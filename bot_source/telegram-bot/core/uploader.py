"""Descargas URL (HTTP Range, curl-cffi, yt-dlp, DVR) y subidas >2GB (GoFile, Buzzheavier, HTTP)."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import inspect
import ipaddress
import json
import logging
import mimetypes
import re
import secrets
import shlex
import shutil
import time
import weakref
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

import aiohttp
from aiohttp import web

from config import BotConfig, normalize_public_base_url
try:
    from core.compucalitv import (
        COMPUCALI_DEFAULT_ARCHIVE_PASSWORDS,
        extract_archive_passwords_from_text,
        extract_multipart_part_info,
        fetch_compucalitv_page_passwords,
        fetch_compucalitv_post,
        format_compucali_provider_label,
        group_compucalitv_host_sources,
        is_compucalitv_url,
        list_compucalitv_server_candidates,
        rank_compucalitv_sources,
        sort_compucalitv_hosts_by_health,
    )
except ImportError:
    COMPUCALI_DEFAULT_ARCHIVE_PASSWORDS = (  # type: ignore
        "www.compucalitv.com",
        "compucalitv.com",
        "compucalitv.tv",
        "www.compucalitv.tv",
        "compucalitv.pro",
        "www.compucalitv.pro",
        "compucalitv.org",
        "www.compucalitv.org",
        "www.compucalidescargas.com",
        "compucalidescargas.com",
        "www.compupaste.com",
        "compupaste.com",
        "compucalitv",
        "www.compucalitv",
    )
    def extract_archive_passwords_from_text(raw_text: str) -> list[str]:  # type: ignore
        return []
    async def fetch_compucalitv_page_passwords(url: str) -> list[str]:  # type: ignore
        return []
    def extract_multipart_part_info(url: str, filename: str = "") -> tuple[str, int, str] | None:  # type: ignore
        return None
    fetch_compucalitv_post = None  # type: ignore
    def format_compucali_provider_label(provider: str, url: str = "") -> str:  # type: ignore
        return provider or "Servidor"
    def group_compucalitv_host_sources(downloads: list[Any]) -> list[tuple[Any, tuple[str, ...], int]]:  # type: ignore
        return [(dl, (dl.url,), 1) for dl in downloads]
    def is_compucalitv_url(url: str) -> bool:  # type: ignore
        return False
    def list_compucalitv_server_candidates(*args: Any, **kwargs: Any) -> list[Any]:  # type: ignore
        return []
    def rank_compucalitv_sources(*args: Any, **kwargs: Any) -> tuple[list[str], list[str], list[str]]:  # type: ignore
        return [], [], []
    def sort_compucalitv_hosts_by_health(host_urls: list[str], *args: Any, **kwargs: Any) -> list[str]:  # type: ignore
        return host_urls

try:
    from core.mega_mkv import (
        MEGA_MKV_DEFAULT_ARCHIVE_PASSWORDS,
        fetch_mega_mkv_page_passwords,
        fetch_mega_mkv_post,
        is_mega_mkv_url,
        list_mega_mkv_server_candidates,
        rank_mega_mkv_sources,
        sort_mega_mkv_hosts_by_health,
    )
except ImportError:
    MEGA_MKV_DEFAULT_ARCHIVE_PASSWORDS = ("Www.Mega-Mkv.com", "www.mega-mkv.com", "mega-mkv.com")  # type: ignore
    async def fetch_mega_mkv_page_passwords(url: str) -> list[str]:  # type: ignore
        return []
    fetch_mega_mkv_post = None  # type: ignore
    def is_mega_mkv_url(url: str) -> bool:  # type: ignore
        return False
    def list_mega_mkv_server_candidates(*args: Any, **kwargs: Any) -> list[Any]:  # type: ignore
        return []
    def rank_mega_mkv_sources(*args: Any, **kwargs: Any) -> tuple[list[str], list[str], list[str]]:  # type: ignore
        return [], [], []
    def sort_mega_mkv_hosts_by_health(host_urls: list[str], *args: Any, **kwargs: Any) -> list[str]:  # type: ignore
        return host_urls

try:
    from core.animeyt import (
        fetch_animeyt_post,
        is_animeyt_url,
        is_direct_animeyt_player_url,
        is_mytsumi_url,
        plan_animeyt_download_candidates,
        rank_animeyt_sources,
    )
except ImportError:
    fetch_animeyt_post = None  # type: ignore
    def is_animeyt_url(url: str) -> bool:  # type: ignore
        return False
    def is_mytsumi_url(url: str) -> bool:  # type: ignore
        return False
    def is_direct_animeyt_player_url(*args: Any, **kwargs: Any) -> bool:  # type: ignore
        return False
    def rank_animeyt_sources(*args: Any, **kwargs: Any) -> tuple[list[str], list[str], list[str]]:  # type: ignore
        return [], [], []
    def plan_animeyt_download_candidates(*args: Any, **kwargs: Any) -> list[tuple[str, str]]:  # type: ignore
        return []

try:
    from core.animeflv import (
        fetch_animeflv_post,
        is_animeflv_url,
        is_direct_animeflv_player_url,
        plan_animeflv_download_candidates,
        rank_animeflv_sources,
    )
except ImportError:
    fetch_animeflv_post = None  # type: ignore
    def is_animeflv_url(url: str) -> bool:  # type: ignore
        return False
    def is_direct_animeflv_player_url(*args: Any, **kwargs: Any) -> bool:  # type: ignore
        return False
    def rank_animeflv_sources(*args: Any, **kwargs: Any) -> tuple[list[str], list[str], list[str]]:  # type: ignore
        return [], [], []
    def plan_animeflv_download_candidates(*args: Any, **kwargs: Any) -> list[tuple[str, str]]:  # type: ignore
        return []

try:
    from core.cuevana3w import (
        Cuevana3wBlockedError,
        fetch_cuevana3w_post,
        is_cuevana3w_url,
        list_cuevana3w_server_candidates,
        plan_cuevana3w_download_candidates,
    )
except ImportError:
    class Cuevana3wBlockedError(RuntimeError):  # type: ignore
        pass
    fetch_cuevana3w_post = None  # type: ignore
    def is_cuevana3w_url(url: str) -> bool:  # type: ignore
        return False
    def list_cuevana3w_server_candidates(*args: Any, **kwargs: Any) -> list[Any]:  # type: ignore
        return []
    def plan_cuevana3w_download_candidates(*args: Any, **kwargs: Any) -> list[tuple[str, str]]:  # type: ignore
        return []

try:
    from core.apk_stores import (
        build_apk_filename,
        fetch_apk_app_details,
        is_apk_store_url,
        resolve_apk_download_target,
    )
except ImportError:
    def is_apk_store_url(url: str) -> bool:  # type: ignore
        return False
    async def fetch_apk_app_details(url: str) -> Any:  # type: ignore
        return None
    async def resolve_apk_download_target(*args: Any, **kwargs: Any) -> Any:  # type: ignore
        raise RuntimeError("Módulo core.apk_stores no disponible.")
    def build_apk_filename(title: str, **kwargs: Any) -> str:  # type: ignore
        return f"{title or 'app'}.apk"

try:
    from core.gamezfull import (
        GAMEZFULL_DEFAULT_PASSWORDS,
        build_gamezfull_filename,
        fetch_gamezfull_post,
        is_gamezfull_url,
    )
except ImportError:
    GAMEZFULL_DEFAULT_PASSWORDS = ("www.gamezfull.com", "gamezfull.com", "gamezfull")  # type: ignore
    fetch_gamezfull_post = None  # type: ignore
    def is_gamezfull_url(url: str) -> bool:  # type: ignore
        return False
    def build_gamezfull_filename(title: str, *, release_tag: str = "", ext: str = ".rar") -> str:  # type: ignore
        return f"{title or 'juego_pc'}{ext}"

try:
    from core.dodi_repacks import (
        DODI_DEFAULT_PASSWORDS,
        build_dodi_filename,
        fetch_dodi_post,
        is_dodi_url,
    )
except ImportError:
    DODI_DEFAULT_PASSWORDS = ()  # type: ignore
    fetch_dodi_post = None  # type: ignore
    def is_dodi_url(url: str) -> bool:  # type: ignore
        return False
    def build_dodi_filename(title: str, *, release_tag: str = "", ext: str = ".rar") -> str:  # type: ignore
        return f"{title or 'juego_pc'}{ext}"

from core import net_guard
from core.archive_tools import (
    DEFAULT_WORKSPACE_TTL_HOURS,
    extract_archive,
    is_archive_file,
    is_video_file,
    is_workspace_pinned,
    load_workspace_ttl,
    probe_archive_status,
    resolve_workspace_path,
)
from core.error_classify import HostLinkError, classify_download_error
from core.ffmpeg_bootstrap import (
    build_disk_safe_env,
    ensure_curl_cffi,
    ensure_ytdlp,
    find_playwright_chromium_executable,
    has_curl_cffi,
)
from core.ffmpeg_engine import JobCancelledError
from core.incident_reporter import (
    read_recent_incidents_from_file,
    read_redacted_log_tail,
    redact_secrets,
    redact_structure,
)
from core.host_extractors import (
    BrowserDownloadRequiredError,
    HostFolder,
    _extract_buzzheavier,
    expand_host_folder,
    identify_file_host,
    invalidate_gofile_cache,
    resolve_host_link,
    sort_urls_by_host_health,
)
from core.mega_dl import (
    MegaClient,
    download_mega_url,
    is_mega_url,
    parse_mega_url,
    probe_mega,
)
from core.torrent_downloader import download_torrent_or_magnet
from core.web_sniffer import (
    _validate_external_url,
    extract_media_resolution_hint,
    is_playwright_available,
    parse_hls_master_text,
    sniff_web_media,
    write_netscape_cookies,
)
from sites.base import SiteHandler, SiteOption
from sites.registry import get_site_handler

logger = logging.getLogger("hydrocompress.uploader")

DownloadProgressCb = Callable[[int, int, float], Awaitable[None]]

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


_NON_VIDEO_EXTS = frozenset({
    ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst",
    ".iso", ".img", ".bin", ".apk", ".xapk", ".apkm", ".apks", ".exe", ".msi", ".deb", ".rpm",
    ".dmg", ".pkg", ".pdf", ".epub", ".mobi", ".azw3", ".fb2", ".cbz", ".cbr", ".doc", ".docx", ".xls", ".xlsx",
    ".ppt", ".pptx", ".txt", ".csv", ".json", ".xml", ".rom", ".sha256", ".md5",
})

_VIDEO_OR_AUDIO_EXTS = frozenset({
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".ts", ".m4v",
    ".m3u8", ".mpd", ".mp3", ".opus", ".ogg", ".flac", ".wav", ".aac", ".m4a",
})

_HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})

# Nombre provisional que usa /leech cuando aún no se conoce el archivo real: nunca debe
# imponerse sobre el nombre que informa el servidor (Content-Disposition / URL).
LEECH_PLACEHOLDER_NAME = "descarga_leech.mp4"


class HtmlInsteadOfFileError(RuntimeError):
    """Se lanza cuando un enlace de descarga directa devuelve una página HTML en vez del archivo."""


def is_non_video_file(filename: str = "", url: str = "", content_type: str = "") -> bool:
    """Indica si el recurso corresponde a un archivo comprimido o documento (no video/audio)."""
    for candidate in (filename, unquote(urlparse(url).path.rsplit("/", 1)[-1]) if url else ""):
        clean = (candidate or "").strip().lower()
        if not clean:
            continue
        suffix = Path(clean.split("?", 1)[0]).suffix.lower()
        if suffix in _VIDEO_OR_AUDIO_EXTS:
            return False
        if suffix in _NON_VIDEO_EXTS:
            return True
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype.startswith(("video/", "audio/")):
        return False
    if ctype in {
        "application/zip",
        "application/x-zip-compressed",
        "application/x-rar-compressed",
        "application/vnd.rar",
        "application/x-7z-compressed",
        "application/x-tar",
        "application/gzip",
        "application/x-gzip",
        "application/x-bzip2",
        "application/x-xz",
        "application/x-iso9660-image",
        "application/vnd.android.package-archive",
        "application/xapk",
        "application/vnd.apkm",
        "application/vnd.android.apkm",
        "application/pdf",
        "application/epub+zip",
        "text/plain",
    }:
        return True
    return False


def _looks_like_html_bytes(chunk: bytes) -> bool:
    head = chunk.lstrip()[:96].lower()
    if not head:
        return False
    return head.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<?xml", b'{"status":"error'))


def _html_error_message(url: str) -> str:
    if "gofile.io" in (url or "").lower():
        return (
            "GoFile devolvió una página HTML en lugar del archivo real "
            "(el enlace directo /download/web/ caducó o requiere la sesión original; usa el enlace gofile.io/d/...)."
        )
    return "El servidor devolvió una página HTML en lugar del archivo binario."


@dataclass(slots=True)
class UrlQualityOption:
    format_id: str
    height: int
    label: str
    estimated_bytes: int = 0
    is_audio_only: bool = False


@dataclass(slots=True)
class AudioTrackOption:
    lang_code: str
    label: str
    format_selector: str = ""


@dataclass(slots=True)
class UrlProbeResult:
    url: str
    title: str
    duration: float = 0.0
    is_live: bool = False
    is_direct_file: bool = False
    is_non_video: bool = False
    direct_size: int = 0
    filename: str = ""
    extractor_key: str = ""
    media_id: str = ""
    qualities: list[UrlQualityOption] = field(default_factory=list)
    audio_tracks: list[AudioTrackOption] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    cookies: list[dict[str, Any]] = field(default_factory=list)
    rescued_by_playwright: bool = False
    # Carpeta remota (GoFile /d/..., Mega /folder/...) con varios archivos: se encolan por separado.
    folder: HostFolder | None = None
    poster_url: str = ""
    overview: str = ""
    year: str = ""
    original_title: str = ""
    rating: str = ""
    genres: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    servers: list[str] = field(default_factory=list)
    server_candidates: list[Any] = field(default_factory=list)
    ccv_post: Any = None
    extra_meta: dict[str, str] = field(default_factory=dict)


def _estimate_stream_bytes(fmt: dict[str, Any], duration_sec: float, height: int) -> int:
    """Estima tamaño seguro en bytes sin permitir picos HLS irreales (ej. 720p > 1080p)."""
    exact = int(fmt.get("filesize") or 0)
    if exact > 0:
        return exact
    approx = int(fmt.get("filesize_approx") or 0)
    dur = max(0.0, float(duration_sec or 0.0))

    # Tope de bitrate razonable según resolución para evitar manifiestos HLS con tbr inflado
    max_sane_kbps_by_h = {
        2160: 28_000.0,
        1440: 16_000.0,
        1080: 9_500.0,
        720: 5_500.0,
        480: 2_800.0,
        360: 1_500.0,
    }
    sane_cap_kbps = 9_500.0
    for h_thr, cap in sorted(max_sane_kbps_by_h.items()):
        if height <= h_thr:
            sane_cap_kbps = cap
            break
    if height > 2160:
        sane_cap_kbps = 35_000.0

    tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0.0)
    if dur > 0 and tbr > 0:
        capped_tbr = min(tbr, sane_cap_kbps)
        est = int((capped_tbr * 1000.0 / 8.0) * dur)
        if approx > 0:
            return min(approx, est * 2) if approx > est * 3 else approx
        return est
    if approx > 0 and dur > 0:
        max_sane_bytes = int((sane_cap_kbps * 1000.0 / 8.0) * dur)
        return min(approx, max_sane_bytes)
    return approx


_DIRECT_FILE_CONTENT_TYPES = frozenset({
    "application/zip",
    "application/x-zip-compressed",
    "application/x-rar-compressed",
    "application/x-rar",
    "application/vnd.rar",
    "application/x-7z-compressed",
    "application/x-tar",
    "application/gzip",
    "application/x-gzip",
    "application/x-bzip2",
    "application/x-xz",
    "application/zstd",
    "application/x-iso9660-image",
    "application/vnd.android.package-archive",
    "application/pdf",
    "application/epub+zip",
    "application/x-msdownload",
    "application/x-msi",
    "application/x-bittorrent",
    "application/force-download",
    "application/download",
    "application/x-download",
    "binary/octet-stream",
})

# Algunos servidores/CDN rechazan HEAD (o lo tratan distinto a GET): se reintenta con un GET de 1 byte.
_HEAD_UNSUPPORTED_STATUSES = frozenset({400, 403, 405, 501})


def _safe_int(value: Any) -> int:
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _classify_direct_response(status: int, headers: Any, cur_url: str) -> tuple[bool, int, str]:
    """(es_archivo_directo, tamaño_total, nombre) a partir de las cabeceras de HEAD o GET parcial."""
    ctype = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    clen = _safe_int(headers.get("Content-Length"))
    m_range = re.search(r"/(\d+)\s*$", str(headers.get("Content-Range") or ""))
    if m_range:
        clen = int(m_range.group(1))
    disp = headers.get("Content-Disposition") or ""
    fname = ""
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\n]+)', disp, re.IGNORECASE)
    if m:
        fname = unquote(m.group(1).strip())
    if not fname:
        fname = unquote(urlparse(cur_url).path.rsplit("/", 1)[-1])
    if ctype in _HTML_CONTENT_TYPES:
        return False, 0, fname
    is_media = (
        ctype.startswith(("video/", "audio/", "application/octet-stream"))
        or ctype in _DIRECT_FILE_CONTENT_TYPES
        or any(fname.lower().endswith(ext) for ext in (*_VIDEO_OR_AUDIO_EXTS, *_NON_VIDEO_EXTS))
    )
    return is_media and status < 400, clen, fname


_SHARED_UPL_AIOHTTP: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = weakref.WeakKeyDictionary()
_SHARED_UPL_CURL: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()


def _is_real_upl_aiohttp() -> bool:
    cls = getattr(aiohttp, "ClientSession", None)
    return bool(cls is not None and getattr(cls, "__module__", "").startswith("aiohttp"))


async def _get_shared_uploader_aiohttp_session() -> aiohttp.ClientSession | None:
    if not _is_real_upl_aiohttp():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _SHARED_UPL_AIOHTTP.get(loop)
    if sess is not None and not getattr(sess, "closed", True):
        return sess
    connector = aiohttp.TCPConnector(limit=16, ttl_dns_cache=300) if hasattr(aiohttp, "TCPConnector") else None
    kw: dict[str, Any] = {"timeout": aiohttp.ClientTimeout(total=20)}
    if connector is not None:
        kw["connector"] = connector
    sess = aiohttp.ClientSession(**kw)
    _SHARED_UPL_AIOHTTP[loop] = sess
    return sess


async def _get_shared_uploader_curl_session() -> Any | None:
    if not has_curl_cffi():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _SHARED_UPL_CURL.get(loop)
    if sess is not None and not getattr(sess, "_closed", False):
        return sess
    from curl_cffi.requests import AsyncSession

    sess = AsyncSession(impersonate="chrome", timeout=20)
    _SHARED_UPL_CURL[loop] = sess
    return sess


async def close_shared_uploader_sessions() -> None:
    for loop in list(_SHARED_UPL_AIOHTTP.keys()):
        sess = _SHARED_UPL_AIOHTTP.pop(loop, None)
        if sess is not None and not getattr(sess, "closed", True):
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión aiohttp de uploader: %s", exc)
    for loop in list(_SHARED_UPL_CURL.keys()):
        sess = _SHARED_UPL_CURL.pop(loop, None)
        if sess is not None:
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión curl_cffi de uploader: %s", exc)


_UPL_BG_TASKS: set[asyncio.Task[Any]] = set()


def _track_uploader_task(task: asyncio.Task[Any], label: str) -> None:
    _UPL_BG_TASKS.add(task)

    def _done(t: asyncio.Task[Any]) -> None:
        _UPL_BG_TASKS.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                logger.warning("Tarea en segundo plano (%s) falló: %s", label, exc)

    task.add_done_callback(_done)


async def _head_direct_url(url: str, headers: dict[str, str] | None = None) -> tuple[bool, int, str]:
    url = _validate_external_url(url)
    hdrs = {"User-Agent": _UA, **(headers or {})}
    timeout = aiohttp.ClientTimeout(total=15)
    active_proxy = net_guard.get_active_proxy(url)
    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    redirect_codes = {301, 302, 303, 307, 308}
    saw_non_media_200 = False
    last_err_res: tuple[bool, int, str] | None = None

    async def _probe_with_sess(sess: Any) -> tuple[bool, int, str] | None:
        nonlocal saw_non_media_200, last_err_res
        cur_url = url
        for _hop in range(8):
            cur_url = _validate_external_url(cur_url)
            req_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": False}
            if aiohttp_proxy:
                req_kw["proxy"] = aiohttp_proxy
            next_url = ""
            head_unsupported = False
            async with sess.head(cur_url, **req_kw) as resp:
                if resp.status in redirect_codes:
                    loc = resp.headers.get("Location")
                    if not loc:
                        break
                    next_url = urljoin(cur_url, loc)
                elif resp.status in _HEAD_UNSUPPORTED_STATUSES:
                    head_unsupported = True
                elif resp.status < 400:
                    res = _classify_direct_response(resp.status, resp.headers, cur_url)
                    if not res[0]:
                        saw_non_media_200 = True
                    return res
                else:
                    last_err_res = _classify_direct_response(resp.status, resp.headers, cur_url)
                    break
            if next_url:
                cur_url = _validate_external_url(next_url)
                continue
            if head_unsupported:
                get_kw = {**req_kw, "headers": {**hdrs, "Range": "bytes=0-0"}}
                async with sess.get(cur_url, **get_kw) as resp:
                    if resp.status in redirect_codes:
                        loc = resp.headers.get("Location")
                        if not loc:
                            break
                        next_url = urljoin(cur_url, loc)
                    elif resp.status < 400:
                        res = _classify_direct_response(resp.status, resp.headers, cur_url)
                        if not res[0]:
                            saw_non_media_200 = True
                        return res
                    else:
                        last_err_res = _classify_direct_response(resp.status, resp.headers, cur_url)
                        break
                if next_url:
                    cur_url = _validate_external_url(next_url)
                    continue
            break
        return None

    try:
        shared_sess = await _get_shared_uploader_aiohttp_session()
        if shared_sess is not None:
            res_p = await _probe_with_sess(shared_sess)
            if res_p is not None:
                return res_p
        else:
            async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
                res_p = await _probe_with_sess(sess)
                if res_p is not None:
                    return res_p
    except ValueError:
        raise
    except Exception as head_exc:
        logger.warning("HEAD directo con aiohttp falló (%s): %s", urlparse(url).hostname or "", head_exc)

    if not saw_non_media_200 and has_curl_cffi():
        try:
            sess_c = await _get_shared_uploader_curl_session()
            if sess_c is not None:
                cur_url = url
                for _hop in range(8):
                    cur_url = _validate_external_url(cur_url)
                    req_kw_c: dict[str, Any] = {"headers": hdrs, "allow_redirects": False}
                    if active_proxy:
                        req_kw_c["proxy"] = active_proxy
                    next_url = ""
                    head_unsupported = False
                    resp_c = await sess_c.head(cur_url, **req_kw_c)
                    if resp_c.status_code in redirect_codes:
                        loc = resp_c.headers.get("Location") or resp_c.headers.get("location")
                        if not loc:
                            break
                        next_url = urljoin(cur_url, str(loc))
                    elif resp_c.status_code in _HEAD_UNSUPPORTED_STATUSES:
                        head_unsupported = True
                    else:
                        return _classify_direct_response(resp_c.status_code, resp_c.headers, cur_url)
                    if next_url:
                        cur_url = _validate_external_url(next_url)
                        continue
                    if head_unsupported:
                        get_kw_c = {**req_kw_c, "headers": {**hdrs, "Range": "bytes=0-0"}}
                        resp_g = await sess_c.get(cur_url, **get_kw_c)
                        if resp_g.status_code in redirect_codes:
                            loc = resp_g.headers.get("Location") or resp_g.headers.get("location")
                            if not loc:
                                break
                            next_url = urljoin(cur_url, str(loc))
                        else:
                            return _classify_direct_response(resp_g.status_code, resp_g.headers, cur_url)
                        if next_url:
                            cur_url = _validate_external_url(next_url)
                            continue
                    break
        except ValueError:
            raise
        except Exception:
            return last_err_res or (False, 0, "")
    return last_err_res or (False, 0, "")


def _split_ytdlp_cmd(ytdlp_cmd: str) -> list[str]:
    return shlex.split(ytdlp_cmd)


async def _fetch_text_resilient(url: str, headers: dict[str, str] | None = None) -> str:
    url = _validate_external_url(url)
    hdrs = {"User-Agent": _UA, **(headers or {})}
    active_proxy = net_guard.get_active_proxy(url)
    if has_curl_cffi():
        try:
            sess = await _get_shared_uploader_curl_session()
            if sess is not None:
                cur_url = url
                for _hop in range(8):
                    cur_url = _validate_external_url(cur_url)
                    req_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": False}
                    if active_proxy:
                        req_kw["proxy"] = active_proxy
                    resp = await sess.get(cur_url, **req_kw)
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        loc = resp.headers.get("location") or resp.headers.get("Location")
                        if not loc:
                            break
                        cur_url = _validate_external_url(urljoin(cur_url, loc))
                        continue
                    if resp.status_code < 400:
                        return resp.text
                    break
        except ValueError:
            raise
        except Exception:
            logger.warning("Error en _fetch_text_resilient con curl_cffi", exc_info=True)
    try:
        cur_url = url
        aiohttp_proxy = (
            active_proxy
            if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
            else None
        )
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), headers=hdrs) as sess:
            for _hop in range(8):
                cur_url = _validate_external_url(cur_url)
                get_kw: dict[str, Any] = {"allow_redirects": False}
                if aiohttp_proxy:
                    get_kw["proxy"] = aiohttp_proxy
                async with sess.get(cur_url, **get_kw) as resp:
                    if resp.status in {301, 302, 303, 307, 308}:
                        loc = resp.headers.get("Location")
                        if not loc:
                            break
                        cur_url = _validate_external_url(urljoin(cur_url, loc))
                        continue
                    if resp.status < 400:
                        return await resp.text(errors="replace")
                    break
    except ValueError:
        raise
    except Exception:
        logger.warning("Error en _fetch_text_resilient con aiohttp", exc_info=True)
    return ""


async def _run_ytdlp_json_probe(
    ytdlp: str,
    url: str,
    impersonate: bool = False,
    headers: dict[str, str] | None = None,
    cookies_file: Path | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    cmd = [
        *_split_ytdlp_cmd(ytdlp),
        "--dump-single-json",
        "--no-playlist",
        "--no-warnings",
        "--socket-timeout",
        "20",
    ]
    if impersonate:
        cmd.extend(["--impersonate", "chrome"])
    if cookies_file and cookies_file.is_file():
        cmd.extend(["--cookies", str(cookies_file)])
    active_proxy = net_guard.get_active_proxy(url)
    if active_proxy:
        cmd.extend(["--proxy", active_proxy])
    for hk, hv in (headers or {}).items():
        if hk.lower() != "cookie":
            cmd.extend(["--add-header", f"{hk}:{hv}"])
    cmd.append(url)

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=45)
    err_txt = err.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        return proc.returncode or 1, None, err_txt
    try:
        return 0, json.loads(out.decode("utf-8", errors="replace")), err_txt
    except json.JSONDecodeError:
        return 1, None, err_txt


_REAL_RUN_YTDLP_JSON_PROBE = _run_ytdlp_json_probe
_OKRU_NAMED_HEIGHTS: dict[str, int] = {
    "ultra": 2160,
    "quad": 2160,
    "full": 1080,
    "hd": 720,
    "sd": 480,
    "low": 360,
    "mobile": 240,
    "lowest": 144,
}
_FMT_P_HEIGHT_RE = re.compile(r"\b(2160|1440|1080|720|540|480|360|240)p\b", re.IGNORECASE)


def equiv_16_9_height(width: int, height: int) -> int:
    """Devuelve la altura equivalente 16:9 (p. ej. 1920x816 -> 1080, 1280x544 -> 720)."""
    w = max(0, int(width or 0))
    h = max(0, int(height or 0))
    if w > 0 and h > 0:
        long_side = max(w, h)
        short_side = min(w, h)
        return max(short_side, (long_side * 9 + 8) // 16)
    if h > 0:
        return h
    if w > 0:
        return (w * 9 + 8) // 16
    return 0


def _extract_max_equiv_height_from_ytdlp_data(data: dict[str, Any], source_url: str = "") -> int:
    """Extrae el nivel máximo equivalente 16:9 entre formatos de video válidos en JSON de yt-dlp."""
    if not isinstance(data, dict):
        return 0
    formats = list(data.get("formats") or [])
    if not formats and (data.get("width") or data.get("height")):
        formats = [data]

    best_dim_equiv = 0
    best_hint_equiv = 0
    low_src = (source_url or "").lower()
    is_okru = "ok.ru" in low_src or "odnoklassniki" in low_src or "ok" == str(data.get("extractor_key") or "").lower()

    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        if fmt.get("vcodec") == "none":
            continue
        fmt_id = str(fmt.get("format_id") or "").strip().lower()
        fmt_note = str(fmt.get("format_note") or "").strip().lower()
        fmt_ext = str(fmt.get("ext") or "").strip().lower()
        if fmt_note == "timeline" or fmt_id.startswith("timeline"):
            continue
        if fmt_ext in {"jpg", "jpeg", "png", "webp", "mhtml", "vtt", "srt", "ass"}:
            continue
        if (
            fmt.get("vcodec") is None
            and fmt.get("acodec") not in (None, "none")
            and not fmt.get("width")
            and not fmt.get("height")
        ):
            continue

        eq = equiv_16_9_height(int(fmt.get("width") or 0), int(fmt.get("height") or 0))
        if eq > best_dim_equiv:
            best_dim_equiv = eq
        elif eq == 0:
            if is_okru and fmt_id in _OKRU_NAMED_HEIGHTS:
                best_hint_equiv = max(best_hint_equiv, _OKRU_NAMED_HEIGHTS[fmt_id])
            for field_val in (fmt_id, fmt_note, str(fmt.get("format") or "")):
                m_p = _FMT_P_HEIGHT_RE.search(field_val)
                if m_p:
                    best_hint_equiv = max(best_hint_equiv, int(m_p.group(1)))

    return best_dim_equiv if best_dim_equiv > 0 else best_hint_equiv


async def _probe_ytdlp_max_equiv_height(
    ytdlp: str,
    url: str,
    headers: dict[str, str],
    *,
    timeout_sec: float = 18.0,
    out_data: dict[str, Any] | None = None,
) -> tuple[int, bool]:
    """Consulta la resolución equivalente máxima sin descargar video. Devuelve (equiv_height, missing_binary)."""
    for use_imp in (False, True):
        if use_imp and not has_curl_cffi():
            break
        try:
            rc, data, err_txt = await asyncio.wait_for(
                _run_ytdlp_json_probe(ytdlp, url, impersonate=use_imp, headers=headers),
                timeout=max(2.0, timeout_sec),
            )
        except FileNotFoundError:
            return 0, True
        except asyncio.TimeoutError:
            logger.warning("Sondeo rápido de resolución agotó %.0fs (%s).", timeout_sec, url.split("?", 1)[0][:80])
            return 0, False
        except Exception as exc:
            logger.warning("Sondeo rápido de resolución falló (%s): %s", url.split("?", 1)[0][:80], exc)
            return 0, False

        if rc == 0 and isinstance(data, dict):
            if out_data is not None:
                out_data["json"] = data
            return _extract_max_equiv_height_from_ytdlp_data(data, url), False

        low_err = (err_txt or "").lower()
        if not use_imp and any(tok in low_err for tok in ("403", "forbidden", "cloudflare", "antibot")):
            continue
        break
    return 0, False


def _extract_progressive_multirange_candidate(
    data: dict[str, Any] | None,
    max_height: int | None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[str, dict[str, str], int, str] | None:
    """Si el JSON ya sondeado tiene como mejor opción un MP4/WebM HTTP único con audio+video, devuelve (url, headers, size, ext)."""
    if not isinstance(data, dict):
        return None
    formats = list(data.get("formats") or [])
    if not formats:
        return None

    valid_video: list[tuple[int, dict[str, Any]]] = []
    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        if fmt.get("vcodec") == "none":
            continue
        fmt_id = str(fmt.get("format_id") or "").strip().lower()
        fmt_note = str(fmt.get("format_note") or "").strip().lower()
        fmt_ext = str(fmt.get("ext") or "").strip().lower()
        if fmt_note == "timeline" or fmt_id.startswith("timeline"):
            continue
        if fmt_ext in {"jpg", "jpeg", "png", "webp", "mhtml", "vtt", "srt", "ass"}:
            continue
        if (
            fmt.get("vcodec") is None
            and fmt.get("acodec") not in (None, "none")
            and not fmt.get("width")
            and not fmt.get("height")
        ):
            continue
        raw_h = int(fmt.get("height") or 0)
        eq_h = equiv_16_9_height(int(fmt.get("width") or 0), raw_h)
        h_eff = raw_h or eq_h
        if h_eff <= 0:
            continue
        if max_height and max_height > 0 and raw_h > max_height and eq_h > max_height:
            continue
        valid_video.append((h_eff, fmt))

    if not valid_video:
        return None

    def _fmt_rank(pair: tuple[int, dict[str, Any]]) -> tuple[int, float, int, float]:
        h_eff, fmt = pair
        vcodec = str(fmt.get("vcodec") or "").lower()
        vp9_tie = 1 if ("vp9" in vcodec or "vp09" in vcodec) else 0
        fps_v = float(fmt.get("fps") or 0.0)
        tbr_v = float(fmt.get("tbr") or fmt.get("filesize") or fmt.get("filesize_approx") or 0.0)
        return (h_eff, fps_v, vp9_tie, tbr_v)

    best_h, best_fmt = max(valid_video, key=_fmt_rank)
    _ = best_h
    proto = str(best_fmt.get("protocol") or "").strip().lower()
    ext = str(best_fmt.get("ext") or "").strip().lower()
    acodec = best_fmt.get("acodec")
    direct_u = str(best_fmt.get("url") or "").strip()
    if (
        acodec in (None, "none")
        or proto not in {"http", "https"}
        or ext not in {"mp4", "webm"}
        or not direct_u.startswith(("http://", "https://"))
        or ".m3u8" in direct_u.lower()
        or ".mpd" in direct_u.lower()
    ):
        return None

    try:
        validated_u = _validate_external_url(direct_u)
    except ValueError:
        return None
    fmt_hdrs = best_fmt.get("http_headers") if isinstance(best_fmt.get("http_headers"), dict) else {}
    merged_hdrs = {
        **dict(extra_headers or {}),
        **{str(k): str(v) for k, v in fmt_hdrs.items() if k and v},
    }
    est_sz = int(best_fmt.get("filesize") or best_fmt.get("filesize_approx") or 0)
    return validated_u, merged_hdrs, est_sz, ext


_AUDIO_LANG_LABELS: dict[str, str] = {
    "es": "Español",
    "spa": "Español",
    "en": "Inglés",
    "eng": "Inglés",
    "ja": "Japonés",
    "jpn": "Japonés",
    "pt": "Portugués",
    "por": "Portugués",
    "fr": "Francés",
    "fra": "Francés",
    "fre": "Francés",
    "de": "Alemán",
    "deu": "Alemán",
    "ger": "Alemán",
    "it": "Italiano",
    "ita": "Italiano",
    "zh": "Chino",
    "zho": "Chino",
    "chi": "Chino",
    "ko": "Coreano",
    "kor": "Coreano",
    "ru": "Ruso",
    "rus": "Ruso",
}


def _extract_audio_tracks_from_formats(formats: list[dict[str, Any]]) -> list[AudioTrackOption]:
    by_lang: dict[str, AudioTrackOption] = {}
    for fmt in formats:
        acodec = fmt.get("acodec")
        if acodec in (None, "none"):
            continue
        raw_lang = str(fmt.get("language") or "").strip()
        if not raw_lang or raw_lang.lower() in {"und", "unknown", "none"}:
            continue
        clean_code = re.sub(r"[^a-zA-Z0-9_-]", "", raw_lang.lower())[:12]
        if not clean_code or clean_code in by_lang:
            continue
        base_code = clean_code.split("-", 1)[0].split("_", 1)[0]
        label = _AUDIO_LANG_LABELS.get(clean_code) or _AUDIO_LANG_LABELS.get(base_code) or clean_code.upper()
        by_lang[clean_code] = AudioTrackOption(
            lang_code=clean_code,
            label=label,
            format_selector=f"ba[language^={clean_code}]",
        )
    tracks = list(by_lang.values())
    return tracks if len(tracks) > 1 else []


def _extract_audio_tracks_from_hls(master_text: str) -> list[AudioTrackOption]:
    by_lang: dict[str, AudioTrackOption] = {}
    for line in (master_text or "").splitlines():
        if "TYPE=AUDIO" not in line.upper():
            continue
        m_lang = re.search(r'LANGUAGE="([^"]+)"', line, re.IGNORECASE)
        m_name = re.search(r'NAME="([^"]+)"', line, re.IGNORECASE)
        raw_lang = (m_lang.group(1) if m_lang else "").strip()
        if not raw_lang or raw_lang.lower() in {"und", "unknown"}:
            continue
        clean_code = re.sub(r"[^a-zA-Z0-9_-]", "", raw_lang.lower())[:12]
        if not clean_code or clean_code in by_lang:
            continue
        base_code = clean_code.split("-", 1)[0].split("_", 1)[0]
        label = (
            _AUDIO_LANG_LABELS.get(clean_code)
            or _AUDIO_LANG_LABELS.get(base_code)
            or (m_name.group(1).strip()[:16] if m_name else clean_code.upper())
        )
        by_lang[clean_code] = AudioTrackOption(
            lang_code=clean_code,
            label=label,
            format_selector=f"ba[language^={clean_code}]",
        )
    tracks = list(by_lang.values())
    return tracks if len(tracks) > 1 else []


def _probe_from_ytdlp_json(
    url: str,
    data: dict[str, Any],
    headers: dict[str, str] | None = None,
    cookies: list[dict[str, Any]] | None = None,
    rescued_by_playwright: bool = False,
) -> UrlProbeResult:
    title = str(data.get("title") or "video_url").strip()
    duration = float(data.get("duration") or 0.0)
    is_live = bool(data.get("is_live"))
    extractor_key = str(data.get("extractor_key") or "").lower()
    media_id = str(data.get("id") or "")

    formats = list(data.get("formats") or [])
    by_height: dict[int, UrlQualityOption] = {}
    for fmt in formats:
        if fmt.get("vcodec") == "none":
            continue
        fmt_id = str(fmt.get("format_id") or "").strip().lower()
        fmt_note = str(fmt.get("format_note") or "").strip().lower()
        fmt_ext = str(fmt.get("ext") or "").strip().lower()
        if fmt_note == "timeline" or fmt_id.startswith("timeline"):
            continue
        if fmt_ext in {"jpg", "jpeg", "png", "webp", "mhtml", "vtt"}:
            continue
        h = int(fmt.get("height") or 0)
        if h <= 0:
            continue
        est = _estimate_stream_bytes(fmt, duration, h)
        prev = by_height.get(h)
        if prev is None or (est > 0 and (prev.estimated_bytes == 0 or est < prev.estimated_bytes)):
            by_height[h] = UrlQualityOption(
                format_id=(
                    f"bv*[format_id!^=?timeline][format_note!=?Timeline][height<={h}]+ba/"
                    f"b[format_id!^=?timeline][format_note!=?Timeline][height<={h}]/"
                    "best[format_id!^=?timeline][format_note!=?Timeline]"
                ),
                height=h,
                label=f"{h}p",
                estimated_bytes=est,
            )

    qualities = sorted(by_height.values(), key=lambda q: q.height, reverse=True)
    # Garantiza monotonicidad visual en estimaciones aproximadas (720p no > 1080p)
    for i in range(1, len(qualities)):
        if qualities[i - 1].estimated_bytes > 0 and qualities[i].estimated_bytes > qualities[i - 1].estimated_bytes:
            qualities[i].estimated_bytes = int(qualities[i - 1].estimated_bytes * 0.72)

    audio_tracks = _extract_audio_tracks_from_formats(formats)
    thumb_url = str(data.get("thumbnail") or "").strip()
    if not thumb_url:
        thumbs = data.get("thumbnails")
        if isinstance(thumbs, list):
            for cand in reversed(thumbs):
                if isinstance(cand, dict) and str(cand.get("url") or "").startswith(("http://", "https://")):
                    thumb_url = str(cand["url"]).strip()
                    break

    return UrlProbeResult(
        url=url,
        title=title,
        duration=duration,
        is_live=is_live,
        extractor_key=extractor_key,
        media_id=media_id,
        qualities=qualities[:6],
        audio_tracks=audio_tracks,
        headers=dict(headers or {}),
        cookies=list(cookies or []),
        rescued_by_playwright=rescued_by_playwright,
        poster_url=thumb_url,
    )


def _site_options_to_probe_result(
    url: str,
    site_handler: SiteHandler,
    site_opts: list[SiteOption],
) -> UrlProbeResult:
    """Convierte la lista de SiteOption en un UrlProbeResult estándar."""
    by_height: dict[int, UrlQualityOption] = {}
    best_headers: dict[str, str] = {}
    probe_title = ""
    probe_dur = 0.0
    probe_url = url
    is_direct = False
    direct_sz = 0
    fname = ""
    for idx, opt in enumerate(site_opts):
        if idx == 0:
            probe_title = opt.title or probe_title
            probe_dur = opt.duration or probe_dur
            best_headers = dict(opt.headers)
            if opt.is_direct_file:
                is_direct = True
                direct_sz = int(opt.estimated_bytes or 0)
                fname = opt.filename
                probe_url = _validate_external_url(opt.url)
        h = int(opt.height or 0)
        if h > 0 and h not in by_height:
            by_height[h] = UrlQualityOption(
                format_id=opt.format_id or opt.url,
                height=h,
                label=opt.label or f"{h}p",
                estimated_bytes=int(opt.estimated_bytes or 0),
            )
    qualities = sorted(by_height.values(), key=lambda q: q.height, reverse=True)[:6]
    return UrlProbeResult(
        url=probe_url,
        title=probe_title or (site_handler.name or "video_url"),
        duration=probe_dur,
        is_direct_file=is_direct,
        direct_size=direct_sz,
        filename=fname,
        extractor_key=site_handler.name or type(site_handler).__name__.lower(),
        qualities=qualities,
        headers=best_headers,
        rescued_by_playwright=False,
    )


_SITE_HANDLER_TOTAL_TIMEOUT_SEC = 180.0
_SITE_HANDLER_ACTIVE_MAX_TIMEOUT_SEC = 1800.0
_MULTIRANGE_MIN_BYTES = 16 * 1024 * 1024
_MULTIRANGE_WORKERS = 8
_MULTIRANGE_CHUNK_BYTES = 4 * 1024 * 1024
_REAL_SNIFF_WEB_MEDIA = sniff_web_media
_REAL_IS_PLAYWRIGHT_AVAILABLE = is_playwright_available
_REAL_FIND_CHROMIUM_EXE = find_playwright_chromium_executable

_RUMBLE_EMBED_ID_RE = re.compile(r"/embed/([A-Za-z0-9_-]+)", re.IGNORECASE)
_DM_VIDEO_ID_RE = re.compile(r"/(?:embed/)?video/([A-Za-z0-9_-]+)", re.IGNORECASE)
_OK_VIDEO_ID_RE = re.compile(r"/video(?:embed)?/([A-Za-z0-9_-]+)", re.IGNORECASE)
_YT_VIDEO_ID_RE = re.compile(r"/(?:embed|shorts|live)/([A-Za-z0-9_-]+)", re.IGNORECASE)
_GENERIC_EMBED_ID_RE = re.compile(r"/(?:embed|videoembed|e|v)/([A-Za-z0-9_-]+)", re.IGNORECASE)


def _site_option_dedup_key(opt: SiteOption, cand_url: str) -> tuple[str, ...]:
    """Clave canónica para deduplicar embeds por ID de video (ignora ?pub= y mirrors redundantes)."""
    parsed = urlparse(cand_url)
    cand_path = parsed.path or ""
    low_path = cand_path.lower()
    if opt.is_direct_file or any(ext in low_path for ext in (".m3u8", ".mp4", ".webm", ".mkv", ".mpd")):
        return ("direct", cand_url)

    host = (parsed.hostname or "").lower().removeprefix("www.")
    qs = parse_qs(parsed.query)

    if host == "rumble.com" or host.endswith(".rumble.com"):
        m = _RUMBLE_EMBED_ID_RE.search(cand_path)
        if m:
            return ("embed", "rumble.com", m.group(1))
    if host == "dailymotion.com" or host.endswith(".dailymotion.com"):
        vid = (qs.get("video") or [""])[0].strip()
        if not vid:
            m = _DM_VIDEO_ID_RE.search(cand_path)
            vid = m.group(1) if m else ""
        if vid:
            return ("embed", "dailymotion.com", vid)
    if host == "dai.ly" and cand_path.strip("/"):
        return ("embed", "dailymotion.com", cand_path.strip("/").split("/", 1)[0])
    if host in {"ok.ru", "odnoklassniki.ru"} or host.endswith((".ok.ru", ".odnoklassniki.ru")):
        m = _OK_VIDEO_ID_RE.search(cand_path)
        if m:
            return ("embed", "ok.ru", m.group(1))
    if host in {"youtube.com", "youtube-nocookie.com", "m.youtube.com"}:
        vid = (qs.get("v") or [""])[0].strip()
        if not vid:
            m = _YT_VIDEO_ID_RE.search(cand_path)
            vid = m.group(1) if m else ""
        if vid:
            return ("embed", "youtube.com", vid)
    if host == "youtu.be" and cand_path.strip("/"):
        return ("embed", "youtube.com", cand_path.strip("/").split("/", 1)[0])

    m_gen = _GENERIC_EMBED_ID_RE.search(cand_path)
    if m_gen:
        return ("embed", host, m_gen.group(1))
    return ("embed_url", cand_url)


async def _download_with_site_handler(
    site_handler: SiteHandler,
    site_opts: list[SiteOption],
    dest_dir: Path,
    bin_dir: Path,
    cancel_event: asyncio.Event,
    max_height: int | None,
    filename_hint: str,
    extra_headers: dict[str, str],
    on_progress: DownloadProgressCb | None,
    audio_lang: str | None,
    *,
    total_timeout_sec: float | None = None,
    resolution_report: dict[str, Any] | None = None,
) -> Path:
    """Ejecuta la cascada de descarga (directa -> yt-dlp -> rescate Chromium -> ffmpeg) con tope de tiempo configurable."""
    sorted_opts = sorted(
        site_opts,
        key=lambda o: (
            0 if (not max_height or (0 < o.height <= max_height)) else 1,
            -(o.height or 0),
            -(o.estimated_bytes or 0),
        ),
    )
    deduped_opts: list[tuple[SiteOption, str]] = []
    seen_keys: set[tuple[str, ...]] = set()
    for opt in sorted_opts:
        cand_url = _validate_external_url(opt.url)
        dkey = _site_option_dedup_key(opt, cand_url)
        if dkey in seen_keys:
            continue
        seen_keys.add(dkey)
        deduped_opts.append((opt, cand_url))

    stall_cap = float(total_timeout_sec) if total_timeout_sec is not None and total_timeout_sec > 0 else _SITE_HANDLER_TOTAL_TIMEOUT_SEC
    explicit_cap = total_timeout_sec is not None and total_timeout_sec > 0
    started_at = time.monotonic()
    hard_max_deadline = started_at + (stall_cap if explicit_cap else max(stall_cap, _SITE_HANDLER_ACTIVE_MAX_TIMEOUT_SEC))
    stall_deadline = started_at + stall_cap
    last_disk_bytes = sum(
        p.stat().st_size for p in dest_dir.iterdir() if p.is_file()
    ) if dest_dir.exists() else 0
    last_prog_bytes = -1

    def _remaining() -> float:
        return min(stall_deadline, hard_max_deadline) - time.monotonic()

    def _touch_activity() -> None:
        nonlocal stall_deadline
        if explicit_cap:
            return
        stall_deadline = min(hard_max_deadline, time.monotonic() + stall_cap)

    async def _tracked_progress(done: int, total: int, speed: float) -> None:
        nonlocal last_prog_bytes
        if done > last_prog_bytes:
            last_prog_bytes = done
            _touch_activity()
        elif done > 0 and speed > 0:
            _touch_activity()
        if on_progress is not None:
            await on_progress(done, total, speed)

    def _refresh_disk_activity() -> None:
        nonlocal last_disk_bytes
        if not dest_dir.exists():
            return
        cur_bytes = 0
        with contextlib.suppress(OSError):
            for p in dest_dir.iterdir():
                if p.is_file():
                    cur_bytes += p.stat().st_size
        if cur_bytes > last_disk_bytes:
            last_disk_bytes = cur_bytes
            _touch_activity()

    async def _await_with_watchdog(coro: Any) -> Any:
        task = asyncio.ensure_future(coro)
        try:
            while not task.done():
                if cancel_event.is_set():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                    raise JobCancelledError("Descarga cancelada por el usuario.")
                _refresh_disk_activity()
                rem_now = _remaining()
                if rem_now <= 0:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                    reason_msg = (
                        "límite máximo de 30 minutos alcanzado"
                        if time.monotonic() >= hard_max_deadline and not explicit_cap
                        else "inactividad de 3 minutos sin progreso"
                    )
                    raise asyncio.TimeoutError(reason_msg)
                step = min(4.0, max(0.05, rem_now))
                await asyncio.wait({task}, timeout=step)
            return await task
        except BaseException:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            raise

    ytdlp_site = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    target_tier = int(max_height) if (max_height and max_height > 0) else 1080
    can_preprobe = bool(ytdlp_site) and len(deduped_opts) > 1 and (
        (_run_ytdlp_json_probe is not _REAL_RUN_YTDLP_JSON_PROBE)
        or (_run_ytdlp_download is _REAL_RUN_YTDLP_DOWNLOAD)
    )
    probed_jsons: dict[str, dict[str, Any]] = {}
    if can_preprobe:
        probed_heights: dict[int, int] = {}
        total_probeable = sum(
            1
            for opt_p, url_p in deduped_opts
            if not (
                opt_p.is_direct_file
                or (
                    any(ext in url_p.lower() for ext in (".mp4", ".webm", ".mkv"))
                    and ".m3u8" not in url_p.lower()
                )
            )
        )
        probe_loop_aborted = False
        for idx, (opt_p, url_p) in enumerate(deduped_opts):
            if cancel_event.is_set():
                raise JobCancelledError("Descarga cancelada por el usuario.")
            rem_probe = _remaining()
            if rem_probe <= 12.0:
                probe_loop_aborted = True
                break
            is_direct_p = opt_p.is_direct_file or (
                any(ext in url_p.lower() for ext in (".mp4", ".webm", ".mkv"))
                and ".m3u8" not in url_p.lower()
            )
            if is_direct_p:
                continue
            p_hdrs = {**extra_headers, **opt_p.headers}
            probe_box: dict[str, Any] = {}
            eq_h, missing_bin = await _probe_ytdlp_max_equiv_height(
                ytdlp_site,
                url_p,
                p_hdrs,
                timeout_sec=min(18.0, max(3.0, rem_probe - 5.0)),
                out_data=probe_box,
            )
            if missing_bin:
                probed_heights.clear()
                probe_loop_aborted = True
                break
            if isinstance(probe_box.get("json"), dict):
                probed_jsons[url_p] = probe_box["json"]
            probed_heights[idx] = eq_h
            if eq_h > 0 and eq_h < target_tier:
                logger.info(
                    "SiteHandler (%s) servidor %s ofrece máx %dp equiv (< %dp); revisando siguientes espejos...",
                    site_handler.name or "sitio",
                    url_p.split("?", 1)[0][:70],
                    eq_h,
                    target_tier,
                )
            if eq_h >= target_tier:
                break

        if probed_heights:
            def _opt_probe_rank(pair_idx: tuple[int, tuple[SiteOption, str]]) -> tuple[int, int, int]:
                orig_idx, _ = pair_idx
                if orig_idx not in probed_heights:
                    return (1, 0, orig_idx)
                eq_v = probed_heights[orig_idx]
                if eq_v >= target_tier:
                    return (0, -eq_v, orig_idx)
                if eq_v > 0:
                    return (2, -eq_v, orig_idx)
                return (3, 0, orig_idx)

            deduped_opts = [
                pair for _, pair in sorted(enumerate(deduped_opts), key=_opt_probe_rank)
            ]
            _touch_activity()
            if resolution_report is not None:
                pos_vals = [v for v in probed_heights.values() if v > 0]
                resolution_report["target_tier"] = target_tier
                resolution_report["servers_checked"] = len(probed_heights)
                resolution_report["probed_all"] = (
                    (not probe_loop_aborted)
                    and total_probeable > 0
                    and len(probed_heights) == total_probeable
                )
                resolution_report["max_site_equiv_height"] = max(pos_vals) if pos_vals else 0

    cand_failures: list[tuple[str, str, bool, str]] = []
    for opt, cand_url in deduped_opts:
        if cancel_event.is_set():
            raise JobCancelledError("Descarga cancelada por el usuario.")
        _refresh_disk_activity()
        rem = _remaining()
        if rem <= 0:
            logger.warning(
                "SiteHandler (%s) alcanzó el tope total de %.0fs sin progreso; deteniendo candidatos restantes.",
                site_handler.name or "sitio",
                stall_cap,
            )
            if not cand_failures:
                cand_failures.append((site_handler.name or "sitio", "timeout", True, "inactividad de 3 minutos sin progreso"))
            break

        cand_url_log = cand_url.split("?", 1)[0].split("#", 1)[0]
        cand_host = (urlparse(cand_url).hostname or cand_url_log).lower()
        cand_hdrs = {**extra_headers, **opt.headers}
        cand_name = (
            "".join(
                c if c.isalnum() or c in " -_.()[]" else "_"
                for c in (filename_hint or opt.filename or opt.title or "download.mp4")
            ).strip(" .")
            or "download.mp4"
        )
        cand_path = (urlparse(cand_url).path or "").lower()
        is_direct_cand = opt.is_direct_file or (
            any(ext in cand_url.lower() for ext in (".mp4", ".webm", ".mkv"))
            and ".m3u8" not in cand_url.lower()
        )
        is_stream_path = any(ext in cand_path for ext in (".m3u8", ".mp4", ".webm", ".mpd"))
        is_embed = (not opt.is_direct_file) and (not is_stream_path)
        cand_cat = "other"
        cand_transient = False
        cand_reason = ""
        timed_out = False

        if is_direct_cand:
            rem = _remaining()
            if rem <= 0:
                timed_out = True
            else:
                try:
                    return await _await_with_watchdog(
                        _stream_direct_http_or_curl(
                            cand_url,
                            dest_dir / cand_name,
                            cand_hdrs,
                            cancel_event,
                            opt.estimated_bytes,
                            _tracked_progress,
                        )
                    )
                except (JobCancelledError, ValueError):
                    raise
                except asyncio.TimeoutError as to_exc:
                    reason_txt = str(to_exc) or "inactividad de 3 minutos sin progreso"
                    cand_cat, cand_transient, cand_reason = "timeout", True, reason_txt
                    timed_out = True
                    logger.warning("SiteHandler descarga directa agotó espera (%s: %s).", reason_txt, cand_url_log)
                except Exception as exc:
                    cand_cat, cand_transient = classify_download_error(exc)
                    cand_reason = str(exc) or type(exc).__name__
                    logger.warning("SiteHandler descarga directa falló (%s): %s", cand_url_log, exc)

        if not timed_out and not is_direct_cand:
            prog_cand = _extract_progressive_multirange_candidate(
                probed_jsons.get(cand_url),
                max_height,
                cand_hdrs,
            )
            if prog_cand is not None:
                prog_url, prog_hdrs, prog_size, prog_ext = prog_cand
                prog_out = dest_dir / f"{Path(cand_name).stem or 'video'}.{prog_ext}"
                try:
                    mr_hit = await _await_with_watchdog(
                        _try_multirange_aiohttp(
                            prog_url,
                            prog_out,
                            prog_hdrs,
                            cancel_event,
                            prog_size,
                            _tracked_progress,
                            workers=_MULTIRANGE_WORKERS,
                        )
                    )
                    if mr_hit is not None:
                        return mr_hit
                except (JobCancelledError, ValueError):
                    raise
                except Exception as mr_exc:
                    logger.debug(
                        "Acelerador multirango de embed cayó a yt-dlp (%s): %s",
                        cand_url_log,
                        mr_exc,
                    )

        if not timed_out and ytdlp_site:
            rem = _remaining()
            if rem <= 0:
                timed_out = True
            else:
                try:
                    rc_s, f_s, err_s = await _await_with_watchdog(
                        _run_ytdlp_download(
                            ytdlp_site,
                            cand_url,
                            dest_dir,
                            cancel_event,
                            max_height,
                            cand_hdrs,
                            on_progress=_tracked_progress,
                            audio_lang=audio_lang,
                        )
                    )
                    if rc_s == 0 and f_s is not None:
                        return f_s
                    err_lines = [ln.strip() for ln in (err_s or "").splitlines() if ln.strip()]
                    err_tail = " | ".join(err_lines[-3:]) if err_lines else f"rc={rc_s}"
                    cat_s, trans_s = classify_download_error(err_s or f"rc={rc_s}")
                    cand_cat, cand_transient, cand_reason = cat_s, trans_s, err_tail
                    logger.warning(
                        "SiteHandler yt-dlp falló (%s) [%s]: %s",
                        cand_url_log,
                        cat_s,
                        err_tail,
                    )
                    if cat_s == "antibot":
                        rem_imp = _remaining()
                        if rem_imp <= 0:
                            timed_out = True
                        else:
                            rc_imp, f_imp, err_imp = await _await_with_watchdog(
                                _run_ytdlp_download(
                                    ytdlp_site,
                                    cand_url,
                                    dest_dir,
                                    cancel_event,
                                    max_height,
                                    cand_hdrs,
                                    impersonate=True,
                                    on_progress=_tracked_progress,
                                    audio_lang=audio_lang,
                                )
                            )
                            if rc_imp == 0 and f_imp is not None:
                                return f_imp
                            imp_lines = [ln.strip() for ln in (err_imp or "").splitlines() if ln.strip()]
                            imp_tail = " | ".join(imp_lines[-3:]) if imp_lines else f"rc={rc_imp}"
                            imp_cat, imp_trans = classify_download_error(err_imp or f"rc={rc_imp}")
                            cand_cat, cand_transient, cand_reason = imp_cat, imp_trans, imp_tail
                            if cat_s == "antibot" and "no such option" in (err_imp or "").lower():
                                cand_cat, cand_transient = "antibot", True
                            logger.warning(
                                "SiteHandler yt-dlp impersonate falló (%s) [%s]: %s",
                                cand_url_log,
                                imp_cat,
                                imp_tail,
                            )
                except (JobCancelledError, ValueError):
                    raise
                except asyncio.TimeoutError as to_exc:
                    reason_txt = str(to_exc) or "inactividad de 3 minutos sin progreso"
                    cand_cat, cand_transient, cand_reason = "timeout", True, reason_txt
                    timed_out = True
                    logger.warning("SiteHandler yt-dlp agotó espera (%s: %s).", reason_txt, cand_url_log)
                except Exception as exc:
                    cand_cat, cand_transient = classify_download_error(exc)
                    cand_reason = str(exc) or type(exc).__name__
                    logger.warning("SiteHandler yt-dlp lanzó excepción (%s) [%s]: %s", cand_url_log, cand_cat, exc)

        if not timed_out and is_embed and cand_cat == "antibot":
            rem_pw = _remaining()
            if rem_pw <= 0:
                timed_out = True
            else:
                pw_explicit_off = (
                    (is_playwright_available is not _REAL_IS_PLAYWRIGHT_AVAILABLE and not is_playwright_available())
                    or (
                        find_playwright_chromium_executable is not _REAL_FIND_CHROMIUM_EXE
                        and find_playwright_chromium_executable(bin_dir) is None
                    )
                )
                pw_missing_real = (
                    sniff_web_media is _REAL_SNIFF_WEB_MEDIA
                    and (not is_playwright_available() or find_playwright_chromium_executable(bin_dir) is None)
                )
                if pw_explicit_off or pw_missing_real:
                    logger.warning(
                        "Rescate con Chromium no disponible para %s (Playwright/Chromium no instalado); continuando con siguiente candidato.",
                        cand_url_log,
                    )
                else:
                    ep_referer = str(cand_hdrs.get("Referer") or extra_headers.get("Referer") or cand_url)
                    logger.info(
                        "SiteHandler activando rescate Chromium para embed antibot (%s, Referer=%s)...",
                        cand_url_log,
                        ep_referer.split("?", 1)[0],
                    )
                    try:
                        sniff_kw: dict[str, Any] = {"bin_dir": bin_dir}
                        try:
                            sig = inspect.signature(sniff_web_media)
                            if "timeout_sec" in sig.parameters or any(
                                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                            ):
                                sniff_kw["timeout_sec"] = min(26.0, max(1.0, rem_pw))
                            if "referer" in sig.parameters:
                                sniff_kw["referer"] = ep_referer
                        except (TypeError, ValueError):
                            pass

                        sniff_res = await asyncio.wait_for(
                            sniff_web_media(cand_url, **sniff_kw),
                            timeout=rem_pw,
                        )
                        sniff_media = list(getattr(sniff_res, "media_urls", None) or [])
                        if sniff_media:
                            sniff_hdrs = dict(getattr(sniff_res, "headers", None) or {})
                            inner_hdrs = {**cand_hdrs, **sniff_hdrs}
                            if not inner_hdrs.get("Referer"):
                                inner_hdrs["Referer"] = ep_referer
                            inner_cookies = write_netscape_cookies(
                                list(getattr(sniff_res, "cookies", None) or []),
                                dest_dir / "cookies.txt",
                            )
                            sorted_media = await asyncio.wait_for(
                                _sort_candidates_by_resolution_and_size(
                                    sniff_media,
                                    max_height=max_height,
                                    headers=inner_hdrs,
                                ),
                                timeout=max(0.1, _remaining()),
                            )
                            for m_u in sorted_media[:4]:
                                if cancel_event.is_set():
                                    raise JobCancelledError("Descarga cancelada por el usuario.")
                                rem_m = _remaining()
                                if rem_m <= 0:
                                    raise asyncio.TimeoutError("inactividad de 3 minutos sin progreso")
                                m_u = _validate_external_url(m_u)
                                low_m = m_u.lower()
                                if any(ext in low_m for ext in (".mp4", ".webm")) and ".m3u8" not in low_m:
                                    try:
                                        m_name = (
                                            cand_name
                                            if cand_name.endswith((".mp4", ".webm"))
                                            else f"{Path(cand_name).stem or 'video'}.mp4"
                                        )
                                        res_dir = await _await_with_watchdog(
                                            _stream_direct_http_or_curl(
                                                m_u,
                                                dest_dir / m_name,
                                                inner_hdrs,
                                                cancel_event,
                                                0,
                                                _tracked_progress,
                                            )
                                        )
                                        if res_dir is not None:
                                            return res_dir
                                    except (JobCancelledError, ValueError, asyncio.TimeoutError):
                                        raise
                                    except Exception as exc_m:
                                        logger.debug(
                                            "SiteHandler rescate descarga directa falló (%s): %s",
                                            cand_url_log,
                                            exc_m,
                                        )
                                rem_m = _remaining()
                                if rem_m <= 0:
                                    raise asyncio.TimeoutError("inactividad de 3 minutos sin progreso")
                                if ytdlp_site:
                                    rc_m, f_m, err_m = await _await_with_watchdog(
                                        _run_ytdlp_download(
                                            ytdlp_site,
                                            m_u,
                                            dest_dir,
                                            cancel_event,
                                            max_height,
                                            inner_hdrs,
                                            cookies_file=inner_cookies,
                                            impersonate=False,
                                            on_progress=_tracked_progress,
                                            audio_lang=audio_lang,
                                        )
                                    )
                                    if rc_m == 0 and f_m is not None:
                                        return f_m
                                    if err_m:
                                        m_lines = [ln.strip() for ln in err_m.splitlines() if ln.strip()]
                                        m_tail = " | ".join(m_lines[-2:]) if m_lines else f"rc={rc_m}"
                                        m_cat, _ = classify_download_error(err_m)
                                        logger.warning(
                                            "SiteHandler yt-dlp rescate falló (%s) [%s]: %s",
                                            m_u.split("?", 1)[0],
                                            m_cat,
                                            m_tail,
                                        )
                                        if m_cat == "antibot" and _remaining() > 0:
                                            rc_m2, f_m2, err_m2 = await _await_with_watchdog(
                                                _run_ytdlp_download(
                                                    ytdlp_site,
                                                    m_u,
                                                    dest_dir,
                                                    cancel_event,
                                                    max_height,
                                                    inner_hdrs,
                                                    cookies_file=inner_cookies,
                                                    impersonate=True,
                                                    on_progress=_tracked_progress,
                                                    audio_lang=audio_lang,
                                                )
                                            )
                                            if rc_m2 == 0 and f_m2 is not None:
                                                return f_m2
                                            if err_m2:
                                                m2_lines = [ln.strip() for ln in err_m2.splitlines() if ln.strip()]
                                                logger.warning(
                                                    "SiteHandler yt-dlp rescate impersonate falló (%s): %s",
                                                    m_u.split("?", 1)[0],
                                                    " | ".join(m2_lines[-2:]) if m2_lines else f"rc={rc_m2}",
                                                )
                                rem_m = _remaining()
                                if rem_m <= 0:
                                    raise asyncio.TimeoutError("inactividad de 3 minutos sin progreso")
                                m_path = (urlparse(m_u).path or "").lower()
                                if any(
                                    ext in m_path or ext in low_m
                                    for ext in (".m3u8", ".mpd", ".mp4", ".webm", ".tar", "r_file=", "master.txt", "playlist")
                                ):
                                    resolved_m = _validate_external_url(
                                        await asyncio.wait_for(
                                            _resolve_hls_variant_for_height(m_u, inner_hdrs, max_height),
                                            timeout=rem_m,
                                        )
                                    )
                                    rem_ff = _remaining()
                                    if rem_ff <= 0:
                                        raise asyncio.TimeoutError("inactividad de 3 minutos sin progreso")
                                    ff_m = await _await_with_watchdog(
                                        _ffmpeg_stream_copy_download(
                                            resolved_m,
                                            dest_dir / f"{Path(cand_name).stem or 'video'}.mp4",
                                            inner_hdrs,
                                            cancel_event,
                                        )
                                    )
                                    if ff_m is not None:
                                        return ff_m
                        else:
                            logger.warning(
                                "Rescate Chromium no capturó URLs de media para %s; pasando al siguiente candidato.",
                                cand_url_log,
                            )
                    except (JobCancelledError, ValueError):
                        raise
                    except asyncio.TimeoutError as to_exc:
                        reason_txt = str(to_exc) or "inactividad de 3 minutos sin progreso"
                        cand_cat, cand_transient, cand_reason = "timeout", True, reason_txt
                        timed_out = True
                        logger.warning("SiteHandler rescate Chromium agotó espera (%s: %s).", reason_txt, cand_url_log)
                    except Exception as sniff_exc:
                        low_sniff = str(sniff_exc).lower()
                        if any(tok in low_sniff for tok in ("chromium", "playwright", "no disponible", "not available")):
                            logger.warning("Rescate con Chromium no disponible para %s: %s", cand_url_log, sniff_exc)
                        else:
                            logger.warning("SiteHandler rescate Chromium falló (%s): %s", cand_url_log, sniff_exc)

        if not timed_out and is_stream_path:
            rem = _remaining()
            if rem <= 0:
                timed_out = True
            else:
                try:
                    resolved_s = _validate_external_url(
                        await asyncio.wait_for(
                            _resolve_hls_variant_for_height(cand_url, cand_hdrs, max_height),
                            timeout=rem,
                        )
                    )
                    rem_ff = _remaining()
                    if rem_ff <= 0:
                        timed_out = True
                    else:
                        ff_s = await _await_with_watchdog(
                            _ffmpeg_stream_copy_download(
                                resolved_s,
                                dest_dir / f"{Path(cand_name).stem or 'video'}.mp4",
                                cand_hdrs,
                                cancel_event,
                            )
                        )
                        if ff_s is not None:
                            return ff_s
                        if not cand_reason:
                            cand_reason = "ffmpeg falló"
                        logger.warning("SiteHandler ffmpeg falló (%s)", cand_url_log)
                except (JobCancelledError, ValueError):
                    raise
                except asyncio.TimeoutError as to_exc:
                    reason_txt = str(to_exc) or "inactividad de 3 minutos sin progreso"
                    cand_cat, cand_transient, cand_reason = "timeout", True, reason_txt
                    timed_out = True
                    logger.warning("SiteHandler ffmpeg agotó espera (%s: %s).", reason_txt, cand_url_log)
                except Exception as exc:
                    cand_cat, cand_transient = classify_download_error(exc)
                    cand_reason = str(exc) or type(exc).__name__
                    logger.warning("SiteHandler ffmpeg lanzó excepción (%s): %s", cand_url_log, exc)

        cand_failures.append((cand_host, cand_cat, cand_transient, cand_reason))
        _refresh_disk_activity()
        if timed_out or _remaining() <= 0:
            logger.warning(
                "SiteHandler (%s) alcanzó el tope total de %.0fs sin progreso; deteniendo candidatos restantes.",
                site_handler.name or "sitio",
                stall_cap,
            )
            break

    transient_hits = [
        item for item in cand_failures if item[2] and item[1] in {"dns", "antibot", "timeout"}
    ]
    if transient_hits:
        final_cat = transient_hits[0][1]
        final_reason = transient_hits[0][3]
    elif cand_failures:
        final_cat = cand_failures[-1][1]
        final_reason = cand_failures[-1][3]
    else:
        final_cat = "other"
        final_reason = ""
    cand_summary = " | ".join(f"{h}: {c}" for h, c, _tr, _rs in cand_failures)
    if cand_summary and final_reason:
        detail = f" [{final_cat}: {cand_summary}] ({final_reason})"
    elif cand_summary:
        detail = f" [{final_cat}: {cand_summary}]"
    elif final_reason:
        detail = f" [{final_cat}: {final_reason}]"
    else:
        detail = f" [{final_cat}]"
    raise RuntimeError(
        f"No se pudo descargar desde {site_handler.name or 'el sitio'}: sin fuentes válidas{detail}."
    )


async def _probe_host_folder(url: str, host: str, bin_dir: Path) -> UrlProbeResult | None:
    """Mega (archivo o carpeta) y carpetas de GoFile: devuelve el resultado listo, o None para seguir.

    - Mega siempre se resuelve aquí (no hay enlace directo: el contenido va cifrado).
    - GoFile solo si es una carpeta /d/<id> con más de un archivo; un archivo suelto sigue
      el camino normal de enlace directo.
    """
    if host in {"mega", "megaup"}:
        folder = await expand_host_folder(url, bin_dir)
        if folder is None:
            if host == "megaup":
                return None
            from core.mega_dl import probe_mega

            listing = await probe_mega(url, bin_dir)
            if not listing.nodes:
                raise HostLinkError("El enlace de Mega no contiene archivos.")
            node = listing.nodes[0]
            return UrlProbeResult(
                url=node.url or url,
                title=node.name,
                is_direct_file=True,
                is_non_video=is_non_video_file(node.name, node.name),
                direct_size=node.size,
                filename=node.name,
                extractor_key="mega",
            )
    else:
        try:
            folder = await expand_host_folder(url, bin_dir)
        except HostLinkError as exc:
            logger.debug("GoFile: no se pudo listar la carpeta (%s): %s", url[:80], exc)
            return None
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("GoFile: listado de carpeta falló (%s): %s", url[:80], exc)
            return None
        if folder is None or len(folder.items) <= 1:
            return None

    if not folder.items:
        raise HostLinkError("La carpeta no contiene archivos.")
    if len(folder.items) == 1:
        only = folder.items[0]
        return UrlProbeResult(
            url=only.url,
            title=only.name,
            is_direct_file=True,
            is_non_video=is_non_video_file(only.name, only.name),
            direct_size=only.size,
            filename=only.name,
            extractor_key=host,
        )
    return UrlProbeResult(
        url=url,
        title=folder.title or "Carpeta",
        is_direct_file=True,
        is_non_video=True,
        direct_size=folder.total_size,
        filename=folder.title or "Carpeta",
        extractor_key=host,
        folder=folder,
    )


async def probe_url_info(url: str, bin_dir: Path) -> UrlProbeResult:
    """Inspecciona enlace vía extractores, HTTP HEAD, yt-dlp (+curl-cffi) y rescate Playwright Chromium."""
    url = _validate_external_url(url)
    if (is_gamezfull_url(url) and fetch_gamezfull_post is not None) or (is_dodi_url(url) and fetch_dodi_post is not None):
        is_dodi = is_dodi_url(url)
        site_lbl = "DODI Repacks" if is_dodi else "Gamezfull"
        try:
            pc_post = await (fetch_dodi_post(url) if is_dodi else fetch_gamezfull_post(url))
        except Exception as exc:
            logger.warning("%s falló en probe (%s): %s", site_lbl, url[:80], exc)
            pc_post = None
        if pc_post is not None:
            pc_fname = (
                build_dodi_filename(pc_post.title, release_tag=pc_post.release_tag, ext=".rar")
                if is_dodi
                else build_gamezfull_filename(pc_post.title, release_tag=pc_post.release_tag, ext=".rar")
            )
            return UrlProbeResult(
                url=pc_post.url,
                title=pc_post.title or site_lbl,
                is_direct_file=True,
                is_non_video=True,
                filename=pc_fname,
                extractor_key="dodi" if is_dodi else "gamezfull",
                rescued_by_playwright=bool(pc_post.downloads),
                poster_url=pc_post.poster_url or "",
                overview=pc_post.overview or "",
                genres=list(pc_post.genres or []),
                languages=list(pc_post.languages or []),
                servers=[opt.label for opt in pc_post.downloads],
            )

    site_handler = get_site_handler(url)
    if site_handler is not None and getattr(site_handler, "handles_download", True):
        try:
            site_opts = await site_handler.get_options(url, bin_dir=bin_dir)
        except Exception as exc:
            logger.warning(
                "SiteHandler %s falló en probe (%s): %s",
                site_handler.name or type(site_handler).__name__,
                url[:80],
                exc,
            )
            site_opts = []
        if site_opts:
            return _site_options_to_probe_result(url, site_handler, site_opts)

    if is_compucalitv_url(url):
        try:
            ccv_post = await fetch_compucalitv_post(url)
            if ccv_post is not None:
                by_height: dict[int, UrlQualityOption] = {}
                untagged_size = 0
                for dl in ccv_post.downloads:
                    if dl.height <= 0:
                        if dl.size_bytes > 0 and (untagged_size == 0 or dl.size_bytes < untagged_size):
                            untagged_size = dl.size_bytes
                        continue
                    prev = by_height.get(dl.height)
                    if prev is None or (dl.size_bytes > 0 and (prev.estimated_bytes == 0 or dl.size_bytes < prev.estimated_bytes)):
                        by_height[dl.height] = UrlQualityOption(
                            format_id=dl.url,
                            height=dl.height,
                            label=f"{dl.height}p",
                            estimated_bytes=dl.size_bytes,
                        )
                for ps in ccv_post.player_sources:
                    h = int(ps.height or 0)
                    if h > 0 and h not in by_height:
                        by_height[h] = UrlQualityOption(
                            format_id=ps.url,
                            height=h,
                            label=f"{h}p",
                        )
                qualities = sorted(by_height.values(), key=lambda q: q.height, reverse=True)[:6]
                has_ccv_sources = bool(qualities or ccv_post.downloads or ccv_post.player_sources)
                return UrlProbeResult(
                    url=ccv_post.url,
                    title=ccv_post.title or "CompucaliTV",
                    duration=float(ccv_post.runtime_min * 60) if ccv_post.runtime_min > 0 else 0.0,
                    extractor_key="compucalitv",
                    media_id=str(ccv_post.post_id),
                    qualities=qualities,
                    direct_size=untagged_size if not qualities else 0,
                    rescued_by_playwright=has_ccv_sources,
                    poster_url=getattr(ccv_post, "poster_url", "") or "",
                    overview=getattr(ccv_post, "overview", "") or "",
                    year=getattr(ccv_post, "year", "") or "",
                    original_title=getattr(ccv_post, "original_title", "") or "",
                    rating=getattr(ccv_post, "rating", "") or "",
                    genres=list(getattr(ccv_post, "genres", None) or []),
                    languages=list(getattr(ccv_post, "languages", None) or []),
                    servers=list(getattr(ccv_post, "servers", None) or []),
                    server_candidates=list_compucalitv_server_candidates(ccv_post, sort_health=False),
                    ccv_post=ccv_post,
                )
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("Probe dedicado CompucaliTV falló (%s): %s", url[:60], exc)

    if is_mega_mkv_url(url) and fetch_mega_mkv_post is not None:
        try:
            mmkv_post = await fetch_mega_mkv_post(url)
            if mmkv_post is not None:
                if (
                    getattr(mmkv_post, "turnstile_only", False)
                    or getattr(mmkv_post, "vip_only", False)
                ) and not mmkv_post.downloads and not mmkv_post.episodes:
                    raise ValueError(
                        getattr(mmkv_post, "protected_notice", "")
                        or "Mega-MKV protegido por Cloudflare Turnstile o VIP."
                    )
                by_height: dict[int, UrlQualityOption] = {}
                untagged_size = 0
                for dl in mmkv_post.downloads:
                    if dl.height <= 0:
                        if dl.size_bytes > 0 and (untagged_size == 0 or dl.size_bytes < untagged_size):
                            untagged_size = dl.size_bytes
                        continue
                    prev = by_height.get(dl.height)
                    if prev is None or (dl.size_bytes > 0 and (prev.estimated_bytes == 0 or dl.size_bytes < prev.estimated_bytes)):
                        by_height[dl.height] = UrlQualityOption(
                            format_id=dl.url,
                            height=dl.height,
                            label=f"{dl.height}p",
                            estimated_bytes=dl.size_bytes,
                        )
                qualities = sorted(by_height.values(), key=lambda q: q.height, reverse=True)[:6]
                has_mmkv_sources = bool(qualities or mmkv_post.downloads or mmkv_post.episodes)
                return UrlProbeResult(
                    url=mmkv_post.url,
                    title=mmkv_post.title or "Mega-MKV",
                    duration=float(mmkv_post.runtime_min * 60) if mmkv_post.runtime_min > 0 else 0.0,
                    extractor_key="mega_mkv",
                    media_id=str(mmkv_post.post_id),
                    qualities=qualities,
                    direct_size=untagged_size if not qualities else 0,
                    rescued_by_playwright=has_mmkv_sources,
                    poster_url=getattr(mmkv_post, "poster_url", "") or "",
                    overview=getattr(mmkv_post, "overview", "") or "",
                    year=getattr(mmkv_post, "year", "") or "",
                    original_title=getattr(mmkv_post, "original_title", "") or "",
                    rating=getattr(mmkv_post, "rating", "") or "",
                    genres=list(getattr(mmkv_post, "genres", None) or []),
                    languages=list(getattr(mmkv_post, "languages", None) or []),
                    servers=list(getattr(mmkv_post, "servers", None) or []),
                    server_candidates=list_mega_mkv_server_candidates(mmkv_post, sort_health=False),
                    ccv_post=mmkv_post,
                )
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("Probe dedicado Mega-MKV falló (%s): %s", url[:60], exc)

    if is_animeyt_url(url):
        try:
            ayt_post = await fetch_animeyt_post(url)
            if ayt_post is not None:
                by_height: dict[int, UrlQualityOption] = {}
                for dl in ayt_post.downloads:
                    if not identify_file_host(dl.url):
                        continue
                    h = dl.height or 720
                    if h not in by_height:
                        by_height[h] = UrlQualityOption(
                            format_id=dl.url,
                            height=h,
                            label=f"{h}p",
                            estimated_bytes=dl.size_bytes,
                        )
                for ps in ayt_post.player_sources:
                    h = ps.height or 720
                    if h not in by_height:
                        by_height[h] = UrlQualityOption(
                            format_id=ps.url,
                            height=h,
                            label=f"{h}p",
                        )
                qualities = sorted(by_height.values(), key=lambda q: q.height, reverse=True)[:6]
                audio_opts = [
                    AudioTrackOption(lang_code=code, label=lbl)
                    for code, lbl in (getattr(ayt_post, "audio_options", None) or [])
                ]
                return UrlProbeResult(
                    url=ayt_post.url,
                    title=ayt_post.title or "AnimeYT",
                    extractor_key="animeyt",
                    media_id=str(ayt_post.post_id),
                    qualities=qualities,
                    audio_tracks=audio_opts,
                    rescued_by_playwright=bool(qualities),
                    poster_url=getattr(ayt_post, "poster_url", "") or "",
                    overview=getattr(ayt_post, "overview", "") or "",
                )
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("Probe dedicado AnimeYT falló (%s): %s", url[:60], exc)

    if is_animeflv_url(url) and fetch_animeflv_post is not None:
        try:
            afv_post = await fetch_animeflv_post(url)
            if afv_post is not None:
                by_height_afv: dict[int, UrlQualityOption] = {}
                for dl in afv_post.downloads:
                    fhost = identify_file_host(dl.url)
                    if not fhost or fhost == "1fichier":
                        continue
                    h = dl.height or 720
                    if h not in by_height_afv:
                        by_height_afv[h] = UrlQualityOption(
                            format_id=dl.url,
                            height=h,
                            label=f"{h}p",
                            estimated_bytes=dl.size_bytes,
                        )
                for ps in afv_post.player_sources:
                    if identify_file_host(ps.url) == "1fichier":
                        continue
                    h = ps.height or 720
                    if h not in by_height_afv:
                        by_height_afv[h] = UrlQualityOption(
                            format_id=ps.url,
                            height=h,
                            label=f"{h}p",
                        )
                qualities_afv = sorted(by_height_afv.values(), key=lambda q: q.height, reverse=True)[:6]
                audio_opts_afv = [
                    AudioTrackOption(lang_code=code, label=lbl)
                    for code, lbl in (getattr(afv_post, "audio_options", None) or [])
                ]
                servers_afv: list[str] = []
                for dl in afv_post.downloads:
                    fh = identify_file_host(dl.url)
                    if fh and fh != "1fichier":
                        lbl = fh.title()
                        if lbl not in servers_afv:
                            servers_afv.append(lbl)
                for ps in afv_post.player_sources:
                    lbl = (ps.label or "Embed").strip()
                    if lbl and "1fichier" not in lbl.lower() and lbl not in servers_afv:
                        servers_afv.append(lbl)
                return UrlProbeResult(
                    url=afv_post.url,
                    title=afv_post.title or "AnimeFLV",
                    extractor_key="animeflv",
                    media_id=str(afv_post.post_id),
                    qualities=qualities_afv,
                    audio_tracks=audio_opts_afv,
                    rescued_by_playwright=bool(qualities_afv or afv_post.player_sources or afv_post.downloads),
                    poster_url=getattr(afv_post, "poster_url", "") or "",
                    overview=getattr(afv_post, "overview", "") or "",
                    year=getattr(afv_post, "year", "") or "",
                    rating=getattr(afv_post, "rating", "") or "",
                    genres=list(getattr(afv_post, "genres", None) or []),
                    servers=servers_afv,
                )
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("Probe dedicado AnimeFLV falló (%s): %s", url[:60], exc)

    if is_cuevana3w_url(url) and fetch_cuevana3w_post is not None:
        try:
            cv3_post = await fetch_cuevana3w_post(url)
            if cv3_post is not None:
                by_height_cv3: dict[int, UrlQualityOption] = {}
                for ps in cv3_post.player_sources:
                    h = int(ps.height or 1080)
                    if h not in by_height_cv3:
                        by_height_cv3[h] = UrlQualityOption(
                            format_id=ps.url,
                            height=h,
                            label=f"{h}p",
                        )
                qualities_cv3 = sorted(by_height_cv3.values(), key=lambda q: q.height, reverse=True)[:6]
                audio_opts_cv3 = [
                    AudioTrackOption(lang_code=code, label=lbl)
                    for code, lbl in (getattr(cv3_post, "audio_options", None) or [])
                ]
                has_cv3_sources = bool(qualities_cv3 or cv3_post.player_sources or cv3_post.episodes)
                return UrlProbeResult(
                    url=cv3_post.url,
                    title=cv3_post.title or "Cuevana3w",
                    duration=float(cv3_post.runtime_min * 60) if cv3_post.runtime_min > 0 else 0.0,
                    extractor_key="cuevana3w",
                    media_id=str(cv3_post.post_id),
                    qualities=qualities_cv3,
                    audio_tracks=audio_opts_cv3,
                    rescued_by_playwright=has_cv3_sources,
                    poster_url=getattr(cv3_post, "poster_url", "") or "",
                    overview=getattr(cv3_post, "overview", "") or "",
                    year=getattr(cv3_post, "year", "") or "",
                    original_title=getattr(cv3_post, "original_title", "") or "",
                    rating=getattr(cv3_post, "rating", "") or "",
                    genres=list(getattr(cv3_post, "genres", None) or []),
                    languages=list(getattr(cv3_post, "languages", None) or []),
                    servers=list(getattr(cv3_post, "servers", None) or []),
                    server_candidates=list_cuevana3w_server_candidates(cv3_post, sort_health=False),
                    ccv_post=cv3_post,
                )
        except (ValueError, Cuevana3wBlockedError):
            raise
        except Exception as exc:
            logger.debug("Probe dedicado Cuevana3w falló (%s): %s", url[:60], exc)

    if is_apk_store_url(url):
        try:
            apk_det = await fetch_apk_app_details(url)
            if apk_det is not None:
                apk_fname = build_apk_filename(
                    apk_det.title,
                    version=apk_det.version,
                    package_id=apk_det.package_id,
                    package_type=apk_det.package_type,
                )
                probe_target_url = (
                    apk_det.url
                    if url.rstrip("/").lower().endswith("/versions")
                    else url
                )
                return UrlProbeResult(
                    url=probe_target_url,
                    title=apk_det.title or apk_det.package_id or "Android App",
                    is_direct_file=True,
                    is_non_video=True,
                    direct_size=int(apk_det.size_bytes or 0),
                    filename=apk_fname,
                    extractor_key=apk_det.store,
                    media_id=apk_det.package_id or apk_det.url,
                    poster_url=apk_det.icon_url or "",
                    overview=apk_det.overview or "",
                    rating=apk_det.rating or "",
                    extra_meta={
                        "apk_package": apk_det.package_id or "",
                        "apk_version": apk_det.version or "",
                        "apk_format": apk_det.package_type or "APK",
                        "apk_store": apk_det.store or "",
                        "apk_developer": apk_det.developer or "",
                        "apk_android_req": apk_det.android_req or "",
                        "apk_size_text": apk_det.size_text or "",
                        "apk_app_url": apk_det.url or "",
                    },
                )
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("Probe dedicado APK (%s) falló: %s", url[:60], exc)

    if is_gamezfull_url(url) and fetch_gamezfull_post is not None:
        try:
            gz_post = await fetch_gamezfull_post(url)
            if gz_post is not None:
                gz_fname = build_gamezfull_filename(
                    gz_post.title,
                    release_tag=gz_post.release_tag,
                    ext=".rar",
                )
                return UrlProbeResult(
                    url=gz_post.url,
                    title=gz_post.title or "Juego PC",
                    is_direct_file=True,
                    is_non_video=True,
                    filename=gz_fname,
                    extractor_key="gamezfull",
                    media_id=gz_post.url,
                    poster_url=gz_post.poster_url or "",
                    overview=gz_post.overview or "",
                    genres=list(gz_post.genres or []),
                    languages=list(gz_post.languages or []),
                    servers=list(dict.fromkeys(opt.label for opt in (gz_post.downloads or []))),
                    extra_meta={
                        "category": "game",
                        "source_site": "gamezfull",
                        "game_size": gz_post.size_text or "",
                        "game_release": gz_post.release_tag or "",
                        "game_platform": gz_post.platform or "PC",
                        "game_requirements": gz_post.requirements or "",
                        "game_languages": ", ".join(gz_post.languages or []),
                    },
                )
        except ValueError:
            raise
        except Exception as exc:
            logger.debug("Probe dedicado Gamezfull (%s) falló: %s", url[:60], exc)

    host = identify_file_host(url)
    if host in {"mega", "gofile"} or (host == "megaup" and "/folder/" in url.lower()):
        folder_res = await _probe_host_folder(url, host, bin_dir)
        if folder_res is not None:
            return folder_res
    if host:
        try:
            ext_res = await resolve_host_link(url)
            if ext_res:
                ext_direct = _validate_external_url(ext_res.direct_url)
                ext_fname = ext_res.filename or unquote(urlparse(ext_direct).path.rsplit("/", 1)[-1]) or host
                ext_is_non_video = is_non_video_file(ext_fname, ext_direct)
                return UrlProbeResult(
                    url=ext_direct,
                    title=ext_fname,
                    is_direct_file=True,
                    is_non_video=ext_is_non_video,
                    direct_size=ext_res.size_bytes,
                    filename=ext_fname,
                    extractor_key=host,
                    headers=ext_res.headers,
                )
        except BrowserDownloadRequiredError as bd_exc:
            logger.info("Host %s requiere descarga vía Chromium (%s)", host, bd_exc)
            fallback_name = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]) or f"{host}_file"
            return UrlProbeResult(
                url=url,
                title=fallback_name,
                is_direct_file=True,
                is_non_video=is_non_video_file(fallback_name, url),
                filename=fallback_name,
                extractor_key=host,
            )
        except (ValueError, HostLinkError):
            raise
        except Exception as exc:
            if host == "gofile":
                logger.warning("Extractor gofile falló (%s): %s", url[:80], exc)
                fallback_name = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]) or "gofile_file"
                return UrlProbeResult(
                    url=url,
                    title=fallback_name,
                    is_direct_file=True,
                    is_non_video=is_non_video_file(fallback_name, url),
                    filename=fallback_name,
                    extractor_key="gofile",
                )
            logger.debug("Extractor %s falló, probando yt-dlp/HEAD (%s)", host, exc)

    is_direct, size_b, fname = await _head_direct_url(url)
    if is_direct or is_non_video_file(fname, url):
        resolved_name = fname or unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]) or "archivo_directo.mp4"
        non_vid = is_non_video_file(resolved_name, url)
        return UrlProbeResult(
            url=url,
            title=resolved_name,
            is_direct_file=True,
            is_non_video=non_vid,
            direct_size=size_b,
            filename=resolved_name,
            extractor_key="http",
        )

    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    if ytdlp:
        rc, data, err_txt = await _run_ytdlp_json_probe(ytdlp, url, impersonate=False)
        if rc == 0 and data is not None:
            return _probe_from_ytdlp_json(url, data)

        if err_txt:
            logger.warning("yt-dlp probe avisos: %s", err_txt[:220])

        # Reintento con impersonación TLS de Chrome vía curl-cffi ante HTTP 403 / Cloudflare
        if await asyncio.to_thread(ensure_curl_cffi, bin_dir):
            rc_imp, data_imp, err_imp = await _run_ytdlp_json_probe(ytdlp, url, impersonate=True)
            if rc_imp == 0 and data_imp is not None:
                logger.info("Enlace resuelto mediante yt-dlp --impersonate chrome.")
                return _probe_from_ytdlp_json(url, data_imp)
            if err_imp and "no such option" not in err_imp.lower():
                logger.debug("yt-dlp --impersonate avisos: %s", err_imp[:180])

    # Rescate automático con Playwright Chromium (iframes, MIME, cookies, headers)
    try:
        sniff = await sniff_web_media(url, bin_dir=bin_dir)
        if sniff.media_urls:
            stream_url = _validate_external_url(sniff.media_urls[0])
            qualities: list[UrlQualityOption] = []
            audio_tracks: list[AudioTrackOption] = []
            if ".m3u8" in stream_url.lower():
                m3u8_txt = await _fetch_text_resilient(stream_url, sniff.headers)
                audio_tracks = _extract_audio_tracks_from_hls(m3u8_txt)
                for v in parse_hls_master_text(m3u8_txt, stream_url)[:6]:
                    if v.height > 0:
                        qualities.append(
                            UrlQualityOption(
                                format_id=f"bv*[height<={v.height}]+ba/b[height<={v.height}]/best",
                                height=v.height,
                                label=v.label,
                            )
                        )
            if not qualities and len(sniff.media_urls) > 1:
                by_h: dict[int, UrlQualityOption] = {}
                for m_u in sniff.media_urls:
                    h = extract_media_resolution_hint(m_u)
                    if h > 0 and h not in by_h:
                        by_h[h] = UrlQualityOption(
                            format_id=m_u,
                            height=h,
                            label=f"{h}p",
                        )
                if by_h:
                    qualities = sorted(by_h.values(), key=lambda q: q.height, reverse=True)[:6]

            return UrlProbeResult(
                url=stream_url,
                title=sniff.title or "video_url",
                qualities=qualities,
                audio_tracks=audio_tracks,
                headers=sniff.headers,
                cookies=sniff.cookies,
                rescued_by_playwright=True,
            )
        if sniff.headers or sniff.cookies:
            return UrlProbeResult(
                url=url,
                title=sniff.title or "video_url.mp4",
                headers=sniff.headers,
                cookies=sniff.cookies,
                rescued_by_playwright=True,
            )
    except ValueError:
        raise
    except Exception as exc:
        logger.debug("Rescate Playwright en probe falló: %s", exc)

    return UrlProbeResult(url=url, title="video_url.mp4")


async def probe_channel_live_status(channel_url: str, bin_dir: Path | None = None) -> dict[str, Any]:
    """Comprueba si un canal (Twitch/YouTube/Kick) está emitiendo en directo."""
    base_dir = Path(__file__).resolve().parent.parent
    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir or (base_dir / "bin"))
    if not ytdlp:
        return {"is_live": False}

    target = channel_url.strip()
    if "youtube.com/" in target.lower() and not target.rstrip("/").endswith("/live"):
        target = target.rstrip("/") + "/live"

    cmd = [
        *_split_ytdlp_cmd(ytdlp),
        "--dump-single-json",
        "--no-warnings",
        "--socket-timeout",
        "18",
        target,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=35)
        if proc.returncode != 0:
            return {"is_live": False}
        data = json.loads(out.decode("utf-8", errors="replace"))
        return {
            "is_live": bool(data.get("is_live")),
            "live_id": str(data.get("id") or ""),
            "live_url": str(data.get("webpage_url") or target),
            "title": str(data.get("title") or "Directo en vivo"),
            "channel_name": str(data.get("channel") or data.get("uploader") or ""),
            "extractor_key": str(data.get("extractor_key") or ""),
        }
    except Exception:
        return {"is_live": False}


async def _try_multirange_aiohttp(
    url: str,
    out_path: Path,
    headers: dict[str, str],
    cancel_event: asyncio.Event,
    expected_size: int = 0,
    on_progress: DownloadProgressCb | None = None,
    workers: int = _MULTIRANGE_WORKERS,
) -> Path | None:
    """Descarga HTTP en múltiples conexiones Range paralelas para acelerar CDN con tope por socket."""
    if out_path.suffix.lower() in {".html", ".htm", ".txt", ".json", ".xml", ".svg"}:
        return None
    if out_path.is_file() and out_path.stat().st_size > 0:
        return None
    if "gofile.io" in (url or "").lower():
        return None

    active_proxy = net_guard.get_active_proxy(url)
    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=90)
    connector_kw: dict[str, Any] = {}
    if hasattr(aiohttp, "TCPConnector"):
        with contextlib.suppress(Exception):
            connector_kw["connector"] = aiohttp.TCPConnector(limit=max(8, workers + 2))

    async with aiohttp.ClientSession(timeout=timeout, headers=headers, **connector_kw) as sess:
        if not callable(getattr(sess, "head", None)):
            return None
        cur_url = _validate_external_url(url)
        total = int(expected_size or 0)
        accepts_ranges = False
        for _hop in range(8):
            head_kw: dict[str, Any] = {"headers": headers, "allow_redirects": False}
            if aiohttp_proxy:
                head_kw["proxy"] = aiohttp_proxy
            try:
                async with sess.head(cur_url, **head_kw) as hresp:
                    if hresp.status in (301, 302, 303, 307, 308):
                        loc = hresp.headers.get("Location") or hresp.headers.get("location")
                        if not loc:
                            return None
                        cur_url = _validate_external_url(urljoin(cur_url, str(loc)))
                        continue
                    if hresp.status in (401, 403, 429):
                        raise RuntimeError(f"Error HTTP {hresp.status} al descargar enlace.")
                    if hresp.status >= 400:
                        return None
                    ctype = (
                        hresp.headers.get("Content-Type") or hresp.headers.get("content-type") or ""
                    ).split(";", 1)[0].strip().lower()
                    if ctype in _HTML_CONTENT_TYPES:
                        return None
                    ar = str(hresp.headers.get("Accept-Ranges") or hresp.headers.get("accept-ranges") or "").lower()
                    clen_raw = hresp.headers.get("Content-Length") or hresp.headers.get("content-length") or 0
                    clen = int(clen_raw) if str(clen_raw).isdigit() else 0
                    total = clen or total
                    accepts_ranges = "bytes" in ar
                    break
            except (JobCancelledError, ValueError):
                raise
            except RuntimeError as r_exc:
                if "error http 4" in str(r_exc).lower():
                    raise
                return None
            except Exception:
                return None

        if not accepts_ranges or total < _MULTIRANGE_MIN_BYTES:
            return None

        ranges: list[tuple[int, int]] = []
        offset = 0
        while offset < total:
            end = min(total - 1, offset + _MULTIRANGE_CHUNK_BYTES - 1)
            ranges.append((offset, end))
            offset = end + 1

        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("wb") as fp_init:
            fp_init.truncate(total)

        queue: asyncio.Queue[tuple[int, int] | None] = asyncio.Queue()
        for rng in ranges:
            queue.put_nowait(rng)
        worker_cnt = max(2, min(workers, len(ranges)))
        for _ in range(worker_cnt):
            queue.put_nowait(None)

        done_bytes = 0
        t0 = time.monotonic()
        last_cb = 0.0
        abort_reason: list[Exception] = []

        fp = out_path.open("r+b")
        try:
            async def _range_worker() -> None:
                nonlocal done_bytes, last_cb
                while True:
                    item = await queue.get()
                    if item is None:
                        return
                    start_b, end_b = item
                    if cancel_event.is_set():
                        raise JobCancelledError("Descarga cancelada por el usuario.")
                    for attempt in range(3):
                        if abort_reason:
                            return
                        cur_pos = start_b
                        try:
                            req_hdrs = {**headers, "Range": f"bytes={start_b}-{end_b}"}
                            get_kw: dict[str, Any] = {"headers": req_hdrs, "allow_redirects": False}
                            if aiohttp_proxy:
                                get_kw["proxy"] = aiohttp_proxy
                            async with sess.get(cur_url, **get_kw) as resp:
                                if resp.status in (401, 403, 429):
                                    err_http = RuntimeError(f"Error HTTP {resp.status} al descargar enlace.")
                                    abort_reason.append(err_http)
                                    raise err_http
                                if resp.status != 206:
                                    raise RuntimeError(f"HTTP {resp.status} sin Range 206")
                                first_piece = start_b == 0
                                async for chunk in resp.content.iter_chunked(512 * 1024):
                                    if cancel_event.is_set():
                                        raise JobCancelledError("Descarga cancelada por el usuario.")
                                    if not chunk:
                                        continue
                                    if first_piece:
                                        first_piece = False
                                        if _looks_like_html_bytes(chunk):
                                            raise HtmlInsteadOfFileError(_html_error_message(cur_url))
                                    fp.seek(cur_pos)
                                    fp.write(chunk)
                                    cur_pos += len(chunk)
                                    done_bytes += len(chunk)
                                    now = time.monotonic()
                                    if on_progress and (now - last_cb >= 1.2 or done_bytes >= total):
                                        last_cb = now
                                        await on_progress(min(done_bytes, total), total, done_bytes / max(0.2, now - t0))
                            if cur_pos <= end_b:
                                raise RuntimeError(f"rango incompleto {cur_pos}/{end_b + 1}")
                            break
                        except (JobCancelledError, HtmlInsteadOfFileError) as fatal_exc:
                            abort_reason.append(fatal_exc)
                            raise
                        except Exception as exc:
                            if "error http 4" in str(exc).lower():
                                raise
                            if cur_pos > start_b:
                                done_bytes -= (cur_pos - start_b)
                                start_b = cur_pos
                            if attempt == 2:
                                abort_reason.append(exc)
                                return
                            await asyncio.sleep(0.5 * (attempt + 1))

            await asyncio.gather(*(_range_worker() for _ in range(worker_cnt)))
        finally:
            with contextlib.suppress(OSError):
                fp.close()

        if abort_reason:
            out_path.unlink(missing_ok=True)
            for exc in abort_reason:
                if isinstance(exc, (JobCancelledError, HtmlInsteadOfFileError)):
                    raise exc
                if isinstance(exc, RuntimeError) and "error http 4" in str(exc).lower():
                    raise exc
            return None
        if out_path.is_file() and out_path.stat().st_size == total:
            if on_progress:
                await on_progress(total, total, total / max(0.2, time.monotonic() - t0))
            return out_path
        out_path.unlink(missing_ok=True)
        return None


async def _stream_direct_http_or_curl(
    url: str,
    out_path: Path,
    headers: dict[str, str],
    cancel_event: asyncio.Event,
    expected_size: int = 0,
    on_progress: DownloadProgressCb | None = None,
    allow_multirange: bool = True,
) -> Path:
    url = _validate_external_url(url)

    if allow_multirange and "gofile.io" not in url.lower():
        try:
            mr_path = await _try_multirange_aiohttp(
                url, out_path, headers, cancel_event, expected_size, on_progress
            )
            if mr_path is not None:
                return mr_path
        except (JobCancelledError, ValueError, HtmlInsteadOfFileError):
            raise
        except RuntimeError as mr_exc:
            if "error http 4" in str(mr_exc).lower():
                raise
            logger.debug("Descarga multirango cayó a flujo continuo (%s)", mr_exc)
        except Exception as mr_exc:
            logger.debug("Descarga multirango cayó a flujo continuo (%s)", mr_exc)

    def _parse_total(hdrs: Any, status_code: int, resume_offset: int) -> int:
        cr = str(hdrs.get("Content-Range") or hdrs.get("content-range") or "")
        m_cr = re.search(r"/(\d+)\s*$", cr)
        if m_cr:
            return int(m_cr.group(1))
        raw_clen = hdrs.get("Content-Length") or hdrs.get("content-length") or 0
        clen = int(raw_clen) if str(raw_clen).isdigit() else 0
        if status_code == 206 and resume_offset > 0 and clen > 0:
            return resume_offset + clen
        return clen or expected_size or 0

    active_proxy = net_guard.get_active_proxy(url)
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            sess_kw: dict[str, Any] = {"impersonate": "chrome", "timeout": 0}
            try:
                from curl_cffi.curl import CurlOpt

                sess_kw["curl_options"] = {
                    CurlOpt.CONNECTTIMEOUT: 20,
                    CurlOpt.LOW_SPEED_LIMIT: 1024,
                    CurlOpt.LOW_SPEED_TIME: 120,
                }
            except Exception as opt_exc:
                logger.warning("No se pudo configurar CurlOpt en descarga directa: %s", opt_exc)
            async with AsyncSession(**sess_kw) as sess:
                for attempt in range(4):
                    resume_from = out_path.stat().st_size if out_path.is_file() else 0
                    req_headers = dict(headers)
                    if resume_from > 0:
                        req_headers["Range"] = f"bytes={resume_from}-"
                    cur_url = _validate_external_url(url)
                    for _hop in range(8):
                        stream_kw: dict[str, Any] = {"headers": req_headers, "allow_redirects": False}
                        if active_proxy:
                            stream_kw["proxy"] = active_proxy
                        async with sess.stream("GET", cur_url, **stream_kw) as resp:
                            if resp.status_code in (301, 302, 303, 307, 308):
                                loc = resp.headers.get("Location") or resp.headers.get("location")
                                if not loc:
                                    break
                                cur_url = _validate_external_url(urljoin(cur_url, str(loc)))
                                continue
                            if resp.status_code == 416 and resume_from > 0:
                                # Rango fuera del archivo: el parcial ya estaba completo o no es válido.
                                if expected_size and resume_from == expected_size:
                                    return out_path
                                out_path.unlink(missing_ok=True)
                                cur_url = "__RETRY__"
                                break
                            if resp.status_code in (401, 403, 429):
                                raise RuntimeError(f"Error HTTP {resp.status_code} al descargar enlace.")
                            if resp.status_code >= 400:
                                cur_url = ""
                                break
                            resp_ctype = (
                                resp.headers.get("Content-Type") or resp.headers.get("content-type") or ""
                            ).split(";", 1)[0].strip().lower()
                            check_magic = out_path.suffix.lower() not in {".html", ".htm", ".txt", ".json", ".xml", ".svg"}
                            if resp_ctype in _HTML_CONTENT_TYPES and out_path.suffix.lower() not in {".html", ".htm"}:
                                raise HtmlInsteadOfFileError(_html_error_message(cur_url))
                            if resp.status_code == 200:
                                mode = "wb"
                                done = 0
                            else:
                                mode = "ab" if resume_from > 0 else "wb"
                                done = resume_from if mode == "ab" else 0
                            total = _parse_total(resp.headers, resp.status_code, done)
                            t0 = time.monotonic()
                            last_cb = 0.0
                            first_chunk = done == 0
                            with out_path.open(mode) as fp:
                                async for chunk in resp.aiter_content(chunk_size=512 * 1024):
                                    if cancel_event.is_set():
                                        raise JobCancelledError("Descarga cancelada por el usuario.")
                                    if not chunk:
                                        continue
                                    if first_chunk:
                                        first_chunk = False
                                        if check_magic and _looks_like_html_bytes(chunk):
                                            fp.close()
                                            out_path.unlink(missing_ok=True)
                                            raise HtmlInsteadOfFileError(_html_error_message(cur_url))
                                    fp.write(chunk)
                                    done += len(chunk)
                                    now = time.monotonic()
                                    if on_progress and (now - last_cb >= 1.5 or (total > 0 and done >= total)):
                                        last_cb = now
                                        await on_progress(done, total, done / max(0.2, now - t0))
                            if total > 0 and done < total:
                                if attempt < 3:
                                    logger.warning(
                                        "Descarga curl_cffi incompleta (%d de %d), reintentando (%d/3)...",
                                        done, total, attempt + 1,
                                    )
                                    cur_url = "__RETRY__"
                                    break
                                raise RuntimeError(f"descarga incompleta: {done} de {total}")
                            if out_path.is_file() and out_path.stat().st_size > 0:
                                return out_path
                            cur_url = ""
                            break
                    if cur_url == "__RETRY__":
                        continue
                    if not cur_url:
                        break
        except (JobCancelledError, ValueError, HtmlInsteadOfFileError):
            raise
        except RuntimeError as exc:
            if "error http 4" in str(exc).lower() or "descarga incompleta" in str(exc).lower():
                raise
            logger.debug("curl_cffi stream fallback a aiohttp (%s)", exc)
        except Exception as exc:
            logger.debug("curl_cffi stream fallback a aiohttp (%s)", exc)

    aiohttp_proxy = (
        active_proxy
        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
        else None
    )
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=120)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as sess:
        for attempt in range(4):
            resume_from = out_path.stat().st_size if out_path.is_file() else 0
            req_headers = dict(headers)
            if resume_from > 0:
                req_headers["Range"] = f"bytes={resume_from}-"
            cur_url = _validate_external_url(url)
            retry_attempt = False
            for _hop in range(8):
                get_kw: dict[str, Any] = {"headers": req_headers, "allow_redirects": False}
                if aiohttp_proxy:
                    get_kw["proxy"] = aiohttp_proxy
                async with sess.get(cur_url, **get_kw) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location") or resp.headers.get("location")
                        if not loc:
                            raise RuntimeError("Redirección HTTP sin cabecera Location.")
                        cur_url = _validate_external_url(urljoin(cur_url, str(loc)))
                        continue
                    if resp.status == 416 and resume_from > 0:
                        if expected_size and resume_from == expected_size:
                            return out_path
                        out_path.unlink(missing_ok=True)
                        retry_attempt = True
                        break
                    if resp.status >= 400:
                        raise RuntimeError(f"Error HTTP {resp.status} al descargar enlace.")
                    resp_ctype = (
                        resp.headers.get("Content-Type") or resp.headers.get("content-type") or ""
                    ).split(";", 1)[0].strip().lower()
                    check_magic = out_path.suffix.lower() not in {".html", ".htm", ".txt", ".json", ".xml", ".svg"}
                    if resp_ctype in _HTML_CONTENT_TYPES and out_path.suffix.lower() not in {".html", ".htm"}:
                        raise HtmlInsteadOfFileError(_html_error_message(cur_url))
                    if resp.status == 200:
                        mode = "wb"
                        done = 0
                    elif resp.status == 206:
                        mode = "ab" if resume_from > 0 else "wb"
                        done = resume_from if mode == "ab" else 0
                    else:
                        mode = "wb"
                        done = 0
                    total = _parse_total(resp.headers, resp.status, done)
                    t0 = time.monotonic()
                    last_cb = 0.0
                    first_chunk = done == 0
                    with out_path.open(mode) as fp:
                        async for chunk in resp.content.iter_chunked(512 * 1024):
                            if cancel_event.is_set():
                                raise JobCancelledError("Descarga cancelada por el usuario.")
                            if not chunk:
                                continue
                            if first_chunk:
                                first_chunk = False
                                if check_magic and _looks_like_html_bytes(chunk):
                                    fp.close()
                                    out_path.unlink(missing_ok=True)
                                    raise HtmlInsteadOfFileError(_html_error_message(cur_url))
                            fp.write(chunk)
                            done += len(chunk)
                            now = time.monotonic()
                            if on_progress and (now - last_cb >= 1.5 or (total > 0 and done >= total)):
                                last_cb = now
                                speed = done / max(0.2, now - t0)
                                await on_progress(done, total, speed)
                    if total > 0 and done < total:
                        if attempt < 3:
                            logger.warning(
                                "Descarga HTTP incompleta (%d de %d), reintentando con Range (%d/3)...",
                                done, total, attempt + 1,
                            )
                            retry_attempt = True
                            break
                        raise RuntimeError(f"descarga incompleta: {done} de {total}")
                    return out_path
            if retry_attempt:
                continue
            raise RuntimeError("Demasiadas redirecciones HTTP al descargar enlace.")
    return out_path


async def _run_ytdlp_download(
    ytdlp: str,
    url: str,
    dest_dir: Path,
    cancel_event: asyncio.Event,
    max_height: int | None,
    extra_headers: dict[str, str],
    cookies_file: Path | None = None,
    impersonate: bool = False,
    on_progress: DownloadProgressCb | None = None,
    audio_lang: str | None = None,
    audio_only: bool = False,
) -> tuple[int, Path | None, str]:
    url = _validate_external_url(url)
    safe_lang = re.sub(r"[^a-zA-Z0-9_-]", "", audio_lang or "")
    h_filt = f"[height<={max_height}]" if max_height else ""
    base_filt = f"[format_id!^=?timeline][format_note!=?Timeline]{h_filt}"
    if audio_only:
        if safe_lang:
            fmt_arg = (
                f"ba[language^={safe_lang}]/ba/bestaudio/"
                "best[format_id!^=?timeline][format_note!=?Timeline]"
            )
        else:
            fmt_arg = (
                "ba/bestaudio/"
                "best[format_id!^=?timeline][format_note!=?Timeline]"
            )
    elif safe_lang:
        fmt_arg = (
            f"bv*{base_filt}+ba[language^={safe_lang}]/"
            f"bv*{base_filt}+ba/"
            f"b{base_filt}/"
            "best[format_id!^=?timeline][format_note!=?Timeline]"
        )
    else:
        fmt_arg = (
            f"bv*{base_filt}+ba/"
            f"b{base_filt}/"
            "best[format_id!^=?timeline][format_note!=?Timeline]"
        )
    out_tpl = str(dest_dir / "%(title).80s.%(ext)s")
    low_u = url.lower()
    is_segmented = any(tok in low_u for tok in (".m3u8", ".mpd"))
    active_proxy = net_guard.get_active_proxy(url)

    def _build_cmd(use_fast_flags: bool) -> list[str]:
        cmd = [
            *_split_ytdlp_cmd(ytdlp),
            "-f", fmt_arg,
        ]
        if not audio_only:
            cmd.extend([
                "-S", "res,fps,vcodec:vp9",
                "--merge-output-format", "webm/mp4",
            ])
        if use_fast_flags:
            cmd.extend(["--concurrent-fragments", "8"])
            if not is_segmented:
                cmd.extend(["--http-chunk-size", "10M"])
        cmd.extend([
            "--retries", "5",
            "--fragment-retries", "8",
            "--socket-timeout", "25",
            "--buffer-size", "256K" if use_fast_flags else "64K",
            "--newline",
            "--no-playlist",
            "-o", out_tpl,
        ])
        if impersonate:
            cmd.extend(["--impersonate", "chrome"])
        if cookies_file and cookies_file.is_file():
            cmd.extend(["--cookies", str(cookies_file)])
        if active_proxy:
            cmd.extend(["--proxy", active_proxy])
        for hk, hv in extra_headers.items():
            if hk.lower() != "cookie":
                cmd.extend(["--add-header", f"{hk}:{hv}"])
        cmd.append(url)
        return cmd

    async def _exec_ytdlp(use_fast_flags: bool) -> tuple[int, Path | None, list[str]]:
        cmd = _build_cmd(use_fast_flags)
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        last_cb = 0.0
        tail_lines: list[str] = []
        assert proc.stdout is not None
        while True:
            if cancel_event.is_set():
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                await proc.wait()
                raise JobCancelledError("Descarga cancelada por el usuario.")
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                tail_lines.append(line)
                if len(tail_lines) > 20:
                    tail_lines.pop(0)
            m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%\s+of\s+~?\s*([\d.]+)([KMG]i?B)", line, re.IGNORECASE)
            if m and on_progress:
                now = time.monotonic()
                if now - last_cb >= 1.5:
                    last_cb = now
                    pct = float(m.group(1))
                    val = float(m.group(2))
                    unit = m.group(3).upper()
                    mult = {"KIB": 1024, "KB": 1000, "MIB": 1024**2, "MB": 1000**2, "GIB": 1024**3, "GB": 1000**3}.get(unit, 1024**2)
                    tot = int(val * mult)
                    await on_progress(int(tot * pct / 100.0), tot, 0.0)

        rc = await proc.wait()
        if rc == 0:
            files = sorted(
                (
                    p
                    for p in dest_dir.iterdir()
                    if p.is_file() and p.name not in {"cookies.txt", "cookies_ayt.txt", "cookies_ccv.txt"}
                ),
                key=lambda p: p.stat().st_size,
                reverse=True,
            )
            if files and files[0].stat().st_size > 0:
                return 0, files[0], tail_lines
        return rc or 1, None, tail_lines

    rc, file_out, tail_lines = await _exec_ytdlp(use_fast_flags=True)
    if rc == 0 and file_out is not None:
        return 0, file_out, "\n".join(tail_lines[-5:])

    err_txt = "\n".join(tail_lines[-6:])
    low_err = err_txt.lower()
    is_meta_403 = (not impersonate) and ("403" in low_err) and any(
        tok in low_err
        for tok in (
            "downloading webpage",
            "downloading json metadata",
            "unable to download webpage",
            "unable to download json metadata",
        )
    )
    skip_compat_retry = (
        not tail_lines
        or is_meta_403
        or any(tok in low_err for tok in ("unsupported url", "no such option", "http error 404"))
    )
    if not skip_compat_retry:
        logger.info(
            "yt-dlp falló en modo acelerado (%s); reintentando en modo compatible...",
            url.split("?", 1)[0][:80],
        )
        with contextlib.suppress(OSError):
            for tmp_f in dest_dir.iterdir():
                if tmp_f.is_file() and tmp_f.suffix.lower() in {".part", ".ytdl", ".frag"}:
                    tmp_f.unlink(missing_ok=True)
        rc2, file_out2, tail2 = await _exec_ytdlp(use_fast_flags=False)
        if rc2 == 0 and file_out2 is not None:
            return 0, file_out2, "\n".join(tail2[-5:])
        if tail2:
            return rc2, None, "\n".join(tail2[-6:])

    return rc, None, err_txt


_REAL_RUN_YTDLP_DOWNLOAD = _run_ytdlp_download


async def _resolve_hls_variant_for_height(
    stream_url: str,
    headers: dict[str, str],
    max_height: int | None,
) -> str:
    """Selecciona la variante HLS nativa <= max_height o la mejor nativa disponible sin recodificar."""
    if ".m3u8" not in stream_url.lower():
        return stream_url
    try:
        m3u8_txt = await _fetch_text_resilient(stream_url, headers)
        variants = parse_hls_master_text(m3u8_txt, stream_url)
        with_height = [v for v in variants if v.height > 0]
        if not with_height:
            if variants:
                best_bw = max(variants, key=lambda v: v.bandwidth)
                logger.info("Variante HLS sin etiqueta de altura, seleccionada por ancho de banda (%d kbps): %s", best_bw.bandwidth // 1000, best_bw.url[:80])
                return best_bw.url
            return stream_url

        if max_height and max_height > 0:
            fitting = [v for v in with_height if v.height <= max_height]
            if fitting:
                chosen = max(fitting, key=lambda v: (v.height, v.bandwidth))
                logger.info("Variante HLS seleccionada (%dp para tope %dp): %s", chosen.height, max_height, chosen.url[:80])
                return chosen.url
            best_native = max(with_height, key=lambda v: (v.height, v.bandwidth))
            logger.info("Sin variante <=%dp en HLS; usando mejor nativa (%dp) sin recodificar.", max_height, best_native.height)
            return best_native.url
        else:
            # max_height <= 0 o None -> Selección de MÁXIMA resolución nativa
            best_native = max(with_height, key=lambda v: (v.height, v.bandwidth))
            logger.info("Máxima resolución HLS seleccionada (%dp, %d kbps): %s", best_native.height, best_native.bandwidth // 1000, best_native.url[:80])
            return best_native.url
    except Exception as exc:
        logger.debug("No se pudo seleccionar variante HLS para %s: %s", max_height, exc)
        return stream_url


async def _ffmpeg_stream_copy_download(
    stream_url: str,
    out_path: Path,
    headers: dict[str, str],
    cancel_event: asyncio.Event,
) -> Path | None:
    ua_val = ""
    other_headers: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if not v:
            continue
        if k.lower() == "user-agent":
            ua_val = str(v)
        else:
            other_headers[k] = str(v)
    header_lines = "".join(f"{k}: {v}\r\n" for k, v in other_headers.items())
    parsed_u = urlparse(stream_url)
    low_u = stream_url.lower()
    low_path = (parsed_u.path or "").lower()
    is_m3u8 = ".m3u8" in low_u or ".m3u8" in low_path
    is_hls_like = is_m3u8 or ".tar" in low_path or "r_file=" in low_u or "master.txt" in low_u or "playlist" in low_path

    async def _run_ff(*, allow_picky_off: bool = False, use_aac_bsf: bool = True) -> tuple[int, str]:
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        if ua_val:
            cmd.extend(["-user_agent", ua_val])
        if header_lines:
            cmd.extend(["-headers", header_lines])
        if is_hls_like:
            if not is_m3u8:
                cmd.extend(["-f", "hls"])
            cmd.extend(["-allowed_extensions", "ALL"])
            if allow_picky_off:
                cmd.extend(["-extension_picky", "0"])
        cmd.extend(["-i", stream_url, "-c", "copy"])
        if use_aac_bsf:
            cmd.extend(["-bsf:a", "aac_adtstoasc"])
        cmd.append(str(out_path))

        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        comm_task = asyncio.ensure_future(proc.communicate())
        try:
            while not comm_task.done():
                if cancel_event.is_set():
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    comm_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await comm_task
                    await proc.wait()
                    raise JobCancelledError("Descarga cancelada por el usuario.")
                await asyncio.wait({comm_task}, timeout=1.5)
            _out_b, err_b = await comm_task
            err_s = (err_b or b"").decode("utf-8", errors="replace").strip()
            return int(proc.returncode or 0), err_s
        except BaseException:
            if not comm_task.done():
                comm_task.cancel()
            raise

    rc, err_txt = await _run_ff(allow_picky_off=False, use_aac_bsf=True)
    if rc != 0:
        low_err = err_txt.lower()
        if is_hls_like and ("extension_picky" in low_err or "allowed_extensions" in low_err or "common multimedia extension" in low_err):
            out_path.unlink(missing_ok=True)
            rc, err_txt = await _run_ff(allow_picky_off=True, use_aac_bsf=True)
        if rc != 0 and ("aac_adtstoasc" in err_txt.lower() or "bitstream" in err_txt.lower()):
            out_path.unlink(missing_ok=True)
            rc, err_txt = await _run_ff(allow_picky_off=is_hls_like, use_aac_bsf=False)

    if rc == 0 and out_path.is_file() and out_path.stat().st_size > 0:
        return out_path
    out_path.unlink(missing_ok=True)
    if err_txt:
        err_tail = " | ".join(ln.strip() for ln in err_txt.splitlines() if ln.strip())[-240:]
        logger.warning("ffmpeg stream copy falló (%s): %s", stream_url.split("?", 1)[0][:80], err_tail)
    return None


def _is_audio_only_hls_url(url: str) -> bool:
    low = (url or "").lower().split("?", 1)[0]
    return bool(
        re.search(r"/(?:index-a\d+|audio[-_]?\d*|sound)\.m3u8$", low)
        or ("audio" in low and "-v" not in low and "video" not in low and ".m3u8" in low)
    )


def _hls_cdn_family_key(url: str) -> str:
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return ""
    for seg in reversed(parts[:-1]):
        clean_seg = re.split(r"[_,]", seg, maxsplit=1)[0]
        if len(clean_seg) >= 8 and clean_seg.lower() not in {"urlset", "master", "playlist"}:
            return f"{host}|{clean_seg.lower()}"
    return ""


def _hls_unpad_pkcs7(data: bytes) -> bytes:
    if not data or len(data) % 16 != 0:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and data.endswith(bytes([pad]) * pad):
        return data[:-pad]
    return data


def _decrypt_hls_aes128(data: bytes, key: bytes, iv: bytes) -> bytes:
    if len(key) != 16 or len(iv) != 16 or not data:
        return data
    trimmed = data[: len(data) - (len(data) % 16)] if (len(data) % 16) else data
    if not trimmed:
        return data
    try:
        from Cryptodome.Cipher import AES  # type: ignore

        plain = AES.new(key, AES.MODE_CBC, iv).decrypt(trimmed)
        return _hls_unpad_pkcs7(plain)
    except ImportError:
        pass
    try:
        from Crypto.Cipher import AES  # type: ignore

        plain = AES.new(key, AES.MODE_CBC, iv).decrypt(trimmed)
        return _hls_unpad_pkcs7(plain)
    except ImportError:
        pass
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        plain = dec.update(trimmed) + dec.finalize()
        return _hls_unpad_pkcs7(plain)
    except ImportError:
        pass
    raise RuntimeError("No hay librería AES disponible para descifrar HLS AES-128.")


def _parse_hls_iv(iv_raw: str, media_seq: int) -> bytes:
    clean = (iv_raw or "").strip()
    if clean:
        if clean.lower().startswith("0x"):
            clean = clean[2:]
        clean = clean.zfill(32)[-32:]
        with contextlib.suppress(ValueError):
            return bytes.fromhex(clean)
    return int(max(0, media_seq)).to_bytes(16, "big")


async def _curl_cffi_hls_download(
    stream_url: str,
    out_path: Path,
    headers: dict[str, str],
    cancel_event: asyncio.Event,
    on_progress: DownloadProgressCb | None = None,
) -> Path | None:
    """Respaldo HLS nativo con TLS Chrome (curl_cffi) cuando ffmpeg recibe HTTP 403/EOF."""
    if not has_curl_cffi():
        return None
    try:
        stream_url = _validate_external_url(stream_url)
        eff_headers = dict(headers)
        header_variants: list[dict[str, str]] = [eff_headers]
        if any(k.lower() == "origin" for k in eff_headers):
            header_variants.append({k: v for k, v in eff_headers.items() if k.lower() != "origin"})
        if eff_headers.get("Referer") or eff_headers.get("referer"):
            ref_val = eff_headers.get("Referer") or eff_headers.get("referer") or ""
            ref_parsed = urlparse(ref_val)
            ua_val = eff_headers.get("User-Agent") or _UA
            if ref_parsed.scheme and ref_parsed.netloc:
                header_variants.append({"User-Agent": ua_val, "Referer": f"{ref_parsed.scheme}://{ref_parsed.netloc}/"})
            header_variants.append({"User-Agent": ua_val})

        playlist_txt = ""
        for cand_hdrs in header_variants:
            txt = await _fetch_text_resilient(stream_url, cand_hdrs)
            if txt and "#EXTM3U" in txt.upper():
                playlist_txt = txt
                eff_headers = cand_hdrs
                break
        if not playlist_txt or "#EXTM3U" not in playlist_txt.upper():
            logger.warning("Respaldo HLS curl_cffi sin playlist válida (%s)", stream_url.split("?", 1)[0][:70])
            return None

        media_url = stream_url
        if "#EXT-X-STREAM-INF" in playlist_txt.upper():
            variants = parse_hls_master_text(playlist_txt, stream_url)
            if not variants:
                return None
            best_v = max(variants, key=lambda v: (v.height, v.bandwidth))
            media_url = _validate_external_url(best_v.url)
            playlist_txt = await _fetch_text_resilient(media_url, eff_headers)
            if not playlist_txt or "#EXTM3U" not in playlist_txt.upper():
                return None

        media_seq = 0
        seg_entries: list[tuple[str, str, bytes | None]] = []
        init_entry: tuple[str, str, bytes | None] | None = None
        cur_method = "NONE"
        cur_key_uri = ""
        cur_iv_str = ""
        seg_idx_counter = 0

        for raw_ln in playlist_txt.splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            up_ln = ln.upper()
            if up_ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                val_s = ln.split(":", 1)[1].strip()
                if val_s.isdigit():
                    media_seq = int(val_s)
                continue
            if up_ln.startswith("#EXT-X-KEY:"):
                m_meth = re.search(r"METHOD=([A-Z0-9-]+)", ln, re.IGNORECASE)
                cur_method = (m_meth.group(1).upper() if m_meth else "NONE")
                if cur_method not in {"NONE", "AES-128"}:
                    logger.warning("Respaldo HLS curl_cffi no soporta cifrado %s.", cur_method)
                    return None
                m_uri = re.search(r'URI="([^"]+)"', ln, re.IGNORECASE)
                cur_key_uri = _validate_external_url(urljoin(media_url, m_uri.group(1))) if (m_uri and cur_method == "AES-128") else ""
                m_iv = re.search(r"IV=(0x[0-9a-fA-F]+)", ln, re.IGNORECASE)
                cur_iv_str = m_iv.group(1) if m_iv else ""
                continue
            if up_ln.startswith("#EXT-X-MAP:"):
                m_map = re.search(r'URI="([^"]+)"', ln, re.IGNORECASE)
                if m_map:
                    init_u = _validate_external_url(urljoin(media_url, m_map.group(1)))
                    iv_b = _parse_hls_iv(cur_iv_str, media_seq) if (cur_method == "AES-128" and cur_key_uri) else None
                    init_entry = (init_u, cur_key_uri if cur_method == "AES-128" else "", iv_b)
                continue
            if ln.startswith("#"):
                continue
            seg_u = _validate_external_url(urljoin(media_url, ln))
            iv_b = (
                _parse_hls_iv(cur_iv_str, media_seq + seg_idx_counter)
                if (cur_method == "AES-128" and cur_key_uri)
                else None
            )
            seg_entries.append((seg_u, cur_key_uri if cur_method == "AES-128" else "", iv_b))
            seg_idx_counter += 1

        if not seg_entries:
            return None
        if init_entry is not None:
            seg_entries = [init_entry, *seg_entries]

        from curl_cffi.requests import AsyncSession

        active_proxy = net_guard.get_active_proxy(media_url)
        tmp_raw = out_path.with_suffix(".fmp4.part" if init_entry is not None else ".ts.part")
        total_segs = len(seg_entries)
        results_buf: dict[int, bytes] = {}
        key_cache: dict[str, bytes] = {}
        key_lock = asyncio.Lock()
        sem = asyncio.Semaphore(8)
        t0 = time.monotonic()
        last_cb = 0.0
        bytes_written = 0

        async with AsyncSession(impersonate="chrome", timeout=35) as sess:
            async def _get_aes_key(k_uri: str) -> bytes:
                async with key_lock:
                    if k_uri in key_cache:
                        return key_cache[k_uri]
                    for att in range(3):
                        req_kw: dict[str, Any] = {"headers": eff_headers, "allow_redirects": True}
                        if active_proxy:
                            req_kw["proxy"] = active_proxy
                        resp = await sess.get(k_uri, **req_kw)
                        if resp.status_code < 400 and resp.content and len(resp.content) == 16:
                            key_cache[k_uri] = bytes(resp.content)
                            return key_cache[k_uri]
                        if att == 2:
                            raise RuntimeError(f"HLS key HTTP {resp.status_code}")
                        await asyncio.sleep(0.4 * (att + 1))
                    raise RuntimeError("HLS key inválida")

            async def _fetch_seg(idx: int, seg_u: str, k_uri: str, iv_b: bytes | None) -> None:
                async with sem:
                    if cancel_event.is_set():
                        raise JobCancelledError("Descarga cancelada por el usuario.")
                    for att in range(3):
                        req_kw: dict[str, Any] = {"headers": eff_headers, "allow_redirects": True}
                        if active_proxy:
                            req_kw["proxy"] = active_proxy
                        resp = await sess.get(seg_u, **req_kw)
                        if resp.status_code < 400 and resp.content:
                            raw_b = bytes(resp.content)
                            if k_uri and iv_b is not None:
                                aes_k = await _get_aes_key(k_uri)
                                raw_b = _decrypt_hls_aes128(raw_b, aes_k, iv_b)
                            results_buf[idx] = raw_b
                            return
                        if att == 2:
                            raise RuntimeError(f"HLS seg HTTP {resp.status_code}")
                        await asyncio.sleep(0.5 * (att + 1))

            batch_sz = 24
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with tmp_raw.open("wb") as fp:
                for start_i in range(0, total_segs, batch_sz):
                    end_i = min(total_segs, start_i + batch_sz)
                    await asyncio.gather(
                        *(_fetch_seg(idx, *seg_entries[idx]) for idx in range(start_i, end_i))
                    )
                    for idx in range(start_i, end_i):
                        chunk = results_buf.pop(idx, b"")
                        fp.write(chunk)
                        bytes_written += len(chunk)
                    now = time.monotonic()
                    if on_progress and (now - last_cb >= 1.5 or end_i >= total_segs):
                        last_cb = now
                        est_total = int(bytes_written * total_segs / max(1, end_i))
                        await on_progress(bytes_written, est_total, bytes_written / max(0.2, now - t0))

        for use_bsf in (True, False):
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(tmp_raw), "-c", "copy",
            ]
            if use_bsf and init_entry is None:
                cmd.extend(["-bsf:a", "aac_adtstoasc"])
            cmd.append(str(out_path))
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            await proc.communicate()
            if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                tmp_raw.unlink(missing_ok=True)
                return out_path
            out_path.unlink(missing_ok=True)
        tmp_raw.unlink(missing_ok=True)
        return None
    except (JobCancelledError, ValueError):
        raise
    except Exception as exc:
        logger.warning("Respaldo HLS curl_cffi falló (%s): %s", stream_url.split("?", 1)[0][:70], exc)
        return None


async def _sort_candidates_by_resolution_and_size(
    candidates: list[str],
    max_height: int | None,
    headers: dict[str, str],
) -> list[str]:
    """Ordena los candidatos multimedia priorizando la mayor resolución permitida (o máxima nativa) y mayor bitrate/tamaño."""
    if not candidates:
        return []
    if len(candidates) == 1:
        return list(candidates)

    meta: list[dict[str, Any]] = []
    head_tasks = []

    probe_sem = asyncio.Semaphore(6)

    async def _probe_len(cand_url: str, idx: int) -> tuple[int, int]:
        low = cand_url.lower()
        if any(ext in low for ext in (".mp4", ".webm", ".mkv", ".mov")):
            async with probe_sem:
                try:
                    ok, clen, _ = await asyncio.wait_for(_head_direct_url(cand_url, headers), timeout=3.0)
                    if ok and clen > 0:
                        return (idx, clen)
                except Exception as probe_exc:
                    logger.warning("Sondeo HEAD de candidato falló (%s): %s", urlparse(cand_url).hostname or "", probe_exc)
        return (idx, 0)

    for i, c in enumerate(candidates):
        low = c.lower()
        is_m3u8 = ".m3u8" in low
        is_master = is_m3u8 and ("master" in low or "playlist" in low)
        is_preview = any(tok in low for tok in ("timeline", "storyboard", "sprite", "/preview"))
        h_hint = extract_media_resolution_hint(c)
        meta.append({
            "url": c,
            "is_m3u8": is_m3u8,
            "is_master": is_master,
            "is_preview": is_preview,
            "height": h_hint,
            "size": 0,
        })
        head_tasks.append(_probe_len(c, i))

    try:
        results = await asyncio.gather(*head_tasks, return_exceptions=True)
        for res in results:
            if isinstance(res, tuple):
                idx, clen = res
                meta[idx]["size"] = clen
    except Exception as gather_exc:
        logger.warning("Fallo recopilando tamaños de candidatos: %s", gather_exc)

    def _sort_key(item: dict[str, Any]) -> tuple[int, int, int]:
        if item["is_preview"]:
            return (9, 0, 0)
        is_master = item["is_master"]
        is_m3u8 = item["is_m3u8"]
        h = item["height"]
        sz = item["size"]

        if not max_height or max_height <= 0:
            if is_master:
                return (0, 0, 0)
            if h >= 720:
                return (1, -h, -sz)
            if is_m3u8 and h == 0:
                return (2, 0, 0)
            if h == 0:
                return (3, 0, -sz)
            return (4, -h, -sz)
        else:
            if is_master:
                return (0, 0, 0)
            hd_floor = min(720, max_height)
            if hd_floor <= h <= max_height:
                return (1, -h, -sz)
            if is_m3u8 and h == 0:
                return (2, 0, 0)
            if h == 0:
                return (3, 0, -sz)
            if 0 < h <= max_height:
                return (4, -h, -sz)
            return (5, h, -sz)

    meta.sort(key=_sort_key)
    return [m["url"] for m in meta]


async def download_from_url(
    url: str,
    dest_dir: Path,
    bin_dir: Path,
    cancel_event: asyncio.Event,
    max_height: int | None = None,
    filename_hint: str = "",
    headers: dict[str, str] | None = None,
    cookies: list[dict[str, Any]] | None = None,
    on_progress: DownloadProgressCb | None = None,
    audio_lang: str | None = None,
    preferred_source_url: str = "",
    preferred_provider: str = "",
    excluded_source_urls: set[str] | list[str] | None = None,
    strict_resolution: bool = True,
    on_stage: Callable[[str], Awaitable[None]] | None = None,
    request_archive_password: Callable[[str, int, int, bool], Awaitable[str | None]] | None = None,
    resolution_report: dict[str, Any] | None = None,
    audio_only: bool = False,
) -> Path:
    """Descarga archivo directo o vía yt-dlp con rescate automático curl-cffi + Playwright Chromium."""
    url = _validate_external_url(url)
    dest_dir.mkdir(parents=True, exist_ok=True)
    extra_headers = {"User-Agent": _UA, **(headers or {})}
    if filename_hint == LEECH_PLACEHOLDER_NAME:
        filename_hint = ""

    async def _emit_stage(label: str) -> None:
        if on_stage and label:
            with contextlib.suppress(Exception):
                await on_stage(label)

    if is_mega_url(url):
        # Mega entrega contenido cifrado: se descifra en streaming (con reanudación) en mega_dl.
        return await download_mega_url(url, dest_dir, cancel_event, on_progress, bin_dir)

    site_handler = get_site_handler(url)
    if site_handler is not None and getattr(site_handler, "handles_download", True):
        try:
            site_opts = await site_handler.get_options(url, bin_dir=bin_dir)
        except Exception as exc:
            logger.warning(
                "SiteHandler %s falló en descarga (%s): %s",
                site_handler.name or type(site_handler).__name__,
                url[:80],
                exc,
            )
            site_opts = []
        if site_opts:
            return await _download_with_site_handler(
                site_handler=site_handler,
                site_opts=site_opts,
                dest_dir=dest_dir,
                bin_dir=bin_dir,
                cancel_event=cancel_event,
                max_height=max_height,
                filename_hint=filename_hint,
                extra_headers=extra_headers,
                on_progress=on_progress,
                audio_lang=audio_lang,
                resolution_report=resolution_report,
            )

    def _apply_curated_filename(downloaded: Path, post_title: str, hint: str = "") -> Path:
        raw_pref = hint if (hint and hint != LEECH_PLACEHOLDER_NAME) else post_title
        if not raw_pref:
            return downloaded
        pref_stem = Path(raw_pref).stem if Path(raw_pref).suffix.lower() in (_VIDEO_OR_AUDIO_EXTS | _NON_VIDEO_EXTS) else raw_pref
        norm_stem = pref_stem.replace(": ", " - ").replace(":", " -")
        clean_stem = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in norm_stem).strip(" .")[:110].strip(" .")
        if not clean_stem:
            return downloaded
        real_ext = downloaded.suffix.lower() or ".mp4"
        target_p = dest_dir / f"{clean_stem}{real_ext}"
        if downloaded == target_p:
            return downloaded
        try:
            downloaded.replace(target_p)
            return target_p
        except OSError:
            return downloaded

    def _find_folder_multipart_group(nodes: list[Any]) -> list[Any]:
        if len(nodes) < 2:
            return []
        groups: dict[str, list[tuple[int, Any]]] = {}
        for nd in nodes:
            name = str(getattr(nd, "name", "") or "")
            low_name = name.lower()
            if any(bad in low_name for bad in ("sample", "trailer", "muestra")) or low_name.endswith((".txt", ".nfo", ".url", ".srt", ".ass")):
                continue
            pinfo = extract_multipart_part_info(str(getattr(nd, "url", "") or ""), name)
            if pinfo is None:
                continue
            stem_key, pnum, _raw_fname = pinfo
            if pnum > 0 and stem_key:
                groups.setdefault(stem_key, []).append((pnum, nd))
        best: list[tuple[int, Any]] = []
        for entries in groups.values():
            by_num: dict[int, Any] = {}
            for pnum, nd in entries:
                if pnum not in by_num:
                    by_num[pnum] = nd
            if len(by_num) >= 2 and len(by_num) > len(best):
                best = sorted(by_num.items(), key=lambda x: x[0])
        return [nd for _, nd in best]

    def _match_ccv_folder_node(nodes: list[Any], post_obj: Any, hint: str) -> Any | None:
        if not nodes:
            return None
        if len(nodes) == 1:
            return nodes[0]
        s_num = int(getattr(post_obj, "season_number", 0) or 0)
        e_num = int(getattr(post_obj, "episode_number", 0) or 0)
        if e_num <= 0:
            m_hint = re.search(r"[sStT]\s*0*(\d{1,2})\s*[eE]\s*0*(\d{1,3})", f"{hint} {getattr(post_obj, 'slug', '')}")
            if m_hint:
                s_num = int(m_hint.group(1))
                e_num = int(m_hint.group(2))
        vid_exts = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm"}
        if e_num <= 0:
            # Película en carpeta: elegir el video principal (sin samples/trailers) o el archivo único/primario
            candidates: list[tuple[int, int, Any]] = []
            for nd in nodes:
                name = str(getattr(nd, "name", "") or "")
                low_name = name.lower()
                if low_name.endswith((".txt", ".nfo", ".url", ".srt", ".ass", ".vtt", ".jpg", ".jpeg", ".png", ".md5", ".sfv")):
                    continue
                is_sample = any(bad in low_name for bad in ("sample", "trailer", "muestra"))
                ext_s = Path(low_name).suffix
                sz = int(getattr(nd, "size", 0) or 0)
                if ext_s in vid_exts and not is_sample:
                    tier = 4
                elif is_archive_file(Path(name)) and not is_sample:
                    tier = 3
                elif ext_s in vid_exts:
                    tier = 2
                else:
                    tier = 1
                candidates.append((tier, sz, nd))
            if not candidates:
                return nodes[0]
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return candidates[0][2]

        scored: list[tuple[int, Any]] = []
        for nd in nodes:
            name = str(getattr(nd, "name", "") or "")
            rel = str(getattr(nd, "rel_path", "") or name)
            low_name = name.lower()
            low_rel = rel.lower()
            if any(bad in low_name for bad in ("sample", "trailer")) or low_name.endswith((".txt", ".nfo", ".url", ".srt")):
                continue
            sc = 0
            if s_num > 0 and (
                re.search(rf"[sStT]\s*0*{s_num}\s*[eE]\s*0*{e_num}(?:\D|$)", low_rel)
                or re.search(rf"(?:^|\D)0*{s_num}\s*[xX×]\s*0*{e_num}(?:\D|$)", low_rel)
            ):
                sc = 100
            elif re.search(rf"(?:^|\D)(?:cap|capitulo|capítulo|ep|episodio|episode|e)[\s._-]*0*{e_num}(?:\D|$)", low_name):
                sc = 60
            elif re.search(rf"(?:^|[\s._\-\[\(#])0*{e_num}(?:v\d+)?(?:[\s._\-\]\)]|$)", Path(low_name).stem):
                sc = 45
            if sc <= 0:
                continue
            if Path(low_name).suffix in vid_exts:
                sc += 15
            scored.append((sc, nd))
        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            # Empate exacto entre varios archivos para el mismo episodio -> evitar bajar el equivocado
            return None
        return scored[0][1]

    async def _download_host_with_recovery(
        orig_host_url: str,
        *,
        host_hint: str = "",
        resolved_init: Any | None = None,
        cur_headers: dict[str, str] | None = None,
        cur_filename_hint: str = "",
        cur_expected_size: int = 0,
        dest_override: Path | None = None,
        progress_cb: DownloadProgressCb | None = None,
    ) -> Path:
        host_kind = host_hint or identify_file_host(orig_host_url)
        hdrs_base = dict(cur_headers or extra_headers)
        target_dir = dest_override or dest_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        eff_prog = progress_cb if progress_cb is not None else on_progress
        try:
            ext_res = resolved_init if resolved_init is not None else (await resolve_host_link(_validate_external_url(orig_host_url)) if host_kind else None)
        except BrowserDownloadRequiredError:
            from core.gofile_browser import download_via_browser_click

            await _emit_stage(f"Resolviendo {format_compucali_provider_label(host_kind or '', orig_host_url)} con Chromium...")
            return await download_via_browser_click(
                orig_host_url,
                target_dir,
                bin_dir=bin_dir,
                cancel_event=cancel_event,
                on_progress=eff_prog,
            )
        except HostLinkError as hl_exc:
            low_hl = str(hl_exc).lower()
            if (
                host_kind == "gofile"
                and "/d/" in orig_host_url.lower()
                and any(t in low_hl for t in ("429", "rate", "too many", "vacía", "token", "autenticación"))
                and "contraseña" not in low_hl
                and "no encontrada" not in low_hl
            ):
                from core.gofile_browser import download_gofile_via_browser

                await _emit_stage("Resolviendo GoFile con Chromium...")
                out_fallback = target_dir / (
                    "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in (cur_filename_hint or "gofile_video.mp4")).strip(" .")
                    or "gofile_video.mp4"
                )
                return await download_gofile_via_browser(
                    orig_host_url,
                    out_fallback,
                    bin_dir=bin_dir,
                    cancel_event=cancel_event,
                    on_progress=eff_prog,
                )
            raise

        target_u = orig_host_url
        eff_hint = cur_filename_hint
        eff_size = int(cur_expected_size or 0)
        caller_cookie = str((headers or {}).get("Cookie") or "")
        if ext_res:
            target_u = _validate_external_url(ext_res.direct_url)
            eff_hint = ext_res.filename or eff_hint
            eff_size = int(ext_res.size_bytes or eff_size or 0)
            if host_kind == "gofile" and target_u == orig_host_url and "accounttoken=" in caller_cookie.lower():
                for hk, hv in ext_res.headers.items():
                    if hk.lower() != "cookie":
                        hdrs_base[hk] = hv
            else:
                hdrs_base.update(ext_res.headers)

        if host_kind == "gofile" and (ext_res is not None or eff_hint):
            head_sz, head_nm = 0, ""
        else:
            is_dir_probe, head_sz, head_nm = await _head_direct_url(target_u, hdrs_base)
            _ = is_dir_probe
        eff_size = eff_size or head_sz
        fallback_url_name = unquote(urlparse(target_u).path.rstrip("/").rsplit("/", 1)[-1])
        chosen_raw_name = (
            head_nm
            if (not (ext_res and ext_res.filename) and head_nm and eff_hint.startswith("parte_"))
            else (eff_hint or head_nm or fallback_url_name or "download.mp4")
        )
        final_name = "".join(
            c if c.isalnum() or c in " -_.()[]" else "_"
            for c in chosen_raw_name
        ).strip(" .") or "download.mp4"
        out_file = target_dir / final_name

        try:
            return await _stream_direct_http_or_curl(
                target_u,
                out_file,
                hdrs_base,
                cancel_event,
                eff_size,
                eff_prog,
            )
        except (HtmlInsteadOfFileError, RuntimeError) as gf_exc:
            low_err = str(gf_exc).lower()
            is_gofile_recoverable = host_kind == "gofile" and (
                isinstance(gf_exc, HtmlInsteadOfFileError)
                or any(tok in low_err for tok in ("error http 401", "error http 403", "error http 429", "http 429", "rate limit", "too many"))
            )
            if not is_gofile_recoverable:
                raise
            logger.warning("GoFile devolvió %s; esperando y reintentando en flujo único (%s)...", str(gf_exc)[:80], orig_host_url[:80])
            out_file.unlink(missing_ok=True)
            if "429" in low_err or "rate" in low_err or "too many" in low_err:
                for _w in range(6):
                    if cancel_event.is_set():
                        raise JobCancelledError("Descarga cancelada por el usuario.")
                    await asyncio.sleep(0.5)
            invalidate_gofile_cache(orig_host_url)
            try:
                refreshed = await resolve_host_link(_validate_external_url(orig_host_url))
                if refreshed:
                    ref_url = _validate_external_url(refreshed.direct_url)
                    ref_headers = {**hdrs_base, **refreshed.headers}
                    ref_size = int(refreshed.size_bytes or eff_size or 0)
                    retry_kw: dict[str, Any] = {}
                    try:
                        import inspect as _insp

                        _sig = _insp.signature(_stream_direct_http_or_curl)
                        if "allow_multirange" in _sig.parameters:
                            retry_kw["allow_multirange"] = False
                    except Exception as sig_exc:
                        logger.warning("No se pudo inspeccionar firma de _stream_direct_http_or_curl: %s", sig_exc)
                    return await _stream_direct_http_or_curl(
                        ref_url,
                        out_file,
                        ref_headers,
                        cancel_event,
                        ref_size,
                        eff_prog,
                        **retry_kw,
                    )
            except (JobCancelledError, ValueError):
                raise
            except Exception as retry_exc:
                logger.warning("GoFile reintento tras renovar token falló (%s): %s", orig_host_url[:80], retry_exc)
                gf_exc = retry_exc
            if "/d/" in orig_host_url.lower() or re.search(
                r"/download/(?:web/|direct/)?[A-Za-z0-9_-]+/.+", orig_host_url.lower()
            ):
                out_file.unlink(missing_ok=True)
                from core.gofile_browser import download_gofile_via_browser

                return await download_gofile_via_browser(
                    orig_host_url,
                    out_file,
                    bin_dir=bin_dir,
                    cancel_event=cancel_event,
                    on_progress=eff_prog,
                )
            raise gf_exc

    if is_compucalitv_url(url) or (is_mega_mkv_url(url) and fetch_mega_mkv_post is not None):
        is_mmkv_source = is_mega_mkv_url(url)
        ccv_post = await (fetch_mega_mkv_post(url) if is_mmkv_source else fetch_compucalitv_post(url))
        if ccv_post is not None:
            if (
                is_mmkv_source
                and (getattr(ccv_post, "turnstile_only", False) or getattr(ccv_post, "vip_only", False))
                and not ccv_post.downloads
                and not ccv_post.episodes
            ):
                raise RuntimeError(
                    getattr(ccv_post, "protected_notice", "")
                    or f"'{ccv_post.title}' requiere verificación Cloudflare Turnstile o cuenta VIP."
                )
            if (
                ccv_post.post_type in {"tvshows", "animes"}
                and ccv_post.episodes
                and not ccv_post.downloads
                and not ccv_post.player_sources
            ):
                raise RuntimeError(
                    f"'{ccv_post.title}' es una serie con {len(ccv_post.episodes)} capítulo(s). "
                    "Envía el enlace en el chat o ábrela desde /buscar para elegir temporada y episodios."
                )
            filename_hint = filename_hint or f"{ccv_post.title}.mp4"
            excluded_set = {str(u).strip() for u in (excluded_source_urls or []) if str(u).strip()}
            embeds, host_urls, magnet_urls = (
                rank_mega_mkv_sources(ccv_post, max_height=max_height)
                if is_mmkv_source
                else rank_compucalitv_sources(ccv_post, max_height=max_height)
            )
            embeds = [u for u in embeds if u not in excluded_set]
            host_urls = [u for u in host_urls if u not in excluded_set]
            magnet_urls = [u for u in magnet_urls if u not in excluded_set]
            host_urls = (
                sort_mega_mkv_hosts_by_health(host_urls, ccv_post, max_height=max_height)
                if is_mmkv_source
                else sort_compucalitv_hosts_by_health(host_urls, ccv_post, max_height=max_height)
            )

            grouped_dls = group_compucalitv_host_sources(ccv_post.downloads)
            part_groups: dict[str, list[str]] = {}
            url_to_group_rep: dict[str, str] = {}
            for rep_dl, purls, nparts in grouped_dls:
                rep_u = (rep_dl.url or "").strip()
                if not rep_u or nparts <= 1:
                    continue
                part_groups[rep_u] = list(purls)
                for pu in purls:
                    url_to_group_rep[pu.strip()] = rep_u

            def _collapse_and_filter_hosts(raw_hosts: list[str]) -> list[str]:
                collapsed: list[str] = []
                seen_reps: set[str] = set()
                for hu in raw_hosts:
                    rep = url_to_group_rep.get(hu.strip(), hu.strip())
                    if not rep or rep in seen_reps:
                        continue
                    grp = part_groups.get(rep, [rep])
                    if any(pu in excluded_set for pu in grp):
                        continue
                    seen_reps.add(rep)
                    collapsed.append(rep)
                return collapsed

            host_urls = _collapse_and_filter_hosts(host_urls)

            pref_url = (preferred_source_url or "").strip()
            pref_prov = (preferred_provider or "").strip().lower()
            embed_url_set = {ps.url.strip() for ps in ccv_post.player_sources if ps.url.strip()}

            if pref_url:
                if pref_url.lower().startswith("magnet:?"):
                    host_urls, embeds, magnet_urls = [], [], [pref_url]
                elif pref_url in embed_url_set:
                    host_urls, embeds, magnet_urls = [], [pref_url], []
                else:
                    rep_pref = url_to_group_rep.get(pref_url, pref_url)
                    host_urls, embeds, magnet_urls = [rep_pref], [], []
            elif pref_prov and pref_prov != "auto":
                def _matches_prov(u_cand: str) -> bool:
                    f_h = (identify_file_host(u_cand) or "").lower()
                    if pref_prov == "embed":
                        return u_cand in embed_url_set
                    if f_h and f_h == pref_prov:
                        return True
                    return pref_prov in u_cand.lower()

                host_urls = [u for u in host_urls if _matches_prov(u)]
                embeds = [u for u in embeds if _matches_prov(u)]
                magnet_urls = [u for u in magnet_urls if _matches_prov(u)]

            if not pref_url and strict_resolution and max_height and max_height > 0:
                dl_height_map = {dl.url.strip(): int(dl.height or 0) for dl in ccv_post.downloads if dl.url.strip()}
                ps_height_map = {ps.url.strip(): int(ps.height or 0) for ps in ccv_post.player_sources if ps.url.strip()}
                exact_hosts = [u for u in host_urls if dl_height_map.get(u, 0) == max_height]
                untagged_hosts = [u for u in host_urls if dl_height_map.get(u, 0) == 0]
                exact_embeds = [u for u in embeds if ps_height_map.get(u, 0) == max_height]
                untagged_embeds = [u for u in embeds if ps_height_map.get(u, 0) == 0]
                if exact_hosts or exact_embeds:
                    host_urls = exact_hosts + untagged_hosts
                    embeds = exact_embeds + untagged_embeds
                    exact_magnets = [u for u in magnet_urls if dl_height_map.get(u, 0) == max_height]
                    untagged_magnets = [u for u in magnet_urls if dl_height_map.get(u, 0) == 0]
                    magnet_urls = exact_magnets + untagged_magnets

            ytdlp_ccv = await asyncio.to_thread(ensure_ytdlp, bin_dir)
            ccv_errs: list[str] = []
            host_embed_errs: list[str] = []
            magnet_errs: list[str] = []
            attempted_urls: set[str] = set()
            broken_urls: set[str] = set()
            has_direct_or_embed = bool(host_urls or embeds)

            def _src_label(src_u: str) -> str:
                return format_compucali_provider_label("", src_u)

            async def _try_ccv_embed(embed_u: str) -> Path | None:
                parsed_emb = urlparse(embed_u)
                emb_origin = f"{parsed_emb.scheme}://{parsed_emb.netloc}" if parsed_emb.scheme and parsed_emb.netloc else ""
                emb_hdrs = {**extra_headers, "Referer": ccv_post.url}
                if emb_origin:
                    emb_hdrs["Origin"] = emb_origin
                local_err = ""
                _non_antibot_ytdlp = (
                    "unsupported url",
                    "http error 404",
                    "video unavailable",
                    "has been removed",
                    "does not exist",
                )
                if ytdlp_ccv:
                    for imp in (False, True) if has_curl_cffi() else (False,):
                        rc_e, f_e, err_e = await _run_ytdlp_download(
                            ytdlp_ccv,
                            embed_u,
                            dest_dir,
                            cancel_event,
                            max_height,
                            emb_hdrs,
                            impersonate=imp,
                            on_progress=on_progress,
                            audio_lang=audio_lang,
                        )
                        if rc_e == 0 and f_e is not None:
                            return f_e
                        if err_e:
                            local_err = err_e.splitlines()[-1][:100]
                            if not imp and any(tok in err_e.lower() for tok in _non_antibot_ytdlp):
                                break
                if identify_file_host(embed_u) == "videoapp":
                    with contextlib.suppress(HostLinkError, BrowserDownloadRequiredError, Exception):
                        va_ext = await resolve_host_link(embed_u)
                        if va_ext and va_ext.direct_url:
                            va_out = dest_dir / f"{Path(filename_hint).stem or 'pelicula'}.mp4"
                            va_hdrs = {**emb_hdrs, **(va_ext.headers or {})}
                            ff_va = await _ffmpeg_stream_copy_download(
                                va_ext.direct_url, va_out, va_hdrs, cancel_event
                            )
                            if ff_va is not None:
                                return ff_va
                try:
                    inner = await sniff_web_media(embed_u, bin_dir=bin_dir, timeout_sec=26.0)
                    raw_inner_hdrs = dict(getattr(inner, "headers", None) or {})
                    inner_hdrs = {**emb_hdrs, **raw_inner_hdrs}
                    if not any(k.lower() == "referer" for k in raw_inner_hdrs):
                        inner_hdrs["Referer"] = embed_u
                    if emb_origin and not any(k.lower() == "origin" for k in raw_inner_hdrs):
                        inner_hdrs["Origin"] = emb_origin
                    inner_ck = write_netscape_cookies(getattr(inner, "cookies", None) or [], dest_dir / "cookies_ccv.txt")
                    sorted_inner = await _sort_candidates_by_resolution_and_size(
                        list(getattr(inner, "media_urls", None) or []), max_height=max_height, headers=inner_hdrs
                    )
                    non_audio = [u for u in sorted_inner if not _is_audio_only_hls_url(u)]
                    if non_audio:
                        sorted_inner = non_audio
                    media_hdrs_map = getattr(inner, "media_headers", None) or {}
                    inner_cookies_hdr = str(getattr(inner, "cookies_header", "") or "").strip()
                    failed_cdn_families: set[str] = set()
                    for m_u in sorted_inner[:4]:
                        m_u = _validate_external_url(m_u)
                        fam = _hls_cdn_family_key(m_u)
                        if fam and fam in failed_cdn_families:
                            continue
                        url_hdrs = {**inner_hdrs, **dict(media_hdrs_map.get(m_u) or {})}
                        if inner_cookies_hdr and not any(k.lower() == "cookie" for k in url_hdrs):
                            url_hdrs["Cookie"] = inner_cookies_hdr
                        if ytdlp_ccv:
                            for imp in (False, True) if has_curl_cffi() else (False,):
                                rc_m, f_m, err_m = await _run_ytdlp_download(
                                    ytdlp_ccv,
                                    m_u,
                                    dest_dir,
                                    cancel_event,
                                    max_height,
                                    url_hdrs,
                                    cookies_file=inner_ck,
                                    impersonate=imp,
                                    on_progress=on_progress,
                                    audio_lang=audio_lang,
                                )
                                if rc_m == 0 and f_m is not None:
                                    return f_m
                                if err_m:
                                    low_em = err_m.lower()
                                    if ("403" in low_em or "forbidden" in low_em) and not local_err:
                                        local_err = "stream HLS rechazó acceso (HTTP 403)"
                                    if not imp and any(tok in low_em for tok in _non_antibot_ytdlp):
                                        break
                        resolved_m = _validate_external_url(
                            await _resolve_hls_variant_for_height(m_u, url_hdrs, max_height)
                        )
                        out_mp4 = dest_dir / f"{Path(filename_hint).stem or 'pelicula'}.mp4"
                        is_hls_resolved = any(
                            tok in resolved_m.lower() for tok in (".m3u8", "master.txt", "playlist")
                        )
                        ff_m = await _ffmpeg_stream_copy_download(
                            resolved_m,
                            out_mp4,
                            url_hdrs,
                            cancel_event,
                        )
                        if ff_m is not None:
                            return ff_m
                        if is_hls_resolved:
                            hls_m = await _curl_cffi_hls_download(
                                resolved_m,
                                out_mp4,
                                url_hdrs,
                                cancel_event,
                                on_progress=on_progress,
                            )
                            if hls_m is not None:
                                return hls_m
                        else:
                            no_org_hdrs = {k: v for k, v in url_hdrs.items() if k.lower() != "origin"}
                            if no_org_hdrs != url_hdrs:
                                ff_m2 = await _ffmpeg_stream_copy_download(
                                    resolved_m,
                                    out_mp4,
                                    no_org_hdrs,
                                    cancel_event,
                                )
                                if ff_m2 is not None:
                                    return ff_m2
                        if fam:
                            failed_cdn_families.add(fam)
                    if not sorted_inner:
                        if not local_err or "unsupported url" in local_err.lower():
                            local_err = "sin streams disponibles o reproductor no soportado"
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    local_err = str(exc)[:100]
                if local_err:
                    msg_e = f"{_src_label(embed_u)} (Embed): {local_err}"
                    ccv_errs.append(msg_e)
                    host_embed_errs.append(msg_e)
                return None

            folder_passwords: list[str] = []
            page_passwords_fetched = False

            def _add_folder_passwords_from_text(raw_txt: str) -> None:
                seen_fp = {p.lower() for p in folder_passwords}
                for cand in extract_archive_passwords_from_text(raw_txt):
                    if cand.lower() not in seen_fp:
                        seen_fp.add(cand.lower())
                        folder_passwords.append(cand)
                stripped_lines = [ln.strip() for ln in (raw_txt or "").splitlines() if ln.strip()]
                if len(stripped_lines) == 1 and 2 <= len(stripped_lines[0]) <= 48 and " " not in stripped_lines[0]:
                    tok = stripped_lines[0].strip("`\"'")
                    if tok and not tok.startswith(("http://", "https://")) and tok.lower() not in seen_fp:
                        seen_fp.add(tok.lower())
                        folder_passwords.append(tok)

            async def _extract_ccv_archive_video(arc_path: Path, cleanup_dir: Path | None = None) -> tuple[Path | None, str]:
                await _emit_stage("Descomprimiendo archivo de video...")
                with contextlib.suppress(OSError):
                    head_b = arc_path.read_bytes()[:96].lstrip().lower()
                    if head_b.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<?xml")):
                        arc_path.unlink(missing_ok=True)
                        if cleanup_dir is not None:
                            shutil.rmtree(cleanup_dir, ignore_errors=True)
                        raise HtmlInsteadOfFileError("el servidor devolvió una página HTML en lugar del archivo comprimido")
                ext_dir = dest_dir / "arc_ext"
                shutil.rmtree(ext_dir, ignore_errors=True)
                ext_dir.mkdir(parents=True, exist_ok=True)

                def _cleanup_all() -> None:
                    shutil.rmtree(ext_dir, ignore_errors=True)
                    arc_path.unlink(missing_ok=True)
                    if cleanup_dir is not None:
                        shutil.rmtree(cleanup_dir, ignore_errors=True)

                def _pick_extracted_video() -> tuple[Path | None, str]:
                    all_files = [p for p in ext_dir.rglob("*") if p.is_file() and p.stat().st_size > 0]
                    for txt_p in all_files:
                        if txt_p.suffix.lower() in {".txt", ".nfo"} and txt_p.stat().st_size <= 65536:
                            with contextlib.suppress(OSError):
                                _add_folder_passwords_from_text(txt_p.read_text(encoding="utf-8", errors="replace"))
                    videos = [p for p in all_files if is_video_file(p) or p.suffix.lower() in _VIDEO_OR_AUDIO_EXTS]
                    if videos:
                        best_vid = max(videos, key=lambda p: p.stat().st_size)
                        target_vid = dest_dir / best_vid.name
                        shutil.move(str(best_vid), str(target_vid))
                        return target_vid, ""
                    if all_files:
                        return None, f"sin pistas de video entre {len(all_files)} archivo(s)"
                    return None, "archivo comprimido sin video válido"

                last_arc_err = ""
                needs_pw = False

                # Paso 1: Intentar sin contraseña (rápido si no está cifrado y compatible con mocks de tests)
                try:
                    await extract_archive(arc_path, ext_dir, bin_dir, password=None)
                    vid_out, vid_err = _pick_extracted_video()
                    if vid_out is not None:
                        _cleanup_all()
                        return vid_out, ""
                    last_arc_err = vid_err
                    _cleanup_all()
                    return None, last_arc_err
                except JobCancelledError:
                    raise
                except Exception as exc_no_pw:
                    last_arc_err = str(exc_no_pw)[:140]
                    shutil.rmtree(ext_dir, ignore_errors=True)
                    ext_dir.mkdir(parents=True, exist_ok=True)

                # Paso 2: Diagnosticar rápidamente si exige contraseña, está dañado o le falta una parte
                probe_res = await probe_archive_status(arc_path, bin_dir, password=None)
                if probe_res.status == "html":
                    _cleanup_all()
                    raise HtmlInsteadOfFileError(probe_res.detail)
                if probe_res.status == "missing_volume":
                    logger.warning("Extracción fallida para %s: %s", arc_path.name, probe_res.detail)
                    _cleanup_all()
                    return None, "falta parte compañera (.part2.rar / .r00)"
                if probe_res.status == "corrupt":
                    logger.warning("Extracción fallida para %s: %s", arc_path.name, probe_res.detail)
                    _cleanup_all()
                    return None, "archivo comprimido dañado o incompleto"

                low_err0 = last_arc_err.lower()
                if probe_res.status in {"needs_password", "wrong_password"} or any(
                    tok in low_err0 for tok in ("contraseña", "password", "encrypted", "headers error")
                ):
                    needs_pw = True

                if not needs_pw:
                    if last_arc_err:
                        logger.warning("Extracción fallida para %s: %s", arc_path.name, last_arc_err)
                    _cleanup_all()
                    return None, last_arc_err or "archivo comprimido sin video válido"

                # Paso 3: Reunir contraseñas de ficha (CompucaliTV/Mega-MKV), .txt de carpeta, HTML y dominios
                nonlocal page_passwords_fetched
                if not page_passwords_fetched and ccv_post.url and not getattr(ccv_post, "passwords", None):
                    page_passwords_fetched = True
                    await _emit_stage("Buscando contraseña en la ficha...")
                    with contextlib.suppress(Exception):
                        scraped_pw = await (
                            fetch_mega_mkv_page_passwords(ccv_post.url)
                            if is_mmkv_source
                            else fetch_compucalitv_page_passwords(ccv_post.url)
                        )
                        if scraped_pw:
                            ccv_post.passwords = list(dict.fromkeys([*(ccv_post.passwords or []), *scraped_pw]))

                cand_passwords: list[str] = []
                seen_cands: set[str] = set()

                def _push_pw(val: str) -> None:
                    clean = (val or "").strip()
                    if clean and clean not in seen_cands:
                        seen_cands.add(clean)
                        cand_passwords.append(clean)

                for pw in getattr(ccv_post, "passwords", None) or []:
                    _push_pw(pw)
                for pw in folder_passwords:
                    _push_pw(pw)
                for pw in (MEGA_MKV_DEFAULT_ARCHIVE_PASSWORDS if is_mmkv_source else COMPUCALI_DEFAULT_ARCHIVE_PASSWORDS):
                    _push_pw(pw)
                post_host = (urlparse(ccv_post.url or "").hostname or "").strip().lower()
                if post_host:
                    _push_pw(post_host)
                    if not post_host.startswith("www."):
                        _push_pw(f"www.{post_host}")

                for pwd in cand_passwords:
                    if cancel_event.is_set():
                        raise JobCancelledError("Descarga cancelada durante descompresión.")
                    try:
                        await extract_archive(arc_path, ext_dir, bin_dir, password=pwd)
                        vid_out, vid_err = _pick_extracted_video()
                        if vid_out is not None:
                            _cleanup_all()
                            return vid_out, ""
                        last_arc_err = vid_err
                        _cleanup_all()
                        return None, last_arc_err
                    except JobCancelledError:
                        raise
                    except Exception as exc_pw:
                        last_arc_err = str(exc_pw)[:140]
                        shutil.rmtree(ext_dir, ignore_errors=True)
                        ext_dir.mkdir(parents=True, exist_ok=True)
                        continue

                # Paso 4: Si la API no tenía la clave y aún no revisamos HTML directo, intentar una última búsqueda en la página
                if not page_passwords_fetched and ccv_post.url:
                    page_passwords_fetched = True
                    await _emit_stage("Revisando página por si hay contraseña...")
                    with contextlib.suppress(Exception):
                        extra_scraped = await (
                            fetch_mega_mkv_page_passwords(ccv_post.url)
                            if is_mmkv_source
                            else fetch_compucalitv_page_passwords(ccv_post.url)
                        )
                        for pwd in extra_scraped:
                            if pwd in seen_cands:
                                continue
                            seen_cands.add(pwd)
                            try:
                                await extract_archive(arc_path, ext_dir, bin_dir, password=pwd)
                                vid_out, vid_err = _pick_extracted_video()
                                if vid_out is not None:
                                    _cleanup_all()
                                    return vid_out, ""
                            except JobCancelledError:
                                raise
                            except Exception as exc_pw2:
                                last_arc_err = str(exc_pw2)[:140]
                                shutil.rmtree(ext_dir, ignore_errors=True)
                                ext_dir.mkdir(parents=True, exist_ok=True)

                # Paso 5: Pedir contraseña en vivo al usuario por Telegram mientras el trabajo espera
                user_skipped_or_timeout = False
                if request_archive_password is not None and not cancel_event.is_set():
                    max_user_tries = 3
                    for attempt_idx in range(1, max_user_tries + 1):
                        if cancel_event.is_set():
                            raise JobCancelledError("Descarga cancelada mientras esperaba contraseña.")
                        await _emit_stage(f"Esperando contraseña en Telegram ({attempt_idx}/{max_user_tries})...")
                        user_pwd = await request_archive_password(
                            arc_path.name,
                            attempt_idx,
                            max_user_tries,
                            attempt_idx > 1,
                        )
                        if not user_pwd:
                            user_skipped_or_timeout = True
                            break
                        if user_pwd in seen_cands:
                            last_arc_err = "La contraseña ingresada ya había sido rechazada."
                            continue
                        seen_cands.add(user_pwd)
                        await _emit_stage("Probando contraseña ingresada...")
                        try:
                            await extract_archive(arc_path, ext_dir, bin_dir, password=user_pwd)
                            vid_out, vid_err = _pick_extracted_video()
                            if vid_out is not None:
                                _cleanup_all()
                                return vid_out, ""
                            last_arc_err = vid_err
                            _cleanup_all()
                            return None, last_arc_err
                        except JobCancelledError:
                            raise
                        except Exception as exc_upw:
                            last_arc_err = str(exc_upw)[:140]
                            shutil.rmtree(ext_dir, ignore_errors=True)
                            ext_dir.mkdir(parents=True, exist_ok=True)

                if last_arc_err:
                    logger.warning("Extracción fallida para %s: %s", arc_path.name, last_arc_err)
                _cleanup_all()
                if user_skipped_or_timeout:
                    return None, "contraseña requerida (omitida o tiempo agotado)"
                return None, "contraseña desconocida o incorrecta"

            async def _download_single_host_file(
                single_u: str,
                *,
                target_dir: Path | None = None,
                part_idx: int = 0,
                total_parts: int = 1,
                hint_override: str = "",
            ) -> Path:
                out_folder = target_dir or dest_dir
                out_folder.mkdir(parents=True, exist_ok=True)

                async def _scaled_prog(done_b: int, tot_b: int, spd_b: float) -> None:
                    if not on_progress:
                        return
                    if total_parts > 1 and tot_b > 0:
                        part_frac = min(1.0, max(0.0, done_b / float(tot_b)))
                        overall_pct = ((part_idx - 1) + part_frac) / float(total_parts)
                        pseudo_tot = max(tot_b * total_parts, 1)
                        await on_progress(int(overall_pct * pseudo_tot), pseudo_tot, spd_b)
                    else:
                        await on_progress(done_b, tot_b, spd_b)

                if is_mega_url(single_u):
                    safe_mega_u = _validate_external_url(single_u)
                    parsed_m = parse_mega_url(safe_mega_u)
                    if parsed_m.kind == "folder" and not parsed_m.sub_id:
                        listing = await probe_mega(safe_mega_u, bin_dir)
                        txt_nodes = [
                            nd for nd in listing.nodes
                            if str(getattr(nd, "name", "") or "").lower().endswith((".txt", ".nfo"))
                            and 0 < int(getattr(nd, "size", 0) or 0) <= 65536
                        ]
                        if txt_nodes:
                            with contextlib.suppress(Exception):
                                async with MegaClient(bin_dir=bin_dir) as txt_cli:
                                    for tnd in txt_nodes[:2]:
                                        tmp_txt = dest_dir / f"pw_{secrets.token_hex(2)}.txt"
                                        dl_txt = await txt_cli.download_node(tnd, tmp_txt, cancel_event, None)
                                        _add_folder_passwords_from_text(
                                            dl_txt.read_text(encoding="utf-8", errors="replace")
                                        )
                                        dl_txt.unlink(missing_ok=True)
                        if int(getattr(ccv_post, "episode_number", 0) or 0) <= 0:
                            mp_nodes = _find_folder_multipart_group(listing.nodes)
                            if len(mp_nodes) >= 2:
                                mp_dir = dest_dir / f"parts_{secrets.token_hex(3)}"
                                mp_dir.mkdir(parents=True, exist_ok=True)
                                part_paths: list[Path] = []
                                try:
                                    async with MegaClient(bin_dir=bin_dir) as cli:
                                        for idx_n, nd in enumerate(mp_nodes, 1):
                                            clean_n = "".join(
                                                c if c.isalnum() or c in " -_.()[]" else "_" for c in (nd.name or f"parte_{idx_n}.rar")
                                            ).strip(" .") or f"parte_{idx_n}.rar"
                                            async def _mp_prog(db: int, tb: int, sb: float, _i: int = idx_n) -> None:
                                                if not on_progress:
                                                    return
                                                if tb > 0:
                                                    p_f = min(1.0, max(0.0, db / float(tb)))
                                                    ov = ((_i - 1) + p_f) / float(len(mp_nodes))
                                                    ptot = max(tb * len(mp_nodes), 1)
                                                    await on_progress(int(ov * ptot), ptot, sb)
                                                else:
                                                    await on_progress(db, tb, sb)
                                            dl_nd = await cli.download_node(nd, mp_dir / clean_n, cancel_event, _mp_prog)
                                            part_paths.append(dl_nd)
                                    vid, arc_err = await _extract_ccv_archive_video(part_paths[0], cleanup_dir=mp_dir)
                                    if vid is None:
                                        raise RuntimeError(arc_err or "archivo comprimido multiparte sin video válido")
                                    return vid
                                except Exception:
                                    shutil.rmtree(mp_dir, ignore_errors=True)
                                    raise
                        matched_node = _match_ccv_folder_node(listing.nodes, ccv_post, filename_hint)
                        if matched_node is None:
                            raise RuntimeError("archivo no encontrado en carpeta de Mega")
                        clean_nd_name = "".join(
                            c if c.isalnum() or c in " -_.()[]" else "_" for c in (matched_node.name or "video.mkv")
                        ).strip(" .") or "video.mkv"
                        async with MegaClient(bin_dir=bin_dir) as cli:
                            return await cli.download_node(
                                matched_node, out_folder / clean_nd_name, cancel_event, _scaled_prog
                            )
                    return await download_mega_url(
                        safe_mega_u, out_folder, cancel_event, _scaled_prog, bin_dir
                    )

                target_host_u = single_u
                h_kind = identify_file_host(single_u)
                if h_kind in {"megaup", "gofile"} and (
                    "/folder/" in single_u.lower() or (h_kind == "gofile" and "/d/" in single_u.lower() and "#" not in single_u)
                ):
                    expanded = None
                    with contextlib.suppress(Exception):
                        expanded = await expand_host_folder(_validate_external_url(single_u), bin_dir)
                    if expanded and expanded.items:
                        txt_items = [
                            it for it in expanded.items
                            if str(getattr(it, "name", "") or "").lower().endswith((".txt", ".nfo"))
                            and int(getattr(it, "size", 0) or 0) <= 65536
                        ]
                        for tit in txt_items[:2]:
                            with contextlib.suppress(Exception):
                                tmp_txt = dest_dir / f"pw_{secrets.token_hex(2)}.txt"
                                dl_txt = await _download_host_with_recovery(
                                    tit.url,
                                    host_hint=identify_file_host(tit.url) or h_kind or "",
                                    cur_headers=extra_headers,
                                    cur_filename_hint=tmp_txt.name,
                                    dest_override=dest_dir,
                                    progress_cb=None,
                                )
                                _add_folder_passwords_from_text(
                                    dl_txt.read_text(encoding="utf-8", errors="replace")
                                )
                                dl_txt.unlink(missing_ok=True)
                    if expanded and expanded.items and len(expanded.items) > 1:
                        if int(getattr(ccv_post, "episode_number", 0) or 0) <= 0:
                            mp_items = _find_folder_multipart_group(expanded.items)
                            if len(mp_items) >= 2:
                                mp_dir = dest_dir / f"parts_{secrets.token_hex(3)}"
                                mp_dir.mkdir(parents=True, exist_ok=True)
                                part_paths = []
                                try:
                                    for idx_n, it in enumerate(mp_items, 1):
                                        await _emit_stage(
                                            f"Descargando {format_compucali_provider_label(h_kind)} · Parte {idx_n}/{len(mp_items)}"
                                        )

                                        async def _folder_mp_prog(db: int, tb: int, sb: float, _i: int = idx_n) -> None:
                                            if not on_progress:
                                                return
                                            if tb > 0:
                                                p_f = min(1.0, max(0.0, db / float(tb)))
                                                ov = ((_i - 1) + p_f) / float(len(mp_items))
                                                ptot = max(tb * len(mp_items), 1)
                                                await on_progress(int(ov * ptot), ptot, sb)
                                            else:
                                                await on_progress(db, tb, sb)

                                        p_dl = await _download_host_with_recovery(
                                            it.url,
                                            host_hint=identify_file_host(it.url) or h_kind or "",
                                            cur_headers=extra_headers,
                                            cur_filename_hint=it.name or f"parte_{idx_n}.rar",
                                            cur_expected_size=int(getattr(it, "size", 0) or 0),
                                            dest_override=mp_dir,
                                            progress_cb=_folder_mp_prog,
                                        )
                                        part_paths.append(p_dl)
                                    vid, arc_err = await _extract_ccv_archive_video(part_paths[0], cleanup_dir=mp_dir)
                                    if vid is None:
                                        raise RuntimeError(arc_err or "carpeta multiparte sin video válido")
                                    return vid
                                except Exception:
                                    shutil.rmtree(mp_dir, ignore_errors=True)
                                    raise
                        matched_it = _match_ccv_folder_node(expanded.items, ccv_post, filename_hint)
                        if matched_it is None:
                            raise RuntimeError(f"{format_compucali_provider_label(h_kind)} archivo no encontrado en carpeta")
                        target_host_u = matched_it.url
                        hint_override = hint_override or matched_it.name

                return await _download_host_with_recovery(
                    target_host_u,
                    host_hint=identify_file_host(target_host_u) or h_kind or "",
                    cur_headers=extra_headers,
                    cur_filename_hint=hint_override or filename_hint or "compucalitv.mkv",
                    dest_override=out_folder,
                    progress_cb=_scaled_prog if total_parts > 1 else on_progress,
                )

            async def _try_ccv_host(host_u: str) -> Path | None:
                norm_host_u = host_u.strip()
                if norm_host_u in broken_urls:
                    return None
                try:
                    group_urls = part_groups.get(norm_host_u, [host_u])
                    if any(g_u.strip() in broken_urls for g_u in group_urls):
                        return None
                    for g_u in group_urls:
                        attempted_urls.add(g_u.strip())

                    if len(group_urls) > 1:
                        parts_dir = dest_dir / f"parts_{secrets.token_hex(3)}"
                        shutil.rmtree(parts_dir, ignore_errors=True)
                        parts_dir.mkdir(parents=True, exist_ok=True)
                        part_files: list[Path] = []
                        try:
                            for idx_p, p_u in enumerate(group_urls, 1):
                                await _emit_stage(
                                    f"Descargando {_src_label(host_u)} · Parte {idx_p}/{len(group_urls)}"
                                )
                                p_name_hint = Path(unquote(urlparse(p_u).path)).name or f"parte_{idx_p}.rar"
                                part_p = await _download_single_host_file(
                                    p_u,
                                    target_dir=parts_dir,
                                    part_idx=idx_p,
                                    total_parts=len(group_urls),
                                    hint_override=p_name_hint,
                                )
                                head_b = part_p.read_bytes()[:96].lstrip().lower()
                                if head_b.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<?xml")):
                                    part_p.unlink(missing_ok=True)
                                    raise HtmlInsteadOfFileError(
                                        f"la parte {idx_p}/{len(group_urls)} devolvió HTML en lugar del archivo"
                                    )
                                part_files.append(part_p)
                            first_arc = next((p for p in part_files if is_archive_file(p)), part_files[0])
                            extracted_vid, arc_err = await _extract_ccv_archive_video(first_arc, cleanup_dir=parts_dir)
                            if extracted_vid is None:
                                msg_arc = f"{_src_label(host_u)} ({len(group_urls)} partes): {arc_err or 'archivo comprimido sin video válido'}"
                                ccv_errs.append(msg_arc)
                                host_embed_errs.append(msg_arc)
                            return extracted_vid
                        except Exception:
                            shutil.rmtree(parts_dir, ignore_errors=True)
                            raise

                    await _emit_stage(f"Probando servidor {_src_label(host_u)}...")
                    downloaded_p = await _download_single_host_file(host_u)
                    if downloaded_p is not None and is_archive_file(downloaded_p) and ccv_post.post_type in {"movies", "episodes"}:
                        extracted_vid, arc_err = await _extract_ccv_archive_video(downloaded_p)
                        if extracted_vid is None:
                            msg_arc = f"{_src_label(host_u)}: {arc_err or 'archivo comprimido sin video válido'}"
                            ccv_errs.append(msg_arc)
                            host_embed_errs.append(msg_arc)
                        return extracted_vid
                    return downloaded_p
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    err_cat, _ = classify_download_error(exc)
                    if err_cat == "not_found":
                        broken_urls.add(norm_host_u)
                        for g_u in part_groups.get(norm_host_u, [host_u]):
                            broken_urls.add(g_u.strip())
                        msg_h = f"{_src_label(host_u)}: archivo eliminado o no encontrado (404)"
                    else:
                        msg_h = f"{_src_label(host_u)}: {str(exc)[:100]}"
                    ccv_errs.append(msg_h)
                    host_embed_errs.append(msg_h)
                    return None

            async def _try_ccv_magnet(mag_u: str) -> Path | None:
                attempted_urls.add(mag_u.strip())
                try:
                    def _free_b() -> int:
                        return max(0, int(shutil.disk_usage(dest_dir).free) - 512 * 1024 * 1024)

                    tor_kw: dict[str, Any] = {"cancel_event": cancel_event}
                    try:
                        tor_sig = inspect.signature(download_torrent_or_magnet)
                        if has_direct_or_embed and "metadata_timeout_sec" in tor_sig.parameters:
                            tor_kw["metadata_timeout_sec"] = 35.0
                        if has_direct_or_embed and "stall_timeout_sec" in tor_sig.parameters:
                            tor_kw["stall_timeout_sec"] = 90.0
                    except Exception as sig_exc:
                        logger.warning("No se pudo inspeccionar firma de download_torrent_or_magnet: %s", sig_exc)

                    tor_res = await download_torrent_or_magnet(
                        mag_u,
                        dest_dir / "torrent_ccv",
                        _free_b,
                        **tor_kw,
                    )
                    if tor_res.files:
                        return tor_res.files[0]
                except JobCancelledError:
                    raise
                except Exception as exc:
                    msg_m = str(exc)[:100]
                    ccv_errs.append(msg_m)
                    magnet_errs.append(msg_m)
                return None

            max_hosts = 1 if pref_url else 10
            max_embeds = 1 if pref_url else 6
            max_magnets = 1 if (pref_url or has_direct_or_embed) else 2

            for h_u in host_urls[:max_hosts]:
                res = await _try_ccv_host(h_u)
                if res is not None:
                    return _apply_curated_filename(res, ccv_post.title, filename_hint)
            for e_u in embeds[:max_embeds]:
                attempted_urls.add(e_u.strip())
                await _emit_stage(f"Probando reproductor {_src_label(e_u)}...")
                res = await _try_ccv_embed(e_u)
                if res is not None:
                    return _apply_curated_filename(res, ccv_post.title, filename_hint)
            for mag_u in magnet_urls[:max_magnets]:
                await _emit_stage("Probando respaldo Magnet...")
                res = await _try_ccv_magnet(mag_u)
                if res is not None:
                    return _apply_curated_filename(res, ccv_post.title, filename_hint)

            if host_embed_errs:
                summary_err = " · ".join(host_embed_errs[:4])
                if magnet_errs:
                    summary_err += " (+ magnet sin semillas)"
                tail_ccv = summary_err[:320]
            elif ccv_errs:
                tail_ccv = ccv_errs[-1][:240]
            elif pref_prov and pref_prov != "auto":
                tail_ccv = f"sin fuentes en {format_compucali_provider_label(pref_prov)}"
            elif max_height:
                tail_ccv = f"sin fuentes disponibles en {max_height}p"
            else:
                tail_ccv = "sin fuentes disponibles"
            site_err_name = "Mega-MKV" if is_mmkv_source else "CompucaliTV"
            ccv_exc = RuntimeError(f"No se pudo descargar '{ccv_post.title}' desde {site_err_name} ({tail_ccv}).")
            ccv_exc.attempted_urls = sorted(attempted_urls)  # type: ignore[attr-defined]
            raise ccv_exc

    if is_animeyt_url(url):
        ayt_post = await fetch_animeyt_post(url)
        if ayt_post is not None:
            filename_hint = filename_hint or f"{ayt_post.title}.mp4"
            planned_candidates = plan_animeyt_download_candidates(
                ayt_post,
                max_height=max_height,
                audio_lang=audio_lang,
            )
            ytdlp_ayt = await asyncio.to_thread(ensure_ytdlp, bin_dir)
            ayt_errs: list[str] = []

            async def _try_ayt_sniff_target(target_u: str, referer_u: str) -> Path | None:
                try:
                    sniff_target = target_u
                    if (
                        is_mytsumi_url(sniff_target)
                        and "container.php" in urlparse(sniff_target).path.lower()
                        and "open=" not in sniff_target.lower()
                    ):
                        sep = "&" if "?" in sniff_target else "?"
                        sniff_target = f"{sniff_target}{sep}open=1"
                    inner = await sniff_web_media(sniff_target, bin_dir=bin_dir, timeout_sec=28.0)
                    inner_hdrs = {**extra_headers, **inner.headers}
                    if not any(k.lower() == "referer" for k in inner.headers):
                        inner_hdrs["Referer"] = referer_u
                    inner_ck = write_netscape_cookies(inner.cookies, dest_dir / "cookies_ayt.txt") if inner.cookies else None
                    sorted_inner = await _sort_candidates_by_resolution_and_size(
                        inner.media_urls, max_height=max_height, headers=inner_hdrs
                    )
                    non_audio = [u for u in sorted_inner if not _is_audio_only_hls_url(u)]
                    if non_audio:
                        sorted_inner = non_audio
                    failed_cdn_families: set[str] = set()
                    for m_u in sorted_inner[:4]:
                        m_u = _validate_external_url(m_u)
                        fam = _hls_cdn_family_key(m_u)
                        if fam and fam in failed_cdn_families:
                            continue
                        if ytdlp_ayt:
                            rc_m, f_m, err_m = await _run_ytdlp_download(
                                ytdlp_ayt,
                                m_u,
                                dest_dir,
                                cancel_event,
                                max_height,
                                inner_hdrs,
                                cookies_file=inner_ck,
                                on_progress=on_progress,
                                audio_lang=audio_lang,
                            )
                            if rc_m == 0 and f_m is not None:
                                return f_m
                            if err_m:
                                ayt_errs.append(err_m.splitlines()[-1][:120])
                        resolved_m = _validate_external_url(
                            await _resolve_hls_variant_for_height(m_u, inner_hdrs, max_height)
                        )
                        ff_m = await _ffmpeg_stream_copy_download(
                            resolved_m,
                            dest_dir / f"{Path(filename_hint).stem or 'anime'}.mp4",
                            inner_hdrs,
                            cancel_event,
                        )
                        if ff_m is not None:
                            return ff_m
                        if any(tok in resolved_m.lower() for tok in (".m3u8", "master.txt", "playlist")):
                            hls_m = await _curl_cffi_hls_download(
                                resolved_m,
                                dest_dir / f"{Path(filename_hint).stem or 'anime'}.mp4",
                                inner_hdrs,
                                cancel_event,
                                on_progress=on_progress,
                            )
                            if hls_m is not None:
                                return hls_m
                        if fam:
                            failed_cdn_families.add(fam)
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    ayt_errs.append(str(exc)[:120])
                return None

            async def _try_ayt_embed(embed_u: str) -> Path | None:
                if is_mega_url(embed_u):
                    mega_u = re.sub(r"/embed/", "/file/", embed_u, count=1)
                    try:
                        return await download_mega_url(
                            _validate_external_url(mega_u), dest_dir, cancel_event, on_progress, bin_dir
                        )
                    except (JobCancelledError, ValueError):
                        raise
                    except Exception as exc:
                        ayt_errs.append(str(exc)[:120])
                        return None
                emb_hdrs = {**extra_headers, "Referer": ayt_post.url}
                if is_direct_animeyt_player_url(embed_u, ayt_post):
                    try:
                        direct_u = _validate_external_url(embed_u)
                        ext_p = Path(urlparse(direct_u).path).suffix.lower()
                        if ext_p not in {".mp4", ".mkv", ".webm", ".mov", ".m4v"}:
                            ext_p = ".mp4"
                        out_fn = f"{Path(filename_hint).stem or 'animeyt'}{ext_p}"
                        out_p = await _stream_direct_http_or_curl(
                            direct_u, dest_dir / out_fn, emb_hdrs, cancel_event, 0, on_progress
                        )
                        if out_p is not None and out_p.is_file():
                            return out_p
                    except (JobCancelledError, ValueError):
                        raise
                    except Exception as exc:
                        ayt_errs.append(str(exc)[:120])
                if ytdlp_ayt:
                    for imp in (False, True) if has_curl_cffi() else (False,):
                        rc_e, f_e, err_e = await _run_ytdlp_download(
                            ytdlp_ayt,
                            embed_u,
                            dest_dir,
                            cancel_event,
                            max_height,
                            emb_hdrs,
                            impersonate=imp,
                            on_progress=on_progress,
                            audio_lang=audio_lang,
                        )
                        if rc_e == 0 and f_e is not None:
                            return f_e
                        if err_e:
                            ayt_errs.append(err_e.splitlines()[-1][:120])
                return await _try_ayt_sniff_target(embed_u, embed_u)

            broken_ayt_urls: set[str] = set()

            async def _try_ayt_host(host_u: str) -> Path | None:
                norm_hu = host_u.strip()
                if norm_hu in broken_ayt_urls or identify_file_host(norm_hu) == "1fichier":
                    return None
                try:
                    if is_mega_url(host_u):
                        return await download_mega_url(
                            _validate_external_url(host_u), dest_dir, cancel_event, on_progress, bin_dir
                        )
                    return await _download_host_with_recovery(
                        host_u,
                        host_hint=identify_file_host(host_u),
                        cur_headers=extra_headers,
                        cur_filename_hint=filename_hint or "animeyt.mkv",
                    )
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    if classify_download_error(exc)[0] == "not_found":
                        broken_ayt_urls.add(norm_hu)
                    ayt_errs.append(str(exc)[:120])
                    return None

            # Reordenar rachas consecutivas de hosts según salud de servidor manteniendo presupuesto de resolución
            ordered_candidates: list[tuple[str, str]] = []
            idx_c = 0
            while idx_c < len(planned_candidates):
                kind_c = planned_candidates[idx_c][0]
                if kind_c == "host":
                    host_chunk: list[str] = []
                    while idx_c < len(planned_candidates) and planned_candidates[idx_c][0] == "host":
                        host_chunk.append(planned_candidates[idx_c][1])
                        idx_c += 1
                    for sorted_hu in sort_urls_by_host_health(host_chunk):
                        ordered_candidates.append(("host", sorted_hu))
                else:
                    ordered_candidates.append(planned_candidates[idx_c])
                    idx_c += 1

            hosts_tried = 0
            embeds_tried = 0
            for cand_kind, cand_u in ordered_candidates:
                if cand_kind == "host":
                    if hosts_tried >= 6:
                        continue
                    hosts_tried += 1
                    res = await _try_ayt_host(cand_u)
                else:
                    if embeds_tried >= 6:
                        continue
                    embeds_tried += 1
                    res = await _try_ayt_embed(cand_u)
                if res is not None:
                    return _apply_curated_filename(res, ayt_post.title, filename_hint)

            # Rescate con Chromium directo sobre la página de AnimeYT si no hubo fuentes previas o todas fallaron
            page_sniff_res = await _try_ayt_sniff_target(ayt_post.url, ayt_post.url)
            if page_sniff_res is not None:
                return _apply_curated_filename(page_sniff_res, ayt_post.title, filename_hint)

            tail_ayt = ayt_errs[-1] if ayt_errs else "sin fuentes disponibles"
            raise RuntimeError(f"No se pudo descargar '{ayt_post.title}' desde AnimeYT ({tail_ayt}).")

    if is_animeflv_url(url) and fetch_animeflv_post is not None:
        afv_post = await fetch_animeflv_post(url)
        if afv_post is not None:
            if (
                afv_post.post_type == "anime"
                and afv_post.episodes
                and not afv_post.downloads
                and not afv_post.player_sources
            ):
                raise RuntimeError(
                    f"'{afv_post.title}' es un anime con {len(afv_post.episodes)} capítulo(s). "
                    "Envía el enlace en el chat o ábrelo desde /anime o /buscar para elegir episodio."
                )
            filename_hint = filename_hint or f"{afv_post.title}.mp4"
            excluded_afv = {str(u).strip() for u in (excluded_source_urls or []) if str(u).strip()}
            planned_afv = [
                (k, u)
                for k, u in plan_animeflv_download_candidates(
                    afv_post,
                    max_height=max_height,
                    audio_lang=audio_lang,
                )
                if u.strip() not in excluded_afv and identify_file_host(u) != "1fichier" and "1fichier." not in u.lower()
            ]
            ytdlp_afv = await asyncio.to_thread(ensure_ytdlp, bin_dir)
            afv_errs: list[str] = []
            broken_afv_urls: set[str] = set()

            async def _try_afv_sniff_target(target_u: str, referer_u: str) -> Path | None:
                try:
                    inner = await sniff_web_media(target_u, bin_dir=bin_dir, timeout_sec=28.0)
                    inner_hdrs = {**extra_headers, **inner.headers}
                    if not any(k.lower() == "referer" for k in inner.headers):
                        inner_hdrs["Referer"] = referer_u
                    inner_ck = write_netscape_cookies(inner.cookies, dest_dir / "cookies_afv.txt") if inner.cookies else None
                    sorted_inner = await _sort_candidates_by_resolution_and_size(
                        inner.media_urls, max_height=max_height, headers=inner_hdrs
                    )
                    non_audio = [u for u in sorted_inner if not _is_audio_only_hls_url(u)]
                    if non_audio:
                        sorted_inner = non_audio
                    failed_cdn_families: set[str] = set()
                    for m_u in sorted_inner[:4]:
                        m_u = _validate_external_url(m_u)
                        fam = _hls_cdn_family_key(m_u)
                        if fam and fam in failed_cdn_families:
                            continue
                        if ytdlp_afv:
                            rc_m, f_m, err_m = await _run_ytdlp_download(
                                ytdlp_afv,
                                m_u,
                                dest_dir,
                                cancel_event,
                                max_height,
                                inner_hdrs,
                                cookies_file=inner_ck,
                                on_progress=on_progress,
                                audio_lang=audio_lang,
                            )
                            if rc_m == 0 and f_m is not None:
                                return f_m
                            if err_m:
                                afv_errs.append(err_m.splitlines()[-1][:120])
                        resolved_m = _validate_external_url(
                            await _resolve_hls_variant_for_height(m_u, inner_hdrs, max_height)
                        )
                        ff_m = await _ffmpeg_stream_copy_download(
                            resolved_m,
                            dest_dir / f"{Path(filename_hint).stem or 'anime'}.mp4",
                            inner_hdrs,
                            cancel_event,
                        )
                        if ff_m is not None:
                            return ff_m
                        if any(tok in resolved_m.lower() for tok in (".m3u8", "master.txt", "playlist")):
                            hls_m = await _curl_cffi_hls_download(
                                resolved_m,
                                dest_dir / f"{Path(filename_hint).stem or 'anime'}.mp4",
                                inner_hdrs,
                                cancel_event,
                                on_progress=on_progress,
                            )
                            if hls_m is not None:
                                return hls_m
                        if fam:
                            failed_cdn_families.add(fam)
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    afv_errs.append(str(exc)[:120])
                return None

            async def _try_afv_host(host_u: str) -> Path | None:
                norm_hu = host_u.strip()
                if norm_hu in broken_afv_urls or identify_file_host(norm_hu) == "1fichier" or "1fichier." in norm_hu.lower():
                    return None
                try:
                    await _emit_stage(f"Probando servidor {format_compucali_provider_label('', host_u)}...")
                    if is_mega_url(host_u):
                        return await download_mega_url(
                            _validate_external_url(host_u), dest_dir, cancel_event, on_progress, bin_dir
                        )
                    return await _download_host_with_recovery(
                        host_u,
                        host_hint=identify_file_host(host_u),
                        cur_headers=extra_headers,
                        cur_filename_hint=filename_hint or "animeflv.mp4",
                    )
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    err_cat, _ = classify_download_error(exc)
                    if err_cat == "not_found":
                        broken_afv_urls.add(norm_hu)
                        afv_errs.append(
                            f"{format_compucali_provider_label('', host_u)}: archivo eliminado o no encontrado (404)"
                        )
                    else:
                        afv_errs.append(f"{format_compucali_provider_label('', host_u)}: {str(exc)[:100]}")
                    return None

            async def _try_afv_embed(embed_u: str) -> Path | None:
                if embed_u.strip() in broken_afv_urls or identify_file_host(embed_u) == "1fichier":
                    return None
                if is_mega_url(embed_u):
                    mega_u = re.sub(r"/embed/", "/file/", embed_u, count=1)
                    try:
                        return await download_mega_url(
                            _validate_external_url(mega_u), dest_dir, cancel_event, on_progress, bin_dir
                        )
                    except (JobCancelledError, ValueError):
                        raise
                    except Exception as exc:
                        if classify_download_error(exc)[0] == "not_found":
                            broken_afv_urls.add(embed_u.strip())
                        afv_errs.append(f"Mega: {str(exc)[:100]}")
                        return None
                emb_hdrs = {**extra_headers, "Referer": afv_post.url}
                if is_direct_animeflv_player_url(embed_u, afv_post):
                    try:
                        direct_u = _validate_external_url(embed_u)
                        ext_p = Path(urlparse(direct_u).path).suffix.lower()
                        if ext_p not in {".mp4", ".mkv", ".webm", ".mov", ".m4v"}:
                            ext_p = ".mp4"
                        out_fn = f"{Path(filename_hint).stem or 'animeflv'}{ext_p}"
                        out_p = await _stream_direct_http_or_curl(
                            direct_u, dest_dir / out_fn, emb_hdrs, cancel_event, 0, on_progress
                        )
                        if out_p is not None and out_p.is_file():
                            return out_p
                    except (JobCancelledError, ValueError):
                        raise
                    except Exception as exc:
                        if classify_download_error(exc)[0] == "not_found":
                            broken_afv_urls.add(embed_u.strip())
                        afv_errs.append(str(exc)[:120])
                if ytdlp_afv:
                    for imp in (False, True) if has_curl_cffi() else (False,):
                        rc_e, f_e, err_e = await _run_ytdlp_download(
                            ytdlp_afv,
                            embed_u,
                            dest_dir,
                            cancel_event,
                            max_height,
                            emb_hdrs,
                            impersonate=imp,
                            on_progress=on_progress,
                            audio_lang=audio_lang,
                        )
                        if rc_e == 0 and f_e is not None:
                            return f_e
                        if err_e:
                            low_ee = err_e.lower()
                            if "unsupported url" not in low_ee:
                                afv_errs.append(err_e.splitlines()[-1][:120])
                            if any(tok in low_ee for tok in ("404", "not found", "removed")):
                                broken_afv_urls.add(embed_u.strip())
                                break
                            if not imp and "unsupported url" in low_ee:
                                break
                return await _try_afv_sniff_target(embed_u, afv_post.url)

            hosts_tried = 0
            embeds_tried = 0
            for cand_kind, cand_u in planned_afv:
                if cand_kind == "host":
                    if hosts_tried >= 8:
                        continue
                    hosts_tried += 1
                    res = await _try_afv_host(cand_u)
                else:
                    if embeds_tried >= 6:
                        continue
                    embeds_tried += 1
                    await _emit_stage(f"Probando reproductor {format_compucali_provider_label('', cand_u)}...")
                    res = await _try_afv_embed(cand_u)
                if res is not None:
                    return _apply_curated_filename(res, afv_post.title, filename_hint)

            page_sniff_res = await _try_afv_sniff_target(afv_post.url, afv_post.url)
            if page_sniff_res is not None:
                return _apply_curated_filename(page_sniff_res, afv_post.title, filename_hint)

            tail_afv = afv_errs[-1] if afv_errs else "sin fuentes disponibles"
            raise RuntimeError(f"No se pudo descargar '{afv_post.title}' desde AnimeFLV ({tail_afv}).")

    if is_cuevana3w_url(url) and fetch_cuevana3w_post is not None:
        cv3_post = await fetch_cuevana3w_post(url)
        if cv3_post is None:
            raise Cuevana3wBlockedError(
                "No se pudo abrir la ficha en Cuevana3w (posible bloqueo Cloudflare / HTTP 403)."
            )
        if cv3_post is not None:
            if (
                cv3_post.post_type == "tvshows"
                and cv3_post.episodes
                and not cv3_post.player_sources
            ):
                raise RuntimeError(
                    f"'{cv3_post.title}' es una serie con {len(cv3_post.episodes)} episodio(s). "
                    "Envía el enlace en el chat o ábrelo desde /cuevana o /buscar para elegir episodio."
                )
            filename_hint = filename_hint or f"{cv3_post.title}.mp4"
            excluded_cv3 = {str(u).strip() for u in (excluded_source_urls or []) if str(u).strip()}
            planned_cv3 = [
                (k, u)
                for k, u in plan_cuevana3w_download_candidates(
                    cv3_post,
                    max_height=max_height,
                    audio_lang=audio_lang,
                )
                if u.strip() not in excluded_cv3
            ]
            pref_u = (preferred_source_url or "").strip()
            if pref_u and pref_u not in excluded_cv3:
                pref_kind = "host" if identify_file_host(pref_u) in {"mega", "pixeldrain", "gofile", "mediafire", "gdrive"} else "embed"
                planned_cv3 = [(pref_kind, pref_u)] + [(k, u) for k, u in planned_cv3 if u.strip() != pref_u]

            ytdlp_cv3 = await asyncio.to_thread(ensure_ytdlp, bin_dir)
            cv3_errs: list[str] = []
            attempted_cv3: list[str] = []

            async def _try_cv3_sniff(target_u: str, referer_u: str) -> Path | None:
                try:
                    inner = await sniff_web_media(target_u, bin_dir=bin_dir, timeout_sec=30.0)
                    inner_hdrs = {**extra_headers, **inner.headers}
                    if not any(k.lower() == "referer" for k in inner.headers):
                        inner_hdrs["Referer"] = referer_u
                    inner_ck = write_netscape_cookies(inner.cookies, dest_dir / "cookies_cv3.txt") if inner.cookies else None
                    sorted_inner = await _sort_candidates_by_resolution_and_size(
                        inner.media_urls, max_height=max_height, headers=inner_hdrs
                    )
                    non_audio = [u for u in sorted_inner if not _is_audio_only_hls_url(u)]
                    if non_audio:
                        sorted_inner = non_audio
                    for m_u in sorted_inner[:4]:
                        m_u = _validate_external_url(m_u)
                        if ytdlp_cv3:
                            rc_m, f_m, err_m = await _run_ytdlp_download(
                                ytdlp_cv3,
                                m_u,
                                dest_dir,
                                cancel_event,
                                max_height,
                                inner_hdrs,
                                cookies_file=inner_ck,
                                on_progress=on_progress,
                                audio_lang=audio_lang,
                            )
                            if rc_m == 0 and f_m is not None:
                                return f_m
                            if err_m:
                                cv3_errs.append(err_m.splitlines()[-1][:120])
                        resolved_m = _validate_external_url(
                            await _resolve_hls_variant_for_height(m_u, inner_hdrs, max_height)
                        )
                        ff_m = await _ffmpeg_stream_copy_download(
                            resolved_m,
                            dest_dir / f"{Path(filename_hint).stem or 'cuevana3w'}.mp4",
                            inner_hdrs,
                            cancel_event,
                        )
                        if ff_m is not None:
                            return ff_m
                        if any(tok in resolved_m.lower() for tok in (".m3u8", "master.txt", "playlist")):
                            hls_m = await _curl_cffi_hls_download(
                                resolved_m,
                                dest_dir / f"{Path(filename_hint).stem or 'cuevana3w'}.mp4",
                                inner_hdrs,
                                cancel_event,
                                on_progress=on_progress,
                            )
                            if hls_m is not None:
                                return hls_m
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc:
                    cv3_errs.append(str(exc)[:120])
                return None

            for cand_kind, cand_u in planned_cv3[:8]:
                attempted_cv3.append(cand_u)
                srv_lbl = format_compucali_provider_label("", cand_u)
                await _emit_stage(f"Probando servidor {srv_lbl} (Cuevana3w)...")
                if cand_kind == "host":
                    try:
                        if is_mega_url(cand_u):
                            res = await download_mega_url(
                                _validate_external_url(cand_u), dest_dir, cancel_event, on_progress, bin_dir
                            )
                        else:
                            res = await _download_host_with_recovery(
                                cand_u,
                                host_hint=identify_file_host(cand_u),
                                cur_headers={**extra_headers, "Referer": cv3_post.url},
                                cur_filename_hint=filename_hint,
                            )
                        if res is not None:
                            return _apply_curated_filename(res, cv3_post.title, filename_hint)
                    except (JobCancelledError, ValueError):
                        raise
                    except Exception as exc:
                        cv3_errs.append(f"{srv_lbl}: {str(exc)[:100]}")
                        continue
                else:
                    emb_hdrs = {**extra_headers, "Referer": cv3_post.url}
                    if ytdlp_cv3:
                        for imp in (False, True) if has_curl_cffi() else (False,):
                            rc_e, f_e, err_e = await _run_ytdlp_download(
                                ytdlp_cv3,
                                cand_u,
                                dest_dir,
                                cancel_event,
                                max_height,
                                emb_hdrs,
                                impersonate=imp,
                                on_progress=on_progress,
                                audio_lang=audio_lang,
                            )
                            if rc_e == 0 and f_e is not None:
                                return _apply_curated_filename(f_e, cv3_post.title, filename_hint)
                            if err_e:
                                low_ee = err_e.lower()
                                if "unsupported url" not in low_ee:
                                    cv3_errs.append(err_e.splitlines()[-1][:120])
                                if not imp and "unsupported url" in low_ee:
                                    break
                    res_s = await _try_cv3_sniff(cand_u, cv3_post.url)
                    if res_s is not None:
                        return _apply_curated_filename(res_s, cv3_post.title, filename_hint)

            res_page = await _try_cv3_sniff(cv3_post.url, cv3_post.url)
            if res_page is not None:
                return _apply_curated_filename(res_page, cv3_post.title, filename_hint)

            tail_cv3 = cv3_errs[-1] if cv3_errs else "sin reproductores accesibles"
            err_obj = RuntimeError(f"No se pudo descargar '{cv3_post.title}' desde Cuevana3w ({tail_cv3}).")
            setattr(err_obj, "attempted_urls", attempted_cv3)
            raise err_obj

    if is_apk_store_url(url):
        await _emit_stage("Resolviendo paquete APK/XAPK en la tienda...")
        clean_hint = filename_hint.strip() if filename_hint else ""
        hint_has_apk_ext = clean_hint.lower().endswith((".apk", ".xapk", ".apkm", ".apks"))
        apk_target = await resolve_apk_download_target(
            url,
            title="" if hint_has_apk_ext else clean_hint,
            bin_dir=bin_dir,
        )
        resolved_ext = f".{(apk_target.package_type or 'apk').strip('.').lower()}"
        if resolved_ext not in {".apk", ".xapk", ".apkm", ".apks"}:
            resolved_ext = ".apk"
        if hint_has_apk_ext:
            base_hint = Path(clean_hint).stem
            safe_base = "".join(c if (c.isalnum() or c in " -_.()[]") else "_" for c in base_hint).strip(" .")
            apk_fname = f"{safe_base or 'app'}{resolved_ext}"
        else:
            apk_fname = apk_target.filename or f"aplicacion{resolved_ext}"

        dl_headers = {**extra_headers, **(apk_target.headers or {})}
        if apk_target.cookies and "Cookie" not in dl_headers and "cookie" not in dl_headers:
            c_pairs = [
                f"{c['name']}={c['value']}"
                for c in apk_target.cookies
                if c.get("name") and c.get("value")
            ]
            if c_pairs:
                dl_headers["Cookie"] = "; ".join(c_pairs)

        out_apk = dest_dir / apk_fname
        await _emit_stage(f"Descargando {apk_target.package_type or 'APK'}...")
        try:
            out_apk = await _stream_direct_http_or_curl(
                apk_target.download_url,
                out_apk,
                dl_headers,
                cancel_event,
                expected_size=int(apk_target.size_bytes or 0),
                on_progress=on_progress,
            )
        except (JobCancelledError, ValueError):
            raise
        except Exception as apk_dl_exc:
            # Si falló por bloqueo/HTML y Chromium está disponible, intentar descarga directa en navegador
            if is_playwright_available():
                try:
                    from core.gofile_browser import download_via_browser_click

                    pw_out = await download_via_browser_click(
                        apk_target.download_url,
                        dest_dir,
                        bin_dir=bin_dir,
                        cancel_event=cancel_event,
                    )
                    if pw_out.is_file() and pw_out.stat().st_size > 0:
                        if pw_out.name != apk_fname and pw_out.suffix.lower() in {".apk", ".xapk", ".apkm", ".apks"}:
                            target_pw = dest_dir / f"{Path(apk_fname).stem}{pw_out.suffix.lower()}"
                            pw_out.replace(target_pw)
                            out_apk = target_pw
                        else:
                            out_apk = pw_out
                    else:
                        raise apk_dl_exc
                except (JobCancelledError, ValueError):
                    raise
                except Exception:
                    raise apk_dl_exc
            else:
                raise

        if not out_apk.is_file() or out_apk.stat().st_size <= 0:
            raise RuntimeError("La descarga del paquete APK terminó vacía.")
        with out_apk.open("rb") as _fp:
            _head = _fp.read(128)
        if _looks_like_html_bytes(_head):
            out_apk.unlink(missing_ok=True)
            raise HtmlInsteadOfFileError(
                "La tienda devolvió una página HTML/antivirus en lugar del binario .apk/.xapk."
            )
        if not _head.startswith(b"PK"):
            out_apk.unlink(missing_ok=True)
            raise RuntimeError(
                "El archivo descargado no tiene firma ZIP/APK válida (posible bloqueo temporal de la tienda)."
            )
        return out_apk

    if (is_gamezfull_url(url) and fetch_gamezfull_post is not None) or (is_dodi_url(url) and fetch_dodi_post is not None):
        is_dodi_site = is_dodi_url(url)
        pc_site_name = "DODI Repacks" if is_dodi_site else "Gamezfull"
        pc_default_pws = DODI_DEFAULT_PASSWORDS if is_dodi_site else GAMEZFULL_DEFAULT_PASSWORDS
        _pc_fn_builder = build_dodi_filename if is_dodi_site else build_gamezfull_filename
        gz_post = await (fetch_dodi_post(url) if is_dodi_site else fetch_gamezfull_post(url))
        if gz_post is not None:
            filename_hint = filename_hint or _pc_fn_builder(
                gz_post.title,
                release_tag=gz_post.release_tag,
                ext=".rar",
            )
            excluded_gz = {str(u).strip() for u in (excluded_source_urls or []) if str(u).strip()}
            gz_options = list(gz_post.downloads or [])
            pref_gz = (preferred_source_url or "").strip()
            pref_gz_prov = (preferred_provider or "").strip().lower()
            if pref_gz:
                matched_opts = [
                    opt
                    for opt in gz_options
                    if opt.option_id == pref_gz or any(u.strip() == pref_gz for u in opt.urls)
                ]
                if matched_opts:
                    gz_options = matched_opts
            elif pref_gz_prov and pref_gz_prov != "auto":
                matched_opts = [
                    opt
                    for opt in gz_options
                    if pref_gz_prov == (opt.provider or "").lower()
                    or pref_gz_prov == (opt.kind or "").lower()
                ]
                if matched_opts:
                    gz_options = matched_opts

            gz_options = [
                opt for opt in gz_options if opt.urls and not any(u.strip() in excluded_gz for u in opt.urls)
            ]

            def _apply_gz_filename(res_path: Path) -> Path:
                ext_real = res_path.suffix.lower() or Path(filename_hint).suffix.lower() or ".rar"
                target_name = _pc_fn_builder(
                    gz_post.title,
                    release_tag=gz_post.release_tag,
                    ext=ext_real,
                )
                target_path = dest_dir / target_name
                if res_path.resolve() != target_path.resolve():
                    try:
                        if target_path.exists():
                            target_path.unlink()
                        shutil.move(str(res_path), str(target_path))
                        return target_path
                    except OSError:
                        return res_path
                return res_path

            async def _extract_gamezfull_archive(
                arc_path: Path,
                cleanup_dir: Path | None = None,
                extra_files: list[Path] | None = None,
            ) -> tuple[Path | None, str]:
                await _emit_stage("Descomprimiendo juego PC...")
                ext_dir = dest_dir / f"gz_ext_{secrets.token_hex(3)}"
                shutil.rmtree(ext_dir, ignore_errors=True)
                ext_dir.mkdir(parents=True, exist_ok=True)
                extra_pws: list[str] = []

                def _cleanup_gz() -> None:
                    shutil.rmtree(ext_dir, ignore_errors=True)
                    with contextlib.suppress(OSError):
                        arc_path.unlink(missing_ok=True)
                    if cleanup_dir is not None:
                        shutil.rmtree(cleanup_dir, ignore_errors=True)

                def _collect_extracted_game() -> tuple[Path | None, str]:
                    all_files = [p for p in ext_dir.rglob("*") if p.is_file() and p.stat().st_size > 0]
                    if not all_files:
                        return None, "archivo comprimido vacío"
                    for txt_p in all_files:
                        if txt_p.suffix.lower() in {".txt", ".nfo"} and txt_p.stat().st_size <= 65536:
                            with contextlib.suppress(OSError):
                                for c_pw in extract_archive_passwords_from_text(
                                    txt_p.read_text(encoding="utf-8", errors="replace")
                                ):
                                    if c_pw not in extra_pws:
                                        extra_pws.append(c_pw)
                    meaningful = [
                        p
                        for p in all_files
                        if p.suffix.lower() not in {".txt", ".nfo", ".url", ".html", ".htm"}
                        and "readme" not in p.name.lower()
                        and "leeme" not in p.name.lower()
                    ]
                    target_files = meaningful or all_files
                    if len(target_files) == 1:
                        only_f = target_files[0]
                        out_f = dest_dir / only_f.name
                        shutil.move(str(only_f), str(out_f))
                        return out_f, ""
                    iso_files = [p for p in target_files if p.suffix.lower() in {".iso", ".img"}]
                    if len(iso_files) == 1 and len(target_files) <= 3:
                        only_iso = iso_files[0]
                        out_f = dest_dir / only_iso.name
                        shutil.move(str(only_iso), str(out_f))
                        return out_f, ""
                    bundle_name = _pc_fn_builder(
                        gz_post.title,
                        release_tag=gz_post.release_tag,
                        ext=".zip",
                    )
                    bundle_path = dest_dir / bundle_name
                    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_STORED) as zf:
                        for f_item in all_files:
                            arcname = f_item.relative_to(ext_dir).as_posix()
                            zf.write(f_item, arcname=arcname)
                    return bundle_path, ""

                cand_pws: list[str] = []
                seen_gz_pw: set[str] = set()
                for pw in [*(gz_post.passwords or []), *pc_default_pws]:
                    cpw = (pw or "").strip()
                    if cpw and cpw.lower() not in seen_gz_pw:
                        seen_gz_pw.add(cpw.lower())
                        cand_pws.append(cpw)

                last_err = ""
                for pw_try in [None, *cand_pws]:
                    if cancel_event.is_set():
                        raise JobCancelledError("Descarga cancelada durante descompresión.")
                    try:
                        await extract_archive(arc_path, ext_dir, bin_dir, password=pw_try)
                        for extra_f in extra_files or ():
                            if not extra_f.exists() or extra_f == arc_path:
                                continue
                            if is_archive_file(extra_f):
                                sub_ext = ext_dir / (extra_f.stem[:40] or "extra")
                                sub_ext.mkdir(parents=True, exist_ok=True)
                                with contextlib.suppress(Exception):
                                    await extract_archive(extra_f, sub_ext, bin_dir, password=pw_try)
                            else:
                                with contextlib.suppress(OSError):
                                    shutil.copy2(str(extra_f), str(ext_dir / extra_f.name))
                        out_game, collect_err = _collect_extracted_game()
                        if out_game is not None:
                            _cleanup_gz()
                            return out_game, ""
                        last_err = collect_err
                        break
                    except JobCancelledError:
                        raise
                    except Exception as exc_ext:
                        last_err = str(exc_ext)[:140]
                        shutil.rmtree(ext_dir, ignore_errors=True)
                        ext_dir.mkdir(parents=True, exist_ok=True)
                        if pw_try is None:
                            st_arc = await probe_archive_status(arc_path, bin_dir, password=None)
                            if st_arc.status == "html":
                                _cleanup_gz()
                                raise HtmlInsteadOfFileError(st_arc.detail)
                            if st_arc.status in {"missing_volume", "corrupt"}:
                                _cleanup_gz()
                                return None, st_arc.detail or last_err
                            if st_arc.status not in {"needs_password", "wrong_password"} and not any(
                                t in last_err.lower() for t in ("contraseña", "password", "encrypted", "headers error")
                            ):
                                break

                if request_archive_password is not None and not cancel_event.is_set() and any(
                    t in last_err.lower() for t in ("contraseña", "password", "encrypted", "headers error")
                ):
                    for attempt_idx in range(1, 4):
                        await _emit_stage(f"Esperando contraseña RAR en Telegram ({attempt_idx}/3)...")
                        user_pw = await request_archive_password(arc_path.name, attempt_idx, 3, attempt_idx > 1)
                        if not user_pw:
                            break
                        try:
                            await extract_archive(arc_path, ext_dir, bin_dir, password=user_pw)
                            out_game, collect_err = _collect_extracted_game()
                            if out_game is not None:
                                _cleanup_gz()
                                return out_game, ""
                            last_err = collect_err
                            break
                        except JobCancelledError:
                            raise
                        except Exception as exc_upw:
                            last_err = str(exc_upw)[:140]
                            shutil.rmtree(ext_dir, ignore_errors=True)
                            ext_dir.mkdir(parents=True, exist_ok=True)

                shutil.rmtree(ext_dir, ignore_errors=True)
                return None, last_err or "no se pudo extraer el archivo del juego"

            gz_errs: list[str] = []
            for opt in gz_options[:12]:
                if cancel_event.is_set():
                    raise JobCancelledError("Descarga cancelada por el usuario.")
                try:
                    if opt.kind == "torrent":
                        await _emit_stage(f"Descargando torrent ({opt.label})...")

                        def _free_gz_b() -> int:
                            return max(0, int(shutil.disk_usage(dest_dir).free) - 512 * 1024 * 1024)

                        tor_res = await download_torrent_or_magnet(
                            opt.urls[0],
                            dest_dir / f"gz_tor_{secrets.token_hex(2)}",
                            _free_gz_b,
                            cancel_event=cancel_event,
                        )
                        tor_files = [Path(f) for f in (tor_res.files or []) if Path(f).is_file()]
                        if not tor_files:
                            raise RuntimeError("el torrent no descargó archivos")
                        if len(tor_files) == 1:
                            only_tf = tor_files[0]
                            if is_archive_file(only_tf):
                                ext_tf, _ = await _extract_gamezfull_archive(only_tf)
                                if ext_tf is not None:
                                    return _apply_gz_filename(ext_tf)
                            return _apply_gz_filename(only_tf)
                        # Múltiples archivos en torrent: empaquetar rápido sin recompresión si no es RAR multiparte
                        arc_first = next((p for p in tor_files if is_archive_file(p)), None)
                        if arc_first is not None:
                            ext_tf, _ = await _extract_gamezfull_archive(arc_first)
                            if ext_tf is not None:
                                return _apply_gz_filename(ext_tf)
                        bundle_t = dest_dir / _pc_fn_builder(
                            gz_post.title, release_tag=gz_post.release_tag, ext=".zip"
                        )
                        with zipfile.ZipFile(bundle_t, "w", compression=zipfile.ZIP_STORED) as zf:
                            for tf in tor_files:
                                zf.write(tf, arcname=tf.name)
                        return bundle_t

                    if len(opt.urls) > 1:
                        parts_dir = dest_dir / f"gz_parts_{secrets.token_hex(3)}"
                        shutil.rmtree(parts_dir, ignore_errors=True)
                        parts_dir.mkdir(parents=True, exist_ok=True)
                        part_files: list[Path] = []
                        try:
                            total_p = len(opt.urls)
                            for idx_p, part_u in enumerate(opt.urls, 1):
                                await _emit_stage(f"Descargando {opt.provider.upper()} · Parte {idx_p}/{total_p}")

                                async def _gz_part_prog(db: int, tb: int, sb: float, _i: int = idx_p, _n: int = total_p) -> None:
                                    if not on_progress:
                                        return
                                    if tb > 0:
                                        pf = min(1.0, max(0.0, db / float(tb)))
                                        ov = ((_i - 1) + pf) / float(_n)
                                        ptot = max(tb * _n, 1)
                                        await on_progress(int(ov * ptot), ptot, sb)
                                    else:
                                        await on_progress(db, tb, sb)

                                raw_path_parts = [seg for seg in urlparse(part_u).path.split("/") if seg]
                                if raw_path_parts and raw_path_parts[-1].lower() == "file" and len(raw_path_parts) >= 2:
                                    raw_p_name = unquote(raw_path_parts[-2])
                                elif raw_path_parts:
                                    raw_p_name = unquote(raw_path_parts[-1])
                                else:
                                    raw_p_name = ""
                                p_hint = raw_p_name if "." in raw_p_name else f"parte_{idx_p:02d}.rar"
                                if is_mega_url(part_u):
                                    p_dl = await download_mega_url(
                                        _validate_external_url(part_u),
                                        parts_dir,
                                        cancel_event,
                                        _gz_part_prog,
                                        bin_dir,
                                    )
                                else:
                                    p_dl = await _download_host_with_recovery(
                                        part_u,
                                        host_hint=identify_file_host(part_u),
                                        cur_headers=extra_headers,
                                        cur_filename_hint=p_hint,
                                        dest_override=parts_dir,
                                        progress_cb=_gz_part_prog,
                                    )
                                head_b = p_dl.read_bytes()[:96].lstrip().lower()
                                if _looks_like_html_bytes(head_b):
                                    p_dl.unlink(missing_ok=True)
                                    raise HtmlInsteadOfFileError(f"la parte {idx_p}/{total_p} devolvió HTML")
                                part_files.append(p_dl)
                            def _arc_priority(p: Path) -> tuple[int, int, str]:
                                low_n = p.name.lower()
                                is_vol1 = 0 if re.search(r"(?:\.part0*1(?:\.rar|\.exe)?|\.001|\.r00)$", low_n) else 1
                                is_aux = 1 if re.search(r"(?:^|[\W_])(crack|fix|parche|patch|trainer)(?:$|[\W_])", low_n) else 0
                                return (is_aux, is_vol1, low_n)

                            part_files.sort(key=_arc_priority)
                            first_arc = next((p for p in part_files if is_archive_file(p)), part_files[0])
                            main_base = re.sub(r"(?:\.part0*\d+|\.\d{3}|\.r\d{2})$", "", first_arc.stem, flags=re.IGNORECASE).lower()
                            extra_arcs = [
                                p
                                for p in part_files
                                if p != first_arc
                                and re.sub(r"(?:\.part0*\d+|\.\d{3}|\.r\d{2})$", "", p.stem, flags=re.IGNORECASE).lower() != main_base
                                and (
                                    not is_archive_file(p)
                                    or not re.search(r"(?:\.part0*\d+|\.\d{3}|\.r\d{2})$", p.name, re.IGNORECASE)
                                )
                            ]
                            ext_out, ext_err = await _extract_gamezfull_archive(
                                first_arc,
                                cleanup_dir=parts_dir,
                                extra_files=extra_arcs or None,
                            )
                            if ext_out is not None:
                                return _apply_gz_filename(ext_out)
                            raise RuntimeError(ext_err or "no se pudo descomprimir el juego multiparte")
                        except Exception:
                            shutil.rmtree(parts_dir, ignore_errors=True)
                            raise

                    single_u = opt.urls[0]
                    await _emit_stage(f"Descargando {opt.label}...")
                    if is_mega_url(single_u):
                        dl_single = await download_mega_url(
                            _validate_external_url(single_u),
                            dest_dir,
                            cancel_event,
                            on_progress,
                            bin_dir,
                        )
                    else:
                        dl_single = await _download_host_with_recovery(
                            single_u,
                            host_hint=identify_file_host(single_u),
                            cur_headers=extra_headers,
                            cur_filename_hint=filename_hint,
                        )
                    if is_archive_file(dl_single):
                        ext_single, _ = await _extract_gamezfull_archive(dl_single)
                        if ext_single is not None:
                            return _apply_gz_filename(ext_single)
                    return _apply_gz_filename(dl_single)
                except (JobCancelledError, ValueError):
                    raise
                except Exception as exc_opt:
                    gz_errs.append(f"{opt.label}: {str(exc_opt)[:100]}")
                    continue

            tail_gz = " · ".join(gz_errs[:3]) if gz_errs else "sin servidores disponibles"
            raise RuntimeError(f"No se pudo descargar '{gz_post.title}' desde {pc_site_name} ({tail_gz}).")

    orig_url = url
    host = identify_file_host(url)
    host_expected_size = 0
    caller_cookie = str((headers or {}).get("Cookie") or "")
    ext_res_init = None
    if host:
        try:
            ext_res_init = await resolve_host_link(url)
        except BrowserDownloadRequiredError:
            from core.gofile_browser import download_via_browser_click

            return await download_via_browser_click(
                orig_url,
                dest_dir,
                bin_dir=bin_dir,
                cancel_event=cancel_event,
            )
        except HostLinkError as hl_exc:
            low_hl = str(hl_exc).lower()
            if (
                host == "gofile"
                and "/d/" in orig_url.lower()
                and any(t in low_hl for t in ("429", "rate", "too many", "vacía", "token", "autenticación"))
                and "contraseña" not in low_hl
                and "no encontrada" not in low_hl
            ):
                from core.gofile_browser import download_gofile_via_browser

                out_fallback = dest_dir / (
                    "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in (filename_hint or "gofile_video.mp4")).strip(" .")
                    or "gofile_video.mp4"
                )
                return await download_gofile_via_browser(
                    orig_url,
                    out_fallback,
                    bin_dir=bin_dir,
                    cancel_event=cancel_event,
                    on_progress=on_progress,
                )
            raise
        if ext_res_init:
            url = _validate_external_url(ext_res_init.direct_url)
            filename_hint = ext_res_init.filename or filename_hint
            host_expected_size = int(ext_res_init.size_bytes or 0)
            if (
                host == "gofile"
                and url == orig_url
                and "accounttoken=" in caller_cookie.lower()
            ):
                for hk, hv in ext_res_init.headers.items():
                    if hk.lower() != "cookie":
                        extra_headers[hk] = hv
            else:
                extra_headers.update(ext_res_init.headers)

    safe_name = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in (filename_hint or "download.mp4")).strip(" .") or "download.mp4"
    cookies_file = write_netscape_cookies(cookies or [], dest_dir / "cookies.txt") if cookies else None

    if host == "gofile":
        is_direct, expected_size, head_name = True, host_expected_size, filename_hint
    else:
        is_direct, expected_size, head_name = await _head_direct_url(url, extra_headers)
    if is_direct or host or is_non_video_file(filename_hint or head_name, url):
        return await _download_host_with_recovery(
            orig_url,
            host_hint=host,
            resolved_init=ext_res_init,
            cur_headers=extra_headers,
            cur_filename_hint=filename_hint or head_name,
            cur_expected_size=expected_size or host_expected_size,
        )

    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    last_err = ""
    if ytdlp:
        rc, file_out, err_log = await _run_ytdlp_download(
            ytdlp,
            url,
            dest_dir,
            cancel_event,
            max_height,
            extra_headers,
            cookies_file=cookies_file,
            impersonate=False,
            on_progress=on_progress,
            audio_lang=audio_lang,
            audio_only=audio_only,
        )
        if rc == 0 and file_out is not None:
            return file_out
        last_err = err_log

        # Reintento 2: yt-dlp con TLS browser impersonation (curl-cffi) ante HTTP 403
        if await asyncio.to_thread(ensure_curl_cffi, bin_dir):
            logger.info("Reintentando descarga yt-dlp con --impersonate chrome para %s...", url[:80])
            rc_imp, file_imp, err_imp = await _run_ytdlp_download(
                ytdlp,
                url,
                dest_dir,
                cancel_event,
                max_height,
                extra_headers,
                cookies_file=cookies_file,
                impersonate=True,
                on_progress=on_progress,
                audio_lang=audio_lang,
                audio_only=audio_only,
            )
            if rc_imp == 0 and file_imp is not None:
                return file_imp
            if err_imp and "no such option" not in err_imp.lower():
                last_err = err_imp

    # Reintento 3: Rescate obligatorio con Playwright Chromium + Multi-Embed + Cookies + FFmpeg fallback
    logger.info("Activando rescate Playwright Chromium para %s...", url[:80])
    sniff = await sniff_web_media(url, bin_dir=bin_dir)
    merged_headers = {**extra_headers, **sniff.headers}
    rescued_cookies = write_netscape_cookies(sniff.cookies, dest_dir / "cookies.txt") or cookies_file

    async def _try_download_candidate(
        cand: str,
        cand_headers: dict[str, str],
        cand_cookies: Path | None,
        allow_ffmpeg_any: bool = False,
    ) -> Path | None:
        nonlocal last_err
        cand = _validate_external_url(cand)
        low = cand.lower()
        if any(ext in low for ext in (".mp4", ".webm")) and ".m3u8" not in low:
            try:
                cand_name = safe_name if safe_name.endswith((".mp4", ".webm")) else f"{Path(safe_name).stem}.mp4"
                return await _stream_direct_http_or_curl(
                    cand, dest_dir / cand_name, cand_headers, cancel_event, 0, on_progress
                )
            except (JobCancelledError, ValueError):
                raise
            except Exception as exc:
                logger.debug("Descarga directa Playwright falló en %s: %s", cand[:60], exc)

        if ytdlp:
            rc_pw, file_pw, err_pw = await _run_ytdlp_download(
                ytdlp,
                cand,
                dest_dir,
                cancel_event,
                max_height,
                cand_headers,
                cookies_file=cand_cookies,
                impersonate=False,
                on_progress=on_progress,
                audio_lang=audio_lang,
                audio_only=audio_only,
            )
            if rc_pw == 0 and file_pw is not None:
                return file_pw
            last_err = err_pw or last_err

            if has_curl_cffi():
                rc_pw2, file_pw2, err_pw2 = await _run_ytdlp_download(
                    ytdlp,
                    cand,
                    dest_dir,
                    cancel_event,
                    max_height,
                    cand_headers,
                    cookies_file=cand_cookies,
                    impersonate=True,
                    on_progress=on_progress,
                    audio_lang=audio_lang,
                    audio_only=audio_only,
                )
                if rc_pw2 == 0 and file_pw2 is not None:
                    return file_pw2
                if err_pw2 and "no such option" not in err_pw2.lower():
                    last_err = err_pw2

        if allow_ffmpeg_any or any(ext in low for ext in (".m3u8", ".mpd", ".mp4", ".webm", "master.txt", "playlist")):
            resolved_stream = _validate_external_url(
                await _resolve_hls_variant_for_height(cand, cand_headers, max_height)
            )
            ff_out = await _ffmpeg_stream_copy_download(
                resolved_stream, dest_dir / f"{Path(safe_name).stem}.mp4", cand_headers, cancel_event
            )
            if ff_out is not None:
                return ff_out
        return None

    sorted_media = await _sort_candidates_by_resolution_and_size(
        sniff.media_urls,
        max_height=max_height,
        headers=merged_headers,
    )
    for cand in sorted_media[:6]:
        res = await _try_download_candidate(cand, merged_headers, rescued_cookies, allow_ffmpeg_any=True)
        if res is not None:
            return res

    # Si no hubo stream directo o fallaron, probar cada iframe/embed de servidor (con 2o salto si hace falta)
    embed_cands = list(sniff.embed_urls[:5])
    probed_emb_jsons: dict[str, dict[str, Any]] = {}
    can_preprobe_emb = bool(ytdlp) and len(embed_cands) > 1 and (
        (_run_ytdlp_json_probe is not _REAL_RUN_YTDLP_JSON_PROBE)
        or (_run_ytdlp_download is _REAL_RUN_YTDLP_DOWNLOAD)
    )
    if can_preprobe_emb:
        emb_target_tier = int(max_height) if (max_height and max_height > 0) else 1080
        emb_probed: dict[int, int] = {}
        emb_aborted = False
        emb_headers = {**merged_headers, "Referer": url}
        for e_idx, e_u in enumerate(embed_cands):
            if cancel_event.is_set():
                raise JobCancelledError("Descarga cancelada por el usuario.")
            emb_box: dict[str, Any] = {}
            eq_e, miss_e = await _probe_ytdlp_max_equiv_height(
                ytdlp, e_u, emb_headers, timeout_sec=16.0, out_data=emb_box
            )
            if miss_e:
                emb_probed.clear()
                emb_aborted = True
                break
            if isinstance(emb_box.get("json"), dict):
                probed_emb_jsons[e_u] = emb_box["json"]
            emb_probed[e_idx] = eq_e
            if eq_e >= emb_target_tier:
                break
        if emb_probed:
            def _emb_rank(pair_idx: tuple[int, str]) -> tuple[int, int, int]:
                orig_idx, _ = pair_idx
                if orig_idx not in emb_probed:
                    return (1, 0, orig_idx)
                eq_v = emb_probed[orig_idx]
                if eq_v >= emb_target_tier:
                    return (0, -eq_v, orig_idx)
                if eq_v > 0:
                    return (2, -eq_v, orig_idx)
                return (3, 0, orig_idx)

            embed_cands = [u_item for _, u_item in sorted(enumerate(embed_cands), key=_emb_rank)]
            if resolution_report is not None:
                pos_vals = [v for v in emb_probed.values() if v > 0]
                resolution_report["target_tier"] = emb_target_tier
                resolution_report["servers_checked"] = len(emb_probed)
                resolution_report["probed_all"] = (not emb_aborted) and (len(emb_probed) == len(embed_cands))
                resolution_report["max_site_equiv_height"] = max(pos_vals) if pos_vals else 0

    for idx, embed_u in enumerate(embed_cands, start=1):
        logger.info("Probando servidor embed #%d (%s)...", idx, embed_u[:80])
        emb_headers = {**merged_headers, "Referer": url}
        prog_emb = _extract_progressive_multirange_candidate(
            probed_emb_jsons.get(embed_u),
            max_height,
            emb_headers,
        )
        if prog_emb is not None:
            prog_u, prog_h, prog_sz, prog_ext = prog_emb
            try:
                mr_emb = await _try_multirange_aiohttp(
                    prog_u,
                    dest_dir / f"{Path(safe_name).stem}.{prog_ext}",
                    prog_h,
                    cancel_event,
                    prog_sz,
                    on_progress,
                    workers=_MULTIRANGE_WORKERS,
                )
                if mr_emb is not None:
                    return mr_emb
            except (JobCancelledError, ValueError):
                raise
            except Exception as mr_emb_exc:
                logger.debug("Acelerador multirango embed Playwright cayó a yt-dlp: %s", mr_emb_exc)
        res = await _try_download_candidate(embed_u, emb_headers, rescued_cookies)
        if res is not None:
            return res

        try:
            inner = await sniff_web_media(embed_u, bin_dir=bin_dir, timeout_sec=24.0)
            inner_hdrs = {**emb_headers, **inner.headers, "Referer": embed_u}
            inner_cookies = write_netscape_cookies(inner.cookies, dest_dir / f"cookies_emb_{idx}.txt") or rescued_cookies
            sorted_inner = await _sort_candidates_by_resolution_and_size(
                inner.media_urls,
                max_height=max_height,
                headers=inner_hdrs,
            )
            for inner_cand in sorted_inner[:4]:
                res_inner = await _try_download_candidate(inner_cand, inner_hdrs, inner_cookies, allow_ffmpeg_any=True)
                if res_inner is not None:
                    return res_inner
        except JobCancelledError:
            raise
        except Exception as exc:
            logger.debug("Segundo salto en embed #%d falló: %s", idx, exc)

    if not sniff.media_urls and not sniff.embed_urls:
        res_self = await _try_download_candidate(url, merged_headers, rescued_cookies)
        if res_self is not None:
            return res_self

    detail_tail = last_err.splitlines()[-1][:160] if last_err else "sin streams ni embeds válidos"
    raise RuntimeError(f"No se pudo descargar tras yt-dlp y Playwright ({detail_tail}).")


async def record_livestream(
    url: str,
    dest_dir: Path,
    bin_dir: Path,
    cancel_event: asyncio.Event,
    max_height: int | None = None,
    stop_event: asyncio.Event | None = None,
    on_progress: DownloadProgressCb | None = None,
) -> Path:
    """Graba una transmisión en directo (DVR) con yt-dlp/ffmpeg hasta finalizar o detenerse."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    if not ytdlp:
        raise RuntimeError("yt-dlp no disponible para grabación DVR.")

    out_path = dest_dir / f"live_{secrets.token_hex(3)}.mp4"
    fmt_arg = (
        f"bv*[height<={max_height}]+ba/b[height<={max_height}]/best"
        if max_height
        else "best"
    )
    cmd = [
        *_split_ytdlp_cmd(ytdlp),
        "-f", fmt_arg,
        "--hls-use-mpegts",
        "--no-part",
        "-o", str(out_path),
        url,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    t0 = time.monotonic()
    while proc.returncode is None:
        if cancel_event.is_set():
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            await proc.wait()
            raise JobCancelledError("Grabación DVR cancelada.")
        if stop_event is not None and stop_event.is_set():
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=15)
            break
        if on_progress and out_path.is_file():
            sz = out_path.stat().st_size
            elapsed = max(1.0, time.monotonic() - t0)
            await on_progress(sz, 0, sz / elapsed)
        await asyncio.sleep(2.0)

    if not out_path.is_file() or out_path.stat().st_size <= 0:
        raise RuntimeError("La grabación DVR terminó sin datos válidos.")
    return out_path


async def upload_to_gofile(
    file_path: Path,
    token: str = "",
    on_progress: DownloadProgressCb | None = None,
    cancel_event: asyncio.Event | None = None,
) -> str:
    total_size = file_path.stat().st_size if file_path.is_file() else 0
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async with sess.get("https://api.gofile.io/servers") as s_resp:
            s_data = await s_resp.json(content_type=None)
            servers = (s_data.get("data") or {}).get("servers") or []
            server_name = servers[0]["name"] if servers else "store1"

        upload_url = f"https://{server_name}.gofile.io/contents/uploadfile"
        headers = {"Authorization": f"Bearer {token}"} if token else {}

        async def _file_chunks():
            done = 0
            t0 = time.monotonic()
            last_cb = 0.0
            chunk_sz = 1024 * 1024
            with file_path.open("rb") as fp:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise JobCancelledError("Subida cancelada por el usuario.")
                    chunk = fp.read(chunk_sz)
                    if not chunk:
                        break
                    done += len(chunk)
                    now = time.monotonic()
                    if on_progress and (now - last_cb >= 1.0 or (total_size > 0 and done >= total_size)):
                        last_cb = now
                        await on_progress(done, total_size, done / max(0.2, now - t0))
                    yield chunk

        form = aiohttp.FormData()
        if total_size > 0 and hasattr(aiohttp, "MultipartWriter"):
            form.add_field("file", _file_chunks(), filename=file_path.name, content_type="application/octet-stream")
            data_payload: Any = form
        else:
            fp_fallback = file_path.open("rb")
            form.add_field("file", fp_fallback, filename=file_path.name)
            data_payload = form
        try:
            async with sess.post(upload_url, data=data_payload, headers=headers) as u_resp:
                u_data = await u_resp.json(content_type=None)
                link = ((u_data.get("data") or {}).get("downloadPage") or "")
                if not link:
                    raise RuntimeError(f"GoFile no devolvió enlace: {u_data}")
                if on_progress and total_size > 0:
                    await on_progress(total_size, total_size, 0.0)
                return str(link)
        finally:
            if "fp_fallback" in locals():
                with contextlib.suppress(OSError):
                    fp_fallback.close()


async def upload_to_buzzheavier(
    file_path: Path,
    on_progress: DownloadProgressCb | None = None,
    cancel_event: asyncio.Event | None = None,
) -> str:
    total_size = file_path.stat().st_size if file_path.is_file() else 0
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
    encoded_name = quote(file_path.name, safe="")
    url = f"https://w.buzzheavier.com/{encoded_name}"

    async def _chunk_gen():
        done = 0
        t0 = time.monotonic()
        last_cb = 0.0
        chunk_sz = 1024 * 1024
        with file_path.open("rb") as fp:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("Subida cancelada por el usuario.")
                chunk = fp.read(chunk_sz)
                if not chunk:
                    break
                done += len(chunk)
                now = time.monotonic()
                if on_progress and (now - last_cb >= 1.0 or (total_size > 0 and done >= total_size)):
                    last_cb = now
                    await on_progress(done, total_size, done / max(0.2, now - t0))
                yield chunk

    headers: dict[str, str] = {}
    if total_size > 0:
        headers["Content-Length"] = str(total_size)

    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async with sess.put(url, data=_chunk_gen(), headers=headers) as resp:
            if resp.status >= 400:
                err_txt = (await resp.text(errors="replace"))[:240]
                raise RuntimeError(f"Buzzheavier HTTP {resp.status}: {err_txt}")
            data = await resp.json(content_type=None)
            file_id = (data.get("data") or {}).get("id") or data.get("id")
            if not file_id:
                raise RuntimeError(f"Buzzheavier falló: {data}")
            if on_progress and total_size > 0:
                await on_progress(total_size, total_size, 0.0)
            return f"https://buzzheavier.com/{file_id}"


async def resolve_buzzheavier_download_url(
    page_url: str,
    *,
    part_path: Path | None = None,
    filename: str = "",
) -> str:
    """Resuelve o construye el enlace de descarga directa de Buzzheavier (https://dl.buzzheavier.com/dl/...)."""
    clean = (page_url or "").strip().rstrip("/")
    if not clean:
        return ""
    file_id = clean.rsplit("/", 1)[-1]
    fname = ""
    if part_path is not None and part_path.is_file():
        fname = part_path.name
    elif filename:
        fname = filename

    try:
        extracted = await asyncio.wait_for(_extract_buzzheavier(clean), timeout=4.0)
        direct = (getattr(extracted, "direct_url", "") or "").strip()
        if direct:
            return direct
    except Exception as exc:
        logger.debug("Extracción HTTP de Buzzheavier omitida/bloqueada para %s (%s)", clean, exc)

    if file_id and fname:
        return f"https://dl.buzzheavier.com/dl/{file_id}/{quote(fname)}"

    return f"{clean}/download" if not clean.endswith("/download") else clean


_STREAM_MIME_OVERRIDES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".ts": "video/mp2t",
    ".flv": "video/x-flv",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".opus": "audio/opus",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".zip": "application/zip",
    ".rar": "application/vnd.rar",
    ".7z": "application/x-7z-compressed",
    ".pdf": "application/pdf",
}


class DirectLinkStore:
    """Servidor HTTP directo para streaming/descarga instantánea de /ls y archivos >2 GB."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.enabled = bool(getattr(config, "direct_link_enabled", True))
        self._items: dict[str, tuple[Path, float]] = {}
        self._ws_tokens: dict[str, dict[str, Any]] = {}
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._bind_error: str = ""
        self._resolved_port: int = int(getattr(config, "direct_link_port", 8080) or 8080)
        self._public_base_url: str = str(getattr(config, "public_download_base_url", "") or "").rstrip("/")
        self.detected_public_ip: str = ""
        data_dir = Path(getattr(config, "data_dir", Path(".")))
        self._ws_links_file: Path = data_dir / "workspace_links.json"
        self._agent_db: Any | None = None
        self._agent_status_provider: Callable[[], dict[str, Any]] | None = None
        self._agent_diagnostic_handler: Callable[[Any], Awaitable[tuple[bool, dict[str, Any], str]]] | None = None
        self._load_workspace_tokens()

    def set_agent_callbacks(
        self,
        *,
        db: Any | None = None,
        status_provider: Callable[[], dict[str, Any]] | None = None,
        diagnostic_handler: Callable[[Any], Awaitable[tuple[bool, dict[str, Any], str]]] | None = None,
    ) -> None:
        self._agent_db = db
        self._agent_status_provider = status_provider
        self._agent_diagnostic_handler = diagnostic_handler

    def _load_workspace_tokens(self) -> None:
        if not self._ws_links_file.is_file():
            self._ws_tokens = {}
            return
        try:
            raw = json.loads(self._ws_links_file.read_text(encoding="utf-8"))
        except Exception:
            self._ws_tokens = {}
            return
        if not isinstance(raw, dict):
            self._ws_tokens = {}
            return
        now = time.time()
        loaded: dict[str, dict[str, Any]] = {}
        for tok, meta in raw.items():
            if not isinstance(tok, str) or not isinstance(meta, dict):
                continue
            rel = str(meta.get("rel_path") or "").strip().lstrip("/\\")
            is_pinned = bool(meta.get("pinned"))
            try:
                exp = float(meta.get("expires_at") or 0)
            except (TypeError, ValueError):
                exp = 0.0
            if not rel or (not is_pinned and exp <= now):
                continue
            loaded[tok] = {
                "rel_path": rel,
                "expires_at": exp,
                "owner_id": int(meta.get("owner_id") or 0),
                "pinned": is_pinned,
            }
        self._ws_tokens = loaded

    def _save_workspace_tokens(self) -> None:
        try:
            self._ws_links_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._ws_links_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._ws_tokens, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self._ws_links_file)
        except OSError as exc:
            logger.debug("No se pudo guardar %s: %s", self._ws_links_file, exc)

    def is_healthy(self) -> bool:
        if not self.enabled:
            return True
        if self._bind_error:
            return False
        return self._runner is not None and self._site is not None

    def status_summary(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "listening": self._runner is not None and self._site is not None,
            "host": str(getattr(self.config, "direct_link_host", "0.0.0.0")),
            "port": self._resolved_port,
            "port_source": str(getattr(self.config, "direct_link_port_source", "default")),
            "bind_error": self._bind_error,
            "public_base_url": self.get_effective_base_url(),
            "configured_base_url": self._public_base_url,
            "detected_ip": self.detected_public_ip,
            "workspace_links": len(self._ws_tokens),
            "temp_links": len(self._items),
        }

    def set_public_base_url(self, raw_url: str) -> str:
        norm = normalize_public_base_url(raw_url)
        self._public_base_url = norm
        with contextlib.suppress(Exception):
            self.config.public_download_base_url = norm
        return norm

    def get_effective_base_url(self) -> str:
        if self._public_base_url:
            return self._public_base_url
        if self.detected_public_ip:
            return f"http://{self.detected_public_ip}:{self._resolved_port}"
        return ""

    async def auto_detect_public_url(self) -> str:
        """Detecta la IP pública de salida y construye la URL HTTP con el puerto activo."""
        endpoints = (
            "https://api.ipify.org",
            "https://ipv4.icanhazip.com",
            "https://ifconfig.me/ip",
        )
        timeout = aiohttp.ClientTimeout(total=5)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                for ep in endpoints:
                    try:
                        async with sess.get(ep, headers={"User-Agent": "curl/8.5"}) as resp:
                            if resp.status >= 400:
                                continue
                            candidate = (await resp.text()).strip()
                            ip_obj = ipaddress.ip_address(candidate)
                            self.detected_public_ip = (
                                f"[{ip_obj}]" if ip_obj.version == 6 else str(ip_obj)
                            )
                            return self.get_effective_base_url()
                    except Exception:
                        continue
        except Exception as ip_exc:
            logger.warning("Detección automática de IP pública falló: %s", ip_exc)
        return self.get_effective_base_url()

    async def test_public_reachability(self, base_url: str = "") -> tuple[bool, int, str]:
        """Comprueba si la URL pública del servidor responde en /health."""
        target_base = (base_url or self.get_effective_base_url()).strip().rstrip("/")
        if not target_base:
            return False, 0, "Sin URL pública configurada ni IP detectada."
        try:
            norm = normalize_public_base_url(target_base)
        except ValueError as exc:
            return False, 0, str(exc)
        probe_url = f"{norm}/health"
        timeout = aiohttp.ClientTimeout(total=6)
        t0 = time.monotonic()
        try:
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(probe_url) as resp:
                    ms = int((time.monotonic() - t0) * 1000)
                    body = (await resp.text())[:160]
                    if resp.status == 200 and "ok" in body.lower():
                        return True, ms, f"HTTP 200 en {probe_url}"
                    return False, ms, f"HTTP {resp.status} en {probe_url}"
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            return False, ms, f"Puerto inaccesible desde fuera ({type(exc).__name__}: {str(exc)[:100]})"

    async def start(self) -> None:
        if not self.enabled:
            return
        self._bind_error = ""
        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/dl/{token}/{filename}", self._handle_download)
        if bool(getattr(self.config, "agent_api_enabled", False)) and bool(
            str(getattr(self.config, "agent_auth_secret", "") or "").strip()
        ):
            app.router.add_get("/agent/status", self._handle_agent_status)
            app.router.add_get("/agent/incidents", self._handle_agent_incidents)
            app.router.add_get("/agent/logs", self._handle_agent_logs)
            app.router.add_post("/agent/diagnostics", self._handle_agent_diagnostics)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        host = str(getattr(self.config, "direct_link_host", "0.0.0.0") or "0.0.0.0")
        port = int(getattr(self.config, "direct_link_port", 8080) or 8080)
        self._resolved_port = port
        self._site = web.TCPSite(self._runner, host=host, port=port)
        try:
            await self._site.start()
        except OSError as exc:
            self._bind_error = f"Puerto {port} ocupado o bloqueado: {exc}"
            logger.warning("DirectLinkStore no pudo escuchar en %s:%s (%s)", host, port, exc)
            with contextlib.suppress(Exception):
                await self._runner.cleanup()
            self._runner = None
            self._site = None
            return
        logger.info(
            "Servidor DirectLinkStore activo en %s:%s (origen=%s)",
            host,
            port,
            getattr(self.config, "direct_link_port_source", "default"),
        )
        if not self._public_base_url and not self.detected_public_ip:
            _track_uploader_task(asyncio.create_task(self.auto_detect_public_url()), "auto_detect_public_url")

    async def stop(self) -> None:
        if self._runner is not None:
            with contextlib.suppress(Exception):
                await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def heal(self) -> str | None:
        if not self.enabled:
            return None
        await self.stop()
        await self.start()
        if self._bind_error:
            return f"DirectLinkStore sin puerto disponible ({self._bind_error})"
        return "Servidor HTTP DirectLinkStore reiniciado"

    def register_file(self, src_path: Path) -> str:
        token = secrets.token_urlsafe(12)
        dest = self.config.links_dir / f"{token}_{src_path.name}"
        src_path.replace(dest)
        exp = time.time() + self.config.direct_link_ttl_hours * 3600
        self._items[token] = (dest, exp)
        base = self.get_effective_base_url().rstrip("/")
        safe_name = quote(src_path.name)
        return f"{base}/dl/{token}/{safe_name}" if base else f"/dl/{token}/{safe_name}"

    def register_workspace_file(
        self,
        rel_path: str,
        *,
        owner_id: int = 0,
        expires_at: float | None = None,
        pinned: bool = False,
    ) -> tuple[str, str, str, float]:
        """Genera o reutiliza un enlace HTTP directo persistente para un archivo en /ls."""
        target = resolve_workspace_path(self.config.workspace_dir, rel_path)
        if not target.is_file():
            raise FileNotFoundError("El archivo solicitado no existe en /ls.")
        ws_root = self.config.workspace_dir.resolve()
        norm_rel = target.resolve().relative_to(ws_root).as_posix()
        eff_pinned = bool(pinned or is_workspace_pinned(self.config.data_dir, norm_rel))

        ttl_map = load_workspace_ttl(self.config.data_dir)
        now = time.time()
        exp = float(expires_at or ttl_map.get(norm_rel) or (now + DEFAULT_WORKSPACE_TTL_HOURS * 3600.0))

        token = ""
        for existing_tok, meta in list(self._ws_tokens.items()):
            if meta.get("rel_path") == norm_rel:
                was_pinned = bool(meta.get("pinned")) or eff_pinned
                if was_pinned or float(meta.get("expires_at") or 0) > now:
                    token = existing_tok
                    meta["expires_at"] = max(float(meta.get("expires_at") or 0), exp)
                    meta["pinned"] = was_pinned
                    if owner_id and not meta.get("owner_id"):
                        meta["owner_id"] = int(owner_id)
                    exp = float(meta["expires_at"])
                else:
                    self._ws_tokens.pop(existing_tok, None)
                break

        if not token:
            token = secrets.token_urlsafe(18)
            self._ws_tokens[token] = {
                "rel_path": norm_rel,
                "expires_at": exp,
                "owner_id": int(owner_id or 0),
                "pinned": eff_pinned,
            }

        self._save_workspace_tokens()
        base = self.get_effective_base_url().rstrip("/")
        safe_name = quote(target.name)
        stream_url = f"{base}/dl/{token}/{safe_name}" if base else ""
        download_url = f"{stream_url}?dl=1" if stream_url else ""
        return token, stream_url, download_url, exp

    def get_workspace_entry_by_token(self, token: str) -> dict[str, Any] | None:
        meta = self._ws_tokens.get(token)
        if not meta:
            return None
        rel = str(meta.get("rel_path") or "")
        is_pinned = bool(meta.get("pinned")) or is_workspace_pinned(self.config.data_dir, rel)
        if not is_pinned and float(meta.get("expires_at") or 0) <= time.time():
            self._ws_tokens.pop(token, None)
            self._save_workspace_tokens()
            return None
        out = dict(meta)
        out["pinned"] = is_pinned
        return out

    def set_workspace_pin(self, rel_path: str, pinned: bool) -> int:
        norm = (rel_path or "").strip().replace("\\", "/").strip("/")
        if not norm:
            return 0
        prefix = f"{norm}/"
        updated = 0
        for meta in self._ws_tokens.values():
            r = str(meta.get("rel_path") or "")
            if r == norm or r.startswith(prefix):
                meta["pinned"] = bool(pinned)
                updated += 1
        if updated:
            self._save_workspace_tokens()
        return updated

    def rename_workspace_path(self, old_rel_path: str, new_rel_path: str) -> int:
        old_norm = (old_rel_path or "").strip().replace("\\", "/").strip("/")
        new_norm = (new_rel_path or "").strip().replace("\\", "/").strip("/")
        if not old_norm or not new_norm:
            return 0
        old_prefix = f"{old_norm}/"
        updated = 0
        for meta in self._ws_tokens.values():
            r = str(meta.get("rel_path") or "")
            if r == old_norm:
                meta["rel_path"] = new_norm
                updated += 1
            elif r.startswith(old_prefix):
                meta["rel_path"] = f"{new_norm}/{r[len(old_prefix):]}"
                updated += 1
        if updated:
            self._save_workspace_tokens()
        return updated

    def revoke_token(self, token: str) -> bool:
        removed = self._ws_tokens.pop(token, None) is not None
        if removed:
            self._save_workspace_tokens()
        return removed

    def revoke_workspace_path(self, rel_path: str) -> int:
        norm = (rel_path or "").strip().replace("\\", "/").strip("/")
        if not norm:
            return 0
        prefix = f"{norm}/"
        removed = 0
        for tok, meta in list(self._ws_tokens.items()):
            r = str(meta.get("rel_path") or "")
            if r == norm or r.startswith(prefix):
                self._ws_tokens.pop(tok, None)
                removed += 1
        if removed:
            self._save_workspace_tokens()
        return removed

    def cleanup_expired(self) -> int:
        now = time.time()
        removed = 0
        for tok, (path, exp) in list(self._items.items()):
            if now >= exp or not path.exists():
                self._items.pop(tok, None)
                path.unlink(missing_ok=True)
                removed += 1
        ws_changed = False
        for tok, meta in list(self._ws_tokens.items()):
            exp = float(meta.get("expires_at") or 0)
            rel = str(meta.get("rel_path") or "")
            is_pinned = bool(meta.get("pinned")) or is_workspace_pinned(self.config.data_dir, rel)
            valid_file = False
            with contextlib.suppress(PermissionError, OSError):
                target = resolve_workspace_path(self.config.workspace_dir, rel)
                valid_file = target.is_file()
            if not valid_file or (not is_pinned and now >= exp):
                self._ws_tokens.pop(tok, None)
                ws_changed = True
                removed += 1
        if ws_changed:
            self._save_workspace_tokens()
        return removed

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "port": self._resolved_port})

    def _authorize_agent_request(self, request: web.Request) -> web.Response | None:
        if not bool(getattr(self.config, "agent_api_enabled", False)):
            return web.json_response({"error": "agent_api_disabled"}, status=403)
        expected = str(getattr(self.config, "agent_auth_secret", "") or "").strip()
        if not expected:
            return web.json_response({"error": "agent_secret_unconfigured"}, status=403)

        auth_hdr = (request.headers.get("Authorization") or "").strip()
        token = ""
        if auth_hdr.lower().startswith("bearer "):
            token = auth_hdr[7:].strip()
        elif request.headers.get("X-HydroCompress-Secret"):
            token = request.headers.get("X-HydroCompress-Secret", "").strip()

        if not token or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
            return web.json_response({"error": "unauthorized"}, status=401)
        return None

    async def _handle_agent_status(self, request: web.Request) -> web.Response:
        denied = self._authorize_agent_request(request)
        if denied is not None:
            return denied
        payload: dict[str, Any] = {
            "status": "ok",
            "timestamp": int(time.time()),
            "direct_link": self.status_summary(),
        }
        if self._agent_status_provider is not None:
            with contextlib.suppress(Exception):
                extra = self._agent_status_provider()
                if isinstance(extra, dict):
                    payload.update(extra)
        return web.json_response(redact_structure(payload))

    async def _handle_agent_incidents(self, request: web.Request) -> web.Response:
        denied = self._authorize_agent_request(request)
        if denied is not None:
            return denied
        try:
            limit = max(1, min(100, int(request.query.get("limit", "20"))))
        except ValueError:
            limit = 20

        incidents: list[dict[str, Any]] = []
        diagnostics: list[dict[str, Any]] = []
        if self._agent_db is not None and hasattr(self._agent_db, "list_agent_incidents"):
            with contextlib.suppress(Exception):
                recs = await self._agent_db.list_agent_incidents(limit=limit)
                incidents = [
                    {
                        "incident_id": r.incident_id,
                        "fingerprint": r.fingerprint,
                        "severity": r.severity,
                        "source": r.source,
                        "module": r.module,
                        "exception_type": r.exception_type,
                        "exit_code": r.exit_code,
                        "summary": r.summary,
                        "traceback": r.traceback_text,
                        "sent_status": r.sent_status,
                        "repeat_count": r.repeat_count,
                        "created_at": r.created_at,
                    }
                    for r in recs
                ]
        if self._agent_db is not None and hasattr(self._agent_db, "list_agent_diagnostics"):
            with contextlib.suppress(Exception):
                d_recs = await self._agent_db.list_agent_diagnostics(limit=min(limit, 30))
                diagnostics = [
                    {
                        "diagnostic_id": d.diagnostic_id,
                        "incident_id": d.incident_id,
                        "agent_name": d.agent_name,
                        "severity": d.severity,
                        "affected_module": d.affected_module,
                        "summary": d.summary,
                        "root_cause": d.root_cause,
                        "recommended_fix": d.recommended_fix,
                        "confidence": d.confidence,
                        "created_at": d.created_at,
                    }
                    for d in d_recs
                ]
        if not incidents:
            data_dir = Path(getattr(self.config, "data_dir", Path(".")))
            incidents = read_recent_incidents_from_file(data_dir / "incidents.log", limit=limit)
        return web.json_response(
            redact_structure({"incidents": incidents, "diagnostics": diagnostics})
        )

    async def _handle_agent_logs(self, request: web.Request) -> web.Response:
        denied = self._authorize_agent_request(request)
        if denied is not None:
            return denied
        try:
            lines = max(5, min(200, int(request.query.get("lines", "60"))))
        except ValueError:
            lines = 60
        errors_only = request.query.get("errors_only", "").strip().lower() in {"1", "true", "yes"}
        data_dir = Path(getattr(self.config, "data_dir", Path(".")))
        source_name = request.query.get("file", "bot").strip().lower()
        target_log = data_dir / ("incidents.log" if source_name == "incidents" else "bot.log")
        tail_text = read_redacted_log_tail(target_log, lines=lines, errors_only=errors_only)
        return web.json_response(
            {
                "file": target_log.name,
                "errors_only": errors_only,
                "lines_requested": lines,
                "content": redact_secrets(tail_text),
            }
        )

    async def _handle_agent_diagnostics(self, request: web.Request) -> web.Response:
        denied = self._authorize_agent_request(request)
        if denied is not None:
            return denied
        try:
            raw_bytes = await request.content.read(32 * 1024 + 1)
        except Exception:
            return web.json_response({"error": "invalid_body"}, status=400)
        if len(raw_bytes) > 32 * 1024:
            return web.json_response({"error": "payload_too_large"}, status=413)
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if self._agent_diagnostic_handler is None:
            return web.json_response({"error": "diagnostic_handler_unavailable"}, status=503)
        ok, diag, err_msg = await self._agent_diagnostic_handler(payload)
        if not ok:
            return web.json_response({"error": "invalid_diagnostic", "detail": err_msg}, status=400)
        return web.json_response(
            {
                "status": "accepted",
                "diagnostic_id": diag.get("diagnostic_id", ""),
                "incident_id": diag.get("incident_id", ""),
            }
        )

    async def _handle_download(self, request: web.Request) -> web.StreamResponse:
        token = (request.match_info.get("token") or "").strip()
        path: Path | None = None
        exp = 0.0

        ws_meta = self._ws_tokens.get(token)
        if ws_meta is not None:
            exp = float(ws_meta.get("expires_at") or 0)
            ws_rel = str(ws_meta.get("rel_path") or "")
            ws_pinned = bool(ws_meta.get("pinned")) or is_workspace_pinned(self.config.data_dir, ws_rel)
            if not ws_pinned and time.time() >= exp:
                self._ws_tokens.pop(token, None)
                self._save_workspace_tokens()
                return web.Response(status=410, text="Enlace expirado.")
            try:
                candidate = resolve_workspace_path(self.config.workspace_dir, str(ws_meta.get("rel_path") or ""))
            except PermissionError:
                return web.Response(status=403, text="Acceso denegado.")
            if not candidate.is_file():
                self._ws_tokens.pop(token, None)
                self._save_workspace_tokens()
                return web.Response(status=404, text="Archivo eliminado o no disponible.")
            path = candidate
        else:
            entry = self._items.get(token)
            if not entry:
                return web.Response(status=404, text="Enlace expirado o inexistente.")
            path, exp = entry
            if time.time() >= exp or not path.is_file():
                self._items.pop(token, None)
                path.unlink(missing_ok=True)
                return web.Response(status=410, text="Enlace expirado.")

        force_dl = request.query.get("dl", "").strip().lower() in {"1", "true", "yes"}
        suffix = path.suffix.lower()
        ctype = _STREAM_MIME_OVERRIDES.get(suffix) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        is_playable = ctype.startswith(("video/", "audio/", "image/"))
        disp_kind = "attachment" if (force_dl or not is_playable) else "inline"
        clean_ascii = re.sub(r'[\r\n"\\]+', "_", path.name)
        utf8_name = quote(path.name)
        headers = {
            "Content-Type": ctype,
            "Accept-Ranges": "bytes",
            "Content-Disposition": f'{disp_kind}; filename="{clean_ascii}"; filename*=UTF-8\'\'{utf8_name}',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
        }
        return web.FileResponse(path, headers=headers)
