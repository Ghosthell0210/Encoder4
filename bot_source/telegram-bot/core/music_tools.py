"""Herramientas de música y letras (/musica y /letra) sin claves API.

Busca canciones mediante yt-dlp, resuelve metadatos de enlaces públicos de
Spotify (oEmbed / OpenGraph), descarga y convierte con FFmpeg incrustando
carátula + etiquetas ID3/MP4, y obtiene letras normales o sincronizadas (.lrc)
desde la API pública y gratuita de LRCLIB.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import html
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile
from typing import Any
from urllib.parse import quote, urlencode, urlparse

import aiohttp

from core.ffmpeg_bootstrap import (
    build_disk_safe_env,
    build_ytdlp_youtube_args,
    detect_js_runtime,
    ensure_curl_cffi,
    ensure_ffmpeg,
    ensure_ytdlp,
    get_js_runtime_version,
    get_ytdlp_version,
)
from core import net_guard
from core.web_sniffer import _validate_external_url
try:
    from core.youtube_fallback import (
        _redact_url_for_log,
        classify_youtube_error,
        format_youtube_blocked_message,
        is_safe_cookie_storage_path,
        resolve_youtube_cookies_path,
        resolve_youtube_fallback_stream,
    )
except ImportError:
    _redact_url_for_log = None  # type: ignore
    classify_youtube_error = None  # type: ignore
    format_youtube_blocked_message = None  # type: ignore
    is_safe_cookie_storage_path = None  # type: ignore
    resolve_youtube_cookies_path = None  # type: ignore
    resolve_youtube_fallback_stream = None  # type: ignore

logger = logging.getLogger("hydrocompress.music_tools")

LRCLIB_API_BASE = "https://lrclib.net/api"
LRCLIB_USER_AGENT = "HydroCompress/4.0 (TelegramBot; +https://lrclib.net)"
DEFAULT_HTTP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

SUPPORTED_AUDIO_FORMATS: tuple[str, ...] = ("mp3", "m4a", "opus", "flac")
AUDIO_FORMAT_LABELS: dict[str, str] = {
    "mp3": "MP3 320k",
    "m4a": "M4A AAC",
    "opus": "Opus 192k",
    "flac": "FLAC",
}

_SPOTIFY_HOSTS = frozenset({"open.spotify.com", "play.spotify.com", "spotify.link"})
_SOUNDCLOUD_HOSTS = frozenset({"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"})
_YT_MUSIC_HOSTS = frozenset({"music.youtube.com"})

_TITLE_NOISE_RE = re.compile(
    r"\s*[\(\[]"
    r"(?:official\s*(?:music\s*)?video|video\s*oficial|audio\s*oficial|official\s*audio|"
    r"lyric(?:s)?(?:\s*video)?|letra(?:\s*oficial)?|visualizer|hd|4k|hq|mv|full\s*song|"
    r"videoclip\s*oficial|clip\s*oficial|prod\.?[^)\]]*)"
    r"[\)\]]",
    re.IGNORECASE,
)
_TRAILING_FEAT_RE = re.compile(r"\s+(?:ft\.?|feat\.?)\s+[^-\(\[]+", re.IGNORECASE)
_UNSAFE_FILE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_OG_TITLE_RE = re.compile(
    r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_OG_DESC_RE = re.compile(
    r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_OG_IMG_RE = re.compile(
    r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_META_CONTENT_FIRST_RE = re.compile(
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:(title|description|image)["\']',
    re.IGNORECASE,
)


@dataclass(slots=True)
class MusicTrack:
    track_id: str
    title: str
    artist: str
    duration_sec: int
    url: str
    thumbnail_url: str = ""
    album: str = ""
    source: str = "youtube"

    @property
    def duration_text(self) -> str:
        return format_duration(self.duration_sec)

    @property
    def display_title(self) -> str:
        if self.artist and self.artist.lower() not in self.title.lower():
            return f"{self.artist} - {self.title}"
        return self.title


@dataclass(slots=True)
class LyricsResult:
    track_name: str
    artist_name: str
    album_name: str
    duration_sec: int
    plain_lyrics: str
    synced_lyrics: str = ""
    instrumental: bool = False
    source: str = "LRCLIB"


def format_duration(seconds: int | float) -> str:
    total = max(0, int(round(float(seconds or 0))))
    if total <= 0:
        return "--:--"
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def _host_of(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    return (urlparse(raw).hostname or "").strip().lower().rstrip(".")


def is_spotify_url(url: str) -> bool:
    host = _host_of(url)
    return host in _SPOTIFY_HOSTS or host.endswith(".spotify.com")


def is_soundcloud_url(url: str) -> bool:
    host = _host_of(url)
    return host in _SOUNDCLOUD_HOSTS


def is_music_platform_url(url: str) -> bool:
    host = _host_of(url)
    return is_spotify_url(url) or is_soundcloud_url(url) or host in _YT_MUSIC_HOSTS


def sanitize_audio_filename(title: str, artist: str, fmt: str) -> str:
    ext = (fmt or "mp3").strip().lower().lstrip(".")
    if ext not in SUPPORTED_AUDIO_FORMATS:
        ext = "mp3"
    base = f"{artist.strip()} - {title.strip()}" if artist.strip() and artist.strip().lower() not in title.lower() else title.strip()
    base = _UNSAFE_FILE_RE.sub(" ", base)
    base = re.sub(r"\s+", " ", base).strip(" .-_")
    if not base:
        base = "cancion"
    return f"{base[:110]}.{ext}"


def clean_track_title_and_artist(raw_title: str, raw_artist: str = "") -> tuple[str, str]:
    """Limpia ruido típico de títulos de YouTube para mejorar búsquedas en LRCLIB."""
    title = html.unescape(str(raw_title or "")).strip()
    artist = html.unescape(str(raw_artist or "")).strip()
    title = _TITLE_NOISE_RE.sub("", title).strip()
    title = re.sub(r"\s{2,}", " ", title).strip(" -|")

    artist_low = artist.lower()
    artist_is_channel = (
        not artist
        or " - topic" in artist_low
        or artist_low.endswith("vevo")
        or artist_low.endswith("official")
        or artist_low in {"various artists", "music", "audio"}
    )
    if " - " in title and artist_is_channel:
        left, right = title.split(" - ", 1)
        if 1 <= len(left.strip()) <= 60 and 1 <= len(right.strip()) <= 100:
            artist = left.strip()
            title = right.strip()
    elif artist_low.endswith(" - topic"):
        artist = artist[:-8].strip()
    elif artist_low.endswith("vevo"):
        artist = re.sub(r"vevo$", "", artist, flags=re.IGNORECASE).strip()

    title_clean = _TRAILING_FEAT_RE.sub("", title).strip() or title
    return title_clean[:120], artist[:100]


def _pick_best_thumb(entry: dict[str, Any]) -> str:
    thumb = str(entry.get("thumbnail") or "").strip()
    if thumb.startswith(("http://", "https://")):
        return thumb
    thumbs = entry.get("thumbnails")
    if isinstance(thumbs, list):
        best_url = ""
        best_area = -1
        for t in thumbs:
            if not isinstance(t, dict):
                continue
            u = str(t.get("url") or "").strip()
            if not u.startswith(("http://", "https://")):
                continue
            area = int(t.get("width") or 0) * int(t.get("height") or 0)
            if area >= best_area:
                best_area = area
                best_url = u
        if best_url:
            return best_url
    vid = str(entry.get("id") or "").strip()
    if vid and len(vid) == 11 and re.match(r"^[A-Za-z0-9_-]{11}$", vid):
        return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
    return ""


def parse_ytdlp_music_entries(stdout_text: str, *, default_source: str = "youtube", limit: int = 20) -> list[MusicTrack]:
    tracks: list[MusicTrack] = []
    seen: set[str] = set()
    for raw_ln in (stdout_text or "").splitlines():
        ln = raw_ln.strip()
        if not ln or not ln.startswith("{"):
            continue
        try:
            data = json.loads(ln)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        url = str(data.get("webpage_url") or data.get("url") or "").strip()
        vid = str(data.get("id") or "").strip()
        if not url and vid:
            url = f"https://www.youtube.com/watch?v={vid}"
        if url and not url.startswith(("http://", "https://")) and vid:
            url = f"https://www.youtube.com/watch?v={vid}"
        if not url or url in seen:
            continue
        raw_title = str(data.get("track") or data.get("title") or "").strip()
        if not raw_title:
            continue
        raw_artist = str(data.get("artist") or data.get("uploader") or data.get("channel") or "").strip()
        title_clean, artist_clean = clean_track_title_and_artist(raw_title, raw_artist)
        duration = int(float(data.get("duration") or 0))
        source = default_source
        if is_soundcloud_url(url):
            source = "soundcloud"
        elif "youtube.com" in url or "youtu.be" in url:
            source = "youtube"
        seen.add(url)
        tracks.append(
            MusicTrack(
                track_id=vid or re.sub(r"[^a-zA-Z0-9]", "", url)[-12:],
                title=title_clean,
                artist=artist_clean,
                album=str(data.get("album") or "").strip(),
                duration_sec=duration,
                url=url,
                thumbnail_url=_pick_best_thumb(data),
                source=source,
            )
        )
        if len(tracks) >= limit:
            break
    return tracks


def parse_spotify_oembed_payload(payload: dict[str, Any], page_html: str = "") -> tuple[str, str, str]:
    """Extrae (titulo, artista, thumbnail_url) desde oEmbed / OpenGraph de Spotify."""
    raw_title = html.unescape(str(payload.get("title") or "")).strip()
    thumb = str(payload.get("thumbnail_url") or "").strip()
    artist = ""

    if page_html:
        if not raw_title:
            m_t = _OG_TITLE_RE.search(page_html)
            if m_t:
                raw_title = html.unescape(m_t.group(1)).strip()
        if not thumb:
            m_i = _OG_IMG_RE.search(page_html)
            if m_i:
                thumb = html.unescape(m_i.group(1)).strip()
        m_d = _OG_DESC_RE.search(page_html)
        desc = html.unescape(m_d.group(1)).strip() if m_d else ""
        if not desc:
            for val, prop in _META_CONTENT_FIRST_RE.findall(page_html):
                if prop.lower() == "description":
                    desc = html.unescape(val).strip()
                elif prop.lower() == "title" and not raw_title:
                    raw_title = html.unescape(val).strip()
                elif prop.lower() == "image" and not thumb:
                    thumb = html.unescape(val).strip()
        # Formato típico Spotify: "Artist · Song · 2024" o "Listen to X on Spotify. Artist · Song · 2024."
        if "·" in desc:
            candidate = desc.split("·", 1)[0].strip()
            candidate = re.sub(r"^.*?\bSpotify\.?\s*", "", candidate, flags=re.IGNORECASE).strip()
            candidate = re.sub(r"^(?:Song|Canción|Single|Album|Álbum)\s*", "", candidate, flags=re.IGNORECASE).strip()
            if 1 <= len(candidate) <= 80 and candidate.lower() != raw_title.lower():
                artist = candidate
        if not artist and " - song and lyrics by " in raw_title.lower():
            parts = re.split(r"\s*-\s*song and lyrics by\s*", raw_title, maxsplit=1, flags=re.IGNORECASE)
            if len(parts) == 2:
                raw_title = parts[0].strip()
                artist = parts[1].split("|", 1)[0].strip()

    if " | Spotify" in raw_title:
        raw_title = raw_title.split(" | Spotify", 1)[0].strip()
    return raw_title, artist, thumb


async def resolve_spotify_url(
    url: str,
    *,
    session: aiohttp.ClientSession | None = None,
) -> tuple[str, str, str]:
    """Resuelve un enlace público de Spotify a (título, artista, portada)."""
    safe_url = _validate_external_url(url)
    oembed_url = f"https://open.spotify.com/oembed?{urlencode({'url': safe_url})}"
    owns_session = session is None
    sess = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12))
    payload: dict[str, Any] = {}
    page_html = ""
    try:
        try:
            async with sess.get(oembed_url, headers={"User-Agent": DEFAULT_HTTP_UA}) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict):
                        payload = data
        except Exception as exc:
            logger.debug("Spotify oEmbed falló para %s: %s", safe_url, exc)

        try:
            async with sess.get(safe_url, headers={"User-Agent": DEFAULT_HTTP_UA}, allow_redirects=True) as resp2:
                if resp2.status == 200:
                    page_html = await resp2.text(errors="replace")
        except Exception as exc:
            logger.debug("Spotify HTML meta falló para %s: %s", safe_url, exc)
    finally:
        if owns_session:
            await sess.close()

    return parse_spotify_oembed_payload(payload, page_html)


_YOUTUBE_FALLBACK_CLIENTS: tuple[str, ...] = (
    "android_vr",
    "tv",
    "mweb",
    "tv_embedded",
    "ios",
    "web_safari",
    "web",
)
_YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
})
_QUERY_REDACT_RE = re.compile(r"(https?://[^\s?#\"'<>]+)\?[^\s#\"'<>]*")
_BARE_QUERY_SECRET_RE = re.compile(
    r"([?&](?:token|access_token|auth|sig|signature|key|api_key|apikey|cookie|cookies|password|pass|session)=)[^&\s#\"'<>]+",
    re.IGNORECASE,
)


def _safe_log_text(text: str, limit: int = 220) -> str:
    raw = (text or "").strip()
    if _redact_url_for_log is not None:
        raw = _redact_url_for_log(raw)
    else:
        raw = _QUERY_REDACT_RE.sub(r"\1?[REDACTED_QUERY]", raw)
    raw = _BARE_QUERY_SECRET_RE.sub(r"\1[REDACTED]", raw)
    return raw[:limit]


def _is_youtube_music_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    except ValueError as exc:
        logger.warning("URL inválida al detectar host de YouTube en música: %s", exc)
        return False
    return host in _YOUTUBE_HOSTS


def _is_youtube_retryable_error(err_text: str) -> bool:
    low = (err_text or "").lower()
    if classify_youtube_error is not None:
        kind = classify_youtube_error(err_text)
        if kind in {
            "po_token_required",
            "cookies_expired",
            "no_formats",
            "outdated_ytdlp",
            "sign_in_challenge",
            "ip_or_rate_limited",
            "age_or_login",
        }:
            return True
    return any(
        tok in low
        for tok in (
            "sign in to confirm you",
            "not a bot",
            "confirm your age",
            "login required",
            "accounts.google.com",
            "cookies are no longer valid",
            "po token",
            "bot detection",
            "no video formats found",
            "requested format is not available",
            "http error 403",
            "forbidden",
        )
    )


def _resolve_music_youtube_cookies(bin_dir: Path, data_dir: Path | None = None) -> Path | None:
    """Resuelve youtube_cookies.txt igual que uploader.py y /setytcookies (sin leer ni loguear valores)."""
    base_dir = Path(__file__).resolve().parent.parent
    candidates: list[Path] = []
    search_dirs: list[Path] = []
    if data_dir is not None:
        search_dirs.append(Path(data_dir))
    data_dir_env = os.getenv("DATA_DIR", "").strip()
    if data_dir_env:
        search_dirs.append(Path(data_dir_env).expanduser())
    search_dirs.append(bin_dir.resolve().parent / "data")
    search_dirs.append(base_dir / "data")

    for ddir in search_dirs:
        if resolve_youtube_cookies_path is not None:
            candidates.append(Path(resolve_youtube_cookies_path(data_dir=ddir)))
        else:
            env_ck = os.getenv("YOUTUBE_COOKIES_FILE", "").strip()
            if env_ck:
                candidates.append(Path(env_ck))
            candidates.append(ddir / "youtube_cookies.txt")

    seen: set[str] = set()
    for cand in candidates:
        try:
            resolved = cand.expanduser().resolve()
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            if is_safe_cookie_storage_path is not None:
                if not is_safe_cookie_storage_path(resolved):
                    continue
            else:
                low_parts = {p.lower() for p in resolved.parts}
                if "public" in low_parts or "assets" in low_parts:
                    continue
            if resolved.is_file() and resolved.stat().st_size > 0:
                return resolved
        except OSError as exc:
            logger.warning("No se pudo inspeccionar ruta de cookies de YouTube (%s): %s", cand.name, exc)
    return None


def _clear_partial_source_files(work_dir: Path) -> None:
    for item in work_dir.iterdir():
        if item.is_file() and item.name.startswith("source."):
            try:
                item.unlink()
            except OSError as exc:
                logger.warning("No se pudo limpiar archivo parcial de audio (%s): %s", item.name, exc)


async def _download_fallback_audio_stream(
    fb_url: str,
    dest_path: Path,
    headers: dict[str, str],
    *,
    timeout_sec: float = 180.0,
    max_bytes: int = 250 * 1024 * 1024,
) -> Path:
    safe_fb = _validate_external_url(fb_url)
    req_headers = {"User-Agent": DEFAULT_HTTP_UA, **headers}
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    total = 0
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as sess:
        async with sess.get(safe_fb, headers=req_headers, allow_redirects=True) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Respaldo de audio devolvió HTTP {resp.status}.")
            with dest_path.open("wb") as fh:
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError("El stream de respaldo excede el tamaño máximo permitido.")
                    fh.write(chunk)
    if total == 0:
        raise RuntimeError("El stream de respaldo llegó vacío.")
    return dest_path


async def _run_ytdlp_cmd(
    args: list[str],
    bin_dir: Path,
    timeout: float = 45.0,
    *,
    data_dir: Path | None = None,
    youtube_player_client: str | None = None,
    impersonate: bool = False,
    use_cookies: bool = True,
) -> tuple[int, str, str]:
    ytdlp_bin = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    if not ytdlp_bin:
        return 1, "", "yt-dlp no está disponible en el servidor."
    ytdlp_parts = shlex.split(ytdlp_bin)
    if not ytdlp_parts:
        return 1, "", "yt-dlp no está disponible en el servidor."
    env = build_disk_safe_env(bin_dir)
    extra_flags: list[str] = []
    target_url = next((str(a) for a in args if str(a).startswith(("http://", "https://"))), "")
    is_yt_call = any(
        tok in str(a).lower()
        for a in args
        for tok in ("youtube.com", "youtu.be", "music.youtube.com", "ytsearch", "ytmsearch")
    )
    if is_yt_call:
        extra_flags.extend(await asyncio.to_thread(build_ytdlp_youtube_args, ytdlp_bin, bin_dir=bin_dir))
        if youtube_player_client:
            extra_flags.extend(["--extractor-args", f"youtube:player_client={youtube_player_client}"])
        if impersonate:
            extra_flags.extend(["--impersonate", "chrome"])
        ck_path: Path | None = None
        if use_cookies and "--cookies" not in args:
            ck_path = _resolve_music_youtube_cookies(bin_dir, data_dir=data_dir)
            if ck_path is not None:
                extra_flags.extend(["--cookies", str(ck_path)])
        yt_ver = await asyncio.to_thread(get_ytdlp_version, ytdlp_bin)
        js_rt = await asyncio.to_thread(detect_js_runtime, bin_dir)
        js_ver = (
            (await asyncio.to_thread(get_js_runtime_version, js_rt[0], js_rt[1]))[0]
            if js_rt
            else ""
        )
        ck_bytes = 0
        if ck_path is not None:
            try:
                ck_bytes = int(ck_path.stat().st_size)
            except OSError as exc:
                logger.warning("No se pudo leer tamaño de cookies de YouTube: %s", exc)
        logger.info(
            "Music yt-dlp intento: exe=%s ver=%s js=%s:%s client=%s cookies=%s cookie_bytes=%d impersonate=%s",
            ytdlp_bin,
            yt_ver or "?",
            js_rt[0] if js_rt else "no",
            js_ver or "?",
            youtube_player_client or "default",
            "present" if ck_path is not None else "absent",
            ck_bytes,
            bool(impersonate),
        )
    if target_url and "--proxy" not in args:
        active_proxy = net_guard.get_active_proxy(target_url)
        if active_proxy:
            extra_flags.extend(["--proxy", active_proxy])
    cmd = [*ytdlp_parts, "--no-warnings", *extra_flags, *args]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", "La consulta de música excedió el tiempo límite."
    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


async def search_music(
    query_or_url: str,
    bin_dir: Path,
    *,
    limit: int = 20,
    session: aiohttp.ClientSession | None = None,
    data_dir: Path | None = None,
) -> list[MusicTrack]:
    """Busca canciones por texto o resuelve un enlace de Spotify, SoundCloud o YouTube Music."""
    raw = (query_or_url or "").strip()
    if not raw:
        return []

    if raw.startswith(("http://", "https://")):
        safe_url = _validate_external_url(raw)
        if is_spotify_url(safe_url):
            sp_title, sp_artist, sp_thumb = await resolve_spotify_url(safe_url, session=session)
            if not sp_title:
                raise ValueError("No se pudo leer la canción de ese enlace de Spotify (¿es privado o inválido?).")
            search_q = f"{sp_artist} {sp_title} audio".strip() if sp_artist else f"{sp_title} audio"
            rc, out, err = await _run_ytdlp_cmd(
                ["--flat-playlist", "--dump-json", f"ytsearch{min(8, max(3, limit))}:{search_q}"],
                bin_dir,
                data_dir=data_dir,
            )
            if rc != 0 and not out.strip():
                raise RuntimeError(_safe_log_text(err) or "No se pudo encontrar la canción en YouTube.")
            tracks = parse_ytdlp_music_entries(out, default_source="spotify", limit=min(8, limit))
            if tracks and sp_thumb:
                tracks[0].thumbnail_url = sp_thumb
                tracks[0].title = sp_title
                if sp_artist:
                    tracks[0].artist = sp_artist
            return tracks

        rc, out, err = await _run_ytdlp_cmd(
            ["--no-playlist", "--dump-json", safe_url],
            bin_dir,
            data_dir=data_dir,
        )
        if rc != 0 and not out.strip():
            raise RuntimeError(_safe_log_text(err) or "No se pudo leer ese enlace de audio.")
        tracks = parse_ytdlp_music_entries(out, default_source="soundcloud" if is_soundcloud_url(safe_url) else "youtube", limit=1)
        return tracks

    rc, out, err = await _run_ytdlp_cmd(
        ["--flat-playlist", "--dump-json", f"ytsearch{max(1, min(limit, 30))}:{raw}"],
        bin_dir,
        data_dir=data_dir,
    )
    if rc != 0 and not out.strip():
        raise RuntimeError(_safe_log_text(err) or "No se encontraron resultados de música.")
    return parse_ytdlp_music_entries(out, default_source="youtube", limit=limit)


def parse_lrclib_entry(item: dict[str, Any]) -> LyricsResult | None:
    if not isinstance(item, dict):
        return None
    plain = str(item.get("plainLyrics") or "").strip()
    synced = str(item.get("syncedLyrics") or "").strip()
    instrumental = bool(item.get("instrumental"))
    if not plain and not synced and not instrumental:
        return None
    if not plain and synced:
        # Derivar versión legible quitando marcas [mm:ss.xx]
        plain = "\n".join(
            re.sub(r"^\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]\s*", "", ln).strip()
            for ln in synced.splitlines()
        ).strip()
    return LyricsResult(
        track_name=str(item.get("trackName") or "").strip(),
        artist_name=str(item.get("artistName") or "").strip(),
        album_name=str(item.get("albumName") or "").strip(),
        duration_sec=int(round(float(item.get("duration") or 0))),
        plain_lyrics=plain,
        synced_lyrics=synced,
        instrumental=instrumental,
        source="LRCLIB",
    )


def pick_best_lrclib_result(
    items: list[dict[str, Any]],
    *,
    duration_sec: int = 0,
    artist_hint: str = "",
) -> LyricsResult | None:
    best: LyricsResult | None = None
    best_score = -10_000
    artist_low = (artist_hint or "").strip().lower()
    for raw in items:
        parsed = parse_lrclib_entry(raw)
        if parsed is None:
            continue
        score = 0
        if parsed.synced_lyrics:
            score += 40
        if parsed.plain_lyrics:
            score += 20
        if artist_low and artist_low in parsed.artist_name.lower():
            score += 35
        if duration_sec > 0 and parsed.duration_sec > 0:
            diff = abs(parsed.duration_sec - duration_sec)
            if diff <= 3:
                score += 40
            elif diff <= 10:
                score += 20
            elif diff > 45:
                score -= 25
        if score > best_score:
            best_score = score
            best = parsed
    return best


async def fetch_lrclib_lyrics(
    title: str,
    artist: str = "",
    *,
    duration_sec: int = 0,
    album: str = "",
    session: aiohttp.ClientSession | None = None,
) -> LyricsResult | None:
    """Obtiene letras normales y sincronizadas (.lrc) desde la API pública LRCLIB."""
    clean_title, clean_artist = clean_track_title_and_artist(title, artist)
    if not clean_title:
        return None
    headers = {"User-Agent": LRCLIB_USER_AGENT, "Accept": "application/json"}
    owns_session = session is None
    sess = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12))
    try:
        # 1. Coincidencia exacta cuando tenemos título + artista
        if clean_artist:
            params: dict[str, Any] = {
                "track_name": clean_title,
                "artist_name": clean_artist,
            }
            if album:
                params["album_name"] = album
            if duration_sec > 0:
                params["duration"] = str(int(duration_sec))
            try:
                async with sess.get(f"{LRCLIB_API_BASE}/get", params=params, headers=headers) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        parsed = parse_lrclib_entry(data) if isinstance(data, dict) else None
                        if parsed is not None:
                            return parsed
            except Exception as exc:
                logger.debug("LRCLIB /get falló: %s", exc)

        # 2. Búsqueda flexible por texto libre
        queries: list[str] = []
        if clean_artist:
            queries.append(f"{clean_artist} {clean_title}")
        queries.append(clean_title)
        for q in queries:
            try:
                async with sess.get(f"{LRCLIB_API_BASE}/search", params={"q": q}, headers=headers) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json(content_type=None)
                    if isinstance(data, list) and data:
                        picked = pick_best_lrclib_result(
                            data,
                            duration_sec=duration_sec,
                            artist_hint=clean_artist,
                        )
                        if picked is not None:
                            return picked
            except Exception as exc:
                logger.debug("LRCLIB /search falló para %r: %s", q, exc)
    finally:
        if owns_session:
            await sess.close()
    return None


def build_ffmpeg_audio_args(
    src_path: Path,
    dst_path: Path,
    fmt: str = "mp3",
    *,
    cover_path: Path | None = None,
    title: str = "",
    artist: str = "",
    album: str = "",
) -> list[str]:
    """Construye los argumentos de FFmpeg para convertir audio e incrustar portada y etiquetas."""
    target_fmt = (fmt or "mp3").strip().lower().lstrip(".")
    if target_fmt not in SUPPORTED_AUDIO_FORMATS:
        target_fmt = "mp3"
    use_cover = bool(cover_path is not None and target_fmt in {"mp3", "m4a", "flac"})

    args: list[str] = ["-y", "-hide_banner", "-loglevel", "error", "-i", str(src_path)]
    if use_cover and cover_path is not None:
        args.extend(["-i", str(cover_path), "-map", "0:a:0", "-map", "1:v:0"])
    else:
        args.extend(["-map", "0:a:0", "-vn"])

    if target_fmt == "mp3":
        args.extend(["-c:a", "libmp3lame", "-b:a", "320k", "-id3v2_version", "3"])
        if use_cover:
            args.extend(["-c:v", "mjpeg", "-disposition:v:0", "attached_pic"])
    elif target_fmt == "m4a":
        args.extend(["-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart"])
        if use_cover:
            args.extend(["-c:v", "mjpeg", "-disposition:v:0", "attached_pic"])
    elif target_fmt == "opus":
        args.extend(["-c:a", "libopus", "-b:a", "192k", "-vbr", "on"])
    elif target_fmt == "flac":
        args.extend(["-c:a", "flac"])
        if use_cover:
            args.extend(["-c:v", "mjpeg", "-disposition:v:0", "attached_pic"])

    if title:
        args.extend(["-metadata", f"title={title[:120]}"])
    if artist:
        args.extend(["-metadata", f"artist={artist[:100]}"])
    if album:
        args.extend(["-metadata", f"album={album[:100]}"])

    args.append(str(dst_path))
    return args


async def _download_cover_art(thumb_url: str, dest_path: Path, max_bytes: int = 5 * 1024 * 1024) -> Path | None:
    if not thumb_url:
        return None
    try:
        safe_url = _validate_external_url(thumb_url)
    except ValueError:
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as sess:
            async with sess.get(safe_url, headers={"User-Agent": DEFAULT_HTTP_UA}, allow_redirects=True) as resp:
                if resp.status != 200:
                    return None
                raw = await resp.read()
                if not raw or len(raw) > max_bytes or len(raw) < 256:
                    return None
                dest_path.write_bytes(raw)
                return dest_path
    except Exception as exc:
        logger.debug("No se pudo descargar portada (%s): %s", safe_url, exc)
        return None


async def download_and_tag_audio(
    track: MusicTrack,
    dest_dir: Path,
    bin_dir: Path,
    fmt: str = "mp3",
    *,
    data_dir: Path | None = None,
) -> tuple[Path, Path | None, int]:
    """Descarga audio con yt-dlp, incrusta carátula + metadatos con FFmpeg y devuelve (audio, thumb, duracion)."""
    target_fmt = (fmt or "mp3").strip().lower().lstrip(".")
    if target_fmt not in SUPPORTED_AUDIO_FORMATS:
        target_fmt = "mp3"
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_url = _validate_external_url(track.url)
    yt_mode = _is_youtube_music_url(safe_url)

    work_dir = Path(tempfile.mkdtemp(prefix="mus_", dir=str(dest_dir)))
    raw_audio_tpl = str(work_dir / "source.%(ext)s")
    cover_path = work_dir / "cover.jpg"
    final_name = sanitize_audio_filename(track.title, track.artist, target_fmt)
    final_path = dest_dir / final_name

    try:
        base_args = [
            "--no-playlist",
            "-f",
            "bestaudio/best",
            "-o",
            raw_audio_tpl,
            safe_url,
        ]
        rc, _out, err = await _run_ytdlp_cmd(
            base_args,
            bin_dir,
            timeout=180.0,
            data_dir=data_dir,
        )
        yt_real_err = err if rc != 0 else ""

        if rc != 0 and yt_mode and _is_youtube_retryable_error(err):
            for yt_client in _YOUTUBE_FALLBACK_CLIENTS:
                _clear_partial_source_files(work_dir)
                logger.info("Music: reintentando YouTube con player_client=%s...", yt_client)
                rc_yt, _out_yt, err_yt = await _run_ytdlp_cmd(
                    base_args,
                    bin_dir,
                    timeout=180.0,
                    data_dir=data_dir,
                    youtube_player_client=yt_client,
                )
                if rc_yt == 0 and any(p.is_file() and p.name.startswith("source.") for p in work_dir.iterdir()):
                    rc = 0
                    break
                if err_yt and "no such option" not in err_yt.lower():
                    yt_real_err = err_yt

            if rc != 0 and await asyncio.to_thread(ensure_curl_cffi, bin_dir):
                _clear_partial_source_files(work_dir)
                logger.info("Music: reintentando YouTube con --impersonate chrome...")
                rc_imp, _out_imp, err_imp = await _run_ytdlp_cmd(
                    base_args,
                    bin_dir,
                    timeout=180.0,
                    data_dir=data_dir,
                    impersonate=True,
                )
                if rc_imp == 0 and any(p.is_file() and p.name.startswith("source.") for p in work_dir.iterdir()):
                    rc = 0
                elif err_imp and "no such option" not in err_imp.lower():
                    yt_real_err = err_imp

            if rc != 0:
                ck_present = _resolve_music_youtube_cookies(bin_dir, data_dir=data_dir) is not None
                cookies_dead = "cookies are no longer valid" in (yt_real_err or err or "").lower()
                if ck_present:
                    _clear_partial_source_files(work_dir)
                    logger.warning(
                        "Music YouTube: comparando extracción sin cookies tras fallar con cookies (archivo conservado; cookies_expired=%s).",
                        cookies_dead,
                    )
                    rc_nc, _out_nc, err_nc = await _run_ytdlp_cmd(
                        base_args,
                        bin_dir,
                        timeout=180.0,
                        data_dir=data_dir,
                        use_cookies=False,
                    )
                    if rc_nc == 0 and any(p.is_file() and p.name.startswith("source.") for p in work_dir.iterdir()):
                        logger.info("Music YouTube: la extracción sin cookies funcionó; revisar la sesión almacenada.")
                        rc = 0
                    else:
                        logger.warning(
                            "Music YouTube: extracción sin cookies también falló (resultado=%s).",
                            classify_youtube_error(err_nc) if classify_youtube_error is not None else "unknown",
                        )

            if rc != 0 and resolve_youtube_fallback_stream is not None:
                _clear_partial_source_files(work_dir)
                fb_res = await resolve_youtube_fallback_stream(
                    safe_url,
                    audio_only=True,
                    validate_url_fn=_validate_external_url,
                )
                if fb_res is not None:
                    fb_url, fb_label, fb_headers = fb_res
                    logger.info("Music YouTube: usando respaldo anónimo (%s).", fb_label)
                    try:
                        if any(tok in fb_url.lower() for tok in (".m3u8", ".mpd")):
                            fb_args = [
                                "--no-playlist",
                                "-f",
                                "bestaudio/best",
                                "-o",
                                raw_audio_tpl,
                                fb_url,
                            ]
                            rc_fb, _out_fb, err_fb = await _run_ytdlp_cmd(
                                fb_args,
                                bin_dir,
                                timeout=180.0,
                                data_dir=data_dir,
                                use_cookies=False,
                            )
                            if rc_fb == 0 and any(p.is_file() and p.name.startswith("source.") for p in work_dir.iterdir()):
                                rc = 0
                            elif err_fb:
                                logger.warning(
                                    "Music YouTube: respaldo segmentado (%s) falló: %s",
                                    fb_label,
                                    _safe_log_text(err_fb, 180),
                                )
                        else:
                            ext_out = ".webm" if "webm" in fb_url.lower() else ".m4a"
                            await _download_fallback_audio_stream(
                                fb_url,
                                work_dir / f"source{ext_out}",
                                fb_headers,
                                timeout_sec=180.0,
                            )
                            rc = 0
                    except Exception as exc:
                        logger.warning("Music YouTube: descarga por respaldo (%s) falló: %s", fb_label, exc)

        if rc != 0:
            if yt_mode and format_youtube_blocked_message is not None and _is_youtube_retryable_error(yt_real_err or err):
                raise RuntimeError(format_youtube_blocked_message(yt_real_err or err, used_fallback=True))
            raise RuntimeError(_safe_log_text(yt_real_err or err) or "No se pudo descargar el audio de esa canción.")

        downloaded = [p for p in work_dir.iterdir() if p.is_file() and p.name.startswith("source.")]
        if not downloaded:
            raise RuntimeError("La descarga terminó sin generar archivo de audio.")
        src_audio = downloaded[0]

        downloaded_cover = await _download_cover_art(track.thumbnail_url, cover_path)
        ffmpeg_bin, _ffprobe_bin = await asyncio.to_thread(ensure_ffmpeg, bin_dir)
        if not ffmpeg_bin:
            raise RuntimeError("FFmpeg no está disponible para convertir el audio.")

        ff_args = build_ffmpeg_audio_args(
            src_audio,
            final_path,
            target_fmt,
            cover_path=downloaded_cover,
            title=track.title,
            artist=track.artist,
            album=track.album,
        )
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            *ff_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _o, ff_err = await asyncio.wait_for(proc.communicate(), timeout=180.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError("La conversión de audio tardó demasiado.")

        if proc.returncode != 0 or not final_path.is_file() or final_path.stat().st_size == 0:
            raise RuntimeError(ff_err.decode("utf-8", errors="replace").strip()[:220] or "Error convirtiendo audio con FFmpeg.")

        thumb_out: Path | None = None
        if downloaded_cover is not None and downloaded_cover.is_file():
            thumb_out = dest_dir / f"{final_path.stem}_thumb.jpg"
            try:
                await asyncio.to_thread(shutil.copy2, downloaded_cover, thumb_out)
            except Exception:
                thumb_out = None

        return final_path, thumb_out, int(track.duration_sec or 0)
    finally:
        await asyncio.to_thread(shutil.rmtree, work_dir, True)
