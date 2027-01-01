"""Cliente modular para Mega-MKV (búsqueda, estrenos, series, pastesmkv.xyz y contraseñas)."""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass, field
import html as html_lib
from html.parser import HTMLParser
import json
import logging
import re
import time
import unicodedata
import weakref
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlparse, urlunparse

import aiohttp

from core import net_guard
from core.compucalitv import (
    CompucaliCatalogItem,
    CompucaliDownloadSource,
    CompucaliEpisodeInfo,
    CompucaliPlayerSource,
    CompucaliPost,
    CompucaliServerCandidate,
    extract_archive_passwords_from_text,
    format_compucali_provider_label,
    group_compucalitv_host_sources,
)
from core.ffmpeg_bootstrap import has_curl_cffi
from core.host_extractors import identify_file_host, sort_urls_by_host_health
from core.imdb_meta import significant_query_tokens
from core.series_extractor import SeasonInfo, SeriesCatalog, SeriesEpisode
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.mega_mkv")

MEGA_MKV_BASE = "https://mega-mkv.com"
MEGA_MKV_WP_API = f"{MEGA_MKV_BASE}/wp-json/wp/v2"

MEGA_MKV_HOSTS: frozenset[str] = frozenset({"mega-mkv.com", "www.mega-mkv.com"})
PASTES_MKV_HOSTS: frozenset[str] = frozenset(
    {"pastesmkv.xyz", "www.pastesmkv.xyz", "mkv-pastes.com", "www.mkv-pastes.com"}
)
_EXTERNAL_SHORTENER_HOSTS: frozenset[str] = frozenset(
    {
        "xl.gl",
        "uii.io",
        "ouo.io",
        "ouo.press",
        "tii.la",
        "shrinkearn.com",
        "shrinkme.io",
        "fc.lc",
        "exe.io",
        "cuty.io",
        "oke.io",
        "bc.vc",
    }
)

MEGA_MKV_DEFAULT_ARCHIVE_PASSWORDS: tuple[str, ...] = (
    "Www.Mega-Mkv.com",
    "www.mega-mkv.com",
    "mega-mkv.com",
    "Mega-Mkv.com",
)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_WP_CAT_ESTRENOS = 102028
_WP_CAT_SERIES_MKV = 55
_WP_CAT_ANIME = 120
_WP_CAT_1080P = 30
_WP_CAT_720P = 29
_WP_CAT_4K = 70
_WP_CAT_CASTELLANO = 1356

_HOST_PRIO_ORDER: dict[str, int] = {
    "pixeldrain": 0,
    "gofile": 1,
    "mediafire": 2,
    "mega": 3,
    "transfer": 4,
    "megaup": 5,
    "buzzheavier": 6,
    "gdrive": 7,
    "dropbox": 8,
    "krakenfiles": 9,
    "1fichier": 14,
    "akirabox": 22,
    "1cloudfile": 23,
}

_POST_CACHE: dict[str, tuple[float, MegaMkvPost]] = {}
_SEARCH_CACHE: dict[str, tuple[float, list[MegaMkvSearchResult]]] = {}
_PASTE_CACHE: dict[str, tuple[float, ParsedPasteResult]] = {}
_FS_CACHE: dict[str, tuple[float, str]] = {}
_POST_TTL_SEC = 600.0
_SEARCH_TTL_SEC = 180.0
_PASTE_TTL_SEC = 600.0
_MAX_CACHE_ENTRIES = 64

_MMKV_CURL_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()
_MMKV_AIO_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)

_LAST_HTTP_FETCH_META: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "mmkv_last_http_meta", default=None
)
_LAST_WP_FETCH_META: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "mmkv_last_wp_meta", default=None
)
_LAST_POST_DIAGNOSTICS: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "mmkv_last_post_diagnostics", default=None
)


def _safe_log_url(url: str) -> str:
    """Devuelve esquema + host + ruta sin query string ni credenciales para logging seguro."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        p = urlparse(raw)
        if p.scheme and p.netloc:
            host = p.hostname or p.netloc
            return f"{p.scheme}://{host}{p.path or '/'}"[:120]
    except Exception as exc:
        logger.debug("No se pudo sanitizar URL Mega-MKV (%s): %s", type(exc).__name__, raw[:40])
    return raw.split("?", 1)[0].split("#", 1)[0][:120]


def _sanitize_exc_text(exc: BaseException) -> str:
    """Formatea un resumen acotado de excepción sin query strings, fragmentos ni credenciales."""
    txt = str(exc or "").strip()
    if txt:
        txt = re.sub(r"://[^/\s@]+@", "://***@", txt)
        txt = re.sub(r"\?[^\s\"'#]+", "?...", txt)
        txt = re.sub(r"(https?://[^\s\"'#]+)#[^\s\"']+", r"\1#...", txt)
    return f"{type(exc).__name__}: {txt[:120]}" if txt else type(exc).__name__


def get_last_mega_mkv_diagnostic() -> dict[str, Any]:
    """Devuelve el último diagnóstico estructurado registrado por fetch_mega_mkv_post()."""
    snap = _LAST_POST_DIAGNOSTICS.get()
    return dict(snap) if isinstance(snap, dict) else {}


@dataclass(slots=True)
class MegaMkvSearchResult:
    post_id: int
    title: str
    original_title: str
    slug: str
    post_type: str
    url: str
    year: str = ""
    rating: str = ""
    runtime_min: int = 0
    overview: str = ""
    poster_url: str = ""
    languages: list[str] = field(default_factory=list)
    language_score: int = 0


@dataclass(slots=True)
class MegaMkvBlock:
    quality: str
    height: int = 0
    size_label: str = ""
    size_bytes: int = 0
    format_name: str = "MKV"
    languages: list[str] = field(default_factory=list)
    language_score: int = 0
    paste_urls: list[str] = field(default_factory=list)
    short_urls: list[str] = field(default_factory=list)
    vip_urls: list[str] = field(default_factory=list)


@dataclass(slots=True)
class MegaMkvPost:
    post_id: int
    title: str
    original_title: str
    slug: str
    post_type: str  # "movies" | "tvshows" | "animes" | "episodes"
    url: str
    runtime_min: int = 0
    rating: str = ""
    overview: str = ""
    year: str = ""
    poster_url: str = ""
    backdrop_url: str = ""
    season_number: int = 0
    episode_number: int = 0
    series_title: str = ""
    series_slug: str = ""
    series_url: str = ""
    genres: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    servers: list[str] = field(default_factory=list)
    player_sources: list[CompucaliPlayerSource] = field(default_factory=list)
    downloads: list[CompucaliDownloadSource] = field(default_factory=list)
    episodes: list[CompucaliEpisodeInfo] = field(default_factory=list)
    passwords: list[str] = field(default_factory=list)
    blocks: list[MegaMkvBlock] = field(default_factory=list)
    turnstile_only: bool = False
    vip_only: bool = False
    shortener_only: bool = False
    protected_notice: str = ""
    language_score: int = 0
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class PasteEpisodeEntry:
    season: int
    episode: int
    episode_label: str
    provider: str
    fs_url: str


@dataclass(slots=True)
class ParsedPasteResult:
    paste_url: str
    title: str = ""
    passwords: list[str] = field(default_factory=list)
    movie_links: list[tuple[str, str]] = field(default_factory=list)  # (provider_hint, fs_or_direct_url)
    episodes: list[PasteEpisodeEntry] = field(default_factory=list)
    shortener_links: list[str] = field(default_factory=list)


def clear_mega_mkv_cache() -> None:
    _POST_CACHE.clear()
    _SEARCH_CACHE.clear()
    _PASTE_CACHE.clear()
    _FS_CACHE.clear()


def _prune_cache(cache: dict[str, tuple[float, Any]], ttl: float) -> None:
    now = time.monotonic()
    expired = [k for k, (ts, _) in cache.items() if now - ts >= ttl]
    for k in expired:
        cache.pop(k, None)
    if len(cache) > _MAX_CACHE_ENTRIES:
        for k in list(cache.keys())[: len(cache) - _MAX_CACHE_ENTRIES]:
            cache.pop(k, None)


def is_mega_mkv_url(url: str) -> bool:
    """Devuelve True si la URL pertenece a mega-mkv.com o a sus dominios de paste soportados."""
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host in MEGA_MKV_HOSTS or host in PASTES_MKV_HOSTS


def is_pastesmkv_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host in PASTES_MKV_HOSTS


def parse_mega_mkv_episode_param(url: str) -> tuple[int, int] | None:
    """Extrae (season, episode) si la URL tiene ?mmkv_ep=T01E05."""
    qs = parse_qs(urlparse((url or "").strip()).query)
    raw = (qs.get("mmkv_ep") or [""])[0].strip()
    if not raw:
        return None
    m = re.match(r"^(?:T?0*(\d{1,2})[Ex])?0*(\d{1,4})$", raw, re.IGNORECASE)
    if not m:
        return None
    sea = max(1, int(m.group(1) or 1))
    ep = max(1, int(m.group(2) or 1))
    return sea, ep


def has_mega_mkv_episode_param(url: str) -> bool:
    return parse_mega_mkv_episode_param(url) is not None


def strip_mega_mkv_episode_param(url: str) -> str:
    clean = (url or "").strip()
    parsed = urlparse(clean)
    if not parsed.query:
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
    pairs = [(k, v) for k, v in parse_qs(parsed.query).items() if k != "mmkv_ep"]
    flat_pairs = [(k, item) for k, vals in pairs for item in vals]
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", urlencode(flat_pairs), ""))


def build_mega_mkv_episode_url(post_url: str, season: int, episode: int) -> str:
    base = strip_mega_mkv_episode_param(post_url)
    parsed = urlparse(base)
    sep = "&" if parsed.query else "?"
    return f"{base}{sep}mmkv_ep=T{max(1, int(season or 1)):02d}E{max(1, int(episode or 1)):02d}"


def is_mega_mkv_series_url(url: str) -> bool:
    """Heurística de URL para detectar series de Mega-MKV (sin parámetro de episodio único)."""
    if not is_mega_mkv_url(url) or is_pastesmkv_url(url) or has_mega_mkv_episode_param(url):
        return False
    low = (url or "").lower()
    return bool(
        "/temporada-" in low
        or "-temporada-" in low
        or "/series-mkv" in low
        or re.search(r"-t\d{1,2}-mkv", low)
    )


def parse_mega_mkv_catalog_route(url: str) -> str | None:
    """Identifica portada o rutas de categoría en Mega-MKV para abrir /estrenos."""
    if not is_mega_mkv_url(url) or is_pastesmkv_url(url):
        return None
    parsed = urlparse((url or "").strip())
    segs = [s.lower() for s in parsed.path.split("/") if s.strip()]
    if not segs:
        return "estrenos"
    if segs[0] == "category" and len(segs) >= 2:
        cat = segs[1]
        if cat in {"estrenos", "estreno"}:
            return "estrenos"
        if cat in {"series-mkv", "series", "serie"}:
            return "tvshows"
        if cat in {"anime", "animes"}:
            return "animes"
        if cat in {"1080p", "720p", "4k-ultra-hd", "pelicula-de-tv", "espanol-castellano"}:
            return "movies"
    if len(segs) == 1 and segs[0] in {"estrenos", "series-mkv", "anime"}:
        return {"estrenos": "estrenos", "series-mkv": "tvshows", "anime": "animes"}[segs[0]]
    return None


def _norm_text(raw: str) -> str:
    norm = unicodedata.normalize("NFD", raw or "")
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.lower().split())


def score_mega_mkv_language_and_format(raw_text: str, categories: list[int] | None = None) -> int:
    """Puntúa preferencia del usuario: priorizar Español Latino o Dual MKV."""
    low = _norm_text(raw_text)
    cats = set(categories or [])
    score = 0
    has_latino = "latino" in low
    has_dual = "dual" in low or "triall" in low or "trial" in low
    has_cast = "castellano" in low or _WP_CAT_CASTELLANO in cats
    has_vose = "v.o.s.e" in low or "vose" in low or "subtitul" in low
    has_mkv = "mkv" in low

    if has_latino and has_dual:
        score += 45
    elif has_latino:
        score += 32
    elif has_dual and not has_cast:
        score += 22
    elif has_dual:
        score += 12

    if has_mkv:
        score += 10
    if not has_latino and (has_cast or has_vose):
        score -= 10
    return score


def parse_mega_mkv_height(raw_text: str) -> int:
    low = _norm_text(raw_text)
    if (
        any(tok in low for tok in ("2160p", "3840x2160", "3840×2160", "4k", "uhd"))
        or re.search(r"\b(?:3840|4096)\s*[x×]\s*\d{3,4}\b", low)
    ):
        return 2160
    if (
        "1080p" in low
        or re.search(r"\b1920\s*[x×]\s*\d{3,4}\b", low)
        or re.search(r"\b\d{3,4}\s*[x×]\s*1080\b", low)
    ):
        return 1080
    if "720p" in low or re.search(r"\b1280\s*[x×]\s*\d{3,4}\b", low):
        return 720
    if "480p" in low:
        return 480
    if "360p" in low:
        return 360
    return 0


def parse_mega_mkv_size_bytes(raw_text: str) -> tuple[str, int]:
    m = re.search(r"(~?\s*\d+(?:[.,]\d+)?\s*(?:TB|GB|MB|KB))", raw_text or "", re.IGNORECASE)
    if not m:
        return "", 0
    label = " ".join(m.group(1).split())
    m_num = re.search(r"(\d+(?:[.,]\d+)?)\s*(TB|GB|MB|KB)", label, re.IGNORECASE)
    if not m_num:
        return label, 0
    val = float(m_num.group(1).replace(",", "."))
    unit = m_num.group(2).upper()
    mult = {"KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}.get(unit, 1)
    return label, int(val * mult)


def _strip_tags(raw: str) -> str:
    txt = re.sub(r"<(?:br|/?p|/?div|/?li|/?tr|/?h[1-6])[^>]*>", "\n", raw or "", flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", " ", txt)
    return " ".join(html_lib.unescape(txt).split()).strip()


def _is_real_aiohttp_client_session() -> bool:
    cls = getattr(aiohttp, "ClientSession", None)
    return bool(cls is not None and getattr(cls, "__module__", "").startswith("aiohttp"))


async def _get_mmkv_curl_session() -> Any | None:
    if not has_curl_cffi():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _MMKV_CURL_SESSIONS.get(loop)
    if sess is not None and not getattr(sess, "_closed", False):
        return sess
    from curl_cffi.requests import AsyncSession

    sess = AsyncSession(impersonate="chrome", timeout=16)
    _MMKV_CURL_SESSIONS[loop] = sess
    return sess


async def _get_mmkv_aio_session() -> aiohttp.ClientSession | None:
    if not _is_real_aiohttp_client_session():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _MMKV_AIO_SESSIONS.get(loop)
    if sess is not None and not getattr(sess, "closed", True):
        return sess
    connector = aiohttp.TCPConnector(limit=16, ttl_dns_cache=300) if hasattr(aiohttp, "TCPConnector") else None
    kw: dict[str, Any] = {"timeout": aiohttp.ClientTimeout(total=16)}
    if connector is not None:
        kw["connector"] = connector
    sess = aiohttp.ClientSession(**kw)
    _MMKV_AIO_SESSIONS[loop] = sess
    return sess


async def close_shared_megamkv_sessions() -> None:
    for loop in list(_MMKV_AIO_SESSIONS.keys()):
        sess = _MMKV_AIO_SESSIONS.pop(loop, None)
        if sess is not None and not getattr(sess, "closed", True):
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión aiohttp de Mega-MKV: %s", exc)
    for loop in list(_MMKV_CURL_SESSIONS.keys()):
        sess = _MMKV_CURL_SESSIONS.pop(loop, None)
        if sess is not None:
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión curl_cffi de Mega-MKV: %s", exc)


async def _fetch_text_with_meta(
    url: str,
    *,
    referer: str = "",
    allow_redirects: bool = True,
) -> tuple[int, str, str, dict[str, str]]:
    """Descarga HTML o JSON con net_guard, curl_cffi y respaldo aiohttp/urllib."""
    clean_u = _validate_external_url(url)
    hdrs = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
    }
    if referer:
        hdrs["Referer"] = referer
    await net_guard.acquire_domain_slot(clean_u, min_delay_override=0.08)
    cookies_dict = net_guard.get_cookies_for_url(clean_u)

    def _looks_blocked(status_code: int, body_txt: str = "") -> bool:
        if status_code in (403, 429, 503):
            return True
        low = (body_txt or "")[:700].lower()
        return "just a moment" in low or "cf-browser-verification" in low or "attention required" in low

    safe_target = _safe_log_url(clean_u)
    last_status = 0
    last_transport = ""
    last_err = ""
    last_blocked = False

    def _record_meta(status_code: int, transport: str, blocked: bool, err_txt: str = "") -> None:
        _LAST_HTTP_FETCH_META.set(
            {
                "target": safe_target,
                "status": int(status_code or 0),
                "transport": transport,
                "blocked": bool(blocked),
                "error": err_txt[:140],
            }
        )

    for proxy_round in range(2):
        active_proxy = net_guard.get_active_proxy(clean_u)
        if has_curl_cffi():
            try:
                c_sess = await _get_mmkv_curl_session()
                if c_sess is not None:
                    req_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": allow_redirects}
                    if active_proxy:
                        req_kw["proxy"] = active_proxy
                    if cookies_dict:
                        req_kw["cookies"] = cookies_dict
                    resp = await c_sess.get(clean_u, **req_kw)
                    body = getattr(resp, "text", "") or ""
                    r_hdrs = {str(k).lower(): str(v) for k, v in dict(getattr(resp, "headers", {}) or {}).items()}
                    st_c = int(resp.status_code)
                    blocked_c = _looks_blocked(st_c, body)
                    last_status, last_transport, last_blocked = st_c, "curl_cffi", blocked_c
                    if st_c < 400 and not blocked_c:
                        net_guard.report_domain_success(clean_u)
                        _record_meta(st_c, "curl_cffi", False)
                        return st_c, str(getattr(resp, "url", clean_u)), body, r_hdrs
                    if blocked_c:
                        last_err = f"blocked_http_{st_c}"
                        net_guard.report_domain_block(clean_u, status_code=st_c, reason="Mega-MKV HTTP")
                        nxt = net_guard.rotate_proxy(active_proxy, reason=f"Mega-MKV HTTP {st_c}")
                        if nxt and nxt != active_proxy and proxy_round == 0:
                            continue
                    else:
                        last_err = f"http_{st_c}"
            except Exception as exc:
                last_transport = "curl_cffi"
                last_err = _sanitize_exc_text(exc)
                logger.warning("curl_cffi mega-mkv falló (%s): %s", safe_target, last_err)

        aio_proxy = (
            active_proxy
            if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
            else None
        )
        sess = await _get_mmkv_aio_session()
        if sess is not None:
            try:
                get_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": allow_redirects}
                if aio_proxy:
                    get_kw["proxy"] = aio_proxy
                if cookies_dict:
                    get_kw["cookies"] = cookies_dict
                async with sess.get(clean_u, **get_kw) as resp:
                    body = await resp.text(encoding="utf-8", errors="replace")
                    r_hdrs = {str(k).lower(): str(v) for k, v in resp.headers.items()}
                    st_a = int(resp.status)
                    blocked_a = _looks_blocked(st_a, body)
                    last_status, last_transport, last_blocked = st_a, "aiohttp", blocked_a
                    if st_a < 400 and not blocked_a:
                        net_guard.report_domain_success(clean_u)
                        _record_meta(st_a, "aiohttp", False)
                        return st_a, str(resp.url), body, r_hdrs
                    if blocked_a:
                        last_err = f"blocked_http_{st_a}"
                        net_guard.report_domain_block(clean_u, status_code=st_a, reason="Mega-MKV HTTP")
                        nxt = net_guard.rotate_proxy(active_proxy, reason=f"Mega-MKV HTTP {st_a}")
                        if nxt and nxt != active_proxy and proxy_round == 0:
                            continue
                    else:
                        last_err = f"http_{st_a}"
                    _record_meta(st_a, "aiohttp", blocked_a, last_err)
                    logger.warning(
                        "Mega-MKV HTTP [%s] %s -> status=%s blocked=%s",
                        "aiohttp",
                        safe_target,
                        st_a,
                        blocked_a,
                    )
                    return st_a, str(resp.url), body, r_hdrs
            except Exception as exc:
                last_transport = "aiohttp"
                last_err = _sanitize_exc_text(exc)
                logger.warning("aiohttp mega-mkv falló (%s): %s", safe_target, last_err)
        else:
            try:
                timeout = aiohttp.ClientTimeout(total=16)
                async with aiohttp.ClientSession(timeout=timeout, headers=hdrs, cookies=cookies_dict or None) as tmp_sess:
                    get_kw2: dict[str, Any] = {"allow_redirects": allow_redirects}
                    if aio_proxy:
                        get_kw2["proxy"] = aio_proxy
                    async with tmp_sess.get(clean_u, **get_kw2) as resp:
                        body = await resp.text(encoding="utf-8", errors="replace")
                        r_hdrs = {str(k).lower(): str(v) for k, v in resp.headers.items()}
                        st_t = int(resp.status)
                        blocked_t = _looks_blocked(st_t, body)
                        last_status, last_transport, last_blocked = st_t, "aiohttp_tmp", blocked_t
                        if st_t < 400 and not blocked_t:
                            net_guard.report_domain_success(clean_u)
                            _record_meta(st_t, "aiohttp_tmp", False)
                            return st_t, str(resp.url), body, r_hdrs
                        _record_meta(st_t, "aiohttp_tmp", blocked_t, f"http_{st_t}")
                        logger.warning(
                            "Mega-MKV HTTP [%s] %s -> status=%s blocked=%s",
                            "aiohttp_tmp",
                            safe_target,
                            st_t,
                            blocked_t,
                        )
                        return st_t, str(resp.url), body, r_hdrs
            except Exception as exc:
                last_transport = "aiohttp_tmp"
                last_err = _sanitize_exc_text(exc)
                logger.warning("aiohttp cliente mega-mkv falló (%s): %s", safe_target, last_err)
        break
    _record_meta(last_status, last_transport or "none", last_blocked, last_err or "unreachable")
    logger.warning(
        "Mega-MKV HTTP sin respuesta utilizable: target=%s transport=%s last_status=%s blocked=%s err=%s",
        safe_target,
        last_transport or "none",
        last_status,
        last_blocked,
        last_err or "unreachable",
    )
    return 0, clean_u, "", {}


async def _fetch_text(url: str, *, referer: str = "") -> str:
    st, _, body, _ = await _fetch_text_with_meta(url, referer=referer)
    return body if st and st < 400 else ""


async def _fetch_wp_json(endpoint: str, params: dict[str, Any] | None = None) -> Any:
    qs = f"?{urlencode(params, doseq=True)}" if params else ""
    url = f"{MEGA_MKV_WP_API}{endpoint}{qs}"
    st, _, txt, _ = await _fetch_text_with_meta(url, referer=f"{MEGA_MKV_BASE}/")
    meta = {"endpoint": endpoint, "status": int(st or 0), "ok": False, "error": ""}
    if not st or st >= 400 or not txt:
        http_meta = _LAST_HTTP_FETCH_META.get() or {}
        meta["error"] = str(http_meta.get("error") or (f"http_{st}" if st else "empty_body"))
        _LAST_WP_FETCH_META.set(meta)
        logger.warning(
            "WP REST Mega-MKV sin datos (%s): status=%s err=%s",
            endpoint,
            st,
            meta["error"],
        )
        return None
    try:
        parsed = json.loads(txt)
        meta["ok"] = True
        _LAST_WP_FETCH_META.set(meta)
        return parsed
    except json.JSONDecodeError as exc:
        meta["error"] = f"JSONDecodeError: {exc.msg}"
        _LAST_WP_FETCH_META.set(meta)
        logger.warning("JSON inválido desde Mega-MKV (%s, status=%s): %s", endpoint, st, exc)
        return None


def _extract_wp_poster(raw: dict[str, Any]) -> str:
    yoast = raw.get("yoast_head_json")
    if isinstance(yoast, dict):
        og_imgs = yoast.get("og_image")
        if isinstance(og_imgs, list) and og_imgs:
            u = str((og_imgs[0] or {}).get("url") or "").strip()
            if u.startswith(("http://", "https://")):
                return u
    embedded = raw.get("_embedded")
    if isinstance(embedded, dict):
        media = embedded.get("wp:featuredmedia")
        if isinstance(media, list) and media:
            m0 = media[0]
            if isinstance(m0, dict):
                src = str(m0.get("source_url") or "").strip()
                if src.startswith(("http://", "https://")):
                    return src
    return ""


def _infer_post_type(title: str, slug: str, cats: list[int] | None = None, html_body: str = "") -> str:
    cset = set(cats or [])
    low = _norm_text(f"{title} {slug}")
    low_html = html_body[:4000].lower() if html_body else ""
    if _WP_CAT_ANIME in cset:
        return "animes"
    if _WP_CAT_SERIES_MKV in cset or "temporada" in low or "serie de tv" in low_html or "<ol class=\"count\"" in low_html:
        return "tvshows"
    return "movies"


def _extract_year_from_text(text: str, date_str: str = "") -> str:
    m = re.search(r"\b((?:19|20)\d{2})\b", text or "")
    if m:
        return m.group(1)
    m2 = re.match(r"^((?:19|20)\d{2})", date_str or "")
    return m2.group(1) if m2 else ""


def _parse_wp_post_to_search_result(raw: dict[str, Any]) -> MegaMkvSearchResult | None:
    if not isinstance(raw, dict):
        return None
    pid = int(raw.get("id") or 0)
    link = str(raw.get("link") or "").strip()
    slug = str(raw.get("slug") or "").strip()
    raw_title = raw.get("title")
    title = _strip_tags(raw_title.get("rendered", "") if isinstance(raw_title, dict) else str(raw_title or ""))
    if not link or not title:
        return None
    title = re.sub(r"^Descargar\s+", "", title, flags=re.IGNORECASE).strip()
    title = re.sub(r"\s+por\s+Mega\s+y\s+Mediafire.*$", "", title, flags=re.IGNORECASE).strip()

    cats = [int(c) for c in (raw.get("categories") or []) if isinstance(c, (int, str)) and str(c).isdigit()]
    raw_content = raw.get("content")
    content_html = raw_content.get("rendered", "") if isinstance(raw_content, dict) else str(raw_content or "")
    raw_excerpt = raw.get("excerpt")
    excerpt_txt = _strip_tags(raw_excerpt.get("rendered", "") if isinstance(raw_excerpt, dict) else str(raw_excerpt or ""))
    if content_html:
        m_syn = re.search(r'<div[^>]*class=["\'][^"\']*tmdb-synopsis-box[^"\']*["\'][^>]*>(.*?)</div>', content_html, re.S | re.I)
        if m_syn:
            excerpt_txt = _strip_tags(m_syn.group(1))

    ptype = _infer_post_type(title, slug, cats, content_html)
    year = _extract_year_from_text(title, str(raw.get("date") or ""))
    lang_score = score_mega_mkv_language_and_format(f"{title} {slug}", cats)
    langs: list[str] = []
    low_t = _norm_text(title)
    if "latino" in low_t:
        langs.append("Español Latino")
    if "castellano" in low_t:
        langs.append("Español Castellano")
    if "dual" in low_t:
        langs.append("Dual")
    return MegaMkvSearchResult(
        post_id=pid,
        title=title,
        original_title="",
        slug=slug,
        post_type=ptype,
        url=link,
        year=year,
        overview=excerpt_txt[:360],
        poster_url=_extract_wp_poster(raw),
        languages=langs,
        language_score=lang_score,
    )


async def _search_html_fallback(query: str, limit: int = 0) -> list[MegaMkvSearchResult]:
    max_results = int(limit or 0)
    q_enc = unquote(query).replace(" ", "+")
    out: list[MegaMkvSearchResult] = []
    seen: set[str] = set()
    for page in range(1, 21):
        search_url = (
            f"{MEGA_MKV_BASE}/?s={q_enc}"
            if page == 1
            else f"{MEGA_MKV_BASE}/page/{page}/?s={q_enc}"
        )
        html_txt = await _fetch_text(search_url, referer=f"{MEGA_MKV_BASE}/")
        if not html_txt:
            break
        # Recortar zonas globales (header, nav, sidebar, footer) para no mezclar estrenos o menús
        scoped_html = re.sub(
            r"<(?:header|nav|aside|footer)\b[^>]*>.*?</(?:header|nav|aside|footer)>",
            " ",
            html_txt,
            flags=re.IGNORECASE | re.S,
        )
        m_main = re.search(r"<main\b[^>]*>(.*?)</main>", scoped_html, flags=re.IGNORECASE | re.S)
        if m_main:
            scoped_html = m_main.group(1)
        added = 0
        for m in re.finditer(
            r'<a[^>]*href=["\'](https://(?:www\.)?mega-mkv\.com/([a-z0-9-]+-[a-z0-9-]+)/?)["\'][^>]*>(.*?)</a>',
            scoped_html,
            re.IGNORECASE | re.S,
        ):
            link, slug, inner = m.group(1), m.group(2), m.group(3)
            if any(seg in link.lower() for seg in ("/category/", "/tag/", "/wp-", "/page/")):
                continue
            norm = link.rstrip("/").lower()
            if norm in seen:
                continue
            title = _strip_tags(inner)
            if not title or len(title) < 3:
                m_alt = re.search(r'alt=["\']([^"\']+)["\']', inner, re.I)
                title = html_lib.unescape(m_alt.group(1)).strip() if m_alt else slug.replace("-", " ").title()
            seen.add(norm)
            m_img = re.search(r'(?:data-src-img|src)=["\'](https://[^"\']+\.(?:jpg|jpeg|png|webp))["\']', inner, re.I)
            out.append(
                MegaMkvSearchResult(
                    post_id=abs(hash(norm)) % 10_000_000,
                    title=title,
                    original_title="",
                    slug=slug,
                    post_type=_infer_post_type(title, slug),
                    url=link,
                    year=_extract_year_from_text(title),
                    poster_url=m_img.group(1) if m_img else "",
                    language_score=score_mega_mkv_language_and_format(f"{title} {slug}"),
                )
            )
            added += 1
            if max_results > 0 and len(out) >= max_results:
                return out
        if added == 0 or f"/page/{page + 1}/" not in html_txt:
            break
    return out


async def search_mega_mkv(query: str, limit: int = 0) -> list[MegaMkvSearchResult]:
    """Busca películas, series y animes en Mega-MKV paginando WP REST / HTML y priorizando Latino/Dual MKV."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []
    max_results = int(limit or 0)
    _prune_cache(_SEARCH_CACHE, _SEARCH_TTL_SEC)
    ck = clean_q.lower()
    cached = _SEARCH_CACHE.get(ck)
    if cached and (time.monotonic() - cached[0]) < _SEARCH_TTL_SEC:
        return list(cached[1][:max_results] if max_results > 0 else cached[1])

    results: list[MegaMkvSearchResult] = []
    seen_urls: set[str] = set()
    wp_per_page = 100
    for page in range(1, 21):
        data = await _fetch_wp_json(
            "/posts",
            {"search": clean_q, "per_page": wp_per_page, "page": page, "_embed": "1"},
        )
        if not isinstance(data, list) or not data:
            break
        added = 0
        for raw in data:
            parsed = _parse_wp_post_to_search_result(raw)
            if parsed is None:
                continue
            nu = parsed.url.rstrip("/").lower()
            if nu in seen_urls:
                continue
            seen_urls.add(nu)
            results.append(parsed)
            added += 1
        if len(data) < wp_per_page or added == 0:
            break
        if max_results > 0 and len(results) >= max_results:
            break

    if not results:
        results = await _search_html_fallback(clean_q, limit=max_results)

    q_norm = _norm_text(clean_q)
    q_toks = significant_query_tokens(clean_q)

    exact_or_all: list[MegaMkvSearchResult] = []
    partial_matches: list[MegaMkvSearchResult] = []
    min_partial = 1 if len(q_toks) <= 2 else max(2, (len(q_toks) + 1) // 2)
    for item in results:
        t_norm = _norm_text(item.title)
        slug_norm = _norm_text(item.slug.replace("-", " "))
        haystack = f"{t_norm} {slug_norm}"
        if not q_toks:
            exact_or_all.append(item)
            continue
        match_full = (q_norm in t_norm) or (q_norm in slug_norm)
        match_toks = sum(1 for tok in q_toks if tok in haystack)
        if match_full or match_toks == len(q_toks):
            exact_or_all.append(item)
        elif match_toks >= min_partial:
            partial_matches.append(item)
    results = exact_or_all if exact_or_all else partial_matches

    def _sort_key(item: MegaMkvSearchResult) -> tuple[int, int, int]:
        t_norm = _norm_text(item.title)
        slug_norm = _norm_text(item.slug.replace("-", " "))
        haystack = f"{t_norm} {slug_norm}"
        full_hit = 1 if (q_norm in t_norm or q_norm in slug_norm) else 0
        hits = sum(1 for tok in q_toks if tok in haystack) if q_toks else 0
        all_hit = 1 if (q_toks and hits == len(q_toks)) else 0
        rel = (60 if full_hit else 0) + (40 if all_hit else 0) + hits * 15
        return (all_hit, rel + item.language_score, item.language_score)

    results.sort(key=_sort_key, reverse=True)
    if results:
        _SEARCH_CACHE[ck] = (time.monotonic(), list(results))
    return results[:max_results] if max_results > 0 else results


async def fetch_mega_mkv_estrenos(category: str = "all", page: int = 1) -> list[CompucaliCatalogItem]:
    """Obtiene estrenos recientes de Mega-MKV desde WP REST API por categoría."""
    cat_key = (category or "all").strip().lower()
    params: dict[str, Any] = {"per_page": 20, "page": max(1, int(page or 1)), "_embed": "1"}
    if cat_key == "tvshows":
        params["categories"] = str(_WP_CAT_SERIES_MKV)
    elif cat_key == "animes":
        params["categories"] = str(_WP_CAT_ANIME)
    elif cat_key == "movies":
        params["categories_exclude"] = f"{_WP_CAT_SERIES_MKV},{_WP_CAT_ANIME}"
    elif cat_key in {"estrenos", "all", "featured"}:
        params["categories"] = str(_WP_CAT_ESTRENOS)

    data = await _fetch_wp_json("/posts", params)
    if not isinstance(data, list) or not data:
        if "categories" in params:
            fallback_p = {"per_page": 20, "page": max(1, int(page or 1)), "_embed": "1"}
            data = await _fetch_wp_json("/posts", fallback_p)

    out: list[CompucaliCatalogItem] = []
    if not isinstance(data, list):
        return out
    scored: list[tuple[int, int, CompucaliCatalogItem]] = []
    for idx, raw in enumerate(data):
        sr = _parse_wp_post_to_search_result(raw)
        if sr is None:
            continue
        item = CompucaliCatalogItem(
            post_id=sr.post_id,
            title=sr.title,
            original_title=sr.original_title,
            slug=sr.slug,
            post_type=sr.post_type,
            url=sr.url,
            year=sr.year,
            rating=sr.rating,
            poster_url=sr.poster_url,
            overview=sr.overview,
        )
        scored.append((sr.language_score, -idx, item))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [it for _, _, it in scored]


def _extract_card_passwords(html_text: str) -> list[str]:
    passwords: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        clean = (val or "").strip().strip("`\"'.,;()[]<>")
        if not clean or len(clean) < 2 or len(clean) > 64:
            return
        if clean.startswith(("http://", "https://")):
            return
        low = clean.lower()
        if low not in seen:
            seen.add(low)
            passwords.append(clean)

    for m in re.finditer(r'<div[^>]*class=["\'][^"\']*tmdb-password-tag[^"\']*["\'][^>]*>(.*?)</div>', html_text, re.S | re.I):
        txt = _strip_tags(m.group(1))
        m_val = re.search(r":\s*(.+)$", txt)
        if m_val:
            _add(m_val.group(1).split()[0])
    for m_cop in re.finditer(r'<span[^>]*class=["\'][^"\']*copiable[^"\']*["\'][^>]*>(.*?)</span>', html_text, re.S | re.I):
        val = _strip_tags(m_cop.group(1))
        if val and " " not in val:
            _add(val)
    for cand in extract_archive_passwords_from_text(html_text):
        _add(cand)
    return passwords


def _looks_like_turnstile_or_gate(html_text: str) -> bool:
    low = (html_text or "").lower()
    return any(
        tok in low
        for tok in (
            "cf-turnstile",
            "challenges.cloudflare.com/turnstile",
            "feuaj-turnstile",
            "feuaj-form",
            "just a moment",
            "attention required",
        )
    )


def _extract_provider_from_label_or_url(label: str, url: str) -> str:
    fh = identify_file_host(url)
    if fh:
        return fh
    low = f"{label} {url}".lower()
    for key in (
        "mediafire",
        "mega.nz",
        "mega",
        "gofile",
        "transfer",
        "buzzheavier",
        "pixeldrain",
        "1fichier",
        "megaup",
        "krakenfiles",
        "akirabox",
        "1cloudfile",
    ):
        if key in low:
            return "mega" if key == "mega.nz" else key
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def _normalize_paste_link_key(url: str) -> str:
    p = urlparse((url or "").strip())
    netloc = p.netloc.lower().removeprefix("www.")
    path = (p.path or "/").rstrip("/") or "/"
    return f"{netloc}{path}?{p.query}#{p.fragment}"


def _extract_balanced_div_blocks(
    html_src: str,
    *,
    class_re: str = "",
    id_re: str = "",
) -> list[str]:
    """Extrae el contenido interno de los <div> que cumplen class_re/id_re respetando <div> anidados."""
    if not html_src:
        return []
    cls_pat = re.compile(class_re, re.I) if class_re else None
    id_pat = re.compile(id_re, re.I) if id_re else None

    line_starts = [0]
    for idx, ch in enumerate(html_src):
        if ch == "\n":
            line_starts.append(idx + 1)

    def _abs_pos(pos: tuple[int, int]) -> int:
        ln, col = pos
        base = line_starts[ln - 1] if 1 <= ln <= len(line_starts) else len(html_src)
        return min(len(html_src), base + max(0, col))

    blocks: list[str] = []

    class _BalancedDivParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=False)
            self.in_target = False
            self.depth = 0
            self.start_inner = 0

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() != "div":
                return
            if not self.in_target:
                attr_map = {k.lower(): (v or "") for k, v in attrs if k}
                matched = False
                if cls_pat is not None and cls_pat.search(attr_map.get("class", "")):
                    matched = True
                if not matched and id_pat is not None and id_pat.search(attr_map.get("id", "")):
                    matched = True
                if matched:
                    raw_tag = self.get_starttag_text() or ""
                    self.start_inner = _abs_pos(self.getpos()) + len(raw_tag)
                    self.in_target = True
                    self.depth = 1
            else:
                self.depth += 1

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() != "div" or not self.in_target:
                return
            self.depth -= 1
            if self.depth <= 0:
                end_pos = _abs_pos(self.getpos())
                blocks.append(html_src[self.start_inner:end_pos])
                self.in_target = False
                self.depth = 0

    parser = _BalancedDivParser()
    parser.feed(html_src)
    parser.close()
    if parser.in_target:
        tail = re.split(
            r'<div[^>]*class=["\'][^"\']*footer[^"\']*["\']|<strong>\s*<table[^>]*>.*?report\.php',
            html_src[parser.start_inner:],
            maxsplit=1,
            flags=re.S | re.I,
        )[0]
        blocks.append(tail)
    return blocks


def _extract_legacy_tab_zone(body_html: str) -> tuple[str, bool]:
    """Extrae el bloque #tab1 / .tab_content / .tab_container en plantillas legacy respetando <div> anidados."""
    src = body_html or ""
    tab_contents = _extract_balanced_div_blocks(src, class_re=r"\btab_content\b")
    if tab_contents:
        return "\n".join(tab_contents), True
    tab_ids = _extract_balanced_div_blocks(src, id_re=r"^tab\d+$")
    if tab_ids:
        return "\n".join(tab_ids), True
    tab_containers = _extract_balanced_div_blocks(src, class_re=r"\btab_container\b")
    if tab_containers:
        return "\n".join(tab_containers), True
    trimmed = re.split(
        r'<div[^>]*class=["\'][^"\']*footer[^"\']*["\']|<strong>\s*<table[^>]*>.*?report\.php',
        src,
        maxsplit=1,
        flags=re.S | re.I,
    )[0]
    return trimmed, False


def parse_pastesmkv_html(paste_html: str, paste_url: str = "") -> ParsedPasteResult:
    """Extrae contraseña, links planos de película y episodios (<ol class='count'> o #tab1 legacy)."""
    res = ParsedPasteResult(paste_url=paste_url)
    if not paste_html:
        return res

    m_t = re.search(r"<title[^>]*>(.*?)</title>", paste_html, re.S | re.I)
    if m_t:
        t_clean = _strip_tags(m_t.group(1))
        t_clean = re.sub(r"\s*[-|]\s*(?:Paste\s+)?mega-mkv\.com.*$", "", t_clean, flags=re.I).strip()
        res.title = t_clean

    res.passwords = _extract_card_passwords(paste_html)
    body = re.sub(r"<style[^>]*>.*?</style>", "", paste_html, flags=re.S | re.I)
    body = re.sub(r"<script[^>]*>.*?</script>", "", body, flags=re.S | re.I)

    # Buscar pestaña principal: primero tab_content_1 (pastesmkv.xyz), luego #tab1/.tab_content (mkv-pastes.com)
    m_tab1 = re.search(
        r'<div[^>]*id=["\']tab_content_1["\'][^>]*>(.*?)</div>\s*<div[^>]*id=["\']tab_content_2["\']',
        body,
        re.S | re.I,
    )
    is_legacy_tab = False
    if m_tab1:
        link_zone = m_tab1.group(1)
    else:
        link_zone, is_legacy_tab = _extract_legacy_tab_zone(body)
        if not is_legacy_tab and (urlparse((paste_url or "").strip()).hostname or "").lower().removeprefix("www.") == "mkv-pastes.com":
            is_legacy_tab = True

    def _is_skip_paste_href(raw_u: str) -> bool:
        p_u = urlparse(raw_u)
        l_host = (p_u.hostname or "").lower().removeprefix("www.")
        l_path = (p_u.path or "").lower()
        if identify_file_host(raw_u):
            return False
        if l_host in {"t.me", "outcontrol.net", "mega-mkv.com", "peliculas-dvdrip.com", "mega1link.com"}:
            return True
        if l_host in PASTES_MKV_HOSTS:
            return "/fs/" not in l_path
        if l_path.endswith(("/report", "/report.php", "/login", "/login.php", "/register", "/register.php", "/index.php")):
            return True
        return False

    # 1) Detectar listas de episodios <ol class="count">
    ols = re.findall(r'<ol[^>]*class=["\'][^"\']*count[^"\']*["\'][^>]*>(.*?)</ol>', link_zone, re.S | re.I)
    if ols:
        seen_ep_keys: set[tuple[int, int, str]] = set()
        for ol_html in ols:
            for li_m in re.finditer(r"<li([^>]*)>(.*?)</li>", ol_html, re.S | re.I):
                li_attrs, li_inner = li_m.group(1), li_m.group(2)
                m_cnt = re.search(r'data-count=["\']([^"\']+)["\']', li_attrs, re.I)
                ep_label_raw = html_lib.unescape(m_cnt.group(1)).strip() if m_cnt else _strip_tags(li_inner)
                m_ep = re.search(r"(?:T\s*0*(\d{1,2})\s*)?(?:Capitulo|Cap[ií]tulo|Episodio|Ep\.?|E)\s*0*(\d{1,4})", ep_label_raw, re.I)
                if not m_ep:
                    m_ep = re.search(r"\b(\d{1,2})x0*(\d{1,4})\b", ep_label_raw, re.I)
                if not m_ep:
                    m_num = re.search(r"0*(\d{1,4})", ep_label_raw)
                    sea_n, ep_n = 1, (int(m_num.group(1)) if m_num else 1)
                else:
                    sea_n = int(m_ep.group(1) or 1)
                    ep_n = int(m_ep.group(2) or 1)

                for a_m in re.finditer(r'<a[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>', li_inner, re.S | re.I):
                    href = html_lib.unescape(a_m.group(1)).strip()
                    lbl = _strip_tags(a_m.group(2))
                    if _is_skip_paste_href(href):
                        continue
                    link_host = (urlparse(href).hostname or "").lower().removeprefix("www.")
                    if link_host in _EXTERNAL_SHORTENER_HOSTS:
                        if href not in res.shortener_links:
                            res.shortener_links.append(href)
                        continue
                    ep_k = (max(1, sea_n), max(1, ep_n), _normalize_paste_link_key(href))
                    if ep_k in seen_ep_keys:
                        continue
                    seen_ep_keys.add(ep_k)
                    prov = _extract_provider_from_label_or_url(lbl, href)
                    res.episodes.append(
                        PasteEpisodeEntry(
                            season=ep_k[0],
                            episode=ep_k[1],
                            episode_label=f"E{ep_k[1]:02d}",
                            provider=prov,
                            fs_url=href,
                        )
                    )
        if res.episodes:
            return res

    # 2) Enlaces planos de película (dentro de content-wrapper, #tab1/.tab_content o link_zone)
    m_wrap = re.search(r'<div[^>]*class=["\'][^"\']*content-wrapper[^"\']*["\'][^>]*>(.*)', link_zone, re.S | re.I)
    scan_zone = m_wrap.group(1) if (m_wrap and not m_tab1 and not is_legacy_tab) else link_zone
    seen_norm_keys: set[str] = set()
    for a_m in re.finditer(r'<a[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>', scan_zone, re.S | re.I):
        href = html_lib.unescape(a_m.group(1)).strip()
        lbl = _strip_tags(a_m.group(2))
        if _is_skip_paste_href(href):
            continue
        parsed_href = urlparse(href)
        link_host = (parsed_href.hostname or "").lower().removeprefix("www.")
        if href.rstrip("/") in {"https://pastesmkv.xyz", "https://mkv-pastes.com"}:
            continue
        if link_host in _EXTERNAL_SHORTENER_HOSTS:
            if href not in res.shortener_links:
                res.shortener_links.append(href)
            continue
        is_fs_unwrap = is_pastesmkv_url(href) and "/fs/" in parsed_href.path.lower()
        recognized_host = identify_file_host(href)
        if is_legacy_tab and not recognized_host and not is_fs_unwrap:
            continue
        norm_k = _normalize_paste_link_key(href)
        if norm_k in seen_norm_keys:
            continue
        seen_norm_keys.add(norm_k)
        prov = recognized_host or _extract_provider_from_label_or_url(lbl, href)
        res.movie_links.append((prov, href))
    return res


def extract_direct_url_from_fs_html(fs_html: str) -> str:
    """Extrae la URL destino real desde el JS de pastesmkv.xyz/fs/<hex> sin ejecutar shrinkearn."""
    if not fs_html:
        return ""
    m_cached = re.search(r'cachedUrl\s*=\s*["\']([^"\']*)["\']', fs_html)
    if m_cached:
        cand = m_cached.group(1).replace("\\/", "/").strip()
        if cand.startswith(("http://", "https://")) and "shrinkearn" not in cand.lower():
            return cand

    for var_name in ("apiUrl", "fallbackUrl"):
        m_var = re.search(rf'{var_name}\s*=\s*["\']([^"\']+)["\']', fs_html)
        if not m_var:
            continue
        raw_u = m_var.group(1).replace("\\/", "/").strip()
        qs = parse_qs(urlparse(raw_u).query)
        target_vals = qs.get("url") or []
        if target_vals:
            target = unquote(target_vals[0]).strip()
            if target.startswith(("http://", "https://")):
                return target
        m_u = re.search(r"[?&]url=(https?[^&\"'\s]+)", raw_u, re.I)
        if m_u:
            target = unquote(m_u.group(1)).strip()
            if target.startswith(("http://", "https://")):
                return target
    return ""


async def unwrap_pastesmkv_fs_url(fs_url: str, *, referer: str = "") -> str:
    """Resuelve un enlace https://pastesmkv.xyz/fs/<hex> hacia la URL real del host."""
    clean = (fs_url or "").strip()
    if not clean:
        return ""
    if not is_pastesmkv_url(clean) or "/fs/" not in urlparse(clean).path.lower():
        return clean
    cached = _FS_CACHE.get(clean)
    if cached and (time.monotonic() - cached[0]) < _PASTE_TTL_SEC:
        return cached[1]

    st, final_u, body, hdrs = await _fetch_text_with_meta(
        clean,
        referer=referer or "https://pastesmkv.xyz/",
        allow_redirects=False,
    )
    if st in (301, 302, 303, 307, 308):
        loc = (hdrs.get("location") or "").strip()
        if loc.startswith(("http://", "https://")) and not is_pastesmkv_url(loc):
            _FS_CACHE[clean] = (time.monotonic(), loc)
            return loc
    if not body and final_u != clean and not is_pastesmkv_url(final_u):
        _FS_CACHE[clean] = (time.monotonic(), final_u)
        return final_u
    extracted = extract_direct_url_from_fs_html(body)
    if extracted:
        safe_u = _validate_external_url(extracted)
        _FS_CACHE[clean] = (time.monotonic(), safe_u)
        return safe_u
    logger.warning(
        "Mega-MKV unwrap /fs/ sin destino: target=%s status=%s body_len=%d",
        _safe_log_url(clean),
        st,
        len(body or ""),
    )
    return clean


async def fetch_pastesmkv(paste_url: str) -> ParsedPasteResult | None:
    clean = (paste_url or "").strip()
    if not clean:
        return None
    _prune_cache(_PASTE_CACHE, _PASTE_TTL_SEC)
    cached = _PASTE_CACHE.get(clean)
    if cached and (time.monotonic() - cached[0]) < _PASTE_TTL_SEC:
        return cached[1]
    st, _, body, _ = await _fetch_text_with_meta(clean, referer=f"{MEGA_MKV_BASE}/")
    if not st or st >= 400 or not body:
        logger.warning(
            "Mega-MKV paste sin respuesta utilizable: target=%s status=%s body_len=%d",
            _safe_log_url(clean),
            st,
            len(body or ""),
        )
        return None
    parsed = parse_pastesmkv_html(body, paste_url=clean)
    _PASTE_CACHE[clean] = (time.monotonic(), parsed)
    return parsed


async def _try_resolve_shortlink(short_url: str, referer: str = "") -> tuple[str, str]:
    """Intenta seguir acortadores simples; detecta Cloudflare Turnstile o login VIP sin bloquear."""
    clean = (short_url or "").strip()
    host = (urlparse(clean).hostname or "").lower().removeprefix("www.")
    if host == "vip-mkv.com":
        return "", "vip"
    st, final_u, body, hdrs = await _fetch_text_with_meta(clean, referer=referer, allow_redirects=True)
    final_host = (urlparse(final_u).hostname or "").lower().removeprefix("www.")
    if _looks_like_turnstile_or_gate(body) or final_host == "xl.gl":
        return "", "turnstile"
    if is_pastesmkv_url(final_u) or identify_file_host(final_u):
        return final_u, ""
    if hdrs.get("location"):
        loc = hdrs["location"].strip()
        if is_pastesmkv_url(loc) or identify_file_host(loc):
            return loc, ""
    return "", "unknown"


def _html_lines(raw: str) -> list[str]:
    """Convierte HTML en líneas preservando saltos de <br>, <p>, <div>, <li>."""
    txt = re.sub(r"<(?:br|/?p|/?div|/?li|/?tr|/?h[1-6])[^>]*>", "\n", raw or "", flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", " ", txt)
    lines: list[str] = []
    for ln in html_lib.unescape(txt).splitlines():
        clean_ln = " ".join(ln.split()).strip()
        if clean_ln:
            lines.append(clean_ln)
    return lines


def _classify_post_anchor(
    href: str,
    lbl: str,
    paste_urls: list[str],
    short_urls: list[str],
    vip_urls: list[str],
) -> None:
    clean_href = (href or "").strip()
    if not clean_href:
        return
    host = (urlparse(clean_href).hostname or "").lower().removeprefix("www.")
    if is_pastesmkv_url(clean_href):
        if clean_href not in paste_urls:
            paste_urls.append(clean_href)
    elif host == "vip-mkv.com":
        if clean_href not in vip_urls:
            vip_urls.append(clean_href)
    elif host in {"xl.gl", "uii.io", "ouo.io", "ouo.press", "tii.la"}:
        low_lbl = (lbl or "").lower()
        if "dvdrip" in low_lbl or "web amiga" in low_lbl:
            return
        if clean_href not in short_urls:
            short_urls.append(clean_href)
    elif identify_file_host(clean_href):
        if clean_href not in paste_urls:
            paste_urls.append(clean_href)


def _parse_blocks_from_html(content_html: str) -> tuple[list[MegaMkvBlock], list[str], list[str], list[str], str, str, str, str, int]:
    """Extrae metadatos TMDB o legacy <p> y bloques de descarga desde el HTML de una entrada."""
    full_title = ""
    orig_title = ""
    year = ""
    runtime_min = 0
    genres: list[str] = []
    languages: list[str] = []
    servers: list[str] = []
    overview = ""

    m_syn = re.search(r'<div[^>]*class=["\'][^"\']*tmdb-synopsis-box[^"\']*["\'][^>]*>(.*?)</div>', content_html, re.S | re.I)
    if m_syn:
        overview = _strip_tags(m_syn.group(1))

    for m_item in re.finditer(r'<div[^>]*class=["\'][^"\']*tmdb-meta-item[^"\']*["\'][^>]*>(.*?)</div>', content_html, re.S | re.I):
        line = _strip_tags(m_item.group(1))
        if ":" not in line:
            continue
        k, v = [p.strip() for p in line.split(":", 1)]
        kl = _norm_text(k)
        if kl in {"titulo latino", "titulo"} and v and not full_title:
            full_title = v
        elif kl == "titulo original" and v:
            orig_title = v
        elif "ano" in kl and v and not year:
            year = _extract_year_from_text(v)
        elif "duracion" in kl and v:
            m_dur = re.search(r"(\d{1,4})", v)
            if m_dur:
                runtime_min = int(m_dur.group(1))
        elif "genero" in kl and v:
            genres = [g.strip() for g in re.split(r"[,·•/]", v) if g.strip()]

    blocks: list[MegaMkvBlock] = []
    section_matches = list(
        re.finditer(r'<section[^>]*class=["\'][^"\']*tmdb-download-block[^"\']*["\'][^>]*>(.*?)</section>', content_html, re.S | re.I)
    )
    if section_matches:
        for m_sec in section_matches:
            zone = m_sec.group(1)
            m_h3 = re.search(r'<h3[^>]*class=["\'][^"\']*tmdb-block-title[^"\']*["\'][^>]*>(.*?)</h3>', zone, re.S | re.I)
            q_title = _strip_tags(m_h3.group(1)) if m_h3 else ""
            m_aud = re.search(r'<div[^>]*class=["\'][^"\']*tmdb-audio-list[^"\']*["\'][^>]*>(.*?)</div>', zone, re.S | re.I)
            aud_txt = _strip_tags(m_aud.group(1)) if m_aud else ""
            aud_clean = re.sub(r"^Audio:\s*", "", aud_txt, flags=re.I).strip()
            m_spec = re.search(r'<div[^>]*class=["\'][^"\']*tmdb-specs-line[^"\']*["\'][^>]*>(.*?)</div>', zone, re.S | re.I)
            spec_txt = _strip_tags(m_spec.group(1)) if m_spec else ""
            m_srv = re.search(r'<div[^>]*class=["\'][^"\']*tmdb-servers-tag[^"\']*["\'][^>]*>(.*?)</div>', zone, re.S | re.I)
            srv_txt = re.sub(r"^Servidores:\s*", "", _strip_tags(m_srv.group(1)), flags=re.I) if m_srv else ""
            for s_item in re.split(r"[•·,|/]", srv_txt):
                s_clean = s_item.strip()
                if s_clean and s_clean not in servers:
                    servers.append(s_clean)

            block_langs = [l.strip() for l in re.split(r"[|/,]", aud_clean) if l.strip()] if aud_clean else []
            for ln in block_langs:
                if ln not in languages:
                    languages.append(ln)

            size_label, size_bytes = parse_mega_mkv_size_bytes(spec_txt)
            height = parse_mega_mkv_height(f"{q_title} {spec_txt}")
            paste_urls: list[str] = []
            short_urls: list[str] = []
            vip_urls: list[str] = []

            for a_m in re.finditer(r'<a[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>', zone, re.S | re.I):
                href = html_lib.unescape(a_m.group(1)).strip()
                lbl = _strip_tags(a_m.group(2))
                _classify_post_anchor(href, lbl, paste_urls, short_urls, vip_urls)
                if height <= 0:
                    height = parse_mega_mkv_height(lbl)

            if paste_urls or short_urls or vip_urls:
                blocks.append(
                    MegaMkvBlock(
                        quality=q_title or (f"{height}p" if height > 0 else "MKV"),
                        height=height,
                        size_label=size_label,
                        size_bytes=size_bytes,
                        format_name="MKV",
                        languages=block_langs,
                        language_score=score_mega_mkv_language_and_format(f"{q_title} {aud_clean}"),
                        paste_urls=paste_urls,
                        short_urls=short_urls,
                        vip_urls=vip_urls,
                    )
                )
        return blocks, genres, languages, servers, full_title, orig_title, year, overview, runtime_min

    # Plantillas legacy (<p> con <br />, sin <section class="tmdb-download-block">)
    p_matches = [m.group(1) for m in re.finditer(r"<p\b[^>]*>(.*?)</p>", content_html, re.S | re.I)]
    chunks = p_matches if p_matches else [content_html]
    cur_blk: dict[str, Any] | None = None

    def _flush_legacy_blk() -> None:
        nonlocal cur_blk
        if not cur_blk:
            return
        if cur_blk["paste_urls"] or cur_blk["short_urls"] or cur_blk["vip_urls"]:
            h_blk = int(cur_blk["height"] or 0)
            q_lbl = str(cur_blk["quality"] or "").strip() or (f"{cur_blk['format_name']} {h_blk}p" if h_blk > 0 else str(cur_blk["format_name"] or "MKV"))
            aud_join = " ".join(cur_blk["languages"])
            for ln in cur_blk["languages"]:
                if ln not in languages:
                    languages.append(ln)
            blocks.append(
                MegaMkvBlock(
                    quality=q_lbl,
                    height=h_blk,
                    size_label=str(cur_blk["size_label"] or ""),
                    size_bytes=int(cur_blk["size_bytes"] or 0),
                    format_name=str(cur_blk["format_name"] or "MKV"),
                    languages=list(cur_blk["languages"]),
                    language_score=score_mega_mkv_language_and_format(f"{q_lbl} {aud_join}"),
                    paste_urls=list(cur_blk["paste_urls"]),
                    short_urls=list(cur_blk["short_urls"]),
                    vip_urls=list(cur_blk["vip_urls"]),
                )
            )
        cur_blk = None

    for chunk in chunks:
        chunk_no_a = re.sub(r"<a\b[^>]*>.*?</a>", " ", chunk, flags=re.S | re.I)
        lines = _html_lines(chunk_no_a)
        anchors = [
            (html_lib.unescape(am.group(1)).strip(), _strip_tags(am.group(2)))
            for am in re.finditer(r'<a[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>', chunk, re.S | re.I)
        ]

        spec_size_lbl = ""
        spec_size_bytes = 0
        spec_ep_size_lbl = ""
        spec_ep_size_bytes = 0
        spec_quality = ""
        spec_res = ""
        spec_fmt = ""
        spec_langs: list[str] = []
        has_spec_header = False
        colon_lines = 0

        for line in lines:
            if ":" not in line:
                continue
            k, v = [part.strip() for part in line.split(":", 1)]
            kl = _norm_text(k)
            colon_lines += 1
            if not v:
                continue
            if kl in {"titulo latino", "titulo"} and not full_title:
                full_title = v
            elif kl == "titulo original" and not orig_title:
                orig_title = v
            elif kl == "ano" and not year:
                year = _extract_year_from_text(v)
            elif kl in {"duracion", "duracion aprox"}:
                m_hm = re.search(r"\b(\d{1,2})\s*:\s*(\d{1,2})\s*hs?\b", v, re.I)
                if m_hm and runtime_min <= 0:
                    runtime_min = int(m_hm.group(1)) * 60 + int(m_hm.group(2))
                else:
                    m_dur = re.search(r"(\d{1,4})\s*(?:min|minutos)?", v, re.I)
                    if m_dur and runtime_min <= 0:
                        runtime_min = int(m_dur.group(1))
            elif kl in {"genero", "generos"} and not genres:
                genres = [g.strip() for g in re.split(r"[,·•/|]", v) if g.strip()]
            elif kl in {"tamano", "peso"}:
                has_spec_header = True
                spec_size_lbl, spec_size_bytes = parse_mega_mkv_size_bytes(v)
            elif "tamano por episodio" in kl:
                has_spec_header = True
                spec_ep_size_lbl, spec_ep_size_bytes = parse_mega_mkv_size_bytes(v)
            elif kl == "calidad":
                has_spec_header = True
                spec_quality = v
            elif kl in {"resolucion", "resolución"}:
                has_spec_header = True
                spec_res = v
            elif kl == "formato":
                has_spec_header = True
                spec_fmt = v.upper()[:16]
            elif kl.startswith("audio"):
                has_spec_header = True
                for ln in re.split(r"[|/,]", v):
                    ln_c = ln.strip()
                    if ln_c and ln_c not in spec_langs:
                        spec_langs.append(ln_c)
            elif kl == "subtitulos":
                has_spec_header = True

        if not has_spec_header and not anchors and colon_lines == 0:
            plain_chunk = _strip_tags(chunk)
            hdr_h = parse_mega_mkv_height(plain_chunk)
            hdr_sz_lbl, hdr_sz_bytes = parse_mega_mkv_size_bytes(plain_chunk)
            if len(plain_chunk) <= 160 and (hdr_h > 0 or hdr_sz_bytes > 0):
                has_spec_header = True
                spec_res = f"{hdr_h}p" if hdr_h > 0 else ""
                spec_size_lbl, spec_size_bytes = hdr_sz_lbl, hdr_sz_bytes
                if "mkv" in plain_chunk.lower():
                    spec_fmt = "MKV"
                elif "mp4" in plain_chunk.lower():
                    spec_fmt = "MP4"
            elif not overview and len(plain_chunk) >= 60:
                overview = plain_chunk

        # Si el bloque no explicitó clave "Tamaño:" pero trae texto suelto con GB/MB dentro de un spec block
        if has_spec_header and not spec_size_bytes:
            if spec_ep_size_bytes:
                spec_size_lbl, spec_size_bytes = spec_ep_size_lbl, spec_ep_size_bytes
            else:
                for line in lines:
                    if "tamano" in _norm_text(line) or "peso" in _norm_text(line):
                        spec_size_lbl, spec_size_bytes = parse_mega_mkv_size_bytes(line)
                        if spec_size_bytes:
                            break

        if has_spec_header:
            _flush_legacy_blk()
            h_val = parse_mega_mkv_height(f"{spec_quality} {spec_res}")
            cur_blk = {
                "quality": spec_quality,
                "height": h_val,
                "size_label": spec_size_lbl,
                "size_bytes": spec_size_bytes,
                "format_name": spec_fmt or "MKV",
                "languages": spec_langs,
                "paste_urls": [],
                "short_urls": [],
                "vip_urls": [],
            }

        c_pastes: list[str] = []
        c_shorts: list[str] = []
        c_vips: list[str] = []
        anchor_h = 0
        for href, lbl in anchors:
            _classify_post_anchor(href, lbl, c_pastes, c_shorts, c_vips)
            if anchor_h <= 0:
                anchor_h = parse_mega_mkv_height(lbl)

        if c_pastes or c_shorts or c_vips:
            if cur_blk is None:
                cur_blk = {
                    "quality": "",
                    "height": anchor_h,
                    "size_label": "",
                    "size_bytes": 0,
                    "format_name": "MKV",
                    "languages": [],
                    "paste_urls": [],
                    "short_urls": [],
                    "vip_urls": [],
                }
            elif cur_blk["height"] <= 0 and anchor_h > 0:
                cur_blk["height"] = anchor_h
            for u_p in c_pastes:
                if u_p not in cur_blk["paste_urls"]:
                    cur_blk["paste_urls"].append(u_p)
            for u_s in c_shorts:
                if u_s not in cur_blk["short_urls"]:
                    cur_blk["short_urls"].append(u_s)
            for u_v in c_vips:
                if u_v not in cur_blk["vip_urls"]:
                    cur_blk["vip_urls"].append(u_v)

    _flush_legacy_blk()
    return blocks, genres, languages, servers, full_title, orig_title, year, overview, runtime_min


async def fetch_mega_mkv_post(url: str) -> MegaMkvPost | None:
    """Obtiene ficha completa de Mega-MKV (película, serie, episodio ?mmkv_ep=... o paste directo)."""
    clean_in = (url or "").strip()
    if not clean_in or not is_mega_mkv_url(clean_in):
        return None
    _prune_cache(_POST_CACHE, _POST_TTL_SEC)
    cache_key = clean_in.rstrip("/").lower()
    cached = _POST_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) < _POST_TTL_SEC:
        _LAST_POST_DIAGNOSTICS.set(dict(cached[1].diagnostics or {}))
        return cached[1]

    safe_in = _safe_log_url(clean_in)
    _LAST_WP_FETCH_META.set(None)
    _LAST_HTTP_FETCH_META.set(None)
    diag: dict[str, Any] = {
        "target": safe_in,
        "method": "",
        "wp_status": None,
        "html_status": None,
        "paste_status": None,
        "blocks_parsed": 0,
        "paste_urls_count": 0,
        "direct_hosts_count": 0,
        "short_urls_count": 0,
        "vip_urls_count": 0,
        "shortlink_results": {"ok": 0, "vip": 0, "turnstile": 0, "unknown": 0, "exceptions": {}},
        "pastes_ok": 0,
        "pastes_none": 0,
        "pastes_empty_links": 0,
        "pastes_exceptions": {},
        "unwrap_attempts": 0,
        "unwrap_ok": 0,
        "unwrap_unresolved": 0,
        "unwrap_exceptions": {},
        "paste_shorteners_count": 0,
        "downloads_count": 0,
        "episodes_count": 0,
        "category": "",
    }

    def _bump_exc(bucket: dict[str, int], exc: BaseException, stage: str, target_hint: str) -> None:
        ename = type(exc).__name__
        bucket[ename] = bucket.get(ename, 0) + 1
        logger.warning(
            "Mega-MKV excepción en %s (%s): target=%s",
            stage,
            _sanitize_exc_text(exc),
            _safe_log_url(target_hint),
        )

    def _finalize_post_diag(post_obj: MegaMkvPost, *, had_resolution_targets: bool) -> MegaMkvPost:
        diag["downloads_count"] = len(post_obj.downloads)
        diag["episodes_count"] = len(post_obj.episodes)
        if post_obj.downloads or post_obj.episodes:
            diag["category"] = ""
        elif post_obj.turnstile_only or post_obj.vip_only:
            diag["category"] = "protegida_turnstile_o_vip"
        elif getattr(post_obj, "shortener_only", False):
            diag["category"] = "acortador_externo_protegido"
        elif had_resolution_targets:
            diag["category"] = "resolución de enlaces fallida"
        else:
            diag["category"] = "ficha sin fuentes publicadas"
        post_obj.diagnostics = dict(diag)
        _LAST_POST_DIAGNOSTICS.set(dict(diag))
        if diag["category"] in {"ficha sin fuentes publicadas", "resolución de enlaces fallida", "acortador_externo_protegido"}:
            logger.warning(
                "Mega-MKV diag: categoria='%s' target=%s method=%s wp_status=%s html_status=%s paste_status=%s "
                "blocks=%d pastes=%d direct=%d short=%d paste_short=%d pastes_ok=%d pastes_none=%d pastes_empty=%d pastes_exc=%s "
                "unwrap=%d/%d unresolved=%d unwrap_exc=%s",
                diag["category"],
                diag["target"],
                diag["method"],
                diag["wp_status"],
                diag["html_status"],
                diag["paste_status"],
                diag["blocks_parsed"],
                diag["paste_urls_count"],
                diag["direct_hosts_count"],
                diag["short_urls_count"],
                diag["paste_shorteners_count"],
                diag["pastes_ok"],
                diag["pastes_none"],
                diag["pastes_empty_links"],
                diag["pastes_exceptions"] or {},
                diag["unwrap_ok"],
                diag["unwrap_attempts"],
                diag["unwrap_unresolved"],
                diag["unwrap_exceptions"] or {},
            )
        return post_obj

    # Caso 1: URL directa de pastesmkv.xyz/?v=...
    if is_pastesmkv_url(clean_in):
        diag["method"] = "direct_paste"
        ep_req = parse_mega_mkv_episode_param(clean_in)
        base_paste = strip_mega_mkv_episode_param(clean_in)
        parsed_paste = await fetch_pastesmkv(base_paste)
        http_meta = _LAST_HTTP_FETCH_META.get() or {}
        if http_meta:
            diag["paste_status"] = http_meta.get("status")
        if parsed_paste is None:
            diag["pastes_none"] = 1
            diag["category"] = "ficha inaccesible/no parseable"
            _LAST_POST_DIAGNOSTICS.set(dict(diag))
            logger.warning(
                "Mega-MKV diag: categoria='%s' target=%s method=direct_paste paste_status=%s err=%s",
                diag["category"],
                safe_in,
                diag["paste_status"],
                http_meta.get("error") or "paste_unavailable",
            )
            return None
        diag["paste_urls_count"] = 1
        diag["pastes_ok"] = 1
        title = parsed_paste.title or "Mega-MKV"
        h = parse_mega_mkv_height(title) or 1080
        passwords = list(dict.fromkeys([*parsed_paste.passwords, *MEGA_MKV_DEFAULT_ARCHIVE_PASSWORDS]))
        if parsed_paste.episodes:
            if ep_req is not None:
                s_req, e_req = ep_req
                matching = [ep for ep in parsed_paste.episodes if ep.season == s_req and ep.episode == e_req]
                diag["unwrap_attempts"] += len(matching)
                resolved_pairs = await asyncio.gather(
                    *(unwrap_pastesmkv_fs_url(ep.fs_url, referer=base_paste) for ep in matching),
                    return_exceptions=True,
                )
                dls: list[CompucaliDownloadSource] = []
                for ep_ent, target in zip(matching, resolved_pairs):
                    if isinstance(target, asyncio.CancelledError):
                        raise target
                    if isinstance(target, BaseException):
                        _bump_exc(diag["unwrap_exceptions"], target, "unwrap_direct_ep", ep_ent.fs_url)
                        continue
                    if isinstance(target, str) and target.startswith(("http://", "https://")) and not is_pastesmkv_url(target):
                        diag["unwrap_ok"] += 1
                        dls.append(
                            CompucaliDownloadSource(
                                url=target,
                                quality=f"{h}p",
                                provider=ep_ent.provider or (identify_file_host(target) or ""),
                                height=h,
                                format_name="MKV",
                            )
                        )
                    else:
                        diag["unwrap_unresolved"] += 1
                post = MegaMkvPost(
                    post_id=abs(hash(clean_in)) % 10_000_000,
                    title=f"{title} - T{s_req:02d}E{e_req:02d}",
                    original_title="",
                    slug="",
                    post_type="episodes",
                    url=clean_in,
                    season_number=s_req,
                    episode_number=e_req,
                    series_title=title,
                    series_url=base_paste,
                    downloads=dls,
                    passwords=passwords,
                    servers=sorted({d.provider for d in dls if d.provider}),
                    language_score=score_mega_mkv_language_and_format(title),
                )
                _finalize_post_diag(post, had_resolution_targets=bool(matching))
                _POST_CACHE[cache_key] = (time.monotonic(), post)
                return post
            ep_map: dict[tuple[int, int], CompucaliEpisodeInfo] = {}
            for ep_ent in parsed_paste.episodes:
                key_se = (ep_ent.season, ep_ent.episode)
                if key_se not in ep_map:
                    ep_map[key_se] = CompucaliEpisodeInfo(
                        post_id=ep_ent.season * 1000 + ep_ent.episode,
                        title=f"Episodio {ep_ent.episode:02d}",
                        slug="",
                        season_number=ep_ent.season,
                        episode_number=ep_ent.episode,
                        url=build_mega_mkv_episode_url(base_paste, ep_ent.season, ep_ent.episode),
                    )
            ep_list = [ep_map[k] for k in sorted(ep_map.keys())]
            post = MegaMkvPost(
                post_id=abs(hash(base_paste)) % 10_000_000,
                title=title,
                original_title="",
                slug="",
                post_type="tvshows",
                url=base_paste,
                episodes=ep_list,
                passwords=passwords,
                language_score=score_mega_mkv_language_and_format(title),
            )
            _finalize_post_diag(post, had_resolution_targets=False)
            _POST_CACHE[cache_key] = (time.monotonic(), post)
            return post

        diag["unwrap_attempts"] += len(parsed_paste.movie_links)
        resolved_urls = await asyncio.gather(
            *(unwrap_pastesmkv_fs_url(u, referer=base_paste) for _, u in parsed_paste.movie_links),
            return_exceptions=True,
        )
        dls = []
        for (prov, src_u), target in zip(parsed_paste.movie_links, resolved_urls):
            if isinstance(target, asyncio.CancelledError):
                raise target
            if isinstance(target, BaseException):
                _bump_exc(diag["unwrap_exceptions"], target, "unwrap_direct_movie", src_u)
                continue
            if isinstance(target, str) and target.startswith(("http://", "https://")) and not is_pastesmkv_url(target):
                diag["unwrap_ok"] += 1
                dls.append(
                    CompucaliDownloadSource(
                        url=target,
                        quality=f"{h}p",
                        provider=prov or (identify_file_host(target) or ""),
                        height=h,
                        format_name="MKV",
                    )
                )
            else:
                diag["unwrap_unresolved"] += 1
        if not parsed_paste.movie_links and not parsed_paste.shortener_links:
            diag["pastes_empty_links"] = 1
        if parsed_paste.shortener_links and not dls:
            diag["paste_shorteners_count"] = len(parsed_paste.shortener_links)
            sh_batch = parsed_paste.shortener_links[:2]
            sh_res = await asyncio.gather(
                *(_try_resolve_shortlink(su, referer=base_paste) for su in sh_batch),
                return_exceptions=True,
            )
            for su, sh_item in zip(sh_batch, sh_res):
                if isinstance(sh_item, asyncio.CancelledError):
                    raise sh_item
                if isinstance(sh_item, BaseException):
                    _bump_exc(diag["shortlink_results"]["exceptions"], sh_item, "paste_shortlink", su)
                    continue
                if isinstance(sh_item, tuple):
                    dest_u, _ = sh_item
                    if dest_u and identify_file_host(dest_u):
                        diag["shortlink_results"]["ok"] += 1
                        dls.append(
                            CompucaliDownloadSource(
                                url=dest_u,
                                quality=f"{h}p",
                                provider=identify_file_host(dest_u) or "",
                                height=h,
                                format_name="MKV",
                            )
                        )
        direct_short_only = bool(parsed_paste.shortener_links and not dls and not parsed_paste.movie_links)
        post = MegaMkvPost(
            post_id=abs(hash(base_paste)) % 10_000_000,
            title=title,
            original_title="",
            slug="",
            post_type="movies",
            url=base_paste,
            downloads=dls,
            passwords=passwords,
            servers=sorted({d.provider for d in dls if d.provider}),
            shortener_only=direct_short_only,
            protected_notice=(
                "Los enlaces de este paste usan un acortador externo protegido o sin redirección directa (no soportado automáticamente)."
                if direct_short_only
                else ""
            ),
            language_score=score_mega_mkv_language_and_format(title),
        )
        _finalize_post_diag(post, had_resolution_targets=bool(parsed_paste.movie_links or parsed_paste.shortener_links))
        _POST_CACHE[cache_key] = (time.monotonic(), post)
        return post

    # Caso 2: Ficha de mega-mkv.com (película, serie o episodio específico ?mmkv_ep=T01E01)
    ep_req = parse_mega_mkv_episode_param(clean_in)
    base_url = strip_mega_mkv_episode_param(clean_in).rstrip("/") + "/"
    parsed_base = urlparse(base_url)
    segs = [s for s in parsed_base.path.split("/") if s]
    slug = segs[-1] if segs else ""

    wp_raw: dict[str, Any] | None = None
    if slug:
        wp_arr = await _fetch_wp_json("/posts", {"slug": slug, "_embed": "1"})
        wp_meta = _LAST_WP_FETCH_META.get()
        if isinstance(wp_meta, dict):
            diag["wp_status"] = wp_meta.get("status")
        elif wp_arr is not None:
            diag["wp_status"] = 200
        else:
            diag["wp_status"] = 0
        if isinstance(wp_arr, list) and wp_arr and isinstance(wp_arr[0], dict):
            wp_raw = wp_arr[0]
    else:
        diag["wp_status"] = "skipped_no_slug"

    content_html = ""
    full_page_html = ""
    cats: list[int] = []
    post_id = 0
    poster_url = ""
    wp_title = ""
    year_from_date = ""

    if wp_raw is not None:
        diag["method"] = "wp_rest"
        diag["html_status"] = "not_needed"
        post_id = int(wp_raw.get("id") or 0)
        base_url = str(wp_raw.get("link") or base_url).strip()
        slug = str(wp_raw.get("slug") or slug).strip()
        raw_t = wp_raw.get("title")
        wp_title = _strip_tags(raw_t.get("rendered", "") if isinstance(raw_t, dict) else str(raw_t or ""))
        raw_c = wp_raw.get("content")
        content_html = raw_c.get("rendered", "") if isinstance(raw_c, dict) else str(raw_c or "")
        cats = [int(c) for c in (wp_raw.get("categories") or []) if isinstance(c, (int, str)) and str(c).isdigit()]
        poster_url = _extract_wp_poster(wp_raw)
        year_from_date = str(wp_raw.get("date") or "")
    else:
        diag["method"] = "html_fallback"
        _LAST_HTTP_FETCH_META.set(None)
        st_html, _, body_html, _ = await _fetch_text_with_meta(base_url, referer=f"{MEGA_MKV_BASE}/")
        diag["html_status"] = int(st_html or 0)
        full_page_html = body_html if (st_html and st_html < 400) else ""
        if not full_page_html:
            http_meta = _LAST_HTTP_FETCH_META.get() or {}
            diag["category"] = "ficha inaccesible/no parseable"
            _LAST_POST_DIAGNOSTICS.set(dict(diag))
            logger.warning(
                "Mega-MKV diag: categoria='%s' target=%s method=html_fallback wp_status=%s html_status=%s blocked=%s err=%s",
                diag["category"],
                safe_in,
                diag["wp_status"],
                diag["html_status"],
                bool(http_meta.get("blocked")),
                http_meta.get("error") or ("empty_html" if not body_html else f"http_{st_html}"),
            )
            return None
        content_html = full_page_html
        m_title = re.search(r"<h1[^>]*>(.*?)</h1>", full_page_html, re.S | re.I) or re.search(r"<title[^>]*>(.*?)</title>", full_page_html, re.S | re.I)
        wp_title = _strip_tags(m_title.group(1)) if m_title else slug.replace("-", " ").title()
        m_og = re.search(r'<meta[^>]*property=["\']og:image["\'][^>]*content=["\']([^"\']+)["\']', full_page_html, re.I)
        poster_url = html_lib.unescape(m_og.group(1)).strip() if m_og else ""
        post_id = abs(hash(base_url)) % 10_000_000

    clean_title = re.sub(r"^Descargar\s+", "", wp_title, flags=re.IGNORECASE).strip()
    clean_title = re.sub(r"\s+por\s+Mega\s+y\s+Mediafire.*$", "", clean_title, flags=re.IGNORECASE).strip()
    if not clean_title:
        clean_title = slug.replace("-", " ").title()

    blocks, genres, languages, servers, card_title, orig_title, card_year, overview, runtime_min = _parse_blocks_from_html(content_html)
    diag["blocks_parsed"] = len(blocks)
    diag["short_urls_count"] = sum(len(b.short_urls) for b in blocks)
    diag["vip_urls_count"] = sum(len(b.vip_urls) for b in blocks)
    title_final = clean_title or card_title
    year = card_year or _extract_year_from_text(title_final, year_from_date)
    ptype = _infer_post_type(title_final, slug, cats, content_html)
    passwords = _extract_card_passwords(content_html)
    for dp in MEGA_MKV_DEFAULT_ARCHIVE_PASSWORDS:
        if dp.lower() not in {p.lower() for p in passwords}:
            passwords.append(dp)

    # Ordenar bloques por preferencia de idioma/MKV
    blocks.sort(key=lambda b: b.language_score, reverse=True)

    # Intentar resolver acortadores simples si algún bloque no tiene paste directo
    turnstile_blocked = False
    vip_blocked = False
    for blk in blocks:
        if blk.paste_urls:
            continue
        if blk.short_urls:
            short_batch = blk.short_urls[:2]
            resolved_results = await asyncio.gather(
                *(_try_resolve_shortlink(su, referer=base_url) for su in short_batch),
                return_exceptions=True,
            )
            for su, item in zip(short_batch, resolved_results):
                if isinstance(item, asyncio.CancelledError):
                    raise item
                if isinstance(item, BaseException):
                    _bump_exc(diag["shortlink_results"]["exceptions"], item, "shortlink", su)
                    continue
                if isinstance(item, tuple):
                    dest_u, reason = item
                    if dest_u:
                        diag["shortlink_results"]["ok"] += 1
                        blk.paste_urls.append(dest_u)
                    elif reason == "turnstile":
                        diag["shortlink_results"]["turnstile"] += 1
                        turnstile_blocked = True
                    elif reason == "vip":
                        diag["shortlink_results"]["vip"] += 1
                        vip_blocked = True
                    else:
                        diag["shortlink_results"]["unknown"] += 1
        if blk.vip_urls and not blk.paste_urls:
            vip_blocked = True

    all_paste_urls: list[tuple[MegaMkvBlock, str]] = []
    direct_host_urls: list[tuple[MegaMkvBlock, str]] = []
    for blk in blocks:
        for pu in blk.paste_urls:
            if is_pastesmkv_url(pu):
                all_paste_urls.append((blk, pu))
            elif identify_file_host(pu):
                direct_host_urls.append((blk, pu))

    diag["paste_urls_count"] = len(all_paste_urls)
    diag["direct_hosts_count"] = len(direct_host_urls)

    paste_results = await asyncio.gather(
        *(fetch_pastesmkv(pu) for _, pu in all_paste_urls),
        return_exceptions=True,
    )
    for (_, pu), pr in zip(all_paste_urls, paste_results):
        if isinstance(pr, asyncio.CancelledError):
            raise pr
        if isinstance(pr, BaseException):
            _bump_exc(diag["pastes_exceptions"], pr, "fetch_pastesmkv", pu)
        elif pr is None:
            diag["pastes_none"] += 1
        elif isinstance(pr, ParsedPasteResult):
            diag["pastes_ok"] += 1
            if pr.shortener_links:
                diag["paste_shorteners_count"] += len(pr.shortener_links)
            if not pr.movie_links and not pr.episodes and not pr.shortener_links:
                diag["pastes_empty_links"] += 1

    # Inspeccionar si alguno de los pastes es una lista de episodios de serie
    has_episode_pastes = any(
        isinstance(pr, ParsedPasteResult) and bool(pr.episodes)
        for pr in paste_results
    )
    if has_episode_pastes and ptype == "movies":
        ptype = "tvshows"

    for pr in paste_results:
        if isinstance(pr, ParsedPasteResult):
            for pw in pr.passwords:
                if pw.lower() not in {p.lower() for p in passwords}:
                    passwords.append(pw)

    downloads: list[CompucaliDownloadSource] = []
    episodes: list[CompucaliEpisodeInfo] = []

    if has_episode_pastes and ep_req is not None:
        s_req, e_req = ep_req
        to_unwrap: list[tuple[MegaMkvBlock, PasteEpisodeEntry, str]] = []
        for (blk, pu), pr in zip(all_paste_urls, paste_results):
            if not isinstance(pr, ParsedPasteResult):
                continue
            for ep_ent in pr.episodes:
                if ep_ent.season == s_req and ep_ent.episode == e_req:
                    to_unwrap.append((blk, ep_ent, pu))

        diag["unwrap_attempts"] += len(to_unwrap)
        unwrapped = await asyncio.gather(
            *(unwrap_pastesmkv_fs_url(ep_ent.fs_url, referer=pu) for _, ep_ent, pu in to_unwrap),
            return_exceptions=True,
        )
        for (blk, ep_ent, _), final_u in zip(to_unwrap, unwrapped):
            if isinstance(final_u, asyncio.CancelledError):
                raise final_u
            if isinstance(final_u, BaseException):
                _bump_exc(diag["unwrap_exceptions"], final_u, "unwrap_ep", ep_ent.fs_url)
                continue
            if not isinstance(final_u, str) or not final_u.startswith(("http://", "https://")) or is_pastesmkv_url(final_u):
                diag["unwrap_unresolved"] += 1
                continue
            diag["unwrap_ok"] += 1
            prov = ep_ent.provider or (identify_file_host(final_u) or "")
            downloads.append(
                CompucaliDownloadSource(
                    url=final_u,
                    quality=blk.quality,
                    resolution=f"{blk.height}p" if blk.height else "",
                    size_label=blk.size_label,
                    size_bytes=blk.size_bytes,
                    format_name=blk.format_name,
                    provider=prov,
                    lang=", ".join(blk.languages[:2]) if blk.languages else "",
                    height=blk.height or parse_mega_mkv_height(title_final) or 1080,
                )
            )
        post = MegaMkvPost(
            post_id=post_id,
            title=f"{title_final} - T{s_req:02d}E{e_req:02d}",
            original_title=orig_title,
            slug=slug,
            post_type="episodes",
            url=clean_in,
            runtime_min=runtime_min,
            overview=overview,
            year=year,
            poster_url=poster_url,
            season_number=s_req,
            episode_number=e_req,
            series_title=title_final,
            series_slug=slug,
            series_url=base_url,
            genres=genres,
            languages=languages,
            servers=sorted({d.provider for d in downloads if d.provider}) or servers,
            downloads=downloads,
            passwords=passwords,
            blocks=blocks,
            language_score=score_mega_mkv_language_and_format(title_final, cats),
        )
        _finalize_post_diag(post, had_resolution_targets=bool(to_unwrap or all_paste_urls))
        _POST_CACHE[cache_key] = (time.monotonic(), post)
        return post

    if has_episode_pastes:
        ep_map: dict[tuple[int, int], CompucaliEpisodeInfo] = {}
        for _, pr in zip(all_paste_urls, paste_results):
            if not isinstance(pr, ParsedPasteResult):
                continue
            for ep_ent in pr.episodes:
                key_se = (ep_ent.season, ep_ent.episode)
                if key_se not in ep_map:
                    ep_map[key_se] = CompucaliEpisodeInfo(
                        post_id=ep_ent.season * 1000 + ep_ent.episode,
                        title=f"Episodio {ep_ent.episode:02d}",
                        slug=slug,
                        season_number=ep_ent.season,
                        episode_number=ep_ent.episode,
                        url=build_mega_mkv_episode_url(base_url, ep_ent.season, ep_ent.episode),
                    )
        episodes = [ep_map[k] for k in sorted(ep_map.keys())]
    else:
        # Película: desenmascarar enlaces de los pastes en paralelo
        to_unwrap_mov: list[tuple[MegaMkvBlock, str, str, str]] = []
        for blk, direct_u in direct_host_urls:
            downloads.append(
                CompucaliDownloadSource(
                    url=direct_u,
                    quality=blk.quality,
                    resolution=f"{blk.height}p" if blk.height else "",
                    size_label=blk.size_label,
                    size_bytes=blk.size_bytes,
                    format_name=blk.format_name,
                    provider=identify_file_host(direct_u) or "",
                    lang=", ".join(blk.languages[:2]) if blk.languages else "",
                    height=blk.height or parse_mega_mkv_height(title_final) or 1080,
                )
            )
        for (blk, pu), pr in zip(all_paste_urls, paste_results):
            if not isinstance(pr, ParsedPasteResult):
                continue
            for prov, fs_u in pr.movie_links:
                to_unwrap_mov.append((blk, pu, prov, fs_u))

        diag["unwrap_attempts"] += len(to_unwrap_mov)
        unwrapped_mov = await asyncio.gather(
            *(unwrap_pastesmkv_fs_url(fs_u, referer=pu) for _, pu, _, fs_u in to_unwrap_mov),
            return_exceptions=True,
        )
        for (blk, _, prov, src_fs), final_u in zip(to_unwrap_mov, unwrapped_mov):
            if isinstance(final_u, asyncio.CancelledError):
                raise final_u
            if isinstance(final_u, BaseException):
                _bump_exc(diag["unwrap_exceptions"], final_u, "unwrap_movie", src_fs)
                continue
            if not isinstance(final_u, str) or not final_u.startswith(("http://", "https://")) or is_pastesmkv_url(final_u):
                diag["unwrap_unresolved"] += 1
                continue
            diag["unwrap_ok"] += 1
            downloads.append(
                CompucaliDownloadSource(
                    url=final_u,
                    quality=blk.quality,
                    resolution=f"{blk.height}p" if blk.height else "",
                    size_label=blk.size_label,
                    size_bytes=blk.size_bytes,
                    format_name=blk.format_name,
                    provider=prov or (identify_file_host(final_u) or ""),
                    lang=", ".join(blk.languages[:2]) if blk.languages else "",
                    height=blk.height or parse_mega_mkv_height(title_final) or 1080,
                )
            )

    if not downloads and not episodes and diag["paste_shorteners_count"] > 0:
        paste_short_targets: list[tuple[MegaMkvBlock, str, str]] = []
        for (blk, pu), pr in zip(all_paste_urls, paste_results):
            if not isinstance(pr, ParsedPasteResult):
                continue
            for su in pr.shortener_links[:2]:
                paste_short_targets.append((blk, pu, su))
        if paste_short_targets:
            sh_batch = paste_short_targets[:3]
            sh_res = await asyncio.gather(
                *(_try_resolve_shortlink(su, referer=pu) for _, pu, su in sh_batch),
                return_exceptions=True,
            )
            for (blk, _, su), sh_item in zip(sh_batch, sh_res):
                if isinstance(sh_item, asyncio.CancelledError):
                    raise sh_item
                if isinstance(sh_item, BaseException):
                    _bump_exc(diag["shortlink_results"]["exceptions"], sh_item, "paste_shortlink", su)
                    continue
                if isinstance(sh_item, tuple):
                    dest_u, _ = sh_item
                    if dest_u and identify_file_host(dest_u):
                        diag["shortlink_results"]["ok"] += 1
                        downloads.append(
                            CompucaliDownloadSource(
                                url=dest_u,
                                quality=blk.quality,
                                resolution=f"{blk.height}p" if blk.height else "",
                                size_label=blk.size_label,
                                size_bytes=blk.size_bytes,
                                format_name=blk.format_name,
                                provider=identify_file_host(dest_u) or "",
                                lang=", ".join(blk.languages[:2]) if blk.languages else "",
                                height=blk.height or parse_mega_mkv_height(title_final) or 1080,
                            )
                        )

    protected_notice = ""
    turnstile_only = bool(turnstile_blocked and not downloads and not episodes)
    vip_only = bool(vip_blocked and not downloads and not episodes and not turnstile_only)
    shortener_only = bool(
        diag["paste_shorteners_count"] > 0
        and not downloads
        and not episodes
        and not turnstile_only
        and not vip_only
        and not diag["pastes_exceptions"]
        and not diag["unwrap_exceptions"]
    )
    if turnstile_only:
        protected_notice = (
            "El enlace público de esta ficha está protegido por Cloudflare Turnstile (xl.gl) "
            "y su opción VIP requiere sesión en vip-mkv.com; no se puede resolver automáticamente sin verificación humana."
        )
    elif shortener_only:
        protected_notice = (
            "Los enlaces de este paste usan un acortador externo protegido o sin redirección directa "
            "(no soportado automáticamente)."
        )
    elif vip_only:
        protected_notice = "Esta ficha solo expone enlaces de acceso VIP (vip-mkv.com)."

    post = MegaMkvPost(
        post_id=post_id,
        title=title_final,
        original_title=orig_title,
        slug=slug,
        post_type=ptype,
        url=base_url,
        runtime_min=runtime_min,
        overview=overview,
        year=year,
        poster_url=poster_url,
        genres=genres,
        languages=languages,
        servers=servers or sorted({d.provider for d in downloads if d.provider}),
        downloads=downloads,
        episodes=episodes,
        passwords=passwords,
        blocks=blocks,
        turnstile_only=turnstile_only,
        vip_only=vip_only,
        shortener_only=shortener_only,
        protected_notice=protected_notice,
        language_score=score_mega_mkv_language_and_format(title_final, cats),
    )
    _finalize_post_diag(
        post,
        had_resolution_targets=bool(
            all_paste_urls
            or direct_host_urls
            or diag["short_urls_count"]
            or diag["paste_shorteners_count"]
            or diag["unwrap_attempts"]
        ),
    )
    _POST_CACHE[cache_key] = (time.monotonic(), post)
    return post


async def fetch_mega_mkv_page_passwords(url: str) -> list[str]:
    """Obtiene posibles contraseñas directamente desde la página/paste de Mega-MKV."""
    post = await fetch_mega_mkv_post(url)
    if post and post.passwords:
        return list(post.passwords)
    return list(MEGA_MKV_DEFAULT_ARCHIVE_PASSWORDS)


def _height_bucket_and_sort(h: int, max_height: int | None) -> tuple[int, int]:
    if max_height and max_height > 0:
        if h == max_height:
            return (0, -h)
        if 0 < h < max_height:
            return (1, -h)
        if h == 0:
            return (2, 0)
        return (3, h)
    if h > 0:
        return (0, -h)
    return (1, 0)


def rank_mega_mkv_sources(
    post: MegaMkvPost | CompucaliPost,
    max_height: int | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Ordena (embeds, host_urls, magnet_urls) respetando calidad elegida, Latino/Dual MKV y host rápido."""
    host_rows: list[tuple[int, int, int, int, int, str]] = []
    seen_magnets: list[str] = []
    for dl in post.downloads:
        u_raw = (dl.url or "").strip()
        if u_raw.lower().startswith("magnet:?") and u_raw not in seen_magnets:
            seen_magnets.append(u_raw)
    for dl, _purls, _nparts in group_compucalitv_host_sources(post.downloads):
        u = dl.url.strip()
        if not u or u.lower().startswith("magnet:?"):
            continue
        fhost = identify_file_host(u) or (dl.provider or "").lower()
        h_val = int(dl.height or 0)
        hb, hs = _height_bucket_and_sort(h_val, max_height)
        lscore = score_mega_mkv_language_and_format(f"{dl.lang} {dl.quality} {dl.format_name}")
        prio = _HOST_PRIO_ORDER.get(fhost, 18) if fhost else 25
        low_u = u.lower()
        is_folder_link = 1 if ("/folder/" in low_u or "/dir/" in low_u) else 0
        host_rows.append((hb, hs, -lscore, is_folder_link, prio, u))

    host_rows.sort(key=lambda t: (t[0], t[1], t[2], t[3], t[4]))
    seen_hosts: list[str] = []
    for _, _, _, _, _, u in host_rows:
        if u not in seen_hosts:
            seen_hosts.append(u)
    return [], seen_hosts, seen_magnets


def sort_mega_mkv_hosts_by_health(
    host_urls: list[str],
    post: MegaMkvPost | CompucaliPost,
    max_height: int | None = None,
) -> list[str]:
    """Reordena por salud de host sin mezclar resoluciones distintas."""
    url_height: dict[str, int] = {}
    for dl in post.downloads:
        u = dl.url.strip()
        if u and u not in url_height:
            url_height[u] = int(dl.height or 0)

    buckets: dict[tuple[int, int], list[str]] = {}
    for u in host_urls:
        h = url_height.get(u, 0)
        buckets.setdefault(_height_bucket_and_sort(h, max_height), []).append(u)

    ordered: list[str] = []
    for bkey in sorted(buckets.keys()):
        ordered.extend(sort_urls_by_host_health(buckets[bkey]))
    return ordered


def list_mega_mkv_server_candidates(
    post: MegaMkvPost | CompucaliPost,
    max_height: int | None = None,
    *,
    exclude_urls: set[str] | None = None,
    sort_health: bool = True,
) -> list[CompucaliServerCandidate]:
    """Construye catálogo estructurado de servidores de Mega-MKV ordenado por calidad y salud."""
    _, host_urls, _ = rank_mega_mkv_sources(post, max_height=max_height)
    if sort_health and host_urls:
        host_urls = sort_mega_mkv_hosts_by_health(host_urls, post, max_height=max_height)

    excluded = {str(u).strip() for u in (exclude_urls or set()) if str(u).strip()}
    grouped_by_head: dict[str, tuple[CompucaliDownloadSource, tuple[str, ...], int]] = {}
    for rep_dl, purls, nparts in group_compucalitv_host_sources(post.downloads):
        u = rep_dl.url.strip()
        if u and u not in grouped_by_head:
            grouped_by_head[u] = (rep_dl, purls, nparts)

    dl_by_url = {dl.url.strip(): dl for dl in post.downloads if dl.url.strip()}
    out: list[CompucaliServerCandidate] = []
    seen: set[str] = set()

    for u in host_urls:
        ginfo = grouped_by_head.get(u)
        purls = ginfo[1] if ginfo else (u,)
        nparts = ginfo[2] if ginfo else 1
        if u in seen or any(pu in excluded for pu in purls):
            continue
        seen.add(u)
        dl = ginfo[0] if ginfo else dl_by_url.get(u)
        h = int(dl.height if dl else 0)
        prov = (dl.provider if dl else "") or identify_file_host(u) or (urlparse(u).hostname or "").lower()
        lbl = format_compucali_provider_label(prov, u)
        sz_b = int(dl.size_bytes if dl else 0)
        sz_l = str(dl.size_label if dl else "")
        res_t = f" · {h}p" if h > 0 else ""
        parts_t = f" · {nparts} partes" if nparts > 1 else ""
        sz_t = ""
        if sz_lbl := (sz_l if nparts <= 1 else ""):
            sz_t = f" · {sz_lbl}"
        elif sz_b > 0:
            sz_t = f" · {sz_b / (1024**3):.1f} GB" if sz_b >= 1024**3 else f" · {max(1, round(sz_b / (1024**2)))} MB"
        matches_h = True if not max_height or max_height <= 0 else (h == max_height)
        out.append(
            CompucaliServerCandidate(
                index=len(out),
                kind="host",
                provider=prov,
                label=lbl,
                url=u,
                height=h,
                size_bytes=sz_b,
                size_label=sz_l,
                lang=str(dl.lang if dl else ""),
                quality=str(dl.quality if dl else ""),
                matches_height=matches_h,
                button_label=f"🟢 {lbl}{res_t}{parts_t}{sz_t}"[:46],
                part_urls=purls,
                total_parts=nparts,
            )
        )
    return out


def build_mega_mkv_series_catalog(post: MegaMkvPost) -> SeriesCatalog | None:
    """Construye un SeriesCatalog paginado por temporadas y episodios para una serie de Mega-MKV."""
    if not post.episodes:
        return None
    by_season: dict[int, list[SeriesEpisode]] = {}
    for ep in post.episodes:
        s_num = max(1, int(ep.season_number or 1))
        e_num = max(1, int(ep.episode_number or 1))
        by_season.setdefault(s_num, []).append(
            SeriesEpisode(
                series_title=post.title,
                season=s_num,
                episode=e_num,
                episode_label=f"E{e_num:02d}",
                title=ep.title or f"Episodio {e_num:02d}",
                url=ep.url,
            )
        )
    seasons: list[SeasonInfo] = []
    for s_num in sorted(by_season.keys()):
        eps = sorted(by_season[s_num], key=lambda e: (e.episode, e.url))
        seasons.append(
            SeasonInfo(
                season_number=s_num,
                label=f"Temporada {s_num}",
                season_url=post.url,
                episodes=eps,
            )
        )

    res_list: list[str] = []
    q_notes: list[str] = []
    sample_b = 0
    for blk in sorted(post.blocks, key=lambda b: b.height, reverse=True):
        if blk.height > 0:
            rtag = f"{blk.height}p"
            if rtag not in res_list:
                res_list.append(rtag)
            note = f"{rtag} ({blk.size_label})" if blk.size_label else rtag
            if note not in q_notes:
                q_notes.append(note)
        if sample_b <= 0 and blk.size_bytes > 0:
            sample_b = blk.size_bytes

    total_eps = sum(len(s.episodes) for s in seasons)
    est_total = sample_b * total_eps if sample_b > 0 and total_eps > 0 else 0
    return SeriesCatalog(
        series_title=post.title,
        series_url=strip_mega_mkv_episode_param(post.url),
        seasons=seasons,
        available_resolutions=res_list,
        sample_episode_bytes=sample_b,
        estimated_total_bytes=est_total,
        quality_notes=q_notes,
        poster_url=post.poster_url,
        overview=post.overview,
        year=post.year,
        rating=post.rating,
    )


async def extract_mega_mkv_series_catalog(url: str) -> SeriesCatalog | None:
    """Extrae catálogo de serie para Mega-MKV reutilizado por el panel de series y /seguir."""
    post = await fetch_mega_mkv_post(strip_mega_mkv_episode_param(url))
    if post is None or not post.episodes:
        return None
    return build_mega_mkv_series_catalog(post)
