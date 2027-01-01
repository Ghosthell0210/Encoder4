"""Gestor de cola FIFO, workers concurrentes, métricas de recursos y entrega >2GB/4GB."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import math
import random
import secrets
import shutil
import time
import traceback
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from hydrogram import Client
from hydrogram.enums import ParseMode
from hydrogram.errors import BadRequest, FloodWait

from config import (
    TELEGRAM_MAX_UPLOAD_BYTES,
    TELEGRAM_PREMIUM_MAX_UPLOAD_BYTES,
    BotConfig,
)
from core import net_guard
from core.archive_tools import (
    DEFAULT_WORKSPACE_TTL_HOURS,
    cleanup_expired_workspace_files,
    is_video_file,
    register_workspace_ttl,
    unique_workspace_path,
)
from core.database import Database
from core.error_classify import classify_download_error
from core.error_dossier import (
    describe_user_error_sentence,
    is_non_actionable_missing_error,
    record_error_entry,
)
from core.fast_transfer import FastTransferPool
from core.ffmpeg_engine import (
    CompressionBloatedError,
    CompressionOptions,
    JobCancelledError,
    compress_video,
)
from core.imdb_meta import fetch_imdb_metadata
from core.job_log_capture import start_job_capture, stop_job_capture
from core.media_probe import MediaInfo, probe_media
from core.media_tools import (
    extract_audio_track,
    generate_thumbnail_frame,
    remux_container,
    split_file_parts,
    split_video_parts,
    verify_video_segment,
)
from core.remux_planner import (
    RemuxPlan,
    build_remux_ffmpeg_cmd,
    format_remux_action_label,
)
from core.resource_monitor import (
    JobResourceMonitor,
    OwnerTelemetry,
    fast_dir_bytes,
    quick_owner_telemetry,
)
from core.net_guard import TORRENT_DISABLED_MSG, is_magnet_link
try:
    from core.compucalitv import (
        fetch_compucalitv_post,
        is_compucalitv_url,
        list_compucalitv_server_candidates,
    )
except ImportError:
    fetch_compucalitv_post = None  # type: ignore
    list_compucalitv_server_candidates = None  # type: ignore
    def is_compucalitv_url(url: str) -> bool:  # type: ignore
        return False

try:
    from core.mega_mkv import (
        fetch_mega_mkv_post,
        is_mega_mkv_url,
        list_mega_mkv_server_candidates,
    )
except ImportError:
    fetch_mega_mkv_post = None  # type: ignore
    list_mega_mkv_server_candidates = None  # type: ignore
    def is_mega_mkv_url(url: str) -> bool:  # type: ignore
        return False

try:
    from core.gatonplayseries import (
        fetch_gatonplay_post,
        is_gatonplay_url,
        list_gatonplay_server_candidates,
    )
except ImportError:
    fetch_gatonplay_post = None  # type: ignore
    list_gatonplay_server_candidates = None  # type: ignore
    def is_gatonplay_url(url: str) -> bool:  # type: ignore
        return False

try:
    from core.gamezfull import fetch_gamezfull_post, is_gamezfull_url
except ImportError:
    fetch_gamezfull_post = None  # type: ignore
    def is_gamezfull_url(url: str) -> bool:  # type: ignore
        return False

try:
    from core.dodi_repacks import fetch_dodi_post, is_dodi_url
except ImportError:
    fetch_dodi_post = None  # type: ignore
    def is_dodi_url(url: str) -> bool:  # type: ignore
        return False

try:
    from core.juegosdepcfull import fetch_juegosdepcfull_post, is_juegosdepcfull_url
except ImportError:
    fetch_juegosdepcfull_post = None  # type: ignore
    def is_juegosdepcfull_url(url: str) -> bool:  # type: ignore
        return False

try:
    from core.submanhwa import (
        SubmanhwaChapter,
        download_chapters_to_zip_pack,
        download_submanhwa_poster,
    )
except ImportError:
    SubmanhwaChapter = None  # type: ignore
    download_chapters_to_zip_pack = None  # type: ignore
    download_submanhwa_poster = None  # type: ignore
from core.ui_helpers import (
    DIVIDER,
    ProgressUpdater,
    TransferProgressTracker,
    build_archive_password_keyboard,
    build_channel_download_keyboard,
    build_job_cancel_keyboard,
    build_live_recording_keyboard,
    build_secondary_server_retry_keyboard,
    build_workspace_saved_keyboard,
    format_channel_release_card,
    format_progress_card,
    format_workspace_saved_card,
    human_duration,
    human_size,
    safe_code,
    safe_code_words,
    safe_edit_text,
    safe_send_message,
    strip_markdown,
)
from core.uploader import (
    DirectLinkStore,
    download_from_url,
    equiv_16_9_height,
    is_non_video_file,
    record_livestream,
    resolve_buzzheavier_download_url,
    upload_to_buzzheavier,
    upload_to_gofile,
)
from core.user_session import UserSessionManager
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.queue")

_DOWNLOAD_RETRY_DELAYS_SEC: tuple[float, ...] = (8.0, 20.0)
_DOWNLOAD_RETRY_MAX_TOTAL_SEC: float = 300.0
_SAME_DOMAIN_COOLDOWN_WINDOW_SEC: float = 5.0
_SAME_DOMAIN_PAUSE_RANGE_SEC: tuple[float, float] = (4.0, 6.0)


async def _wait_cancelable(cancel_event: asyncio.Event, delay_sec: float) -> bool:
    """Espera delay_sec cancelable por cancel_event; devuelve False si se canceló."""
    if cancel_event.is_set():
        return False
    if delay_sec <= 0:
        return True
    try:
        await asyncio.wait_for(cancel_event.wait(), timeout=delay_sec)
        return False
    except asyncio.TimeoutError:
        return not cancel_event.is_set()


_TEMP_SUFFIXES = (".part", ".ytdl", ".temp", ".tmp", ".frag", ".aria2")


def _clear_job_dir_partials(job_dir: Path, *, keep_resumable: bool = False) -> None:
    """Limpia la carpeta del trabajo entre reintentos.

    Con ``keep_resumable`` se conservan solo los archivos con datos que escribe la descarga directa
    (HTTP Range) o Mega con su nombre final: así un corte a mitad de un archivo grande se reanuda
    en vez de empezar de cero. Temporales de yt-dlp (.part, .ytdl), carpetas de fragmentos y
    ficheros vacíos se eliminan siempre. Sin ``keep_resumable`` se borra todo.
    """
    if not job_dir.exists():
        return
    for item in list(job_dir.iterdir()):
        try:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
                continue
            resumable = (
                keep_resumable
                and item.stat().st_size > 0
                and item.suffix.lower() not in _TEMP_SUFFIXES
                and not item.name.lower().startswith("cookies")
            )
            if not resumable:
                item.unlink(missing_ok=True)
        except OSError:
            continue

ActionKind = Literal[
    "compress",
    "leech",
    "remux_mp4",
    "remux_mkv",
    "audio_opus",
    "audio_mp3",
    "record_live_raw",
    "record_live_compress",
]


def _sanitize_summary_for_user(summary: str) -> str:
    """Limpia líneas técnicas largas o rutas internas antes de mostrar errores al usuario."""
    return safe_code(summary, 380, fallback="Error desconocido.")


@dataclass(slots=True)
class CompressionJob:
    job_id: str
    user_id: int
    user_label: str
    chat_id: int
    status_message: Any
    filename: str
    options: CompressionOptions
    source_message: Any = None
    source_url: str = ""
    local_input_path: Path | None = None
    download_max_height: int | None = None
    download_headers: dict[str, str] = field(default_factory=dict)
    download_cookies: list[dict[str, Any]] = field(default_factory=list)
    download_audio_lang: str = ""
    preserve_filename: bool = False
    expected_size: int = 0
    action_kind: ActionKind = "compress"
    expect_video: bool = True
    try_dvr: bool = False
    dedup_key: str = ""
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    stop_dvr_event: asyncio.Event = field(default_factory=asyncio.Event)
    created_at: float = field(default_factory=time.time)
    stage: str = "En cola"
    ffmpeg_pid: int | None = None
    batch_id: str = ""
    batch_index: int = 0
    poster_url: str = ""
    media_meta: dict[str, Any] = field(default_factory=dict)
    source_chat_id: int = 0
    source_message_id: int = 0
    save_to_server: bool = False
    preferred_source_url: str = ""
    preferred_source_label: str = ""
    preferred_provider: str = ""
    excluded_source_urls: list[str] = field(default_factory=list)
    strict_resolution: bool = True
    _poster_card_path: Path | None = None


_AUDIO_LABELS = {
    "sub": "Sub Español",
    "lat": "Latino",
    "cast": "Castellano",
}


POSTER_THUMB_VF = (
    "scale='min(320,iw)':'min(320,ih)':force_original_aspect_ratio=decrease,"
    "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=rgb24,format=yuvj420p"
)
POSTER_CARD_VF = (
    "scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease,"
    "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=rgb24,format=yuvj420p"
)


_POSTER_AIO_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()


def _get_poster_aio_session(aiohttp_mod: Any) -> Any | None:
    """Reutiliza una sesión aiohttp compartida por event loop (segura ante mocks de tests)."""
    try:
        sess_cls = getattr(aiohttp_mod, "ClientSession", None)
        if sess_cls is None or getattr(sess_cls, "__module__", "") != "aiohttp.client":
            return None
        loop = asyncio.get_running_loop()
        sess = _POSTER_AIO_SESSIONS.get(loop)
        if sess is not None and not getattr(sess, "closed", False):
            return sess
        timeout = aiohttp_mod.ClientTimeout(total=20, sock_read=10)
        sess = sess_cls(timeout=timeout)
        _POSTER_AIO_SESSIONS[loop] = sess
        return sess
    except Exception as exc:
        logger.debug("No se pudo inicializar sesión HTTP compartida de carátulas: %s", exc)
        return None


def _is_audiovisual_imdb_candidate(job: CompressionJob, output_path: Path | None = None) -> bool:
    """Devuelve True solo para películas, series y animes (excluye APKs, libros, mangas y archivos no-video)."""
    meta = job.media_meta if isinstance(job.media_meta, dict) else {}
    cat = str(meta.get("category") or "").strip().lower()
    if cat in {"apk", "book", "manga", "pcgame"}:
        return False
    if meta.get("apk_package") or meta.get("apk_version") or str(meta.get("apk_format") or "").upper() in {"APK", "XAPK", "APKM", "APKS"}:
        return False
    src_site = str(meta.get("source_site") or "").strip().lower()
    if src_site in {"uptodown", "apkpure", "submanhwa", "olympus", "gamezfull", "dodi"}:
        return False
    if output_path is not None:
        if output_path.suffix.lower() not in {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}:
            return False
    elif is_non_video_file(job.filename, ""):
        return False
    return bool(str(meta.get("title") or job.filename or "").strip())


async def _enrich_job_with_imdb(job: CompressionJob, output_path: Path | None = None) -> None:
    """Obtiene ficha completa (portada, título, año, rating y sinopsis) desde IMDb con respaldo al sitio origen."""
    if not _is_audiovisual_imdb_candidate(job, output_path):
        return
    meta = job.media_meta if isinstance(job.media_meta, dict) else {}
    if meta.get("_imdb_enriched"):
        return
    job.media_meta = meta
    raw_title = str(meta.get("series_title") or meta.get("title") or Path(job.filename).stem or "").strip()
    raw_year = str(meta.get("year") or "").strip()
    ptype = str(meta.get("post_type") or "").strip().lower()
    is_series = bool(
        meta.get("season")
        or meta.get("episode")
        or ptype in {"tvshows", "animes", "episodes", "series", "tv", "donghua"}
    )
    try:
        import aiohttp

        shared_sess = _get_poster_aio_session(aiohttp)
        imdb_res = await fetch_imdb_metadata(
            raw_title,
            year=raw_year,
            is_series=is_series,
            session=shared_sess,
        )
    except Exception as exc:
        logger.warning("Enriquecimiento IMDb falló para %s: %s", raw_title[:60], exc)
        return
    meta["_imdb_enriched"] = True
    if imdb_res is None:
        return

    if imdb_res.poster_url:
        if job.poster_url and job.poster_url != imdb_res.poster_url and not meta.get("_fallback_poster_url"):
            meta["_fallback_poster_url"] = job.poster_url
        job.poster_url = imdb_res.poster_url
    if imdb_res.overview:
        meta["overview"] = imdb_res.overview
    if imdb_res.rating:
        meta["rating"] = imdb_res.rating
    if imdb_res.year and not meta.get("year"):
        meta["year"] = imdb_res.year
    if imdb_res.title and not meta.get("title"):
        meta["title"] = imdb_res.title
    elif imdb_res.title and not meta.get("season") and not meta.get("episode"):
        meta["title"] = imdb_res.title
    meta["imdb_id"] = imdb_res.imdb_id


async def _download_poster_thumb(
    poster_url: str,
    dest_path: Path,
    *,
    for_photo_card: bool = False,
    referer: str = "",
) -> Path | None:
    """Descarga una carátula completa hasta EOF (con sesión HTTP compartida) y la normaliza."""
    clean_u = (poster_url or "").strip()
    if not clean_u.startswith(("http://", "https://")):
        return None
    raw_path = dest_path.with_suffix(".raw_img")
    try:
        import aiohttp

        safe_u = _validate_external_url(clean_u)
        parsed = urlparse(safe_u)
        eff_ref = referer or f"{parsed.scheme}://{parsed.netloc}/"
        req_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Referer": eff_ref,
        }
        max_img_bytes = 8 * 1024 * 1024
        shared_sess = _get_poster_aio_session(aiohttp)

        async def _read_from(sess_obj: Any) -> bytes | None:
            async with sess_obj.get(
                safe_u,
                headers=req_headers,
                allow_redirects=True,
            ) as resp:
                if resp.status >= 400:
                    logger.warning("Descarga de carátula devolvió HTTP %s (%s)", resp.status, clean_u[:80])
                    return None
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if ctype and not ctype.startswith("image/"):
                    logger.warning("Carátula con Content-Type inesperado '%s' (%s)", ctype, clean_u[:80])
                    return None
                clen_raw = resp.headers.get("Content-Length") or ""
                expected_len = int(clen_raw) if clen_raw.isdigit() else 0
                if expected_len > max_img_bytes:
                    return None
                chunks: list[bytes] = []
                total_read = 0
                while True:
                    chunk = await resp.content.read(65536)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > max_img_bytes:
                        return None
                    chunks.append(chunk)
                blob = b"".join(chunks)
                if len(blob) < 256 or (expected_len > 0 and len(blob) < expected_len):
                    return None
                return blob

        if shared_sess is not None:
            data = await _read_from(shared_sess)
        else:
            timeout = aiohttp.ClientTimeout(total=20, sock_read=10)
            async with aiohttp.ClientSession(timeout=timeout) as tmp_sess:
                data = await _read_from(tmp_sess)
        if not data:
            return None
        raw_path.write_bytes(data)

        vf_filter = POSTER_CARD_VF if for_photo_card else POSTER_THUMB_VF
        q_val = "3" if for_photo_card else "4"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(raw_path),
            "-vf",
            vf_filter,
            "-frames:v",
            "1",
            "-q:v",
            q_val,
            str(dest_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _out, err_bytes = await asyncio.wait_for(proc.communicate(), timeout=15)
        err_txt = (err_bytes or b"").decode("utf-8", "ignore").lower()
        if any(tok in err_txt for tok in ("corrupt", "truncated", "premature end", "invalid data")):
            dest_path.unlink(missing_ok=True)
            return None
        if not for_photo_card and proc.returncode == 0 and dest_path.is_file() and dest_path.stat().st_size > 195 * 1024:
            # Telegram rechaza o degrada miniaturas de video > 200 KB
            proc2 = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-xerror",
                "-i",
                str(raw_path),
                "-vf",
                vf_filter,
                "-frames:v",
                "1",
                "-q:v",
                "8",
                str(dest_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc2.communicate(), timeout=15)
            proc = proc2
        if proc.returncode == 0 and dest_path.is_file() and dest_path.stat().st_size > 0:
            return dest_path
        dest_path.unlink(missing_ok=True)
    except Exception as exc:
        logger.debug("No se pudo descargar/normalizar carátula %s: %s", clean_u[:80], exc)
        dest_path.unlink(missing_ok=True)
    finally:
        with contextlib.suppress(OSError):
            raw_path.unlink(missing_ok=True)
    return None


def _build_delivery_caption(
    job: CompressionJob,
    *,
    action_label: str,
    res_lbl: str,
    in_size: int,
    out_size: int,
    elapsed: float,
    output_path: Path,
) -> str:
    """Construye caption enriquecido para canales/usuarios usando metadatos curados si existen."""
    saved_pct = ((in_size - out_size) / in_size * 100.0) if in_size > 0 and out_size <= in_size else 0.0
    is_doc = is_non_video_file(job.filename, str(output_path))
    meta = job.media_meta or {}

    title_raw = str(meta.get("title") or "").strip()
    season = int(meta.get("season") or 0) if str(meta.get("season") or "").isdigit() else 0
    episode = int(meta.get("episode") or 0) if str(meta.get("episode") or "").isdigit() else 0
    year = str(meta.get("year") or "").strip()
    rating = str(meta.get("rating") or "").strip()
    audio_code = str(meta.get("audio_lang") or job.download_audio_lang or "").strip().lower()
    audio_lbl = _AUDIO_LABELS.get(audio_code, audio_code.upper() if audio_code else "")
    overview = " ".join(str(meta.get("overview") or "").split()).strip()

    apk_pkg = str(meta.get("apk_package") or "").strip()
    apk_ver = str(meta.get("apk_version") or "").strip()
    apk_dev = str(meta.get("apk_developer") or "").strip()
    apk_fmt = str(meta.get("apk_format") or "").strip().upper()
    apk_store = str(meta.get("apk_store") or meta.get("source_site") or "").strip().lower()
    apk_android = str(meta.get("apk_android_req") or "").strip()
    is_apk_job = bool(
        apk_pkg
        or apk_ver
        or apk_fmt in {"APK", "XAPK", "APKM", "APKS"}
        or apk_store in {"uptodown", "apkpure"}
        or output_path.suffix.lower() in {".apk", ".xapk", ".apkm", ".apks"}
    )
    if is_apk_job:
        app_title = title_raw or Path(job.filename).stem or "Aplicación Android"
        try:
            from core.apk_stores import clean_apk_version

            apk_ver = clean_apk_version(apk_ver, app_title)
        except Exception:
            apk_ver = apk_ver.lstrip("vV")
        ver_tag = f" (v{safe_code(apk_ver, 24)})" if (apk_ver and apk_ver.lower() not in app_title.lower()) else ""
        lines = [f"📱 **{safe_code_words(app_title, 78)}{ver_tag}**"]
        if apk_pkg:
            lines.append(f"• **Paquete:** `{safe_code(apk_pkg, 68)}`")
        elif job.filename:
            lines.append(f"• **Archivo:** `{safe_code_words(job.filename, 110)}`")
        fmt_eff = apk_fmt or output_path.suffix.lstrip(".").upper() or "APK"
        fmt_line = f"• **Formato:** `{fmt_eff}`"
        if apk_android:
            fmt_line += f" · **Android:** `{safe_code(apk_android, 24)}`"
        lines.append(fmt_line)
        if apk_store:
            st_lbl = "🟢 Uptodown" if apk_store == "uptodown" else ("🔵 APKPure" if apk_store == "apkpure" else apk_store.title())
            lines.append(f"• **Tienda:** `{st_lbl}`" + (f" ⭐ `{safe_code(rating, 10)}`" if rating and rating != "0" else ""))
        if apk_dev:
            lines.append(f"• **Desarrollador:** `{safe_code_words(apk_dev, 52)}`")
        lines.append(f"• **Peso:** `{human_size(out_size)}` · **Tiempo:** `{human_duration(elapsed)}`")
        if overview:
            cand_cap = "\n".join(lines)
            rem = 1010 - len(cand_cap)
            if rem > 48:
                lines.append(f"• **Descripción:** {safe_code_words(overview, min(380, rem - 18))}")
        return "\n".join(lines)[:1020]

    is_book_job = str(meta.get("category") or "").strip().lower() == "book" or output_path.suffix.lower() in {
        ".epub",
        ".mobi",
        ".azw3",
        ".fb2",
    }
    if is_book_job:
        book_title = title_raw or Path(job.filename).stem or "Libro"
        book_authors = str(meta.get("book_authors") or "").strip()
        book_src = str(meta.get("book_source") or "").strip()
        book_lang = str(meta.get("book_language") or "").strip()
        book_fmt = str(meta.get("book_format") or output_path.suffix.lstrip(".") or "EPUB").strip().upper()
        lines = [f"📚 **{safe_code_words(book_title, 85)}**"]
        if book_authors:
            lines.append(f"• **Autor:** `{safe_code_words(book_authors, 72)}`")
        if job.filename:
            lines.append(f"• **Archivo:** `{safe_code_words(job.filename, 90)}`")
        fmt_line = f"• **Formato:** `{safe_code(book_fmt, 16)}`"
        if book_lang:
            fmt_line += f" · **Idioma:** `{safe_code(book_lang, 20)}`"
        lines.append(fmt_line)
        if book_src:
            lines.append(f"• **Fuente:** `{safe_code_words(book_src, 48)}`")
        lines.append(f"• **Peso:** `{human_size(out_size)}` · **Tiempo:** `{human_duration(elapsed)}`")
        if overview:
            cand_cap = "\n".join(lines)
            rem = 1010 - len(cand_cap)
            if rem > 48:
                lines.append(f"• **Descripción:** {safe_code_words(overview, min(380, rem - 18))}")
        return "\n".join(lines)[:1020]

    is_manga_job = (
        str(meta.get("category") or "").strip().lower() == "manga"
        or output_path.suffix.lower() in {".cbz", ".cbr"}
    )
    if is_manga_job:
        manga_title = title_raw or Path(job.filename).stem or "Manga"
        ch_lbl = str(meta.get("manga_selection_label") or "").strip()
        ch_packed = int(meta.get("manga_chapters_packed") or 1)
        tot_pages = int(meta.get("manga_total_pages") or 0)
        fmt_lbl = (
            f"ZIP ({ch_packed} .cbz adentro)"
            if output_path.suffix.lower() == ".zip"
            else "CBZ"
        )
        lines = [f"📖 **{safe_code_words(manga_title, 85)}**"]
        if ch_lbl:
            lines.append(f"• **Capítulos:** `{safe_code_words(ch_lbl, 64)}`")
        if job.filename:
            lines.append(f"• **Archivo:** `{safe_code_words(job.filename, 90)}`")
        fmt_line = f"• **Formato:** `{fmt_lbl}`"
        if tot_pages > 0:
            fmt_line += f" · **Páginas:** `{tot_pages}`"
        lines.append(fmt_line)
        src_raw = str(meta.get("source_site") or "").strip().lower()
        src_name = "Olympus Scanlation" if src_raw == "olympus" else "SubManhwa"
        lines.append(f"• **Fuente:** `{src_name}`")
        lines.append(f"• **Peso:** `{human_size(out_size)}` · **Tiempo:** `{human_duration(elapsed)}`")
        return "\n".join(lines)[:1020]

    if title_raw:
        ep_tag = f" · S{season or 1:02d}E{episode:02d}" if episode > 0 else ""
        yr_tag = f" ({year})" if (year and year not in title_raw) else ""
        header = f"🎬 **{safe_code_words(title_raw, 80)}{yr_tag}{ep_tag}**"
    else:
        header = f"✅ **{safe_code_words(job.filename, 85)}**"

    lines: list[str] = [header]
    if title_raw and job.filename:
        fname_stem = Path(job.filename).stem.lower().replace("-", " ").replace("_", " ")
        t_clean = title_raw.lower().replace("-", " ").replace("_", " ")
        if fname_stem not in t_clean and t_clean not in fname_stem:
            lines.append(f"• **Archivo:** `{safe_code_words(job.filename, 85)}`")

    extra_tags: list[str] = []
    if audio_lbl:
        extra_tags.append(f"🔊 {audio_lbl}")
    if rating and rating != "0":
        extra_tags.append(f"⭐ {rating}")
    if extra_tags:
        lines.append(f"• **Ficha:** `{' · '.join(extra_tags)}`")

    lines.append(f"• **Acción:** `{safe_code_words(action_label, 80)}`")
    if is_doc:
        lines.append("• **Tipo:** `Documento / Archivo`")
    else:
        site_max_note = str(meta.get("site_max_res_note") or "").strip()
        res_suffix = f" ({safe_code_words(site_max_note, 28)})" if site_max_note else ""
        lines.append(f"• **Resolución:** `{safe_code_words(res_lbl, 28)}`{res_suffix}")

    lines.append(
        f"• **Peso:** `{human_size(in_size)}` → `{human_size(out_size)}` (`-{saved_pct:.1f}%`)"
    )
    lines.append(f"• **Tiempo total:** `{human_duration(elapsed)}`")

    if overview:
        cand_cap = "\n".join(lines)
        rem = 1010 - len(cand_cap)
        if rem > 48:
            lines.append(f"• **Sinopsis:** {safe_code_words(overview, min(420, rem - 16))}")

    return "\n".join(lines)[:1020]


@dataclass(slots=True)
class _PreparedBatchItem:
    batch_index: int
    job: CompressionJob
    status: Literal["pending", "ready", "failed", "cancelled", "uploaded"] = "pending"
    job_dir: Path | None = None
    files_to_send: list[Path] = field(default_factory=list)
    caption: str = ""
    thumb_path: Path | None = None
    duration_sec: int = 0
    width: int = 0
    height: int = 0
    in_size: int = 0
    out_size: int = 0
    elapsed_prep_sec: float = 0.0
    resolution_tag: str = ""
    codec_tag: str = ""
    peak_ram_bytes: int = 0
    avg_ram_bytes: int = 0
    peak_cpu_pct: float = 0.0
    avg_cpu_pct: float = 0.0
    peak_disk_bytes: int = 0
    error_summary: str = ""
    error_category: str = ""


@dataclass(slots=True)
class BatchState:
    batch_id: str
    user_id: int
    chat_id: int
    title: str
    total_count: int
    summary_message: Any = None
    items: dict[int, _PreparedBatchItem] = field(default_factory=dict)
    next_upload_idx: int = 0
    uploading_started: bool = False
    flush_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class QueueManager:
    """Cola FIFO con workers resilientes, límite de disco y auto-reparación."""

    def __init__(
        self,
        client: Client,
        config: BotConfig,
        db: Database,
        direct_store: DirectLinkStore,
        user_session: UserSessionManager,
    ) -> None:
        self.client = client
        self.config = config
        self.db = db
        self.direct_store = direct_store
        self.user_session = user_session
        self.fast_pool = FastTransferPool(
            client,
            workers=config.fast_transfer_workers,
            max_sockets=getattr(config, "fast_transfer_sockets", 4),
        )

        self.bot_start_time = time.time()
        self.concurrency_limit = max(1, min(12, int(getattr(config, "max_concurrent_jobs", 3) or 3)))
        self._pending: dict[str, CompressionJob] = {}
        self._active: dict[str, CompressionJob] = {}
        self._sched_cond = asyncio.Condition()
        self._user_rr_order: list[int] = []
        self._last_dispatched_user_id: int | None = None
        self._user_max_caps: dict[int, int] = {}
        self._user_pref_caps: dict[int, int] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._maint_task: asyncio.Task[None] = None  # type: ignore[assignment]
        self._running = False
        self._shutting_down = False
        self._domain_last_job_end: dict[str, float] = {}
        self._batches: dict[str, BatchState] = {}
        self.pending_retry_jobs: dict[str, dict[str, Any]] = {}
        self.pending_password_prompts: dict[int, dict[str, Any]] = {}
        self._password_prompts_by_job: dict[str, dict[str, Any]] = {}
        self._low_disk_confirms_by_job: dict[str, dict[str, Any]] = {}

        qm_self = self

        class _QueueCompat:
            async def join(self) -> None:
                await qm_self.wait_idle()

            def qsize(self) -> int:
                return len(qm_self._pending)

        self._queue: Any = _QueueCompat()

    async def wait_idle(self) -> None:
        """Espera hasta que la cola no tenga trabajos pendientes ni activos."""
        async with self._sched_cond:
            while self._pending or self._active:
                await self._sched_cond.wait()

    def has_pending_password_prompt(self, user_id: int) -> bool:
        entry = self.pending_password_prompts.get(int(user_id))
        if not entry:
            return False
        fut = entry.get("future")
        return fut is not None and not fut.done()

    def submit_password_input(self, user_id: int, password: str) -> bool:
        entry = self.pending_password_prompts.pop(int(user_id), None)
        if not entry:
            return False
        jid = str(entry.get("job_id") or "")
        if jid:
            self._password_prompts_by_job.pop(jid, None)
        fut = entry.get("future")
        if fut is not None and not fut.done():
            fut.set_result(password)
            return True
        return False

    def resolve_password_prompt_by_job(self, job_id: str, value: str | None = None) -> bool:
        entry = self._password_prompts_by_job.pop(str(job_id), None)
        if not entry:
            return False
        uid = int(entry.get("user_id") or 0)
        cur = self.pending_password_prompts.get(uid)
        if cur is entry:
            self.pending_password_prompts.pop(uid, None)
        fut = entry.get("future")
        if fut is not None and not fut.done():
            fut.set_result(value)
            return True
        return False

    def resolve_low_disk_confirm_by_job(self, job_id: str, approved: bool) -> bool:
        entry = self._low_disk_confirms_by_job.pop(str(job_id), None)
        if not entry:
            return False
        fut = entry.get("future")
        if fut is not None and not fut.done():
            fut.set_result(bool(approved))
            return True
        return False

    async def request_job_low_disk_confirm(
        self,
        job: CompressionJob,
        message_text: str,
        *,
        timeout_sec: float = 180.0,
    ) -> bool:
        if job.cancel_event.is_set():
            raise JobCancelledError("Descarga cancelada por el usuario.")
        loop = asyncio.get_running_loop()
        prev = self._low_disk_confirms_by_job.pop(job.job_id, None)
        if prev:
            pfut = prev.get("future")
            if pfut is not None and not pfut.done():
                pfut.set_result(False)
        fut: asyncio.Future[bool] = loop.create_future()
        kb = None
        try:
            from hydrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "✅ Confirmar y extraer (borrando partes)",
                            callback_data=f"ldconfirm:yes:{job.job_id}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "❌ Cancelar",
                            callback_data=f"ldconfirm:no:{job.job_id}",
                        )
                    ],
                ]
            )
        except Exception as exc:
            logger.warning("No se pudo construir teclado de confirmación poco disco: %s", exc)
        prompt_msg = None
        if self.client is not None and job.chat_id:
            try:
                prompt_msg = await safe_send_message(
                    self.client,
                    job.chat_id,
                    message_text,
                    reply_markup=kb,
                )
            except Exception as exc:
                logger.warning("No se pudo enviar aviso de poco disco para %s: %s", job.job_id, exc)
        self._low_disk_confirms_by_job[job.job_id] = {
            "job_id": job.job_id,
            "user_id": int(job.user_id),
            "future": fut,
            "prompt_msg": prompt_msg,
        }
        job.stage = "Esperando confirmación de poco disco"
        cancel_wait_task = asyncio.create_task(job.cancel_event.wait())
        try:
            done, _ = await asyncio.wait(
                {fut, cancel_wait_task},
                timeout=timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if job.cancel_event.is_set():
                raise JobCancelledError("Descarga cancelada mientras esperaba confirmación de poco disco.")
            if fut in done:
                return bool(fut.result())
            if prompt_msg is not None:
                with contextlib.suppress(Exception):
                    await safe_edit_text(
                        prompt_msg,
                        "⏱️ **Tiempo agotado esperando confirmación de poco disco.** No se borró ninguna parte.",
                    )
            return False
        finally:
            if not cancel_wait_task.done():
                cancel_wait_task.cancel()
            self._low_disk_confirms_by_job.pop(job.job_id, None)

    async def request_job_archive_password(
        self,
        job: CompressionJob,
        archive_name: str,
        *,
        attempt: int = 1,
        max_attempts: int = 3,
        previous_wrong: bool = False,
        timeout_sec: float = 180.0,
    ) -> str | None:
        if job.cancel_event.is_set():
            raise JobCancelledError("Descarga cancelada por el usuario.")
        loop = asyncio.get_running_loop()
        # Cerrar cualquier solicitud anterior del mismo usuario
        prev = self.pending_password_prompts.pop(int(job.user_id), None)
        if prev:
            self._password_prompts_by_job.pop(str(prev.get("job_id") or ""), None)
            pfut = prev.get("future")
            if pfut is not None and not pfut.done():
                pfut.set_result(None)

        fut: asyncio.Future[str | None] = loop.create_future()
        header = (
            f"🔐 **Contraseña incorrecta · Intento {attempt}/{max_attempts}**"
            if previous_wrong
            else "🔐 **Archivo comprimido protegido con contraseña**"
        )
        prompt_text = (
            f"{header}\n"
            f"`{DIVIDER}`\n"
            f"├ **Archivo:** `{safe_code(archive_name, 72)}`\n"
            f"└ **Trabajo:** `{safe_code(job.filename, 64)}` (`{job.job_id}`)\n\n"
            f"No se encontró ninguna contraseña automática válida.\n"
            f"💬 **Responde en este chat con la contraseña** (esperando `{int(timeout_sec)}s`) "
            f"o pulsa **Omitir / Probar otro servidor**."
        )
        prompt_msg = None
        if self.client is not None and job.chat_id:
            with contextlib.suppress(Exception):
                prompt_msg = await safe_send_message(
                    self.client,
                    job.chat_id,
                    prompt_text,
                    reply_markup=build_archive_password_keyboard(job.job_id),
                )

        entry = {
            "job_id": job.job_id,
            "user_id": int(job.user_id),
            "chat_id": int(job.chat_id),
            "future": fut,
            "prompt_msg": prompt_msg,
        }
        self.pending_password_prompts[int(job.user_id)] = entry
        self._password_prompts_by_job[job.job_id] = entry
        job.stage = "Esperando contraseña en Telegram"

        cancel_wait_task = asyncio.create_task(job.cancel_event.wait())
        try:
            done, _ = await asyncio.wait(
                {fut, cancel_wait_task},
                timeout=timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if job.cancel_event.is_set():
                raise JobCancelledError("Descarga cancelada mientras esperaba contraseña.")
            if fut in done:
                res = fut.result()
                return res.strip() if isinstance(res, str) and res.strip() else None
            # Timeout alcanzado
            if prompt_msg is not None:
                with contextlib.suppress(Exception):
                    await safe_edit_text(
                        prompt_msg,
                        f"⏱️ **Tiempo agotado esperando contraseña** para `{safe_code(archive_name, 64)}`.",
                    )
            return None
        finally:
            if not cancel_wait_task.done():
                cancel_wait_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cancel_wait_task
            cur_u = self.pending_password_prompts.get(int(job.user_id))
            if cur_u is entry:
                self.pending_password_prompts.pop(int(job.user_id), None)
            cur_j = self._password_prompts_by_job.get(job.job_id)
            if cur_j is entry:
                self._password_prompts_by_job.pop(job.job_id, None)
            if prompt_msg is not None and fut.done():
                val = fut.result() if not fut.cancelled() else None
                with contextlib.suppress(Exception):
                    if val:
                        await safe_edit_text(
                            prompt_msg,
                            f"🔑 **Probando contraseña ingresada** en `{safe_code(archive_name, 64)}`...",
                        )
                    else:
                        await safe_edit_text(
                            prompt_msg,
                            f"⏭️ **Contraseña omitida** para `{safe_code(archive_name, 64)}`.",
                        )

    def register_batch(
        self,
        batch_id: str,
        *,
        user_id: int,
        chat_id: int,
        title: str,
        total_count: int,
        summary_message: Any = None,
    ) -> BatchState:
        """Registra un lote que esperará a completar todas sus descargas antes de subir en orden."""
        st = BatchState(
            batch_id=batch_id,
            user_id=user_id,
            chat_id=chat_id,
            title=title,
            total_count=max(1, int(total_count)),
            summary_message=summary_message,
        )
        self._batches[batch_id] = st
        return st

    def threads_per_job(self) -> int:
        active_or_pending = max(1, len(self._active) + len(self._pending))
        eff_parallel = max(1, min(self.concurrency_limit, active_or_pending))
        return max(1, int(self.config.max_cpu_threads) // eff_parallel)

    def active_job_pids(self) -> dict[str, int]:
        return {
            jid: job.ffmpeg_pid
            for jid, job in self._active.items()
            if job.ffmpeg_pid is not None
        }

    def has_active_dedup_key(self, key: str) -> bool:
        if not key:
            return False
        return any(j.dedup_key == key for j in self._active.values()) or any(
            j.dedup_key == key for j in self._pending.values()
        )

    def get_queue_snapshot(self) -> tuple[list[CompressionJob], list[CompressionJob]]:
        return list(self._active.values()), list(self._pending.values())

    async def set_concurrency_limit(self, new_limit: int, *, persist: bool = True) -> int:
        clamped = max(1, min(12, int(new_limit)))
        self.concurrency_limit = clamped
        self.config.max_concurrent_jobs = clamped
        if persist and callable(getattr(self.db, "set_setting", None)):
            await self.db.set_setting("max_concurrent_jobs", str(clamped))

        if self._running:
            self._workers = [t for t in self._workers if not t.done()]
            cur_workers = len(self._workers)
            if cur_workers < clamped:
                for idx in range(cur_workers, clamped):
                    self._workers.append(asyncio.create_task(self._worker_loop(idx)))
            async with self._sched_cond:
                self._sched_cond.notify_all()
        return clamped

    async def notify_scheduler(self) -> None:
        """Despierta a los workers cuando cambian los límites de concurrencia."""
        async with self._sched_cond:
            self._sched_cond.notify_all()

    async def load_user_concurrency_overrides(self) -> None:
        """Carga desde SQLite techos por usuario (owner) y preferencias estrictas (usuario)."""
        loaded_max: dict[int, int] = {}
        loaded_pref: dict[int, int] = {}
        if callable(getattr(self.db, "get_all_settings", None)):
            try:
                settings = await self.db.get_all_settings()
                if isinstance(settings, dict):
                    for key, raw_val in settings.items():
                        clean_key = str(key or "").strip()
                        raw_str = str(raw_val if raw_val is not None else "").strip()
                        if not raw_str:
                            continue
                        if clean_key.startswith("user_max_jobs:"):
                            uid_part = clean_key.split(":", 1)[1]
                            if uid_part.isdigit():
                                try:
                                    loaded_max[int(uid_part)] = max(1, min(12, int(raw_str)))
                                except ValueError as exc:
                                    logger.warning("Valor inválido en %s (%r): %s", clean_key, raw_str, exc)
                        elif clean_key.startswith("user_pref_jobs:"):
                            uid_part = clean_key.split(":", 1)[1]
                            if uid_part.isdigit():
                                try:
                                    loaded_pref[int(uid_part)] = max(1, min(12, int(raw_str)))
                                except ValueError as exc:
                                    logger.warning("Valor inválido en %s (%r): %s", clean_key, raw_str, exc)
            except Exception as exc:
                logger.warning("No se pudieron cargar límites por usuario desde BD: %s", exc)
        self._user_max_caps = loaded_max
        self._user_pref_caps = loaded_pref

    def get_global_user_cap(self) -> int:
        return max(1, min(12, int(getattr(self.config, "max_user_concurrent_jobs", 1) or 1)))

    def get_user_max_cap_override(self, user_id: int) -> int | None:
        return self._user_max_caps.get(int(user_id))

    def get_user_effective_ceiling(self, user_id: int) -> int:
        uid = int(user_id)
        override = self._user_max_caps.get(uid)
        if override is not None:
            return max(1, min(12, int(override)))
        return self.get_global_user_cap()

    def get_user_selected_cap(self, user_id: int) -> int | None:
        return self._user_pref_caps.get(int(user_id))

    def get_user_effective_concurrency(self, user_id: int) -> int:
        uid = int(user_id)
        ceiling = self.get_user_effective_ceiling(uid)
        pref = self._user_pref_caps.get(uid)
        if pref is None:
            return ceiling
        return max(1, min(ceiling, int(pref)))

    def get_user_job_counts(self, user_id: int) -> tuple[int, int]:
        uid = int(user_id)
        active_cnt = sum(1 for j in self._active.values() if j.user_id == uid)
        pending_cnt = sum(1 for j in self._pending.values() if j.user_id == uid)
        return active_cnt, pending_cnt

    async def set_user_max_cap(
        self, user_id: int, limit: int | None, *, persist: bool = True
    ) -> int:
        uid = int(user_id)
        if limit is None or int(limit) <= 0:
            self._user_max_caps.pop(uid, None)
            if persist and callable(getattr(self.db, "set_setting", None)):
                await self.db.set_setting(f"user_max_jobs:{uid}", "")
            resolved = self.get_global_user_cap()
        else:
            clamped = max(1, min(12, int(limit)))
            self._user_max_caps[uid] = clamped
            if persist and callable(getattr(self.db, "set_setting", None)):
                await self.db.set_setting(f"user_max_jobs:{uid}", str(clamped))
            resolved = clamped
        await self.notify_scheduler()
        return resolved

    async def set_user_pref_cap(
        self, user_id: int, limit: int | None, *, persist: bool = True
    ) -> int:
        uid = int(user_id)
        ceiling = self.get_user_effective_ceiling(uid)
        if limit is None or int(limit) <= 0:
            self._user_pref_caps.pop(uid, None)
            if persist and callable(getattr(self.db, "set_setting", None)):
                await self.db.set_setting(f"user_pref_jobs:{uid}", "")
            resolved = ceiling
        else:
            clamped = max(1, min(ceiling, int(limit)))
            self._user_pref_caps[uid] = clamped
            if persist and callable(getattr(self.db, "set_setting", None)):
                await self.db.set_setting(f"user_pref_jobs:{uid}", str(clamped))
            resolved = clamped
        await self.notify_scheduler()
        return resolved

    async def start(self) -> None:
        if self._running:
            return
        resolved_conc = max(1, min(12, int(getattr(self.config, "max_concurrent_jobs", 3) or 3)))
        if callable(getattr(self.db, "get_setting", None)):
            try:
                raw_saved = await self.db.get_setting("max_concurrent_jobs", str(resolved_conc))
                resolved_conc = max(1, min(12, int(str(raw_saved).strip())))
            except Exception as exc:
                logger.warning("No se pudo leer max_concurrent_jobs desde BD (%s); usando %d.", exc, resolved_conc)
        self.concurrency_limit = resolved_conc
        self.config.max_concurrent_jobs = resolved_conc
        await self.load_user_concurrency_overrides()
        self._running = True
        self._workers = [
            asyncio.create_task(self._worker_loop(idx))
            for idx in range(self.concurrency_limit)
        ]
        self._maint_task = asyncio.create_task(self._maintenance_loop())
        logger.debug("QueueManager iniciado con %d worker(s).", len(self._workers))

    async def stop(self) -> None:
        self._shutting_down = True
        self._running = False
        await self.cancel_all()
        async with self._sched_cond:
            self._sched_cond.notify_all()
        for t in self._workers:
            t.cancel()
        if self._maint_task is not None:
            self._maint_task.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        if self._maint_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._maint_task
        self._workers.clear()
        self._maint_task = None  # type: ignore[assignment]
        for batch in list(self._batches.values()):
            for item in batch.items.values():
                if item.job_dir is not None:
                    await asyncio.to_thread(shutil.rmtree, item.job_dir, True)
        self._batches.clear()

    @staticmethod
    def _serialize_job(job: CompressionJob) -> dict[str, Any]:
        src_chat_id = job.source_chat_id
        src_msg_id = job.source_message_id
        if job.source_message is not None:
            if not src_chat_id and getattr(job.source_message, "chat", None) is not None:
                src_chat_id = int(getattr(job.source_message.chat, "id", 0) or 0)
            if not src_msg_id:
                src_msg_id = int(getattr(job.source_message, "id", 0) or 0)
        return {
            "job_id": job.job_id,
            "user_id": job.user_id,
            "user_label": job.user_label,
            "chat_id": job.chat_id,
            "filename": job.filename,
            "options": job.options.to_dict(),
            "source_url": job.source_url,
            "local_input_path": str(job.local_input_path) if job.local_input_path is not None else "",
            "download_max_height": job.download_max_height,
            "download_headers": dict(job.download_headers or {}),
            "download_audio_lang": job.download_audio_lang,
            "preserve_filename": bool(job.preserve_filename),
            "expected_size": int(job.expected_size or 0),
            "action_kind": job.action_kind,
            "expect_video": bool(job.expect_video),
            "try_dvr": bool(job.try_dvr),
            "dedup_key": job.dedup_key,
            "poster_url": job.poster_url,
            "media_meta": dict(job.media_meta or {}),
            "source_chat_id": int(src_chat_id or 0),
            "source_message_id": int(src_msg_id or 0),
            "save_to_server": bool(job.save_to_server),
            "preferred_source_url": str(job.preferred_source_url or ""),
            "preferred_source_label": str(job.preferred_source_label or ""),
            "preferred_provider": str(job.preferred_provider or ""),
            "excluded_source_urls": list(job.excluded_source_urls or []),
            "strict_resolution": bool(job.strict_resolution),
            "created_at": float(job.created_at),
        }

    async def _persist_job(self, job: CompressionJob, status: str = "pending") -> None:
        if not hasattr(self.db, "upsert_queued_job"):
            return
        try:
            await self.db.upsert_queued_job(job.job_id, self._serialize_job(job), status=status)
        except Exception as exc:
            logger.debug("No se pudo persistir trabajo %s en SQLite: %s", job.job_id, exc)

    async def _delete_persisted_job(self, job_id: str) -> None:
        if not hasattr(self.db, "delete_queued_job"):
            return
        with contextlib.suppress(Exception):
            await self.db.delete_queued_job(job_id)

    async def restore_pending_jobs(self, *, notify_owner: bool = True) -> int:
        """Restaura trabajos pendientes o interrumpidos tras un reinicio del bot."""
        if not hasattr(self.db, "list_queued_jobs"):
            return 0
        saved = await self.db.list_queued_jobs()
        if not saved:
            return 0

        restored = 0
        for row in saved:
            jid = str(row.get("job_id") or "").strip()
            if not jid or jid in self._pending or jid in self._active:
                continue
            src_url = str(row.get("source_url") or "").strip()
            raw_local = str(row.get("local_input_path") or "").strip()
            local_p = Path(raw_local) if raw_local else None
            src_chat_id = int(row.get("source_chat_id") or 0)
            src_msg_id = int(row.get("source_message_id") or 0)

            if local_p is not None and not local_p.is_file():
                if not src_url and not (src_chat_id and src_msg_id):
                    await self._delete_persisted_job(jid)
                    continue
                local_p = None

            src_msg_obj = None
            if not src_url and local_p is None:
                if src_chat_id and src_msg_id and hasattr(self.client, "get_messages"):
                    try:
                        fetched = await self.client.get_messages(src_chat_id, src_msg_id)
                        if fetched and (fetched.video or fetched.document or fetched.animation):
                            src_msg_obj = fetched
                    except Exception:
                        src_msg_obj = None
                if src_msg_obj is None:
                    await self._delete_persisted_job(jid)
                    continue

            opts = CompressionOptions.from_saved_dict(
                row.get("options") if isinstance(row.get("options"), dict) else None
            )
            job = CompressionJob(
                job_id=jid,
                user_id=int(row.get("user_id") or self.config.owner_id),
                user_label=str(row.get("user_label") or "Usuario"),
                chat_id=int(row.get("chat_id") or self.config.owner_id),
                status_message=None,
                filename=str(row.get("filename") or "video.mp4"),
                options=opts,
                source_message=src_msg_obj,
                source_url=src_url,
                local_input_path=local_p,
                download_max_height=row.get("download_max_height"),
                download_headers=dict(row.get("download_headers") or {}),
                download_audio_lang=str(row.get("download_audio_lang") or ""),
                preserve_filename=bool(row.get("preserve_filename", False)),
                expected_size=int(row.get("expected_size") or 0),
                action_kind=row.get("action_kind") or "compress",
                expect_video=bool(row.get("expect_video", True)),
                try_dvr=bool(row.get("try_dvr", False)),
                dedup_key=str(row.get("dedup_key") or ""),
                poster_url=str(row.get("poster_url") or ""),
                media_meta=dict(row.get("media_meta") or {}),
                source_chat_id=src_chat_id,
                source_message_id=src_msg_id,
                save_to_server=bool(row.get("save_to_server", False)),
                preferred_source_url=str(row.get("preferred_source_url") or ""),
                preferred_source_label=str(row.get("preferred_source_label") or ""),
                preferred_provider=str(row.get("preferred_provider") or ""),
                excluded_source_urls=list(row.get("excluded_source_urls") or []),
                strict_resolution=bool(row.get("strict_resolution", True)),
            )
            await self.enqueue(job)
            restored += 1

        if restored > 0 and notify_owner and self.config.owner_id:
            with contextlib.suppress(Exception):
                await safe_send_message(
                    self.client,
                    self.config.owner_id,
                    f"♻️ **Cola Restaurada Tras Reinicio**\n`{DIVIDER}`\n"
                    f"• Se reencolaron automáticamente `{restored}` trabajo(s) pendiente(s).",
                    disable_web_page_preview=True,
                )
        return restored

    async def check_and_heal_workers(self) -> list[str]:
        if not self._running:
            return []
        events: list[str] = []
        self._workers = [t for t in self._workers if not (t.done() and len(self._workers) > self.concurrency_limit)]
        for idx in range(min(len(self._workers), self.concurrency_limit)):
            task = self._workers[idx]
            if task.done():
                reason = "worker terminado"
                if not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        reason = f"{type(exc).__name__}: {exc}"
                self._workers[idx] = asyncio.create_task(self._worker_loop(idx))
                events.append(f"Worker #{idx + 1} reiniciado ({reason[:80]})")
        while len(self._workers) < self.concurrency_limit:
            idx = len(self._workers)
            self._workers.append(asyncio.create_task(self._worker_loop(idx)))
            events.append(f"Worker #{idx + 1} añadido por concurrencia {self.concurrency_limit}")

        if self._maint_task is None or self._maint_task.done():
            self._maint_task = asyncio.create_task(self._maintenance_loop())
            events.append("Tarea de mantenimiento de enlaces reiniciada")
        return events

    async def enqueue(self, job: CompressionJob) -> int:
        if job.source_message is not None:
            if not job.source_chat_id and getattr(job.source_message, "chat", None) is not None:
                job.source_chat_id = int(getattr(job.source_message.chat, "id", 0) or 0)
            if not job.source_message_id:
                job.source_message_id = int(getattr(job.source_message, "id", 0) or 0)
        async with self._sched_cond:
            self._pending[job.job_id] = job
            if job.user_id not in self._user_rr_order:
                self._user_rr_order.append(job.user_id)
            total = len(self._pending) + len(self._active)
            self._sched_cond.notify_all()
        await self._persist_job(job, status="pending")
        return total

    async def _wake_scheduler(self) -> None:
        async with self._sched_cond:
            self._sched_cond.notify_all()

    @staticmethod
    def _validated_owner_id(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            owner_id = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return owner_id if owner_id > 0 else None

    def get_job_owner_id(self, job_id: str) -> int | None:
        jid = str(job_id or "")
        job = self._active.get(jid) or self._pending.get(jid)
        if job is not None:
            return self._validated_owner_id(getattr(job, "user_id", None))
        for batch in self._batches.values():
            for item in batch.items.values():
                if item.job.job_id == jid:
                    return self._validated_owner_id(getattr(item.job, "user_id", None))
        pw_entry = self._password_prompts_by_job.get(jid)
        if pw_entry is not None:
            return self._validated_owner_id(pw_entry.get("user_id"))
        ld_entry = self._low_disk_confirms_by_job.get(jid)
        if ld_entry is not None:
            return self._validated_owner_id(ld_entry.get("user_id"))
        return None

    def get_password_prompt_owner_id(self, job_id: str) -> int | None:
        entry = self._password_prompts_by_job.get(str(job_id or ""))
        if not entry:
            return None
        future = entry.get("future")
        if future is None or future.done():
            return None
        return self._validated_owner_id(entry.get("user_id"))

    def get_low_disk_confirm_owner_id(self, job_id: str) -> int | None:
        entry = self._low_disk_confirms_by_job.get(str(job_id or ""))
        if not entry:
            return None
        future = entry.get("future")
        if future is None or future.done():
            return None
        return self._validated_owner_id(entry.get("user_id"))

    def cancel_job(self, job_id: str) -> bool:
        self.resolve_password_prompt_by_job(job_id, None)
        self.resolve_low_disk_confirm_by_job(job_id, False)
        job = self._active.get(job_id) or self._pending.get(job_id)
        if job is not None:
            job.cancel_event.set()
            if not self._shutting_down:
                t = asyncio.create_task(self._delete_persisted_job(job_id))
                self._bg_tasks.add(t)

                def _done_del(done_t: asyncio.Task[Any]) -> None:
                    self._bg_tasks.discard(done_t)
                    if not done_t.cancelled():
                        exc = done_t.exception()
                        if exc is not None:
                            logger.warning("Error borrando trabajo cancelado %s: %s", job_id, exc)

                t.add_done_callback(_done_del)
            with contextlib.suppress(RuntimeError):
                tw = asyncio.create_task(self._wake_scheduler())
                self._bg_tasks.add(tw)
                tw.add_done_callback(lambda d: self._bg_tasks.discard(d))
            return True
        for batch in self._batches.values():
            for item in batch.items.values():
                if item.job.job_id == job_id and not item.job.cancel_event.is_set():
                    item.job.cancel_event.set()
                    return True
        return False

    def stop_dvr_job(self, job_id: str) -> bool:
        job = self._active.get(job_id)
        if job is None:
            return False
        job.stop_dvr_event.set()
        return True

    async def cancel_all(self) -> int:
        seen_ids: set[str] = set()
        count = 0
        for job in list(self._active.values()) + list(self._pending.values()):
            self.resolve_password_prompt_by_job(job.job_id, None)
            job.cancel_event.set()
            seen_ids.add(job.job_id)
            count += 1
        for batch in list(self._batches.values()):
            for item in list(batch.items.values()):
                if item.job.job_id not in seen_ids and not item.job.cancel_event.is_set():
                    self.resolve_password_prompt_by_job(item.job.job_id, None)
                    item.job.cancel_event.set()
                    seen_ids.add(item.job.job_id)
                    count += 1
        if not self._shutting_down:
            for jid in seen_ids:
                await self._delete_persisted_job(jid)
        async with self._sched_cond:
            self._sched_cond.notify_all()
        return count

    async def cancel_user_jobs(self, user_id: int) -> int:
        seen_ids: set[str] = set()
        count = 0
        for job in list(self._active.values()) + list(self._pending.values()):
            if job.user_id == user_id:
                self.resolve_password_prompt_by_job(job.job_id, None)
                job.cancel_event.set()
                seen_ids.add(job.job_id)
                count += 1
        for batch in list(self._batches.values()):
            if batch.user_id != user_id:
                continue
            for item in list(batch.items.values()):
                if item.job.job_id not in seen_ids and not item.job.cancel_event.is_set():
                    self.resolve_password_prompt_by_job(item.job.job_id, None)
                    item.job.cancel_event.set()
                    seen_ids.add(item.job.job_id)
                    count += 1
        for jid in seen_ids:
            await self._delete_persisted_job(jid)
        async with self._sched_cond:
            self._sched_cond.notify_all()
        return count

    def purge_temps(self) -> int:
        removed = self.direct_store.cleanup_expired()
        for sub in (self.config.work_dir, self.config.links_dir):
            if not sub.exists():
                continue
            for item in sub.iterdir():
                try:
                    if item.is_dir():
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        item.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    continue
        return removed

    async def _maintenance_loop(self) -> None:
        try:
            while self._running:
                self.direct_store.cleanup_expired()
                with contextlib.suppress(Exception):
                    cleanup_expired_workspace_files(self.config.workspace_dir, self.config.data_dir)
                await asyncio.sleep(300)
        except asyncio.CancelledError:
            return

    def _select_next_fair_job_locked(self) -> CompressionJob | None:
        if not self._pending:
            return None

        pending_jobs = list(self._pending.values())
        active_by_user: dict[int, int] = {}
        for act_job in self._active.values():
            active_by_user[act_job.user_id] = active_by_user.get(act_job.user_id, 0) + 1

        queued_users = [uid for uid in self._user_rr_order if any(j.user_id == uid for j in pending_jobs)]
        for j in pending_jobs:
            if j.user_id not in queued_users:
                queued_users.append(j.user_id)
        self._user_rr_order = list(queued_users)

        if not queued_users:
            return None

        if self._last_dispatched_user_id in queued_users:
            start_pos = (queued_users.index(self._last_dispatched_user_id) + 1) % len(queued_users)
        else:
            start_pos = 0
        rotated_users = queued_users[start_pos:] + queued_users[:start_pos]

        # Límite estricto por usuario: nunca arrancar más trabajos que su límite efectivo
        eligible_users = [
            uid
            for uid in rotated_users
            if active_by_user.get(uid, 0) < self.get_user_effective_concurrency(uid)
        ]
        if not eligible_users:
            return None

        best_user = min(
            eligible_users,
            key=lambda uid: (
                active_by_user.get(uid, 0),
                rotated_users.index(uid),
            ),
        )
        for j in pending_jobs:
            if j.user_id == best_user:
                self._last_dispatched_user_id = best_user
                self._pending.pop(j.job_id, None)
                return j
        return None

    async def _worker_loop(self, worker_idx: int) -> None:
        while self._running:
            cancelled_jobs: list[CompressionJob] = []
            job: CompressionJob | None = None
            try:
                async with self._sched_cond:
                    while self._running:
                        if worker_idx >= self.concurrency_limit:
                            return
                        # Limpiar trabajos cancelados antes de arrancar
                        for jid in list(self._pending.keys()):
                            pj = self._pending[jid]
                            if pj.cancel_event.is_set():
                                self._pending.pop(jid, None)
                                cancelled_jobs.append(pj)
                        if cancelled_jobs:
                            break
                        if len(self._active) < self.concurrency_limit and self._pending:
                            job = self._select_next_fair_job_locked()
                            if job is not None:
                                self._active[job.job_id] = job
                                break
                        await self._sched_cond.wait()
            except asyncio.CancelledError:
                return

            if cancelled_jobs:
                for cj in cancelled_jobs:
                    if not self._shutting_down:
                        await self._delete_persisted_job(cj.job_id)
                    if cj.batch_id:
                        with contextlib.suppress(Exception):
                            await self._mark_batch_item_terminal(
                                cj,
                                status="cancelled",
                                error_summary="Cancelado antes de iniciar.",
                            )
                continue

            if job is None:
                continue

            if hasattr(self.db, "mark_queued_job_status"):
                with contextlib.suppress(Exception):
                    await self.db.mark_queued_job_status(job.job_id, "active")
            try:
                await self._execute_job(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Fallo crítico en worker #%d (job %s): %s", worker_idx, job.job_id, exc, exc_info=True)
            finally:
                async with self._sched_cond:
                    self._active.pop(job.job_id, None)
                    self._sched_cond.notify_all()
                if self._shutting_down:
                    if hasattr(self.db, "mark_queued_job_status"):
                        with contextlib.suppress(Exception):
                            await self.db.mark_queued_job_status(job.job_id, "pending")
                else:
                    await self._delete_persisted_job(job.job_id)

    def _free_disk_bytes(self) -> int:
        usage = shutil.disk_usage(self.config.work_dir)
        reserve = int(float(getattr(self.config, "disk_reserve_gb", 2.0) or 0.0) * (1024**3))
        physical_free = max(0, int(usage.free) - reserve)
        if str(getattr(self.config, "disk_limit_mode", "auto") or "auto").lower() == "manual":
            max_disk_gb = float(getattr(self.config, "max_disk_gb", 0.0) or 0.0)
            if max_disk_gb > 0:
                used_bot = fast_dir_bytes(self.config.work_dir) + fast_dir_bytes(self.config.links_dir)
                budget_free = max(0, int(max_disk_gb * (1024**3)) - used_bot - reserve)
                return min(physical_free, budget_free)
        return physical_free

    async def _resolve_destination_chat(self, job: CompressionJob) -> tuple[int, str]:
        default_cid = int(getattr(self.config, "default_output_channel_id", 0) or 0)
        if hasattr(self.db, "get_effective_output_channel"):
            out_cid, out_title = await self.db.get_effective_output_channel(
                job.user_id, default_channel_id=default_cid
            )
        else:
            out_cid, out_title = await self.db.get_output_channel(job.user_id)
            if not out_cid and default_cid:
                out_cid, out_title = default_cid, f"Grupo {default_cid}"
        if out_cid:
            return out_cid, out_title or str(out_cid)
        return job.chat_id, ""

    async def _send_text_safe(self, chat_id: int, text: str, reply_markup: Any = None) -> None:
        with contextlib.suppress(Exception):
            await safe_send_message(
                self.client,
                chat_id,
                text,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )

    def _owner_telemetry(self, job: CompressionJob) -> OwnerTelemetry | None:
        if job.user_id != self.config.owner_id:
            return None
        return quick_owner_telemetry(self.config.work_dir, self.threads_per_job())

    def _job_res_label(self, job: CompressionJob, info: MediaInfo | None = None) -> str:
        if is_non_video_file(job.filename, job.source_url):
            return "Documento"
        if info is not None and info.width > 0 and info.height > 0:
            if (
                job.action_kind == "compress"
                and job.options.resolution != "original"
                and job.options.resolution.isdigit()
            ):
                return f"{info.width}×{info.height} → {job.options.resolution}p"
            return f"{info.width}×{info.height}"
        if job.download_max_height and job.download_max_height > 0:
            return f"{job.download_max_height}p"
        if job.options.resolution != "original":
            return f"{job.options.resolution}p"
        return "Máxima"

    async def _send_channel_photo_card(
        self,
        *,
        dest_chat_id: int,
        photo_path: Path,
        caption: str,
        reply_markup: Any = None,
    ) -> bool:
        """Envía la foto de ficha usando el bot primero (soporta botones y admin); registra cualquier fallo."""
        if not photo_path or not photo_path.is_file():
            return False
        cap_md = (caption or "")[:1020]
        cap_plain = strip_markdown(cap_md)[:1000]
        send_candidates: list[tuple[str, Any, Any]] = [("bot", self.client, reply_markup)]
        if self.user_session.is_connected and self.user_session.client is not None:
            # Las cuentas de usuario de Telegram no admiten InlineKeyboardMarkup
            send_candidates.append(("user_session", self.user_session.client, None))

        for label, cli, kb in send_candidates:
            if cli is None or not hasattr(cli, "send_photo"):
                continue
            kw: dict[str, Any] = {"chat_id": dest_chat_id, "photo": str(photo_path), "caption": cap_md}
            if kb is not None:
                kw["reply_markup"] = kb
            try:
                await cli.send_photo(**kw)
                return True
            except BadRequest as br:
                err_up = str(br).upper()
                if any(k in err_up for k in ("ENTITY", "PARSE", "TOO_LONG")):
                    try:
                        kw_plain: dict[str, Any] = {
                            "chat_id": dest_chat_id,
                            "photo": str(photo_path),
                            "caption": cap_plain,
                            "parse_mode": ParseMode.DISABLED,
                        }
                        if kb is not None:
                            kw_plain["reply_markup"] = kb
                        await cli.send_photo(**kw_plain)
                        return True
                    except Exception as plain_exc:
                        logger.warning(
                            "send_photo (texto plano, %s) falló en destino %s: %s",
                            label,
                            dest_chat_id,
                            plain_exc,
                        )
                        continue
                logger.warning("send_photo (%s) devolvió BadRequest en destino %s: %s", label, dest_chat_id, br)
            except Exception as exc:
                logger.warning("send_photo (%s) falló en destino %s: %s", label, dest_chat_id, exc)
        return False

    async def _deliver_raw_stream_parts(
        self,
        job: CompressionJob,
        files_to_send: list[Path],
        caption: str,
        thumb_path: Path | None,
        duration_sec: int,
        width: int,
        height: int,
        updater: ProgressUpdater,
        part_index_override: int | None = None,
        total_parts_override: int | None = None,
        notify_dest_summary: bool = True,
    ) -> bool:
        """Entrega archivos resultantes vía Telegram Bot/Premium o enlaces externos."""
        dest_chat_id, dest_title = await self._resolve_destination_chat(job)
        max_tg_bytes = (
            TELEGRAM_PREMIUM_MAX_UPLOAD_BYTES
            if (self.user_session.is_connected and self.user_session.is_premium)
            else TELEGRAM_MAX_UPLOAD_BYTES
        )

        # Determinar destino preferido para archivos que superen 2GB/4GB
        uploader_pref = await self.db.get_setting("large_file_uploader", self.config.large_file_uploader)
        delivered_via_link = False
        res_txt = f"{width}×{height}" if width > 0 and height > 0 else self._job_res_label(job)

        if uploader_pref == "split":
            expanded_files: list[Path] = []
            for fp in files_to_send:
                if fp.is_file() and fp.stat().st_size > max_tg_bytes:
                    sub_dir = fp.parent / f"split_sub_{fp.stem}"
                    sub_parts = await split_file_parts(
                        fp, sub_dir, duration_sec=float(duration_sec), max_part_bytes=max_tg_bytes - 10 * 1024 * 1024
                    )
                    expanded_files.extend(sub_parts)
                else:
                    expanded_files.append(fp)
            files_to_send = expanded_files

        total_parts_cnt = total_parts_override or len(files_to_send)

        async def _fallback_to_origin(reason: str) -> None:
            nonlocal dest_chat_id, dest_title
            logger.warning("Destino %s rechazó entrega (%s); cayendo a chat origen %s.", dest_chat_id, reason, job.chat_id)
            dest_chat_id = job.chat_id
            dest_title = ""
            await self._send_text_safe(
                job.chat_id,
                "⚠️ **No pude enviar al destino configurado en `/canal`** "
                f"(`{safe_code(reason, 90)}`).\n"
                "En un grupo ejecuta `/canal aqui`, o indica el ID numérico negativo (`-100...`). "
                "Entregando el resultado aquí directamente:",
            )

        poster_card_path = getattr(job, "_poster_card_path", None)
        if poster_card_path is None and files_to_send:
            meta_obj = job.media_meta if isinstance(job.media_meta, dict) else {}
            poster_candidates: list[str] = []
            if job.poster_url:
                poster_candidates.append(job.poster_url)
            fb_poster = str(meta_obj.get("_fallback_poster_url") or "").strip()
            if fb_poster and fb_poster not in poster_candidates:
                poster_candidates.append(fb_poster)
            for cand_u in poster_candidates:
                try:
                    dl_card = await _download_poster_thumb(
                        cand_u,
                        files_to_send[0].parent / "poster_card.jpg",
                        for_photo_card=True,
                    )
                    if dl_card is not None and dl_card.is_file():
                        poster_card_path = dl_card
                        job._poster_card_path = dl_card
                        break
                except Exception as card_exc:
                    logger.warning("Fallo descargando carátula para ficha (%s): %s", cand_u[:80], card_exc)

        photo_card_sent = False
        for idx, part_path in enumerate(files_to_send, start=1):
            if job.cancel_event.is_set():
                raise JobCancelledError("Entrega cancelada por el usuario.")

            part_num = part_index_override if (part_index_override is not None and len(files_to_send) == 1) else idx
            part_size = part_path.stat().st_size

            if idx == 1 and poster_card_path is not None and poster_card_path.is_file():
                photo_card_sent = await self._send_channel_photo_card(
                    dest_chat_id=dest_chat_id,
                    photo_path=poster_card_path,
                    caption=caption[:1020],
                    reply_markup=None,
                )

            if idx == 1 and photo_card_sent:
                part_caption = f"📦 **Archivo:** `{safe_code_words(part_path.name, 110)}`"
                if total_parts_cnt > 1:
                    part_caption += f"\n📦 **Parte:** `{part_num}/{total_parts_cnt}`"
            else:
                part_caption = caption if total_parts_cnt <= 1 else f"{caption}\n📦 **Parte:** `{part_num}/{total_parts_cnt}`"

            if part_size <= max_tg_bytes:
                send_client = (
                    self.user_session.client
                    if (part_size > TELEGRAM_MAX_UPLOAD_BYTES and self.user_session.is_connected and self.user_session.client)
                    else self.client
                )
                target_label = "Telegram"
                tracker = TransferProgressTracker()
                await updater.update(
                    format_progress_card(
                        title=f"📤 **Subiendo a {target_label}...**",
                        filename=part_path.name,
                        percent=0.0,
                        done_bytes=0,
                        total_bytes=part_size,
                        speed_text="Iniciando...",
                        eta_sec=0.0,
                        resolution=res_txt,
                        extra_line=f"**Parte:** `{part_num}/{total_parts_cnt}`" if total_parts_cnt > 1 else "",
                        job_id=job.job_id,
                        owner_telemetry=self._owner_telemetry(job),
                    ),
                    reply_markup=build_job_cancel_keyboard(job.job_id),
                    force=True,
                )

                async def _tg_prog(current: int, total: int) -> None:
                    if job.cancel_event.is_set():
                        raise JobCancelledError("Subida cancelada.")
                    pct = (current / total * 100.0) if total > 0 else 0.0
                    spd_bps, eta_s = tracker.update(current, total)
                    spd_lbl = f"{human_size(spd_bps)}/s" if spd_bps > 0 else "Calculando..."
                    await updater.update(
                        format_progress_card(
                            title=f"📤 **Subiendo a {target_label}...**",
                            filename=part_path.name,
                            percent=pct,
                            done_bytes=current,
                            total_bytes=total,
                            speed_text=spd_lbl,
                            eta_sec=eta_s,
                            resolution=res_txt,
                            extra_line=f"**Parte:** `{part_num}/{total_parts_cnt}`" if total_parts_cnt > 1 else "",
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                    )

                use_plain_caption = False
                is_doc = bool(
                    job.options.send_as_document
                    or part_path.suffix.lower() not in {".mp4", ".mkv", ".webm", ".mov"}
                )
                for attempt in range(4):
                    cap_to_send = strip_markdown(part_caption)[:1024] if use_plain_caption else part_caption[:1024]
                    extra_kw = {"parse_mode": ParseMode.DISABLED} if use_plain_caption else {}
                    try:
                        sent_fast = False
                        if part_size >= 4 * 1024 * 1024 and hasattr(self.fast_pool, "send_media_fast"):
                            try:
                                await self.fast_pool.send_media_fast(
                                    send_client=send_client,
                                    chat_id=dest_chat_id,
                                    file_path=part_path,
                                    caption=cap_to_send,
                                    parse_mode=ParseMode.DISABLED if use_plain_caption else ParseMode.MARKDOWN,
                                    as_document=is_doc,
                                    duration_sec=duration_sec,
                                    width=width,
                                    height=height,
                                    thumb_path=thumb_path,
                                    cancel_event=job.cancel_event,
                                    on_progress=_tg_prog,
                                )
                                sent_fast = True
                            except (JobCancelledError, FloodWait):
                                raise
                            except asyncio.CancelledError:
                                if job.cancel_event.is_set():
                                    raise JobCancelledError("Subida cancelada.")
                                raise
                            except BadRequest as fast_br:
                                err_fast_up = str(fast_br).upper()
                                if any(
                                    k in err_fast_up
                                    for k in (
                                        "USER_IS_BOT",
                                        "PEER_ID_INVALID",
                                        "CHAT_WRITE_FORBIDDEN",
                                        "CHANNEL_PRIVATE",
                                        "CHAT_ID_INVALID",
                                        "ENTITY",
                                        "PARSE",
                                        "TOO_LONG",
                                    )
                                ):
                                    raise
                                logger.warning(
                                    "SendMedia MTProto devolvió %s; usando respaldo estándar.",
                                    fast_br,
                                )
                            except Exception as fast_exc:
                                logger.warning(
                                    "Subida paralela MTProto falló (%s): %s; usando respaldo estándar.",
                                    type(fast_exc).__name__,
                                    fast_exc,
                                )

                        if not sent_fast:
                            if is_doc:
                                await send_client.send_document(
                                    chat_id=dest_chat_id,
                                    document=str(part_path),
                                    caption=cap_to_send,
                                    thumb=str(thumb_path) if thumb_path and thumb_path.is_file() else None,
                                    progress=_tg_prog,
                                    **extra_kw,
                                )
                            else:
                                await send_client.send_video(
                                    chat_id=dest_chat_id,
                                    video=str(part_path),
                                    caption=cap_to_send,
                                    duration=max(0, int(duration_sec)),
                                    width=max(0, int(width)),
                                    height=max(0, int(height)),
                                    thumb=str(thumb_path) if thumb_path and thumb_path.is_file() else None,
                                    supports_streaming=True,
                                    progress=_tg_prog,
                                    **extra_kw,
                                )
                        break
                    except FloodWait as fw:
                        await asyncio.sleep(min(float(getattr(fw, "value", 5) or 5) + 1.0, 40.0))
                    except BadRequest as br:
                        err_up = str(br).upper()
                        if dest_chat_id != job.chat_id and any(
                            k in err_up
                            for k in ("USER_IS_BOT", "PEER_ID_INVALID", "CHAT_WRITE_FORBIDDEN", "CHANNEL_PRIVATE", "CHAT_ID_INVALID")
                        ):
                            await _fallback_to_origin(str(br))
                            continue
                        if not use_plain_caption and (
                            "ENTITY" in err_up or "PARSE" in err_up or "TOO_LONG" in err_up
                        ):
                            use_plain_caption = True
                            continue
                        if attempt >= 3:
                            raise
                        await asyncio.sleep(2.0)
                    except Exception:
                        if attempt >= 3:
                            raise
                        await asyncio.sleep(2.0)
            else:
                delivered_via_link = True
                ext_tracker = TransferProgressTracker()
                await updater.update(
                    format_progress_card(
                        title=f"☁️ **Subiendo archivo >2GB vía `{uploader_pref}`...**",
                        filename=part_path.name,
                        percent=0.0,
                        done_bytes=0,
                        total_bytes=part_size,
                        speed_text="Subiendo...",
                        eta_sec=0.0,
                        resolution=res_txt,
                        extra_line=f"**Parte:** `{part_num}/{total_parts_cnt}`" if total_parts_cnt > 1 else "",
                        job_id=job.job_id,
                        owner_telemetry=self._owner_telemetry(job),
                    ),
                    reply_markup=build_job_cancel_keyboard(job.job_id),
                    force=True,
                )

                async def _ext_prog(done: int, total: int, reported_speed: float = 0.0) -> None:
                    if job.cancel_event.is_set():
                        raise JobCancelledError("Subida cancelada por el usuario.")
                    eff_tot = total or part_size
                    pct = (done / eff_tot * 100.0) if eff_tot > 0 else 0.0
                    spd_bps, eta_s = ext_tracker.update(done, eff_tot, reported_speed)
                    spd_lbl = f"{human_size(spd_bps)}/s" if spd_bps > 0 else "Calculando..."
                    await updater.update(
                        format_progress_card(
                            title=f"☁️ **Subiendo archivo >2GB vía `{uploader_pref}`...**",
                            filename=part_path.name,
                            percent=pct,
                            done_bytes=done,
                            total_bytes=eff_tot,
                            speed_text=spd_lbl,
                            eta_sec=eta_s,
                            resolution=res_txt,
                            extra_line=f"**Parte:** `{part_num}/{total_parts_cnt}`" if total_parts_cnt > 1 else "",
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                    )

                page_link = ""
                if uploader_pref == "direct_http" and self.direct_store.enabled:
                    link = self.direct_store.register_file(part_path)
                    dl_link = link
                elif uploader_pref == "buzzheavier":
                    link = await upload_to_buzzheavier(
                        part_path,
                        on_progress=_ext_prog,
                        cancel_event=job.cancel_event,
                    )
                    dl_link = await resolve_buzzheavier_download_url(link, part_path=part_path)
                    page_link = link
                else:
                    link = await upload_to_gofile(
                        part_path,
                        token=self.config.gofile_token,
                        on_progress=_ext_prog,
                        cancel_event=job.cancel_event,
                    )
                    dl_link = link

                ch_fmt = str((job.media_meta or {}).get("apk_format") or part_path.suffix.lstrip(".")).upper()
                ch_is_vid = bool(is_video_file(part_path))
                ch_kb = build_channel_download_keyboard(
                    download_url=dl_link,
                    stream_url=link if ch_is_vid else "",
                    page_url=page_link if not ch_is_vid else "",
                    package_type=ch_fmt if not ch_is_vid else "",
                    size_bytes=part_size,
                    is_video=ch_is_vid,
                )
                if dest_chat_id != job.chat_id:
                    msg_txt = format_channel_release_card(
                        caption=part_caption,
                        filename=part_path.name,
                        size_bytes=part_size,
                        download_url=dl_link,
                        stream_url=link if ch_is_vid else "",
                        page_url=page_link if not ch_is_vid else "",
                        package_type=ch_fmt if not ch_is_vid else "",
                        is_video=ch_is_vid,
                        has_button=ch_kb is not None,
                    )
                else:
                    url_lines = [f"🌐 **URL:** {link}"]
                    if dl_link and dl_link != link:
                        url_lines.append(f"📥 **Descarga directa:** {dl_link}")
                    msg_txt = (
                        f"🔗 **Enlace de Descarga ({safe_code(uploader_pref, 24)})**\n"
                        f"`{DIVIDER}`\n"
                        f"{part_caption}\n\n"
                        + "\n".join(url_lines)
                    )
                try:
                    await safe_send_message(
                        self.client,
                        dest_chat_id,
                        msg_txt,
                        reply_markup=ch_kb,
                        disable_web_page_preview=True,
                    )
                except BadRequest as br:
                    if dest_chat_id != job.chat_id and any(
                        k in str(br).upper()
                        for k in ("USER_IS_BOT", "PEER_ID_INVALID", "CHAT_WRITE_FORBIDDEN", "CHANNEL_PRIVATE", "CHAT_ID_INVALID")
                    ):
                        await _fallback_to_origin(str(br))
                        await safe_send_message(
                            self.client,
                            dest_chat_id,
                            msg_txt,
                            reply_markup=ch_kb,
                            disable_web_page_preview=True,
                        )
                    else:
                        raise

                # Si un APK/XAPK superó el límite de Telegram, guardarlo también en /ls para descarga directa
                if part_path.suffix.lower() in {".apk", ".xapk", ".apkm", ".apks"} and self.config.workspace_dir:
                    with contextlib.suppress(Exception):
                        saved_apk_path = unique_workspace_path(self.config.workspace_dir, part_path.name)
                        try:
                            shutil.move(str(part_path), str(saved_apk_path))
                        except OSError:
                            await asyncio.to_thread(shutil.copy2, str(part_path), str(saved_apk_path))
                            part_path.unlink(missing_ok=True)
                        apk_expires = register_workspace_ttl(
                            self.config.workspace_dir, self.config.data_dir, saved_apk_path
                        )
                        ws_tok, st_u, dl_u = "", "", ""
                        srv_p = int(getattr(self.config, "direct_link_port", 8080) or 8080)
                        if self.direct_store is not None and hasattr(self.direct_store, "register_workspace_file"):
                            with contextlib.suppress(Exception):
                                if not self.direct_store.get_effective_base_url():
                                    await self.direct_store.auto_detect_public_url()
                                rel_apk = saved_apk_path.resolve().relative_to(self.config.workspace_dir.resolve()).as_posix()
                                ws_tok, st_u, dl_u, _ = self.direct_store.register_workspace_file(
                                    rel_apk,
                                    owner_id=job.user_id,
                                    expires_at=apk_expires,
                                )
                                srv_p = int(self.direct_store.status_summary().get("port") or srv_p)
                        apk_saved_msg = format_workspace_saved_card(
                            filename=saved_apk_path.name,
                            size_bytes=part_size,
                            stream_url=st_u,
                            download_url=dl_u,
                            ttl_hours=DEFAULT_WORKSPACE_TTL_HOURS,
                            port=srv_p,
                            is_video=False,
                        )
                        apk_saved_kb = (
                            build_workspace_saved_keyboard(ws_tok, st_u, dl_u, is_video=False)
                            if ws_tok
                            else None
                        )
                        await self._send_text_safe(job.chat_id, apk_saved_msg, reply_markup=apk_saved_kb)

        if notify_dest_summary and dest_chat_id != job.chat_id:
            await self._send_text_safe(
                job.chat_id,
                f"✅ **Entregado en canal destino:** `{safe_code(dest_title, 48)}` (`{safe_code(job.filename, 40)}`)",
            )
        return delivered_via_link

    async def _execute_job(self, job: CompressionJob) -> None:
        job_dir = self.config.work_dir / f"job_{job.job_id}"
        job_dir.mkdir(parents=True, exist_ok=True)
        if job.status_message is None:
            with contextlib.suppress(Exception):
                job.status_message = await safe_send_message(
                    self.client,
                    job.chat_id,
                    f"⏳ **Iniciando `{safe_code(job.filename, 52)}`...**\n`{DIVIDER}`\n└ Trabajo `{job.job_id}`",
                    reply_markup=build_job_cancel_keyboard(job.job_id),
                    disable_web_page_preview=True,
                )
        updater = ProgressUpdater(job.status_message, min_interval_sec=self.config.progress_interval_sec)

        collector, ctx_token = start_job_capture(job.job_id)
        collector.add_step(f"Iniciando trabajo ({job.action_kind})", job.filename)
        monitor = JobResourceMonitor(watch_dirs=[job_dir])
        monitor.start()
        t_start = time.monotonic()

        input_path: Path | None = None
        output_path: Path | None = None
        thumb_path: Path | None = None
        delivered_via_link = False
        url_domain_key = ""
        defer_cleanup = False

        try:
            # 1) ADQUISICIÓN DEL ARCHIVO FUENTE
            if job.local_input_path is not None and job.local_input_path.is_file():
                input_path = job.local_input_path
                job.stage = "Preparando archivo local"
                collector.add_step(job.stage)
            elif job.source_message is not None:
                job.stage = "Descargando de Telegram"
                collector.add_step(job.stage)
                dl_tracker = TransferProgressTracker()
                res_lbl = self._job_res_label(job)
                await updater.update(
                    format_progress_card(
                        title="📥 **Descargando de Telegram...**",
                        filename=job.filename,
                        percent=0.0,
                        done_bytes=0,
                        total_bytes=job.expected_size,
                        speed_text="Conectando...",
                        eta_sec=0.0,
                        resolution=res_lbl,
                        job_id=job.job_id,
                        owner_telemetry=self._owner_telemetry(job),
                    ),
                    reply_markup=build_job_cancel_keyboard(job.job_id),
                    force=True,
                )
                dl_dest = job_dir / job.filename

                async def _dl_cb(done: int, total: int) -> None:
                    pct = (done / total * 100.0) if total > 0 else 0.0
                    spd_bps, eta_s = dl_tracker.update(done, total)
                    spd_txt = f"{human_size(spd_bps)}/s" if spd_bps > 0 else "Calculando..."
                    await updater.update(
                        format_progress_card(
                            title="📥 **Descargando de Telegram...**",
                            filename=job.filename,
                            percent=pct,
                            done_bytes=done,
                            total_bytes=total,
                            speed_text=spd_txt,
                            eta_sec=eta_s,
                            resolution=res_lbl,
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                    )

                input_path = await self.fast_pool.download_media_fast(
                    job.source_message,
                    dl_dest,
                    cancel_event=job.cancel_event,
                    on_progress=_dl_cb,
                )
            elif job.source_url:
                res_lbl = self._job_res_label(job)
                job_meta = job.media_meta if isinstance(job.media_meta, dict) else {}
                if (
                    str(job_meta.get("category") or "").strip().lower() == "manga"
                    and isinstance(job_meta.get("manga_chapters"), list)
                    and download_chapters_to_zip_pack is not None
                    and SubmanhwaChapter is not None
                ):
                    raw_chaps = job_meta["manga_chapters"]
                    ch_objs = [
                        SubmanhwaChapter(
                            index=int(c.get("index") or i),
                            label=str(c.get("label") or f"Cap. {i}"),
                            url=str(c.get("url") or job.source_url),
                            chapter_num=c.get("chapter_num"),
                            title=str(c.get("title") or ""),
                            release_date=str(c.get("release_date") or ""),
                        )
                        for i, c in enumerate(raw_chaps, start=1)
                        if isinstance(c, dict)
                    ]
                    manga_title = str(job_meta.get("title") or Path(job.filename).stem or "Manga")
                    sel_label = str(job_meta.get("manga_selection_label") or "")
                    src_raw = str(job_meta.get("source_site") or "").strip().lower()
                    src_lbl = "Olympus" if src_raw == "olympus" else "SubManhwa"
                    job.stage = "Descargando páginas de manga"
                    collector.add_step(job.stage, f"{len(ch_objs)} cap(s)")
                    await updater.update(
                        format_progress_card(
                            title=f"📖 **Descargando Manga {src_lbl}...**",
                            filename=job.filename,
                            percent=0.0,
                            speed_text="Extrayendo capítulos...",
                            resolution=f"{len(ch_objs)} cap(s)",
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                        force=True,
                    )

                    async def _manga_prog(
                        ch_lbl: str,
                        done_ch: int,
                        tot_ch: int,
                        done_p: int,
                        tot_p: int,
                        bytes_done: int,
                    ) -> None:
                        if tot_ch > 1:
                            ch_frac = (done_p / tot_p) if tot_p > 0 else 0.0
                            pct = min(99.5, ((done_ch + ch_frac) / tot_ch) * 100.0)
                            extra_s = f"**Capítulo:** `{safe_code(ch_lbl, 28)}` (`{min(done_ch + 1, tot_ch)}/{tot_ch}` · `{done_p}/{tot_p} págs`)"
                        else:
                            pct = min(99.5, (done_p / tot_p * 100.0)) if tot_p > 0 else 0.0
                            extra_s = f"**Capítulo:** `{safe_code(ch_lbl, 28)}` · `{done_p}/{tot_p} págs`"
                        await updater.update(
                            format_progress_card(
                                title="📖 **Empaquetando Manga (CBZ/ZIP)...**",
                                filename=job.filename,
                                percent=pct,
                                done_bytes=bytes_done,
                                speed_text=f"{done_p}/{tot_p} pág",
                                resolution="ZIP (.cbz)" if tot_ch > 1 else "CBZ",
                                extra_line=extra_s,
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_job_cancel_keyboard(job.job_id),
                        )

                    try:
                        pack_res = await download_chapters_to_zip_pack(
                            manga_title,
                            ch_objs,
                            job_dir / "manga_pack",
                            selection_label=sel_label,
                            cancel_event=job.cancel_event,
                            on_progress=_manga_prog,
                        )
                    except asyncio.CancelledError as exc:
                        raise JobCancelledError("Descarga de manga cancelada por el usuario.") from exc

                    input_path = pack_res.output_path
                    job.filename = input_path.name
                    job_meta["manga_total_pages"] = pack_res.total_pages
                    job_meta["manga_chapters_packed"] = pack_res.chapters_packed
                    job_meta["manga_pack_mode"] = pack_res.mode
                    if job.poster_url and download_submanhwa_poster is not None:
                        dl_p = await download_submanhwa_poster(
                            job.poster_url, job_dir / "poster_thumb_raw.jpg"
                        )
                        if dl_p is not None and dl_p.is_file():
                            job._poster_card_path = dl_p
                            (job_dir / "poster_thumb.jpg").write_bytes(dl_p.read_bytes())
                elif job.try_dvr:
                    job.stage = "Grabando Directo (DVR)"
                    collector.add_step(job.stage)
                    await updater.update(
                        format_progress_card(
                            title="🔴 **Grabando Transmisión en Vivo (DVR)...**",
                            filename=job.filename,
                            speed_text="En vivo...",
                            resolution=res_lbl,
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_live_recording_keyboard(job.job_id),
                        force=True,
                    )

                    async def _dvr_prog(done: int, _tot: int, spd: float) -> None:
                        spd_txt = f"{human_size(spd)}/s" if spd > 0 else "En vivo..."
                        await updater.update(
                            format_progress_card(
                                title="🔴 **Grabando Directo (DVR)...**",
                                filename=job.filename,
                                done_bytes=done,
                                speed_text=spd_txt,
                                resolution=res_lbl,
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_live_recording_keyboard(job.job_id),
                        )

                    refresh_cb = (job.media_meta or {}).get("_dvr_refresh_cb") if isinstance(job.media_meta, dict) else None
                    input_path = await record_livestream(
                        job.source_url,
                        job_dir,
                        self.config.bin_dir,
                        cancel_event=job.cancel_event,
                        max_height=job.download_max_height,
                        stop_event=job.stop_dvr_event,
                        on_progress=_dvr_prog,
                        headers=job.download_headers,
                        refresh_url_cb=refresh_cb if callable(refresh_cb) else None,
                    )
                elif is_magnet_link(job.source_url) or job.source_url.lower().endswith(".torrent"):
                    raise RuntimeError(TORRENT_DISABLED_MSG)
                else:
                    job.stage = "Descargando desde URL"
                    collector.add_step(job.stage)
                    url_tracker = TransferProgressTracker()
                    await updater.update(
                        format_progress_card(
                            title="🌐 **Descargando desde URL...**",
                            filename=job.filename,
                            percent=0.0,
                            done_bytes=0,
                            total_bytes=job.expected_size,
                            speed_text="Iniciando...",
                            eta_sec=0.0,
                            resolution=res_lbl,
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                        force=True,
                    )

                    url_extra_stage = ""

                    async def _url_prog(done: int, total: int, spd: float) -> None:
                        pct = (done / total * 100.0) if total > 0 else 0.0
                        spd_bps, eta_s = url_tracker.update(done, total, reported_speed=spd)
                        spd_txt = f"{human_size(spd_bps)}/s" if spd_bps > 0 else "Calculando..."
                        await updater.update(
                            format_progress_card(
                                title="🌐 **Descargando URL...**",
                                filename=job.filename,
                                percent=pct,
                                done_bytes=done,
                                total_bytes=total,
                                speed_text=spd_txt,
                                eta_sec=eta_s,
                                resolution=res_lbl,
                                extra_line=f"**Estado:** `{safe_code(url_extra_stage, 48)}`" if url_extra_stage else "",
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_job_cancel_keyboard(job.job_id),
                        )

                    async def _url_stage(stage_lbl: str) -> None:
                        nonlocal url_extra_stage
                        url_extra_stage = stage_lbl
                        job.stage = stage_lbl
                        collector.add_step(stage_lbl)
                        await updater.update(
                            format_progress_card(
                                title="🌐 **Descargando URL...**",
                                filename=job.filename,
                                percent=0.0,
                                done_bytes=0,
                                total_bytes=job.expected_size,
                                speed_text="Preparando...",
                                eta_sec=0.0,
                                resolution=res_lbl,
                                extra_line=f"**Estado:** `{safe_code(stage_lbl, 48)}`",
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_job_cancel_keyboard(job.job_id),
                        )

                    domain_key = net_guard.normalize_domain_key(job.source_url)
                    if domain_key:
                        last_end = self._domain_last_job_end.get(domain_key, 0.0)
                        if last_end > 0.0 and (time.monotonic() - last_end) < _SAME_DOMAIN_COOLDOWN_WINDOW_SEC:
                            pause_sec = random.uniform(*_SAME_DOMAIN_PAUSE_RANGE_SEC)
                            job.stage = "Pausa entre capítulos"
                            logger.info(
                                "Pausa entre capítulos para %s (%s): esperando %.2fs.",
                                domain_key,
                                job.job_id,
                                pause_sec,
                            )
                            if not await _wait_cancelable(job.cancel_event, pause_sec):
                                raise JobCancelledError("Trabajo cancelado durante pausa entre capítulos.")
                            job.stage = "Descargando desde URL"
                        url_domain_key = domain_key

                    async def _req_arc_pw(
                        arc_name: str,
                        attempt: int = 1,
                        max_attempts: int = 3,
                        previous_wrong: bool = False,
                    ) -> str | None:
                        return await self.request_job_archive_password(
                            job,
                            arc_name,
                            attempt=attempt,
                            max_attempts=max_attempts,
                            previous_wrong=previous_wrong,
                        )

                    async def _req_low_disk_confirm(msg_text: str) -> bool:
                        return await self.request_job_low_disk_confirm(job, msg_text)

                    retry_deadline = time.monotonic() + _DOWNLOAD_RETRY_MAX_TOTAL_SEC
                    dl_res_report: dict[str, Any] = {}
                    extra_dl_kwargs: dict[str, Any] = {}
                    try:
                        dl_params = inspect.signature(download_from_url).parameters
                        accepts_var_kw = any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in dl_params.values()
                        )
                        if accepts_var_kw or "preferred_source_url" in dl_params:
                            extra_dl_kwargs["preferred_source_url"] = job.preferred_source_url
                        if accepts_var_kw or "preferred_provider" in dl_params:
                            extra_dl_kwargs["preferred_provider"] = job.preferred_provider
                        if accepts_var_kw or "excluded_source_urls" in dl_params:
                            extra_dl_kwargs["excluded_source_urls"] = list(job.excluded_source_urls or [])
                        if accepts_var_kw or "strict_resolution" in dl_params:
                            extra_dl_kwargs["strict_resolution"] = bool(job.strict_resolution)
                        if accepts_var_kw or "on_stage" in dl_params:
                            extra_dl_kwargs["on_stage"] = _url_stage
                        if accepts_var_kw or "request_archive_password" in dl_params:
                            extra_dl_kwargs["request_archive_password"] = _req_arc_pw
                        if accepts_var_kw or "request_low_disk_confirm" in dl_params:
                            extra_dl_kwargs["request_low_disk_confirm"] = _req_low_disk_confirm
                        if accepts_var_kw or "resolution_report" in dl_params:
                            extra_dl_kwargs["resolution_report"] = dl_res_report
                        if accepts_var_kw or "audio_only" in dl_params:
                            extra_dl_kwargs["audio_only"] = job.action_kind in {"audio_mp3", "audio_opus"}
                    except Exception as sig_exc:
                        logger.warning("No se pudo inspeccionar firma de download_from_url: %s", sig_exc)
                        if job.preferred_source_url:
                            extra_dl_kwargs["preferred_source_url"] = job.preferred_source_url
                        if job.preferred_provider and job.preferred_provider != "auto":
                            extra_dl_kwargs["preferred_provider"] = job.preferred_provider
                        if job.excluded_source_urls:
                            extra_dl_kwargs["excluded_source_urls"] = list(job.excluded_source_urls)
                        if job.strict_resolution:
                            extra_dl_kwargs["strict_resolution"] = True
                        if job.action_kind in {"audio_mp3", "audio_opus"}:
                            extra_dl_kwargs["audio_only"] = True
                    for attempt_idx in range(len(_DOWNLOAD_RETRY_DELAYS_SEC) + 1):
                        if job.cancel_event.is_set():
                            raise JobCancelledError("Descarga cancelada.")
                        try:
                            input_path = await download_from_url(
                                job.source_url,
                                job_dir,
                                self.config.bin_dir,
                                cancel_event=job.cancel_event,
                                max_height=job.download_max_height,
                                filename_hint=job.filename,
                                headers=job.download_headers,
                                cookies=job.download_cookies,
                                on_progress=_url_prog,
                                audio_lang=job.download_audio_lang or None,
                                **extra_dl_kwargs,
                            )
                            break
                        except JobCancelledError:
                            raise
                        except Exception as dl_exc:
                            err_cat, is_transient = classify_download_error(dl_exc)
                            # Si CompucaliTV ya agotó múltiples hosts/embeds/magnet en esta corrida, no repetir todo 3 veces
                            if "desde CompucaliTV (" in str(dl_exc) and not job.preferred_source_url:
                                is_transient = False
                            if (not is_transient) or attempt_idx >= len(_DOWNLOAD_RETRY_DELAYS_SEC):
                                raise
                            remaining_sec = retry_deadline - time.monotonic()
                            if remaining_sec <= 0:
                                raise
                            wait_sec = min(_DOWNLOAD_RETRY_DELAYS_SEC[attempt_idx], remaining_sec)
                            logger.warning(
                                "Reintento %d/%d de descarga para %s [%s] en %.0fs: %s",
                                attempt_idx + 1,
                                len(_DOWNLOAD_RETRY_DELAYS_SEC),
                                job.job_id,
                                err_cat,
                                wait_sec,
                                dl_exc,
                            )
                            _clear_job_dir_partials(job_dir, keep_resumable=True)
                            job.stage = f"Reintentando descarga ({err_cat})"
                            if not await _wait_cancelable(job.cancel_event, wait_sec):
                                raise JobCancelledError("Descarga cancelada durante espera de reintento.")
                            if time.monotonic() > retry_deadline:
                                raise
                            job.stage = "Descargando desde URL"
                    if job.preserve_filename and job.filename:
                        orig_ext = Path(job.filename).suffix.lower()
                        real_ext = input_path.suffix.lower() or orig_ext
                        if job.action_kind in {"audio_mp3", "audio_opus"}:
                            allowed_audio_exts = {
                                ".mp3", ".m4a", ".opus", ".ogg", ".aac", ".flac", ".wav", ".webm", ".mp4", ".mkv", ".mov"
                            }
                            if real_ext not in allowed_audio_exts:
                                real_ext = ".m4a"
                        elif not is_non_video_file(job.filename, str(input_path)):
                            if real_ext not in {".mp4", ".mkv", ".webm", ".mov"}:
                                real_ext = ".mp4"
                        elif not real_ext:
                            real_ext = orig_ext
                        target_name = f"{Path(job.filename).stem}{real_ext}"
                        target_path = job_dir / target_name
                        if input_path != target_path:
                            with contextlib.suppress(OSError):
                                input_path.replace(target_path)
                                input_path = target_path
                        job.filename = input_path.name
                    else:
                        job.filename = input_path.name
            else:
                raise RuntimeError("Trabajo sin archivo ni URL de origen.")

            assert input_path is not None and input_path.is_file()
            in_size = input_path.stat().st_size

            # 2) ANÁLISIS FFPROBE (omitido para archivos no multimedia)
            is_non_vid_input = is_non_video_file(job.filename, str(input_path))
            if is_non_vid_input:
                job.options.send_as_document = True
                if job.action_kind not in {"leech", "record_live_raw"}:
                    job.action_kind = "leech"
                info = MediaInfo(path=input_path, file_size=in_size)
                res_lbl = "Documento / Archivo"
            else:
                info = await probe_media(input_path)
                if info.file_size <= 0:
                    info.file_size = in_size
                res_lbl = self._job_res_label(job, info)
                if job.source_url and info.width > 0 and info.height > 0:
                    actual_equiv = equiv_16_9_height(info.width, info.height)
                    rep_tier = int(dl_res_report.get("target_tier") or 0) if "dl_res_report" in locals() else 0
                    req_tier = int(job.download_max_height) if (job.download_max_height and job.download_max_height > 0) else 0
                    probed_all = bool(dl_res_report.get("probed_all")) if "dl_res_report" in locals() else False
                    if (
                        (probed_all and rep_tier > 0 and 0 < actual_equiv < rep_tier)
                        or (req_tier >= 1080 and 0 < actual_equiv < req_tier)
                    ):
                        if not isinstance(job.media_meta, dict):
                            job.media_meta = {}
                        job.media_meta["site_max_res_note"] = "máxima del sitio"
            max_tg = (
                TELEGRAM_PREMIUM_MAX_UPLOAD_BYTES
                if (self.user_session.is_connected and self.user_session.is_premium)
                else TELEGRAM_MAX_UPLOAD_BYTES
            )
            uploader_pref = await self.db.get_setting("large_file_uploader", self.config.large_file_uploader)

            # 3) PROCESAMIENTO SEGÚN ACTION_KIND
            stem = Path(job.filename).stem or input_path.stem or "video"
            incremental_done = False
            out_size = 0

            if job.action_kind in {"leech", "record_live_raw"}:
                output_path = input_path
                action_label = "Leech (Sin recodificar)"
            elif job.action_kind in {"remux_mp4", "remux_mkv"}:
                job.stage = "Remux sin recodificar"
                collector.add_step(job.stage)
                raw_rplan = (job.media_meta or {}).get("remux_plan") if isinstance(job.media_meta, dict) else None
                remux_plan = RemuxPlan.from_dict(raw_rplan)
                if remux_plan is not None:
                    ext = f".{remux_plan.container}"
                else:
                    ext = ".mkv" if job.action_kind == "remux_mkv" else ".mp4"
                output_path = job_dir / f"{stem}_remux{ext}"
                await updater.update(
                    format_progress_card(
                        title="⚡ **Remux instantáneo (`-c copy`)...**",
                        filename=output_path.name,
                        total_bytes=in_size,
                        speed_text="Copia directa",
                        resolution=res_lbl,
                        job_id=job.job_id,
                        owner_telemetry=self._owner_telemetry(job),
                    ),
                    force=True,
                )
                if remux_plan is not None:
                    rmx_cmd, rmx_compat = build_remux_ffmpeg_cmd(input_path, output_path, info, remux_plan)
                    for w_msg in rmx_compat.warnings:
                        logger.info("Remux %s aviso: %s", job.job_id, w_msg)
                    output_path = await remux_container(
                        input_path,
                        output_path,
                        ffmpeg_cmd=rmx_cmd,
                        cancel_event=job.cancel_event,
                    )
                    action_label = format_remux_action_label(remux_plan)
                else:
                    output_path = await remux_container(
                        input_path,
                        output_path,
                        cancel_event=job.cancel_event,
                    )
                    action_label = f"Remux {ext.upper()}"
                try:
                    info = await probe_media(output_path)
                except Exception as p_exc:
                    logger.warning("No se pudo verificar salida de remux %s: %s", output_path.name, p_exc)
            elif job.action_kind in {"audio_opus", "audio_mp3"}:
                job.stage = "Extrayendo audio"
                collector.add_step(job.stage)
                codec = "mp3" if job.action_kind == "audio_mp3" else "opus"
                ext = ".mp3" if codec == "mp3" else ".opus"
                output_path = job_dir / f"{stem}{ext}"
                job.options.send_as_document = True
                output_path = await extract_audio_track(input_path, output_path, codec=codec)
                action_label = f"Audio {codec.upper()}"
            else:
                # Comprobar si el usuario activó modo por partes o si el disco libre requiere modo incremental
                usable_free = self._free_disk_bytes()
                user_wants_parts = getattr(job.options, "split_parts_mb", 0) != 0
                disk_low_for_full = usable_free < (int(in_size * 0.90) + 512 * 1024 * 1024)
                needs_incremental = (
                    job.action_kind == "compress"
                    and job.options.sample_sec == 0
                    and info.duration > 30.0
                    and (user_wants_parts or (job.options.target_mb == 0 and disk_low_for_full))
                )

                threads = self.threads_per_job()
                ext = f".{job.options.container}"

                def _on_pid(pid: int | None) -> None:
                    job.ffmpeg_pid = pid

                if needs_incremental:
                    incremental_done = True
                    job.stage = "Compresión incremental verificada"
                    collector.add_step(job.stage)
                    if job.options.target_mb > 0:
                        est_total_out = max(64 * 1024 * 1024, int(job.options.target_mb) * 1024 * 1024)
                    else:
                        est_total_out = max(128 * 1024 * 1024, int(in_size * 0.55))
                    # Mantener cada segmento por debajo del límite elegido, del espacio libre seguro y del tope Telegram
                    safe_disk_cap = max(150 * 1024 * 1024, int(usable_free * 0.65))
                    tg_cap = int(max_tg * 0.85)
                    req_mb = int(getattr(job.options, "split_parts_mb", 0) or 0)
                    if req_mb > 0:
                        req_part_bytes = max(64 * 1024 * 1024, req_mb * 1024 * 1024)
                        part_budget = min(tg_cap, safe_disk_cap, req_part_bytes)
                    elif req_mb < 0:
                        part_budget = min(tg_cap, safe_disk_cap, 900 * 1024 * 1024)
                    else:
                        part_budget = min(tg_cap, safe_disk_cap)

                    num_chunks = max(
                        2,
                        min(max(2, int(info.duration // 20)), math.ceil(est_total_out / max(1, part_budget))),
                    )
                    chunk_dur = info.duration / num_chunks
                    seg_opts = job.options
                    if job.options.target_mb > 0:
                        seg_opts = CompressionOptions.from_saved_dict(
                            job.options.to_dict(),
                            watermark_text=job.options.watermark_text,
                            watermark_pos=job.options.watermark_pos,
                            send_as_document=job.options.send_as_document,
                        )
                        seg_opts.target_mb = max(20, round(job.options.target_mb / num_chunks))
                        seg_opts.sample_sec = 0

                    custom_thumb_id = await self.db.get_custom_thumb(job.user_id)
                    if custom_thumb_id:
                        with contextlib.suppress(Exception):
                            dl_thumb = await self.client.download_media(
                                custom_thumb_id, file_name=str(job_dir / "custom_thumb.jpg")
                            )
                            if dl_thumb:
                                thumb_path = Path(dl_thumb)
                    if thumb_path is None and job.poster_url:
                        thumb_path = await _download_poster_thumb(job.poster_url, job_dir / "poster_thumb.jpg")
                    if thumb_path is None:
                        thumb_path = await generate_thumbnail_frame(
                            input_path, job_dir / "auto_thumb.jpg", info.duration
                        )


                    action_label = f"Comprimido por Partes Verificadas ({job.options.summary_tag()})"
                    seg_out_total = 0

                    for part_idx in range(1, num_chunks + 1):
                        if job.cancel_event.is_set():
                            raise JobCancelledError("Compresión incremental cancelada.")

                        seg_start = (part_idx - 1) * chunk_dur
                        seg_len = (info.duration - seg_start) if part_idx == num_chunks else chunk_dur
                        seg_path = job_dir / f"{stem}_part{part_idx:03d}{ext}"

                        async def _seg_ff_prog(pct: float, speed_x: float, eta_sec: float, _frame: int) -> None:
                            overall_pct = ((part_idx - 1) + (pct / 100.0)) / num_chunks * 100.0
                            spd_txt = f"{speed_x:.2f}x" if speed_x > 0 else "Codificando..."
                            await updater.update(
                                format_progress_card(
                                    title=f"🎬 **Comprimiendo Parte {part_idx}/{num_chunks} ({job.options.summary_tag()})**",
                                    filename=job.filename,
                                    percent=overall_pct,
                                    speed_text=spd_txt,
                                    eta_sec=eta_sec,
                                    resolution=res_lbl,
                                    extra_line=f"**Tramo:** `{human_duration(seg_start)} → {human_duration(seg_start + seg_len)}`",
                                    job_id=job.job_id,
                                    owner_telemetry=self._owner_telemetry(job),
                                ),
                                reply_markup=build_job_cancel_keyboard(job.job_id),
                            )

                        await updater.update(
                            format_progress_card(
                                title=f"⚙️ **Comprimiendo Parte {part_idx}/{num_chunks}...**",
                                filename=job.filename,
                                percent=(part_idx - 1) / num_chunks * 100.0,
                                speed_text="Iniciando FFmpeg...",
                                resolution=res_lbl,
                                extra_line="**Modo:** `Ahorro de disco + subida por parte`",
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_job_cancel_keyboard(job.job_id),
                            force=True,
                        )

                        verified = False
                        verify_err = ""
                        for _v_try in range(2):
                            seg_path.unlink(missing_ok=True)
                            await compress_video(
                                input_path=input_path,
                                output_path=seg_path,
                                info=info,
                                opts=seg_opts,
                                threads=threads,
                                cancel_event=job.cancel_event,
                                on_progress=_seg_ff_prog,
                                on_pid=_on_pid,
                                segment_start=seg_start,
                                segment_duration=seg_len,
                            )
                            verified, verify_err = await verify_video_segment(seg_path)
                            if verified:
                                break
                            logger.warning(
                                "Segmento %d/%d de %s falló verificación (%s), reintentando...",
                                part_idx, num_chunks, job.job_id, verify_err,
                            )

                        if not verified:
                            seg_path.unlink(missing_ok=True)
                            raise RuntimeError(f"Segmento {part_idx}/{num_chunks} corrupto: {verify_err}")

                        seg_size = seg_path.stat().st_size
                        seg_out_total += seg_size

                        seg_cap = (
                            f"✅ **{safe_code(job.filename, 56)}**\n"
                            f"• **Acción:** `{safe_code(action_label, 72)}`\n"
                            f"• **Tamaño parte:** `{human_size(seg_size)}` · **Integridad:** `Verificada ✓`"
                        )
                        subparts_dir = job_dir / f"subparts_{part_idx}"
                        seg_files = [seg_path]
                        if seg_size > max_tg and (uploader_pref == "split" or user_wants_parts):
                            seg_files = await split_video_parts(
                                seg_path, subparts_dir, seg_len, max_part_bytes=max_tg - 10 * 1024 * 1024
                            )

                        try:
                            via_link = await self._deliver_raw_stream_parts(
                                job=job,
                                files_to_send=seg_files,
                                caption=seg_cap,
                                thumb_path=thumb_path,
                                duration_sec=int(seg_len),
                                width=int(info.width),
                                height=int(info.height),
                                updater=updater,
                                part_index_override=part_idx,
                                total_parts_override=num_chunks,
                                notify_dest_summary=(part_idx == num_chunks),
                            )
                            delivered_via_link = delivered_via_link or via_link
                        finally:
                            for sp in seg_files:
                                if sp != input_path:
                                    sp.unlink(missing_ok=True)
                            seg_path.unlink(missing_ok=True)
                            await asyncio.to_thread(shutil.rmtree, subparts_dir, True)

                    if job.local_input_path is None:
                        with contextlib.suppress(OSError):
                            input_path.unlink(missing_ok=True)
                    out_size = seg_out_total
                    output_path = input_path
                else:
                    job.stage = "Comprimiendo con FFmpeg"
                    collector.add_step(job.stage)
                    output_path = job_dir / f"{stem}_compressed{ext}"
                    await updater.update(
                        format_progress_card(
                            title=f"⚙️ **Iniciando compresión ({job.options.summary_tag()})**",
                            filename=job.filename,
                            percent=0.0,
                            total_bytes=in_size,
                            speed_text="Preparando...",
                            resolution=res_lbl,
                            extra_line=f"**Hilos:** `{threads}`",
                            job_id=job.job_id,
                            owner_telemetry=self._owner_telemetry(job),
                        ),
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                        force=True,
                    )

                    async def _ff_prog(pct: float, speed_x: float, eta_sec: float, _frame: int) -> None:
                        spd_txt = f"{speed_x:.2f}x" if speed_x > 0 else "Calculando..."
                        await updater.update(
                            format_progress_card(
                                title=f"🎬 **Comprimiendo Video (`{job.options.summary_tag()}`)**",
                                filename=job.filename,
                                percent=pct,
                                total_bytes=in_size,
                                speed_text=spd_txt,
                                eta_sec=eta_sec,
                                resolution=res_lbl,
                                job_id=job.job_id,
                                owner_telemetry=self._owner_telemetry(job),
                            ),
                            reply_markup=build_job_cancel_keyboard(job.job_id),
                        )

                    try:
                        output_path = await compress_video(
                            input_path=input_path,
                            output_path=output_path,
                            info=info,
                            opts=job.options,
                            threads=threads,
                            cancel_event=job.cancel_event,
                            on_progress=_ff_prog,
                            on_pid=_on_pid,
                        )
                        action_label = f"Comprimido ({job.options.summary_tag()})"
                    except CompressionBloatedError as bloat:
                        output_path = input_path
                        action_label = (
                            f"Original conservado (Anti-Engorde: comprimido pesaba {human_size(bloat.output_bytes)})"
                        )

            if not incremental_done:
                assert output_path is not None and output_path.is_file()
                out_size = output_path.stat().st_size

                # 4) MINIATURA PERSONALIZADA, CARÁTULA O EXTRAÍDA
                custom_thumb_id = await self.db.get_custom_thumb(job.user_id)
                if custom_thumb_id:
                    with contextlib.suppress(Exception):
                        dl_thumb = await self.client.download_media(
                            custom_thumb_id, file_name=str(job_dir / "custom_thumb.jpg")
                        )
                        if dl_thumb:
                            thumb_path = Path(dl_thumb)
                if thumb_path is None and (job_dir / "poster_thumb.jpg").is_file():
                    thumb_path = job_dir / "poster_thumb.jpg"
                if thumb_path is None and job.poster_url:
                    thumb_path = await _download_poster_thumb(job.poster_url, job_dir / "poster_thumb.jpg")
                if thumb_path is None and output_path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}:
                    thumb_path = await generate_thumbnail_frame(
                        output_path, job_dir / "auto_thumb.jpg", info.duration
                    )


                # 5) DIVISIÓN SI EXCEDE LÍMITE Y NO SE USA SUBIDA EXTERNA
                files_to_send = [output_path]
                user_wants_parts = getattr(job.options, "split_parts_mb", 0) != 0
                if not job.save_to_server and out_size > max_tg and (uploader_pref == "split" or user_wants_parts):
                    files_to_send = await split_file_parts(
                        output_path, job_dir / "parts", info.duration, max_part_bytes=max_tg - 10 * 1024 * 1024
                    )

                # 6) ENTREGA FINAL (ficha completa desde IMDb para películas/series/animes)
                elapsed = time.monotonic() - t_start
                await _enrich_job_with_imdb(job, output_path)
                caption = _build_delivery_caption(
                    job,
                    action_label=action_label,
                    res_lbl=res_lbl,
                    in_size=in_size,
                    out_size=out_size,
                    elapsed=elapsed,
                    output_path=output_path,
                )

                active_batch = self._batches.get(job.batch_id) if job.batch_id else None
                keep_status_message = False
                if job.save_to_server:
                    job.stage = "Guardando en servidor (/ls)"
                    collector.add_step(job.stage)
                    final_name = job.filename or output_path.name
                    if output_path.suffix and Path(final_name).suffix.lower() != output_path.suffix.lower():
                        final_name = f"{Path(final_name).stem}{output_path.suffix}"
                    saved_path = unique_workspace_path(self.config.workspace_dir, final_name)
                    try:
                        shutil.move(str(output_path), str(saved_path))
                    except OSError:
                        await asyncio.to_thread(shutil.copy2, str(output_path), str(saved_path))
                        with contextlib.suppress(OSError):
                            output_path.unlink(missing_ok=True)
                    expires_at = register_workspace_ttl(self.config.workspace_dir, self.config.data_dir, saved_path)

                    ws_token = ""
                    stream_url = ""
                    dl_url = ""
                    srv_port = int(getattr(self.config, "direct_link_port", 8080) or 8080)
                    if self.direct_store is not None and hasattr(self.direct_store, "register_workspace_file"):
                        try:
                            if not self.direct_store.get_effective_base_url():
                                await self.direct_store.auto_detect_public_url()
                            rel_ws = saved_path.resolve().relative_to(self.config.workspace_dir.resolve()).as_posix()
                            ws_token, stream_url, dl_url, _ = self.direct_store.register_workspace_file(
                                rel_ws,
                                owner_id=job.user_id,
                                expires_at=expires_at,
                            )
                            st = self.direct_store.status_summary()
                            srv_port = int(st.get("port") or srv_port)
                        except Exception as link_exc:
                            logger.debug("No se pudo generar enlace HTTP directo para /ls: %s", link_exc)

                    vid_flag = bool(is_video_file(saved_path))
                    pkg_fmt_lbl = str((job.media_meta or {}).get("apk_format") or saved_path.suffix.lstrip(".")).upper()
                    dest_chat_id, _dest_title = await self._resolve_destination_chat(job)
                    channel_kb = build_channel_download_keyboard(
                        download_url=dl_url,
                        stream_url=stream_url,
                        package_type=pkg_fmt_lbl if not vid_flag else "",
                        size_bytes=out_size,
                        is_video=vid_flag,
                    )
                    if dest_chat_id != job.chat_id:
                        photo_sent = False
                        meta_obj = job.media_meta if isinstance(job.media_meta, dict) else {}
                        poster_candidates = [u for u in (job.poster_url, str(meta_obj.get("_fallback_poster_url") or "")) if u]
                        seen_pc: set[str] = set()
                        for cand_u in poster_candidates:
                            if cand_u in seen_pc:
                                continue
                            seen_pc.add(cand_u)
                            card_path = await _download_poster_thumb(
                                cand_u,
                                job_dir / "poster_card.jpg",
                                for_photo_card=True,
                            )
                            if card_path is not None and card_path.is_file():
                                photo_sent = await self._send_channel_photo_card(
                                    dest_chat_id=dest_chat_id,
                                    photo_path=card_path,
                                    caption=caption[:1020],
                                    reply_markup=channel_kb,
                                )
                                if photo_sent:
                                    break
                        if not photo_sent:
                            chan_msg = format_channel_release_card(
                                caption=caption,
                                filename=saved_path.name,
                                size_bytes=out_size,
                                download_url=dl_url,
                                stream_url=stream_url,
                                package_type=pkg_fmt_lbl if not vid_flag else "",
                                is_video=vid_flag,
                                has_button=channel_kb is not None,
                            )
                            await self._send_text_safe(dest_chat_id, chan_msg, reply_markup=channel_kb)
                        elif channel_kb is None and (dl_url or stream_url):
                            chan_link = format_channel_release_card(
                                caption="",
                                filename=saved_path.name,
                                size_bytes=out_size,
                                download_url=dl_url,
                                stream_url=stream_url,
                                package_type=pkg_fmt_lbl if not vid_flag else "",
                                is_video=vid_flag,
                                has_button=False,
                            )
                            if chan_link:
                                await self._send_text_safe(dest_chat_id, chan_link)

                    saved_msg = format_workspace_saved_card(
                        filename=saved_path.name,
                        size_bytes=out_size,
                        stream_url=stream_url,
                        download_url=dl_url,
                        ttl_hours=DEFAULT_WORKSPACE_TTL_HOURS,
                        port=srv_port,
                        is_video=vid_flag,
                    )
                    saved_kb = (
                        build_workspace_saved_keyboard(ws_token, stream_url, dl_url, is_video=vid_flag)
                        if ws_token
                        else None
                    )
                    edited_in_place = False
                    if job.status_message is not None:
                        try:
                            await safe_edit_text(
                                job.status_message,
                                saved_msg,
                                reply_markup=saved_kb,
                                disable_web_page_preview=True,
                            )
                            edited_in_place = True
                            keep_status_message = True
                        except Exception as edit_exc:
                            logger.debug("No se pudo editar mensaje de progreso a /ls (%s): %s", job.job_id, edit_exc)
                    if not edited_in_place:
                        await self._send_text_safe(job.chat_id, saved_msg, reply_markup=saved_kb)
                    delivered_via_link = bool(dl_url or stream_url)
                elif active_batch is not None:
                    defer_cleanup = True
                    metrics = await monitor.stop()
                    # Liberar archivo de entrada crudo si ya fue comprimido/remuxeado en otro archivo
                    kept_paths = {p for p in files_to_send}
                    if thumb_path is not None:
                        kept_paths.add(thumb_path)
                    if input_path is not None and input_path not in kept_paths:
                        with contextlib.suppress(OSError):
                            input_path.unlink(missing_ok=True)
                    if output_path is not None and output_path not in kept_paths:
                        with contextlib.suppress(OSError):
                            output_path.unlink(missing_ok=True)

                    job.stage = "Listo en lote (esperando subida)"
                    active_batch.items[job.batch_index] = _PreparedBatchItem(
                        batch_index=job.batch_index,
                        job=job,
                        status="ready",
                        job_dir=job_dir,
                        files_to_send=list(files_to_send),
                        caption=caption,
                        thumb_path=thumb_path,
                        duration_sec=int(info.duration),
                        width=int(info.width),
                        height=int(info.height),
                        in_size=in_size,
                        out_size=out_size,
                        elapsed_prep_sec=elapsed,
                        resolution_tag=f"{info.width}x{info.height}" if info.width else job.options.resolution,
                        codec_tag=job.options.codec,
                        peak_ram_bytes=metrics.peak_ram_bytes,
                        avg_ram_bytes=metrics.avg_ram_bytes,
                        peak_cpu_pct=metrics.peak_cpu_pct,
                        avg_cpu_pct=metrics.avg_cpu_pct,
                        peak_disk_bytes=metrics.peak_disk_bytes,
                    )
                    done_cnt = sum(1 for it in active_batch.items.values() if it.status != "pending")
                    await updater.update(
                        f"📦 **Listo en lote (`{done_cnt}/{active_batch.total_count}`)**\n"
                        f"`{DIVIDER}`\n"
                        f"├ **Archivo:** `{safe_code(job.filename, 52)}`\n"
                        f"└ Esperando a que terminen los demás capítulos para subir en orden.",
                        reply_markup=build_job_cancel_keyboard(job.job_id),
                        force=True,
                    )
                    await self._update_batch_summary(active_batch, final=False)
                    if self._free_disk_bytes() < 256 * 1024 * 1024:
                        logger.warning(
                            "Espacio libre bajo durante lote %s; adelantando subida ordenada de capítulos listos.",
                            active_batch.batch_id,
                        )
                        await self._flush_ready_batch_items(active_batch.batch_id, only_contiguous=True)
                    if self._is_batch_prep_complete(active_batch):
                        await self._flush_ready_batch_items(active_batch.batch_id, only_contiguous=False)
                    return

                else:
                    job.stage = "Entregando resultado"
                    collector.add_step(job.stage)
                    delivered_via_link = await self._deliver_raw_stream_parts(
                        job=job,
                        files_to_send=files_to_send,
                        caption=caption,
                        thumb_path=thumb_path,
                        duration_sec=int(info.duration),
                        width=int(info.width),
                        height=int(info.height),
                        updater=updater,
                    )
            else:
                elapsed = time.monotonic() - t_start

            # 7) MÉTRICAS, HISTORIAL Y AUTO-LOG
            metrics = await monitor.stop()
            await self.db.record_job_completion(in_size, out_size, delivered_via_link=delivered_via_link)
            await self.db.record_job_metrics(
                job_id=job.job_id,
                filename=job.filename,
                codec=job.options.codec,
                resolution=f"{info.width}x{info.height}" if info.width else job.options.resolution,
                input_bytes=in_size,
                output_bytes=out_size,
                duration_sec=info.duration,
                elapsed_sec=elapsed,
                peak_ram_bytes=metrics.peak_ram_bytes,
                avg_ram_bytes=metrics.avg_ram_bytes,
                peak_cpu_pct=metrics.peak_cpu_pct,
                avg_cpu_pct=metrics.avg_cpu_pct,
                peak_disk_bytes=metrics.peak_disk_bytes,
            )
            if job.dedup_key:
                await self.db.record_processed_item(
                    item_key=job.dedup_key,
                    title=job.filename,
                    source_url=job.source_url,
                    file_size=out_size,
                    action_kind=job.action_kind,
                )

            if not keep_status_message and job.status_message is not None:
                with contextlib.suppress(Exception):
                    await job.status_message.delete()

            if job.batch_id and job.batch_id in self._batches:
                await self._mark_batch_item_terminal(
                    job,
                    status="uploaded",
                    in_size=in_size,
                    out_size=out_size,
                )

        except asyncio.CancelledError as cancel_exc:
            if not job.cancel_event.is_set():
                raise
            await monitor.stop()
            await updater.update(
                f"🛑 **Trabajo `{job.job_id}` cancelado.**\n"
                f"`{DIVIDER}`\n"
                "Se liberaron todos los archivos temporales.",
                force=True,
            )
            if job.batch_id and job.batch_id in self._batches:
                with contextlib.suppress(Exception):
                    await self._mark_batch_item_terminal(
                        job,
                        status="cancelled",
                        error_summary="Cancelado por el usuario.",
                    )
        except JobCancelledError:
            await monitor.stop()
            await updater.update(
                f"🛑 **Trabajo `{job.job_id}` cancelado.**\n"
                f"`{DIVIDER}`\n"
                "Se liberaron todos los archivos temporales.",
                force=True,
            )
            if job.batch_id and job.batch_id in self._batches:
                with contextlib.suppress(Exception):
                    await self._mark_batch_item_terminal(
                        job,
                        status="cancelled",
                        error_summary="Cancelado por el usuario.",
                    )
        except Exception as exc:
            await monitor.stop()
            err_clean = _sanitize_summary_for_user(str(exc))
            err_category, is_transient = classify_download_error(exc)
            is_missing_remote = is_non_actionable_missing_error(
                err_clean,
                exc_type=type(exc).__name__,
                category=err_category,
            )
            if is_missing_remote:
                logger.info(
                    "Trabajo %s detenido por archivo/enlace eliminado o expirado [%s]: %s",
                    job.job_id,
                    err_category,
                    err_clean,
                )
            else:
                logger.error(
                    "Error en trabajo %s [%s | pasajero=%s]: %s",
                    job.job_id,
                    err_category,
                    is_transient,
                    exc,
                    exc_info=True,
                    extra={"skip_error_dossier": True},
                )
                proc_steps = list(collector.steps)
                if collector.entries:
                    proc_steps.extend(collector.entries[-4:])
                proc_steps.append(f"FALLO en etapa '{job.stage}': {err_clean}")
                record_error_entry(
                    self.config.data_dir,
                    source="queue_job",
                    module="core.queue_manager",
                    exc_type=type(exc).__name__,
                    category=err_category,
                    error_text=f"{type(exc).__name__}: {exc}",
                    procedure=proc_steps,
                    context={
                        "trabajo": job.job_id,
                        "archivo": job.filename,
                        "etapa": job.stage,
                        "accion": job.action_kind,
                        "pasajero": "sí" if is_transient else "no",
                        "url": job.source_url or "",
                    },
                    traceback_tail=traceback.format_exc(),
                    dedup_window_sec=0.0,
                )
            retry_kb = None
            retry_hint_line = ""
            is_ccv_retry = bool(
                job.source_url
                and is_compucalitv_url(job.source_url)
                and fetch_compucalitv_post is not None
                and list_compucalitv_server_candidates is not None
            )
            is_mmkv_retry = bool(
                not is_ccv_retry
                and job.source_url
                and is_mega_mkv_url(job.source_url)
                and fetch_mega_mkv_post is not None
                and list_mega_mkv_server_candidates is not None
            )
            is_gp_retry = bool(
                not is_ccv_retry
                and not is_mmkv_retry
                and job.source_url
                and is_gatonplay_url(job.source_url)
                and fetch_gatonplay_post is not None
                and list_gatonplay_server_candidates is not None
            )
            is_gz_retry = bool(
                not is_ccv_retry
                and not is_mmkv_retry
                and not is_gp_retry
                and job.source_url
                and is_gamezfull_url(job.source_url)
                and fetch_gamezfull_post is not None
            )
            is_dodi_retry = bool(
                not is_ccv_retry
                and not is_mmkv_retry
                and not is_gp_retry
                and not is_gz_retry
                and job.source_url
                and is_dodi_url(job.source_url)
                and fetch_dodi_post is not None
            )
            is_jdpc_retry = bool(
                not is_ccv_retry
                and not is_mmkv_retry
                and not is_gp_retry
                and not is_gz_retry
                and not is_dodi_retry
                and job.source_url
                and is_juegosdepcfull_url(job.source_url)
                and fetch_juegosdepcfull_post is not None
            )
            if is_gz_retry or is_dodi_retry or is_jdpc_retry:
                pc_post = None
                try:
                    pc_post = await (
                        fetch_dodi_post(job.source_url)
                        if is_dodi_retry
                        else (fetch_juegosdepcfull_post(job.source_url) if is_jdpc_retry else fetch_gamezfull_post(job.source_url))
                    )
                except Exception as retry_exc:
                    logger.warning("No se pudo recargar ficha PC en reintento (%s): %s", job.job_id, retry_exc)
                if pc_post is not None and getattr(pc_post, "downloads", None):
                    from types import SimpleNamespace as _SimpleNamespace

                    tried_gz: set[str] = {
                        str(u).strip() for u in (job.excluded_source_urls or []) if str(u).strip()
                    }
                    for eu in (getattr(exc, "attempted_urls", None) or []):
                        if str(eu).strip():
                            tried_gz.add(str(eu).strip())
                    if job.preferred_source_url:
                        tried_gz.add(job.preferred_source_url.strip())
                    remaining_gz = [
                        _SimpleNamespace(
                            url=opt.option_id,
                            label=opt.label,
                            button_label=opt.label,
                            provider=opt.provider,
                            height=0,
                            kind=opt.kind,
                            matches_height=True,
                            part_urls=tuple(opt.urls),
                        )
                        for opt in pc_post.downloads
                        if opt.urls
                        and opt.kind != "torrent"
                        and opt.option_id not in tried_gz
                        and not any(u.strip() in tried_gz for u in opt.urls)
                    ]
                    if remaining_gz:
                        retry_token = secrets.token_hex(4)
                        while len(self.pending_retry_jobs) >= 80:
                            oldest_k = next(iter(self.pending_retry_jobs))
                            self.pending_retry_jobs.pop(oldest_k, None)
                        self.pending_retry_jobs[retry_token] = {
                            "job": job,
                            "post": pc_post,
                            "candidates": remaining_gz,
                            "tried_urls": sorted(tried_gz),
                            "created_at": time.monotonic(),
                        }
                        retry_kb = build_secondary_server_retry_keyboard(
                            retry_token,
                            remaining_gz,
                            selected_height=None,
                        )
                        retry_hint_line = (
                            f"\n├ **Respaldo:** `{len(remaining_gz)} servidor(es) alternativo(s) disponible(s)`"
                        )
                    else:
                        retry_hint_line = (
                            "\n├ **Respaldo:** `Todos los servidores disponibles ya fueron probados`"
                        )
            elif is_ccv_retry or is_mmkv_retry or is_gp_retry:
                ccv_post = None
                with contextlib.suppress(Exception):
                    if is_mmkv_retry:
                        ccv_post = await fetch_mega_mkv_post(job.source_url)
                    elif is_gp_retry:
                        ccv_post = await fetch_gatonplay_post(job.source_url)
                    else:
                        ccv_post = await fetch_compucalitv_post(job.source_url)
                list_cands_fn = (
                    list_mega_mkv_server_candidates
                    if is_mmkv_retry
                    else (list_gatonplay_server_candidates if is_gp_retry else list_compucalitv_server_candidates)
                )
                if ccv_post is not None and list_cands_fn is not None:
                    tried_urls: set[str] = {
                        str(u).strip() for u in (job.excluded_source_urls or []) if str(u).strip()
                    }
                    exc_tried = [str(u).strip() for u in (getattr(exc, "attempted_urls", None) or []) if str(u).strip()]
                    if exc_tried:
                        tried_urls.update(exc_tried)
                    if job.preferred_source_url:
                        tried_urls.add(job.preferred_source_url.strip())
                    elif not exc_tried:
                        # En modo Auto ya intentamos los servidores directos/embeds/magnets elegibles
                        auto_cands = list_cands_fn(
                            ccv_post,
                            max_height=job.download_max_height,
                            exclude_urls=tried_urls,
                        )
                        if job.preferred_provider and job.preferred_provider.lower() != "auto":
                            for ac in auto_cands:
                                if ac.provider == job.preferred_provider.lower() or (
                                    job.preferred_provider.lower() == "embed" and ac.kind == "embed"
                                ):
                                    tried_urls.add(ac.url)
                                    tried_urls.update(getattr(ac, "part_urls", ()) or ())
                        else:
                            for ac in auto_cands:
                                if ac.matches_height and ac.kind in {"host", "embed", "magnet"}:
                                    tried_urls.add(ac.url)
                                    tried_urls.update(getattr(ac, "part_urls", ()) or ())
                    remaining = list_cands_fn(
                        ccv_post,
                        max_height=job.download_max_height,
                        exclude_urls=tried_urls,
                    )
                    if remaining:
                        retry_token = secrets.token_hex(4)
                        while len(self.pending_retry_jobs) >= 80:
                            oldest_k = next(iter(self.pending_retry_jobs))
                            self.pending_retry_jobs.pop(oldest_k, None)
                        self.pending_retry_jobs[retry_token] = {
                            "job": job,
                            "post": ccv_post,
                            "candidates": remaining,
                            "tried_urls": sorted(tried_urls),
                            "created_at": time.monotonic(),
                        }
                        retry_kb = build_secondary_server_retry_keyboard(
                            retry_token,
                            remaining,
                            selected_height=job.download_max_height,
                        )
                        retry_hint_line = (
                            f"\n├ **Respaldo:** `{len(remaining)} servidor(es) alternativo(s) disponible(s)`"
                        )
                    else:
                        retry_hint_line = (
                            "\n├ **Respaldo:** `Todos los servidores disponibles ya fueron probados`"
                        )

            srv_failed_line = (
                f"\n├ **Servidor fallido:** `{safe_code(job.preferred_source_label, 36)}`"
                if job.preferred_source_label
                else ""
            )
            user_reason = describe_user_error_sentence(
                err_clean,
                exc_type=type(exc).__name__,
                category=err_category,
            )
            owner_id = int(getattr(self.config, "owner_id", 0) or 0)
            is_owner_job = bool(owner_id and int(getattr(job, "user_id", 0) or 0) == owner_id)
            if is_owner_job:
                err_card_text = (
                    f"❌ **Error en el trabajo `{job.job_id}`**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Archivo:** `{safe_code(job.filename, 46)}`"
                    f"{srv_failed_line}\n"
                    f"├ **Resumen:** {user_reason}\n"
                    f"├ **Etapa:** `{safe_code(job.stage, 48)}`\n"
                    f"├ **Motivo:** `{err_category}` (`{'pasajero' if is_transient else 'definitivo'}`)"
                    f"{retry_hint_line}\n"
                    f"└ **Detalle:** `{err_clean}`"
                )
            else:
                err_card_text = (
                    f"❌ **No se pudo completar `{job.job_id}`**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Archivo:** `{safe_code(job.filename, 46)}`"
                    f"{srv_failed_line}"
                    f"{retry_hint_line}\n"
                    f"└ **Problema:** {user_reason}"
                )
            if updater.message is not None:
                await updater.update(
                    err_card_text,
                    reply_markup=retry_kb,
                    force=True,
                )
            elif job.chat_id:
                try:
                    await safe_send_message(
                        self.client,
                        job.chat_id,
                        err_card_text,
                        reply_markup=retry_kb,
                        disable_web_page_preview=True,
                    )
                except Exception as notify_exc:
                    logger.warning(
                        "No se pudo notificar el error al chat %s (%s): %s",
                        job.chat_id,
                        job.job_id,
                        notify_exc,
                    )
            if collector.has_issues and not is_missing_remote:
                report_path = collector.save_report(
                    self.config.data_dir / "job_logs",
                    {"Archivo": job.filename, "Etapa": job.stage, "Motivo": err_category, "Error": err_clean},
                )
                alerts_on = await self.db.get_setting("error_alerts", "1")
                if alerts_on == "1" and self.config.owner_id:
                    auto_cap = f"🚨 **Auto-Log Trabajo `{job.job_id}`**\n• `{safe_code(err_clean, 200)}`"
                    try:
                        await self.client.send_document(
                            self.config.owner_id,
                            document=str(report_path),
                            caption=auto_cap,
                        )
                    except BadRequest:
                        with contextlib.suppress(Exception):
                            await self.client.send_document(
                                self.config.owner_id,
                                document=str(report_path),
                                caption=strip_markdown(auto_cap)[:200],
                                parse_mode=ParseMode.DISABLED,
                            )
                    except Exception as rep_exc:
                        logger.warning("No se pudo enviar auto-log al owner (%s): %s", job.job_id, rep_exc)
            if job.batch_id and job.batch_id in self._batches:
                with contextlib.suppress(Exception):
                    await self._mark_batch_item_terminal(
                        job,
                        status="failed",
                        error_category=err_category,
                        error_summary=err_clean,
                    )
        finally:
            if url_domain_key:
                self._domain_last_job_end[url_domain_key] = time.monotonic()
            stop_job_capture(job.job_id, ctx_token)
            if not defer_cleanup:
                await asyncio.to_thread(shutil.rmtree, job_dir, True)

    @staticmethod
    def _is_batch_prep_complete(batch: BatchState) -> bool:
        if len(batch.items) < batch.total_count:
            return False
        return all(it.status != "pending" for it in batch.items.values())

    async def _update_batch_summary(self, batch: BatchState, *, final: bool = False) -> None:
        if batch.summary_message is None:
            return
        ready_cnt = sum(1 for it in batch.items.values() if it.status == "ready")
        uploaded_cnt = sum(1 for it in batch.items.values() if it.status == "uploaded")
        failed_items = [it for it in sorted(batch.items.values(), key=lambda x: x.batch_index) if it.status == "failed"]
        cancelled_cnt = sum(1 for it in batch.items.values() if it.status == "cancelled")
        done_prep = ready_cnt + uploaded_cnt + len(failed_items) + cancelled_cnt

        if final:
            lines = [
                f"✅ **Lote Completado en Orden**",
                f"`{DIVIDER}`",
                f"├ **Serie:** `{safe_code(batch.title, 52, fallback='Serie')}`",
                f"├ **Subidos en orden:** `{uploaded_cnt}/{batch.total_count}`",
            ]
            if failed_items or cancelled_cnt:
                lines.append(f"├ **Fallidos/Cancelados:** `{len(failed_items)} fallidos · {cancelled_cnt} cancelados`")
                for fit in failed_items[:6]:
                    fit_reason = describe_user_error_sentence(
                        fit.error_summary,
                        category=fit.error_category,
                    )
                    lines.append(
                        f"• `{safe_code(fit.job.filename, 34)}`: {fit_reason}"
                    )
            else:
                lines.append("└ Todos los capítulos se descargaron y subieron en orden.")
        elif batch.uploading_started:
            total_to_send = uploaded_cnt + ready_cnt
            lines = [
                f"📤 **Subiendo Lote en Orden (`{uploaded_cnt}/{max(1, total_to_send)}`)**",
                f"`{DIVIDER}`",
                f"├ **Serie:** `{safe_code(batch.title, 52, fallback='Serie')}`",
                f"└ **Preparados:** `{done_prep}/{batch.total_count}` · **Fallidos:** `{len(failed_items)}`",
            ]
        else:
            lines = [
                f"📦 **Lote en Preparación (`{done_prep}/{batch.total_count}`)**",
                f"`{DIVIDER}`",
                f"├ **Serie:** `{safe_code(batch.title, 52, fallback='Serie')}`",
                f"├ **Listos esperando subida:** `{ready_cnt}` · **Fallidos:** `{len(failed_items)}`",
                "└ Cuando terminen todas las descargas se subirán en orden.",
            ]
        with contextlib.suppress(Exception):
            await safe_edit_text(
                batch.summary_message,
                "\n".join(lines),
                disable_web_page_preview=True,
            )

    async def _mark_batch_item_terminal(
        self,
        job: CompressionJob,
        *,
        status: Literal["failed", "cancelled", "uploaded"],
        error_category: str = "",
        error_summary: str = "",
        in_size: int = 0,
        out_size: int = 0,
    ) -> None:
        batch = self._batches.get(job.batch_id)
        if batch is None:
            return
        batch.items[job.batch_index] = _PreparedBatchItem(
            batch_index=job.batch_index,
            job=job,
            status=status,
            in_size=in_size,
            out_size=out_size,
            error_category=error_category,
            error_summary=error_summary,
        )
        await self._update_batch_summary(batch, final=False)
        if self._is_batch_prep_complete(batch):
            await self._flush_ready_batch_items(batch.batch_id, only_contiguous=False)

    async def _flush_ready_batch_items(self, batch_id: str, *, only_contiguous: bool = False) -> None:
        batch = self._batches.get(batch_id)
        if batch is None:
            return
        async with batch.flush_lock:
            all_prep_done = self._is_batch_prep_complete(batch)
            if not all_prep_done and not only_contiguous:
                return
            batch.uploading_started = True
            for idx in range(batch.next_upload_idx, batch.total_count):
                item = batch.items.get(idx)
                if item is None or item.status == "pending":
                    if not all_prep_done:
                        break
                    batch.next_upload_idx = idx + 1
                    continue

                if item.status == "ready":
                    await self._update_batch_summary(batch, final=False)
                    item_job = item.job
                    try:
                        if item_job.cancel_event.is_set():
                            item.status = "cancelled"
                            item.error_summary = "Cancelado antes de subir."
                        else:
                            item_job.stage = "Subiendo capítulo del lote"
                            item_updater = ProgressUpdater(
                                item_job.status_message,
                                min_interval_sec=self.config.progress_interval_sec,
                            )
                            via_link = await self._deliver_raw_stream_parts(
                                job=item_job,
                                files_to_send=item.files_to_send,
                                caption=item.caption,
                                thumb_path=item.thumb_path,
                                duration_sec=item.duration_sec,
                                width=item.width,
                                height=item.height,
                                updater=item_updater,
                            )
                            await self.db.record_job_completion(
                                item.in_size,
                                item.out_size,
                                delivered_via_link=via_link,
                            )
                            await self.db.record_job_metrics(
                                job_id=item_job.job_id,
                                filename=item_job.filename,
                                codec=item.codec_tag or item_job.options.codec,
                                resolution=item.resolution_tag or item_job.options.resolution,
                                input_bytes=item.in_size,
                                output_bytes=item.out_size,
                                duration_sec=float(item.duration_sec),
                                elapsed_sec=item.elapsed_prep_sec,
                                peak_ram_bytes=item.peak_ram_bytes,
                                avg_ram_bytes=item.avg_ram_bytes,
                                peak_cpu_pct=item.peak_cpu_pct,
                                avg_cpu_pct=item.avg_cpu_pct,
                                peak_disk_bytes=item.peak_disk_bytes,
                            )
                            if item_job.dedup_key:
                                await self.db.record_processed_item(
                                    item_key=item_job.dedup_key,
                                    title=item_job.filename,
                                    source_url=item_job.source_url,
                                    file_size=item.out_size,
                                    action_kind=item_job.action_kind,
                                )
                            with contextlib.suppress(Exception):
                                if item_job.status_message is not None:
                                    await item_job.status_message.delete()
                            item.status = "uploaded"
                    except JobCancelledError:
                        item.status = "cancelled"
                        item.error_summary = "Subida cancelada."
                    except Exception as up_exc:
                        err_cat, _ = classify_download_error(up_exc)
                        item.status = "failed"
                        item.error_category = err_cat
                        item.error_summary = _sanitize_summary_for_user(str(up_exc))
                        logger.error(
                            "Error subiendo elemento %d del lote %s [%s]: %s",
                            idx,
                            batch_id,
                            err_cat,
                            up_exc,
                            exc_info=True,
                        )
                    finally:
                        if item.job_dir is not None:
                            await asyncio.to_thread(shutil.rmtree, item.job_dir, True)
                        item.files_to_send.clear()

                batch.next_upload_idx = idx + 1

            if batch.next_upload_idx >= batch.total_count:
                await self._update_batch_summary(batch, final=True)
                self._batches.pop(batch_id, None)
            else:
                await self._update_batch_summary(batch, final=False)
