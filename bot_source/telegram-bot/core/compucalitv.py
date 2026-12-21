"""Cliente optimizado para CompucaliTV (búsqueda, películas, series y extracción directa sin recomendados)."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
import html
import logging
import re
import time
import unicodedata
import weakref
from typing import Any
from urllib.parse import unquote, urlencode, urlparse

import aiohttp

from core import net_guard
from core.ffmpeg_bootstrap import has_curl_cffi
from core.host_extractors import (
    get_shared_aiohttp_session,
    identify_file_host,
    is_host_cooling_down,
    sort_urls_by_host_health,
)
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.compucalitv")

COMPUCALI_BASE = "https://compucalitv.tv"
COMPUCALI_API_BASE = f"{COMPUCALI_BASE}/api/rest"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SEARCH_STOPWORDS = frozenset({
    "el", "la", "los", "las", "un", "una", "unos", "unas",
    "de", "del", "al", "en", "y", "o", "con", "por", "para", "sin",
    "the", "of", "and", "or", "in", "on", "to", "a", "an", "for",
})

_POST_CACHE: dict[str, tuple[float, CompucaliPost]] = {}
_SEARCH_CACHE: dict[str, tuple[float, list[CompucaliSearchResult]]] = {}
_POST_TTL_SEC = 600.0
_SEARCH_TTL_SEC = 180.0
_MAX_CACHE_ENTRIES = 64


@dataclass(slots=True)
class CompucaliSearchResult:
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


@dataclass(slots=True)
class CompucaliPlayerSource:
    url: str
    lang: str = ""
    quality: str = ""
    height: int = 0


@dataclass(slots=True)
class CompucaliDownloadSource:
    url: str
    quality: str = ""
    resolution: str = ""
    size_label: str = ""
    size_bytes: int = 0
    format_name: str = ""
    provider: str = ""
    lang: str = ""
    height: int = 0


@dataclass(slots=True)
class CompucaliEpisodeInfo:
    post_id: int
    title: str
    slug: str
    season_number: int
    episode_number: int
    url: str


@dataclass(slots=True)
class CompucaliPost:
    post_id: int
    title: str
    original_title: str
    slug: str
    post_type: str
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


COMPUCALI_DEFAULT_ARCHIVE_PASSWORDS: tuple[str, ...] = (
    "hackstore.ac",
    "www.hackstore.ac",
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

_PASSWORD_LABEL_RE = re.compile(
    r"(?:contrase(?:ñ|n)a|password|rar\s*pass(?:word)?|zip\s*pass(?:word)?|"
    r"clave(?:\s+de\s+extracc[ióo]n|\s+rar)?|descomprimir(?:\s+con)?|pass(?:word)?|pwd)"
    r"\s*(?:[:=\-]|es\b|->|»)\s*([^\r\n<>{}\[\]\"']{2,64})",
    re.IGNORECASE,
)
_PASSWORD_HTML_STOPWORDS = frozenset({
    "null", "none", "n/a", "na", "no", "sin", "no tiene", "sin contraseña",
    "sin contrasena", "no password", "ninguna", "ninguno", "gratis", "http", "https",
    "href", "class", "style", "span", "div", "true", "false", "password",
    "contraseña", "contrasena", "clave", "pass", "archivo", "descargar",
    "copiar", "copy", "haz clic", "click", "mostrar", "ver", "enlace",
    "copiar contraseña", "copiar contrasena", "ver contraseña", "ver contrasena",
    "mostrar contraseña", "mostrar contrasena", "vacio", "vacío", "aqui", "aquí",
    "cargando", "loading",
})


def extract_archive_passwords_from_text(raw_text: str) -> list[str]:
    """Extrae posibles contraseñas de .rar/.zip desde texto o HTML de fichas y .txt."""
    text = str(raw_text or "")
    if not text.strip():
        return []
    # Preservar saltos de línea al limpiar HTML para no fusionar etiquetas vecinas
    cleaned = re.sub(r"<(?:br|/?p|/?div|/?li|/?tr|/?h[1-6])[^>]*>", "\n", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)

    found: list[str] = []
    seen_lower: set[str] = set()

    def _add(cand: str) -> None:
        val = (cand or "").strip().strip("`\"'.,;()[]<>")
        if not val or len(val) < 2 or len(val) > 64:
            return
        if val.startswith(("http://", "https://", "//", "/")):
            return
        low = val.lower()
        if low in _PASSWORD_HTML_STOPWORDS or any(low.startswith(sw + " ") for sw in ("sin ", "no ")):
            return
        if low not in seen_lower:
            seen_lower.add(low)
            found.append(val)

    for m in _PASSWORD_LABEL_RE.finditer(cleaned):
        segment = (m.group(1) or "").strip()
        if not segment:
            continue
        # Cortar comentarios posteriores típicos ("www.compucalitv.com (usar WinRAR 5)")
        segment = re.split(r"\s+(?:\(|-|o\s+si|usar\s+|con\s+winrar|si\s+pide)\b", segment, maxsplit=1, flags=re.IGNORECASE)[0].strip()
        if not segment:
            continue
        first_tok = segment.split()[0] if " " in segment else segment
        if len(segment) <= 36 and " " not in segment:
            _add(segment)
        else:
            _add(first_tok)
            if 2 <= len(segment) <= 32 and not any(ch in segment for ch in ("\t", "|")):
                _add(segment)

    # Detectar dominios o marcas explícitas de portales / pastes citados en texto plano
    for m_dom in re.finditer(
        r"\b((?:www\.)?(?:compucalitv|compucalidescargas|compupaste|gamezfull|dodi-repacks)\.(?:com|tv|pro|org|net|cc|site))\b",
        cleaned,
        re.IGNORECASE,
    ):
        _add(m_dom.group(1))

    return found


_COMPUCALI_GENRES_MAP = {
    26: "Acción", 9306: "Action & Adventure", 51: "Animación", 25: "Aventura", 158: "Bélica",
    27: "Ciencia ficción", 192: "Comedia", 136: "Crimen", 23209: "Documental", 157: "Drama",
    52: "Familia", 86: "Fantasía", 404: "Historia", 9307: "Kids", 249: "Misterio",
    307: "Música", 9496: "Película de TV", 15487: "Reality", 215: "Romance", 9334: "Sci-Fi & Fantasy",
    23714: "Soap", 87: "Suspense", 48809: "Talk", 422: "Terror", 9582: "War & Politics", 1594: "Western"
}


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _resolve_genres(raw_genres: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(raw_genres, list):
        return names
    for g in raw_genres:
        if isinstance(g, (int, str)):
            try:
                gid = int(g)
                if gid in _COMPUCALI_GENRES_MAP and _COMPUCALI_GENRES_MAP[gid] not in names:
                    names.append(_COMPUCALI_GENRES_MAP[gid])
            except ValueError:
                pass
        elif isinstance(g, dict):
            n = str(g.get("name") or g.get("title") or "").strip()
            if n and n not in names:
                names.append(n)
    return names


def _extract_compucali_poster(raw: dict[str, Any]) -> str:
    """Extrae la URL de carátula/póster desde las variantes del REST API de CompucaliTV."""
    candidates: list[str] = []
    images = raw.get("images")
    if isinstance(images, dict):
        for k in ("poster", "thumbnail", "thumb", "cover"):
            val = images.get(k)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
    for k in ("poster_url", "poster", "poster_path", "image", "thumbnail", "thumb", "backdrop_path", "still_path"):
        val = raw.get(k)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    for cand in candidates:
        if cand.startswith(("http://", "https://")):
            return cand
        if cand.startswith("//"):
            return f"https:{cand}"
        if cand.startswith("/"):
            if re.match(r"^/[A-Za-z0-9]{15,}\.(?:jpg|jpeg|png|webp)", cand, re.IGNORECASE):
                return f"https://image.tmdb.org/t/p/w500{cand}"
            if cand.startswith(("/thumbs/", "/backdrops/", "/logos/")):
                return f"{COMPUCALI_BASE}/wp-content/uploads{cand}"
            return f"{COMPUCALI_BASE}{cand}"
    return ""


def _extract_compucali_backdrop(raw: dict[str, Any]) -> str:
    images = raw.get("images")
    if isinstance(images, dict):
        val = images.get("backdrop") or images.get("cover")
        if isinstance(val, str) and val.strip():
            cand = val.strip()
            if cand.startswith(("http://", "https://")):
                return cand
            if cand.startswith("/"):
                if cand.startswith(("/thumbs/", "/backdrops/", "/logos/")):
                    return f"{COMPUCALI_BASE}/wp-content/uploads{cand}"
                return f"{COMPUCALI_BASE}{cand}"
    cand = str(raw.get("backdrop_path") or "").strip()
    if cand:
        if cand.startswith(("http://", "https://")):
            return cand
        if cand.startswith("/"):
            if cand.startswith(("/thumbs/", "/backdrops/", "/logos/")):
                return f"{COMPUCALI_BASE}/wp-content/uploads{cand}"
            return f"{COMPUCALI_BASE}{cand}"
    return ""


def is_compucalitv_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host == "compucalitv.tv" or host.endswith(".compucalitv.tv")


def parse_compucalitv_url(url: str) -> tuple[str, str]:
    """Devuelve (post_type, slug) para una URL de CompucaliTV."""
    parsed = urlparse((url or "").strip())
    segs = [s.strip() for s in parsed.path.split("/") if s.strip()]
    if not segs:
        return "", ""
    type_map = {
        "peliculas": "movies",
        "pelicula": "movies",
        "series": "tvshows",
        "serie": "tvshows",
        "animes": "animes",
        "anime": "animes",
        "episodio": "episodes",
        "episodios": "episodes",
    }
    if len(segs) >= 2 and segs[0].lower() in type_map:
        return type_map[segs[0].lower()], segs[1]
    return "", segs[-1]


def is_compucalitv_series_url(url: str) -> bool:
    if not is_compucalitv_url(url):
        return False
    pt, slug = parse_compucalitv_url(url)
    return bool(slug and pt in {"tvshows", "animes"})


def build_compucalitv_url(post_type: str, slug: str) -> str:
    prefix_map = {
        "movies": "peliculas",
        "tvshows": "series",
        "animes": "animes",
        "episodes": "episodio",
    }
    prefix = prefix_map.get(post_type, "peliculas")
    return f"{COMPUCALI_BASE}/{prefix}/{slug.strip('/')}"


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")


def _parse_resolution_height(quality_lbl: str = "", resolution_str: str = "") -> int:
    combined = f"{quality_lbl} {resolution_str}".lower()
    m_dim = re.search(r"(\d{3,4})\s*[x×]\s*(\d{3,4})", combined)
    if m_dim:
        w, h = int(m_dim.group(1)), int(m_dim.group(2))
        if w >= 3800 or h >= 2000:
            return 2160
        if w >= 2500 or h >= 1400:
            return 1440
        if w >= 1900 or h >= 1000:
            return 1080
        if w >= 1200 or h >= 700:
            return 720
        if h >= 300:
            return h
    if "4k" in combined or "2160" in combined or "uhd" in combined:
        return 2160
    if "1440" in combined or "2k" in combined:
        return 1440
    if "1080" in combined or "full hd" in combined or "fhd" in combined:
        return 1080
    if "720" in combined or "hd" in combined:
        return 720
    if "480" in combined or "dvdrip" in combined:
        return 480
    if "360" in combined:
        return 360
    return 0


def _parse_size_bytes(size_str: str) -> int:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(tb|gb|mb|kb)\b", (size_str or "").lower())
    if not m:
        return 0
    val = float(m.group(1).replace(",", "."))
    mult = {
        "kb": 1024,
        "mb": 1024**2,
        "gb": 1024**3,
        "tb": 1024**4,
    }.get(m.group(2), 1)
    return int(val * mult)


def _prune_cache(cache: dict[str, tuple[float, Any]], ttl: float) -> None:
    now = time.monotonic()
    expired = [k for k, (ts, _) in cache.items() if (now - ts) > ttl]
    for k in expired:
        cache.pop(k, None)
    while len(cache) >= _MAX_CACHE_ENTRIES:
        oldest = next(iter(cache), None)
        if oldest is None:
            break
        cache.pop(oldest, None)


def clear_compucalitv_cache() -> None:
    _POST_CACHE.clear()
    _SEARCH_CACHE.clear()


_CCV_CURL_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()


async def _get_ccv_curl_session() -> Any | None:
    if not has_curl_cffi():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _CCV_CURL_SESSIONS.get(loop)
    if sess is not None and not getattr(sess, "_closed", False):
        return sess
    from curl_cffi.requests import AsyncSession

    sess = AsyncSession(impersonate="chrome", timeout=18)
    _CCV_CURL_SESSIONS[loop] = sess
    return sess


async def close_shared_compucalitv_sessions() -> None:
    for loop in list(_CCV_CURL_SESSIONS.keys()):
        sess = _CCV_CURL_SESSIONS.pop(loop, None)
        if sess is not None:
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión curl_cffi de CompucaliTV: %s", exc)


async def _fetch_api_json(
    path: str,
    params: dict[str, Any] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any] | None:
    qs = f"?{urlencode(params)}" if params else ""
    url = _validate_external_url(f"{COMPUCALI_API_BASE}{path}{qs}")
    hdrs = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{COMPUCALI_BASE}/",
    }
    await net_guard.acquire_domain_slot(url, min_delay_override=0.12)
    cookies_dict = net_guard.get_cookies_for_url(url)

    def _looks_blocked(status_code: int, body_txt: str = "") -> bool:
        if status_code in (403, 429, 503):
            return True
        low = (body_txt or "")[:600].lower()
        return "just a moment" in low or "cf-browser-verification" in low or "attention required" in low

    for proxy_round in range(2):
        active_proxy = net_guard.get_active_proxy(url)
        if has_curl_cffi():
            try:
                c_sess = await _get_ccv_curl_session()
                if c_sess is not None:
                    req_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
                    if active_proxy:
                        req_kw["proxy"] = active_proxy
                    if cookies_dict:
                        req_kw["cookies"] = cookies_dict
                    resp = await c_sess.get(url, **req_kw)
                    if resp.status_code < 400:
                        try:
                            data = resp.json()
                            if isinstance(data, dict):
                                net_guard.report_domain_success(url)
                                return data
                        except Exception as json_exc:
                            logger.warning("JSON inesperado en CompucaliTV %s: %s", path, json_exc)
                    if _looks_blocked(resp.status_code, getattr(resp, "text", "") or ""):
                        net_guard.report_domain_block(url, status_code=resp.status_code, reason=f"API {path}")
                        nxt = net_guard.rotate_proxy(active_proxy, reason=f"CompucaliTV HTTP {resp.status_code}")
                        if nxt and nxt != active_proxy and proxy_round == 0:
                            continue
            except Exception as exc:
                logger.debug("curl_cffi compucalitv error en %s: %s", path, exc)

        aio_proxy = (
            active_proxy
            if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
            else None
        )
        if session is not None:
            try:
                get_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
                if aio_proxy:
                    get_kw["proxy"] = aio_proxy
                if cookies_dict:
                    get_kw["cookies"] = cookies_dict
                async with session.get(url, **get_kw) as resp:
                    if resp.status < 400:
                        data = await resp.json(content_type=None)
                        if isinstance(data, dict):
                            net_guard.report_domain_success(url)
                            return data
                    elif _looks_blocked(resp.status):
                        net_guard.report_domain_block(url, status_code=resp.status, reason=f"API {path}")
                        nxt = net_guard.rotate_proxy(active_proxy, reason=f"CompucaliTV HTTP {resp.status}")
                        if nxt and nxt != active_proxy and proxy_round == 0:
                            continue
            except Exception as exc:
                logger.debug("aiohttp pool compucalitv error en %s: %s", path, exc)
        else:
            try:
                shared_sess = await get_shared_aiohttp_session() if not cookies_dict else None
                if shared_sess is not None:
                    get_kw_s: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
                    if aio_proxy:
                        get_kw_s["proxy"] = aio_proxy
                    async with shared_sess.get(url, **get_kw_s) as resp:
                        if resp.status < 400:
                            data = await resp.json(content_type=None)
                            if isinstance(data, dict):
                                net_guard.report_domain_success(url)
                                return data
                        elif _looks_blocked(resp.status):
                            net_guard.report_domain_block(url, status_code=resp.status, reason=f"API {path}")
                            nxt = net_guard.rotate_proxy(active_proxy, reason=f"CompucaliTV HTTP {resp.status}")
                            if nxt and nxt != active_proxy and proxy_round == 0:
                                continue
                else:
                    timeout = aiohttp.ClientTimeout(total=18)
                    async with aiohttp.ClientSession(timeout=timeout, headers=hdrs, cookies=cookies_dict or None) as sess:
                        get_kw2: dict[str, Any] = {"allow_redirects": True}
                        if aio_proxy:
                            get_kw2["proxy"] = aio_proxy
                        async with sess.get(url, **get_kw2) as resp:
                            if resp.status < 400:
                                data = await resp.json(content_type=None)
                                if isinstance(data, dict):
                                    net_guard.report_domain_success(url)
                                    return data
                            elif _looks_blocked(resp.status):
                                net_guard.report_domain_block(url, status_code=resp.status, reason=f"API {path}")
                                nxt = net_guard.rotate_proxy(active_proxy, reason=f"CompucaliTV HTTP {resp.status}")
                                if nxt and nxt != active_proxy and proxy_round == 0:
                                    continue
            except Exception as exc:
                logger.debug("aiohttp compucalitv error en %s: %s", path, exc)
        break
    return None


async def _fetch_post_from_html(url: str) -> CompucaliPost | None:
    """Respaldo HTML directo si /api/rest/single falla o está bloqueado."""
    safe_url = _validate_external_url(url)
    hdrs = {"User-Agent": _UA, "Referer": f"{COMPUCALI_BASE}/", "Accept-Language": "es-ES,es;q=0.9"}
    cookies_dict = net_guard.get_cookies_for_url(safe_url)
    active_proxy = net_guard.get_active_proxy(safe_url)
    html_txt = ""
    status_code = 0
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=18) as sess:
                kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
                if active_proxy:
                    kw["proxy"] = active_proxy
                if cookies_dict:
                    kw["cookies"] = cookies_dict
                resp = await sess.get(safe_url, **kw)
                status_code = int(resp.status_code)
                if status_code < 400:
                    html_txt = resp.text or ""
        except Exception as exc:
            logger.debug("Fallback HTML curl_cffi compucalitv falló (%s): %s", safe_url[:60], exc)
    if not html_txt:
        aio_proxy = (
            active_proxy
            if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
            else None
        )
        try:
            timeout = aiohttp.ClientTimeout(total=18)
            async with aiohttp.ClientSession(timeout=timeout, headers=hdrs, cookies=cookies_dict or None) as sess:
                kw2: dict[str, Any] = {"allow_redirects": True}
                if aio_proxy:
                    kw2["proxy"] = aio_proxy
                async with sess.get(safe_url, **kw2) as resp:
                    status_code = int(resp.status)
                    if status_code < 400:
                        html_txt = await resp.text(errors="replace")
        except Exception as exc:
            logger.debug("Fallback HTML aiohttp compucalitv falló (%s): %s", safe_url[:60], exc)
            return None
    if not html_txt or "just a moment" in html_txt[:600].lower():
        return None

    pt_hint, slug = parse_compucalitv_url(safe_url)
    m_title = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', html_txt, re.IGNORECASE)
    if not m_title:
        m_title = re.search(r"<h1[^>]*>(.*?)</h1>", html_txt, re.IGNORECASE | re.DOTALL)
    if not m_title:
        m_title = re.search(r"<title>(.*?)</title>", html_txt, re.IGNORECASE | re.DOTALL)
    raw_t = re.sub(r"<[^>]+>", "", m_title.group(1)) if m_title else (slug or "CompucaliTV")
    title = html.unescape(raw_t).split(" - CompucaliTV")[0].split(" | CompucaliTV")[0].strip()

    m_poster = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html_txt, re.IGNORECASE)
    poster = html.unescape(m_poster.group(1).strip()) if m_poster else ""
    m_desc = re.search(r'<meta[^>]+(?:property=["\']og:description["\']|name=["\']description["\'])[^>]+content=["\']([^"\']+)["\']', html_txt, re.IGNORECASE)
    overview = html.unescape(m_desc.group(1).strip()) if m_desc else ""

    player_sources: list[CompucaliPlayerSource] = []
    seen_embeds: set[str] = set()
    for m_ifr in re.finditer(r'<iframe[^>]+(?:src|data-src)=["\'](https?://[^"\']+)["\']', html_txt, re.IGNORECASE):
        eu = html.unescape(m_ifr.group(1).strip())
        if eu not in seen_embeds and not is_compucalitv_url(eu) and "youtube" not in eu.lower():
            seen_embeds.add(eu)
            player_sources.append(CompucaliPlayerSource(url=eu))

    downloads: list[CompucaliDownloadSource] = []
    seen_dl: set[str] = set()
    for m_a in re.finditer(r'href=["\']((?:https?://|magnet:\?)[^"\']+)["\']', html_txt, re.IGNORECASE):
        du = html.unescape(m_a.group(1).strip())
        if du in seen_dl or is_compucalitv_url(du):
            continue
        fhost = "magnet" if du.lower().startswith("magnet:?") else (identify_file_host(du) or "")
        if not fhost:
            continue
        seen_dl.add(du)
        h_hint = 0
        m_res = re.search(r"(?<![a-z0-9])(2160p?|4k|1440p?|1080p?|720p?|480p?|360p?)(?![a-z0-9])", unquote(du).lower())
        if m_res:
            h_hint = _parse_resolution_height(m_res.group(1), "")
        downloads.append(CompucaliDownloadSource(url=du, provider=fhost, height=h_hint))

    if not player_sources and not downloads:
        return None
    m_yr = re.search(r"((?:19|20)\d{2})", title)
    html_passwords = extract_archive_passwords_from_text(html_txt)
    return CompucaliPost(
        post_id=0,
        title=title,
        original_title="",
        slug=slug,
        post_type=pt_hint or "movies",
        url=safe_url,
        overview=overview,
        year=m_yr.group(1) if m_yr else "",
        poster_url=poster,
        servers=sorted({d.provider for d in downloads if d.provider}),
        player_sources=player_sources,
        downloads=downloads,
        passwords=html_passwords,
    )


def _build_search_terms(query: str) -> list[str]:
    """Genera términos <= 15 caracteres porque la API /search de CompucaliTV ignora consultas >= 16."""
    cleaned = " ".join(re.sub(r"[^\w\sáéíóúüñÁÉÍÓÚÜÑ-]", " ", (query or "")).split())
    if not cleaned:
        return []

    terms: list[str] = []

    def _add(t: str) -> None:
        s = t.strip()
        if 3 <= len(s) <= 15 and s.lower() not in {x.lower() for x in terms}:
            terms.append(s)

    if len(cleaned) <= 15:
        _add(cleaned)
        if " " in cleaned and "-" not in cleaned:
            _add(cleaned.replace(" ", "-"))

    raw_words = [w for w in re.split(r"[\s]+", cleaned) if w]
    distinctive = [
        w for w in raw_words
        if len(w) >= 3 and _strip_accents(w).lower() not in _SEARCH_STOPWORDS and not re.fullmatch(r"(?:19|20)\d{2}", w)
    ]
    distinctive.sort(key=len, reverse=True)
    for w in distinctive[:3]:
        _add(w[:15])

    if not terms:
        _add(cleaned[:15])
    return terms[:3]


def _score_search_match(user_query: str, raw_post: dict[str, Any]) -> int:
    q_norm = _strip_accents(user_query).lower()
    q_tokens = [
        t for t in re.split(r"[^a-z0-9]+", q_norm)
        if len(t) >= 2 and (t not in _SEARCH_STOPWORDS or len(q_norm) <= 12)
    ]
    if not q_tokens:
        q_tokens = [t for t in re.split(r"[^a-z0-9]+", q_norm) if t]

    title_norm = _strip_accents(str(raw_post.get("title") or "")).lower()
    orig_norm = _strip_accents(str(raw_post.get("original_title") or "")).lower()
    slug_norm = _strip_accents(str(raw_post.get("slug") or "")).lower()
    haystack = f"{title_norm} {orig_norm} {slug_norm.replace('-', ' ')}"

    matched = sum(1 for tok in q_tokens if tok in haystack)
    if matched == 0:
        return 0

    score = matched * 10
    if q_norm.strip() and (q_norm.strip() in title_norm or q_norm.strip() in orig_norm):
        score += 25
    if matched == len(q_tokens):
        score += 15
    return score


async def search_compucalitv(
    query: str,
    post_types: tuple[str, ...] = ("movies", "tvshows", "animes"),
    limit: int = 0,
) -> list[CompucaliSearchResult]:
    """Busca películas, series o animes en CompucaliTV recorriendo todas las páginas disponibles."""
    terms = _build_search_terms(query)
    if not terms:
        return []

    max_results = int(limit or 0)
    cache_key = f"{_strip_accents(query).lower().strip()}|{','.join(post_types)}"
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _SEARCH_TTL_SEC:
        return cached[1][:max_results] if max_results > 0 else list(cached[1])

    by_id: dict[int, tuple[int, CompucaliSearchResult]] = {}

    def _collect_single_response(resp: Any) -> int:
        if not isinstance(resp, dict) or resp.get("error"):
            return 1
        data_obj = resp.get("data") or {}
        if not isinstance(data_obj, dict):
            return 1
        posts = data_obj.get("posts") or []
        for raw in posts:
            if not isinstance(raw, dict):
                continue
            try:
                pid = int(raw.get("_id") or raw.get("id") or 0)
            except (TypeError, ValueError):
                continue
            slug = str(raw.get("slug") or "").strip()
            title = str(raw.get("title") or "").strip()
            ptype = str(raw.get("type") or "movies").strip()
            if pid <= 0 or not slug or not title:
                continue

            score = _score_search_match(query, raw)
            if score <= 0:
                continue

            rel_date = str(raw.get("release_date") or "")
            m_year = re.search(r"((?:19|20)\d{2})", f"{title} {rel_date}")
            year = m_year.group(1) if m_year else ""
            try:
                rt = int(float(raw.get("runtime") or 0))
            except (TypeError, ValueError):
                rt = 0

            cand = CompucaliSearchResult(
                post_id=pid,
                title=title,
                original_title=str(raw.get("original_title") or "").strip(),
                slug=slug,
                post_type=ptype,
                url=build_compucalitv_url(ptype, slug),
                year=year,
                rating=str(raw.get("rating") or "").strip(),
                runtime_min=rt,
                overview=str(raw.get("overview") or "").strip(),
                poster_url=_extract_compucali_poster(raw),
            )
            prev = by_id.get(pid)
            if prev is None or score > prev[0]:
                by_id[pid] = (score, cand)

        pag = data_obj.get("pagination")
        if isinstance(pag, dict):
            try:
                return max(1, min(int(pag.get("last_page") or 1), 25))
            except (TypeError, ValueError):
                return 1
        return 1

    async def _search_for_term(sess: aiohttp.ClientSession, term: str) -> None:
        first_resps = await asyncio.gather(
            *[_fetch_api_json("/search", {"post_type": pt, "query": term}, session=sess) for pt in post_types],
            return_exceptions=True,
        )
        extra_sem = asyncio.Semaphore(6)
        extra_tasks: list[Any] = []

        async def _fetch_page(pt_name: str, pg_num: int) -> Any:
            async with extra_sem:
                return await _fetch_api_json("/search", {"post_type": pt_name, "query": term, "page": pg_num}, session=sess)

        for pt_name, resp in zip(post_types, first_resps):
            if isinstance(resp, Exception):
                continue
            last_pg = _collect_single_response(resp)
            if max_results > 0 and len(by_id) >= max_results:
                continue
            for pg_num in range(2, last_pg + 1):
                extra_tasks.append(_fetch_page(pt_name, pg_num))

        if extra_tasks:
            more_resps = await asyncio.gather(*extra_tasks, return_exceptions=True)
            for resp in more_resps:
                if not isinstance(resp, Exception):
                    _collect_single_response(resp)

    shared_sess = await get_shared_aiohttp_session()
    if shared_sess is not None:
        await _search_for_term(shared_sess, terms[0])
        if not by_id and len(terms) > 1:
            await _search_for_term(shared_sess, terms[1])
    else:
        timeout = aiohttp.ClientTimeout(total=28)
        connector = aiohttp.TCPConnector(limit=8)
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as sess:
            await _search_for_term(sess, terms[0])
            if not by_id and len(terms) > 1:
                await _search_for_term(sess, terms[1])

    ranked = sorted(
        by_id.values(),
        key=lambda item: (item[0], item[1].year, item[1].post_id),
        reverse=True,
    )
    results = [item[1] for item in ranked]
    if results:
        _prune_cache(_SEARCH_CACHE, _SEARCH_TTL_SEC)
        _SEARCH_CACHE[cache_key] = (time.monotonic(), results)
    return results[:max_results] if max_results > 0 else results


def _parse_player_items(raw_items: Any) -> list[CompucaliPlayerSource]:
    out: list[CompucaliPlayerSource] = []
    if not isinstance(raw_items, list):
        return out
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        q_lbl = str(item.get("quality") or "").strip()
        out.append(
            CompucaliPlayerSource(
                url=u,
                lang=str(item.get("lang") or "").strip(),
                quality=q_lbl,
                height=_parse_resolution_height(q_lbl, ""),
            )
        )
    return out


def _parse_download_items(raw_items: Any) -> list[CompucaliDownloadSource]:
    out: list[CompucaliDownloadSource] = []
    if not isinstance(raw_items, list):
        return out
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or "").strip()
        if not u:
            continue
        q_lbl = str(item.get("quality") or "").strip()
        res_lbl = str(item.get("resolution") or "").strip()
        sz_lbl = str(item.get("size") or "").strip()
        fmt_lbl = str(item.get("format") or "").strip()
        height = _parse_resolution_height(q_lbl, res_lbl)
        if height == 0 and fmt_lbl:
            height = _parse_resolution_height(fmt_lbl, "")
        if height == 0 and u.startswith(("http://", "https://")):
            u_path = unquote(urlparse(u).path or "").lower()
            m_res = re.search(
                r"(?<![a-z0-9])(2160p?|4k|1440p?|1080p?|720p?|480p?|360p?)(?![a-z0-9])",
                u_path,
            )
            if m_res:
                height = _parse_resolution_height(m_res.group(1), "")

        raw_prov = str(item.get("provider") or item.get("server") or "").strip().lower()
        if not raw_prov:
            if u.lower().startswith("magnet:?"):
                raw_prov = "magnet"
            else:
                raw_prov = identify_file_host(u) or (urlparse(u).hostname or "").lower().removeprefix("www.")

        out.append(
            CompucaliDownloadSource(
                url=u,
                quality=q_lbl,
                resolution=res_lbl,
                size_label=sz_lbl,
                size_bytes=_parse_size_bytes(sz_lbl),
                format_name=fmt_lbl,
                provider=raw_prov,
                lang=str(item.get("language") or item.get("lang") or "").strip(),
                height=height,
            )
        )
    return out


async def fetch_compucalitv_post(url: str, *, force_refresh: bool = False) -> CompucaliPost | None:
    """Obtiene ficha exacta, embeds, descargas y episodios de CompucaliTV con conexión TLS única y caché TTL."""
    if not is_compucalitv_url(url):
        return None
    pt_hint, slug = parse_compucalitv_url(url)
    if not slug:
        return None

    cache_key = f"{pt_hint or '*'}:{slug.lower()}"
    if not force_refresh:
        cached = _POST_CACHE.get(cache_key)
        if cached and (time.monotonic() - cached[0]) <= _POST_TTL_SEC:
            return cached[1]

    type_candidates = [pt_hint] if pt_hint else ["movies", "tvshows", "animes", "episodes"]
    raw_single: dict[str, Any] | None = None
    resolved_type = pt_hint or "movies"

    async def _run_single_queries(sess: aiohttp.ClientSession) -> None:
        nonlocal raw_single, resolved_type
        if len(type_candidates) == 1:
            resp = await _fetch_api_json("/single", {"post_name": slug, "post_type": type_candidates[0]}, session=sess)
            if resp and not resp.get("error") and isinstance(resp.get("data"), dict):
                raw_single = resp["data"]
                resolved_type = type_candidates[0]
        else:
            resps = await asyncio.gather(
                *(_fetch_api_json("/single", {"post_name": slug, "post_type": pt}, session=sess) for pt in type_candidates),
                return_exceptions=True,
            )
            for pt, resp in zip(type_candidates, resps):
                if isinstance(resp, dict) and not resp.get("error") and isinstance(resp.get("data"), dict):
                    raw_single = resp["data"]
                    resolved_type = pt
                    break

    shared_sess = await get_shared_aiohttp_session()
    sess_cm = (
        contextlib.nullcontext(shared_sess)
        if shared_sess is not None
        else aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=18),
            connector=aiohttp.TCPConnector(limit=8, ttl_dns_cache=300),
        )
    )
    async with sess_cm as sess:
        await _run_single_queries(sess)

        if not raw_single:
            html_post = await _fetch_post_from_html(url)
            if html_post is not None:
                _prune_cache(_POST_CACHE, _POST_TTL_SEC)
                _POST_CACHE[cache_key] = (time.monotonic(), html_post)
            return html_post

        # /single para post_type=episodes devuelve {"episode": {...}, "serie": {...}}
        serie_data: dict[str, Any] = {}
        if isinstance(raw_single.get("episode"), dict):
            single_data = raw_single["episode"]
            if isinstance(raw_single.get("serie"), dict):
                serie_data = raw_single["serie"]
            resolved_type = str(single_data.get("type") or resolved_type or "episodes")
        else:
            single_data = raw_single
            resolved_type = str(single_data.get("type") or resolved_type)

        post_id = _safe_int(single_data.get("_id") or single_data.get("id"))
        if post_id <= 0:
            return None

        is_series_container = resolved_type in {"tvshows", "animes"}
        if is_series_container:
            # En series/animes, /player y /downloads en el ID padre devuelven "Wrong post type";
            # solo consultamos /episodes y preservamos /downloads por si algún especial los trajera.
            episodes_task = _fetch_api_json("/episodes", {"post_id": post_id}, session=sess)
            downloads_task = _fetch_api_json("/downloads", {"post_id": post_id}, session=sess)
            player_task = asyncio.sleep(0, result=None)
        else:
            player_task = _fetch_api_json("/player", {"post_id": post_id}, session=sess)
            downloads_task = _fetch_api_json("/downloads", {"post_id": post_id}, session=sess)
            episodes_task = asyncio.sleep(0, result=None)

        player_resp, dl_resp, ep_resp = await asyncio.gather(
            player_task, downloads_task, episodes_task, return_exceptions=True
        )

    title = str(single_data.get("title") or single_data.get("name") or slug).strip()
    runtime_min = _safe_int(single_data.get("runtime"))

    player_sources = (
        _parse_player_items(player_resp.get("data"))
        if isinstance(player_resp, dict) and not player_resp.get("error")
        else []
    )
    downloads = (
        _parse_download_items(dl_resp.get("data"))
        if isinstance(dl_resp, dict) and not dl_resp.get("error")
        else []
    )

    episodes: list[CompucaliEpisodeInfo] = []
    if isinstance(ep_resp, dict) and not ep_resp.get("error"):
        raw_ep_data = ep_resp.get("data")
        ep_items: list[dict[str, Any]] = []
        if isinstance(raw_ep_data, list):
            ep_items = [x for x in raw_ep_data if isinstance(x, dict)]
        elif isinstance(raw_ep_data, dict):
            if isinstance(raw_ep_data.get("episodes"), list):
                ep_items = [x for x in raw_ep_data["episodes"] if isinstance(x, dict)]
            elif isinstance(raw_ep_data.get("seasons"), list):
                for sea in raw_ep_data["seasons"]:
                    if isinstance(sea, dict) and isinstance(sea.get("episodes"), list):
                        s_hint = _safe_int(sea.get("season_number") or sea.get("season"), 1)
                        for e_obj in sea["episodes"]:
                            if isinstance(e_obj, dict):
                                copy_e = dict(e_obj)
                                copy_e.setdefault("season_number", s_hint)
                                ep_items.append(copy_e)

        for item in ep_items:
            ep_slug = str(item.get("slug") or item.get("post_name") or "").strip()
            if not ep_slug:
                continue
            ep_id = _safe_int(item.get("_id") or item.get("id"))
            s_num = max(1, _safe_int(item.get("season_number") or item.get("season"), 1))
            e_num = max(1, _safe_int(item.get("episode_number") or item.get("episode"), 1))
            ep_title = str(item.get("title") or item.get("name") or f"Episodio {e_num}").strip()
            episodes.append(
                CompucaliEpisodeInfo(
                    post_id=ep_id,
                    title=ep_title,
                    slug=ep_slug,
                    season_number=s_num,
                    episode_number=e_num,
                    url=build_compucalitv_url("episodes", ep_slug),
                )
            )

    rel_single = str(single_data.get("release_date") or serie_data.get("release_date") or "")
    m_single_year = re.search(
        r"((?:19|20)\d{2})",
        f"{title} {serie_data.get('title') or ''} {rel_single}",
    )
    single_year = m_single_year.group(1) if m_single_year else ""
    poster_url = _extract_compucali_poster(serie_data) if serie_data else ""
    if not poster_url:
        poster_url = _extract_compucali_poster(single_data)
    if not poster_url and single_data.get("still_path"):
        poster_url = _extract_compucali_poster({"poster_path": single_data.get("still_path")})

    raw_overview = str(single_data.get("overview") or serie_data.get("overview") or "").strip()
    overview = html.unescape(re.sub(r"<[^>]+>", "", raw_overview)).strip()
    rating = str(single_data.get("rating") or serie_data.get("rating") or single_data.get("vote_average") or "").strip()
    orig_title = str(single_data.get("original_title") or serie_data.get("original_title") or "").strip()
    resolved_slug = str(single_data.get("slug") or slug)
    genres = _resolve_genres(single_data.get("genres") or serie_data.get("genres"))
    backdrop_url = _extract_compucali_backdrop(serie_data) or _extract_compucali_backdrop(single_data)
    languages = sorted(list({dl.lang for dl in downloads if dl.lang}))
    servers = sorted(list({dl.provider for dl in downloads if dl.provider}))

    serie_slug = str(serie_data.get("slug") or "").strip() if serie_data else ""
    serie_type = str(serie_data.get("type") or ("animes" if resolved_type == "animes" else "tvshows")).strip() if serie_data else ""
    serie_url = build_compucalitv_url(serie_type, serie_slug) if serie_slug else ""

    post_passwords: list[str] = []
    seen_pw: set[str] = set()

    def _collect_pw(raw_val: Any, *, literal_first: bool = False) -> None:
        if not raw_val:
            return
        if isinstance(raw_val, list):
            for entry in raw_val:
                _collect_pw(entry, literal_first=literal_first)
            return
        s = str(raw_val).strip()
        if not s:
            return
        if literal_first and 2 <= len(s) <= 64 and "\n" not in s and " " not in s:
            low = s.lower()
            if low not in seen_pw and low not in _PASSWORD_HTML_STOPWORDS:
                seen_pw.add(low)
                post_passwords.append(s)
        for cand in extract_archive_passwords_from_text(s):
            low = cand.lower()
            if low not in seen_pw:
                seen_pw.add(low)
                post_passwords.append(cand)

    for pw_key in ("password", "pass", "clave", "rar_password", "archive_password"):
        _collect_pw(single_data.get(pw_key), literal_first=True)
        _collect_pw(serie_data.get(pw_key), literal_first=True)
    for txt_key in ("overview", "description", "content", "note", "notes", "info", "links_note"):
        _collect_pw(single_data.get(txt_key))
        _collect_pw(serie_data.get(txt_key))
    if isinstance(dl_resp, dict) and isinstance(dl_resp.get("data"), list):
        for dl_item in dl_resp["data"]:
            if isinstance(dl_item, dict):
                for pw_key in ("password", "pass", "clave"):
                    _collect_pw(dl_item.get(pw_key), literal_first=True)
                for txt_key in ("note", "notes", "info", "description", "quality"):
                    _collect_pw(dl_item.get(txt_key))

    post = CompucaliPost(
        post_id=post_id,
        title=title,
        original_title=orig_title,
        slug=resolved_slug,
        post_type=resolved_type,
        url=build_compucalitv_url(resolved_type, resolved_slug),
        runtime_min=runtime_min,
        rating=rating,
        overview=overview,
        year=single_year,
        poster_url=poster_url,
        backdrop_url=backdrop_url,
        season_number=_safe_int(single_data.get("season_number")),
        episode_number=_safe_int(single_data.get("episode_number")),
        series_title=str(serie_data.get("title") or "").strip(),
        series_slug=serie_slug,
        series_url=serie_url,
        genres=genres,
        languages=languages,
        servers=servers,
        player_sources=player_sources,
        downloads=downloads,
        episodes=episodes,
        passwords=post_passwords,
    )
    _prune_cache(_POST_CACHE, _POST_TTL_SEC)
    _POST_CACHE[cache_key] = (time.monotonic(), post)
    return post


async def fetch_compucalitv_page_passwords(url: str) -> list[str]:
    """Consulta la ficha HTML de CompucaliTV para extraer posibles contraseñas publicadas en la página."""
    if not is_compucalitv_url(url):
        return []
    safe_url = _validate_external_url(url)
    hdrs = {"User-Agent": _UA, "Referer": f"{COMPUCALI_BASE}/", "Accept-Language": "es-ES,es;q=0.9"}
    cookies_dict = net_guard.get_cookies_for_url(safe_url)
    active_proxy = net_guard.get_active_proxy(safe_url)
    html_txt = ""
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=15) as sess:
                kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
                if active_proxy:
                    kw["proxy"] = active_proxy
                if cookies_dict:
                    kw["cookies"] = cookies_dict
                resp = await sess.get(safe_url, **kw)
                if int(resp.status_code) < 400:
                    html_txt = resp.text or ""
        except Exception:
            html_txt = ""
    if not html_txt:
        aio_proxy = (
            active_proxy
            if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
            else None
        )
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout, headers=hdrs, cookies=cookies_dict or None) as sess:
                kw2: dict[str, Any] = {"allow_redirects": True}
                if aio_proxy:
                    kw2["proxy"] = aio_proxy
                async with sess.get(safe_url, **kw2) as resp:
                    if int(resp.status) < 400:
                        html_txt = await resp.text(errors="replace")
        except Exception:
            return []
    if not html_txt or "just a moment" in html_txt[:600].lower():
        return []
    return extract_archive_passwords_from_text(html_txt)


async def probe_compucalitv_series_stats(
    post: CompucaliPost,
    max_samples: int = 2,
) -> dict[str, Any]:
    """Muestrea 1-2 episodios de una serie CompucaliTV para estimar resoluciones y peso."""
    with_ids = [ep for ep in post.episodes if ep.post_id > 0]
    if not with_ids:
        return {}
    samples: list[CompucaliEpisodeInfo] = [with_ids[0]]
    if len(with_ids) > 1 and max_samples > 1 and with_ids[-1].post_id != with_ids[0].post_id:
        samples.append(with_ids[-1])

    timeout = aiohttp.ClientTimeout(total=8)
    connector = aiohttp.TCPConnector(limit=4)
    all_players: list[CompucaliPlayerSource] = []
    all_downloads: list[CompucaliDownloadSource] = []

    shared_sess = await get_shared_aiohttp_session()
    if shared_sess is not None:
        tasks: list[Any] = []
        for ep in samples[:max_samples]:
            tasks.append(_fetch_api_json("/downloads", {"post_id": ep.post_id}, session=shared_sess))
            tasks.append(_fetch_api_json("/player", {"post_id": ep.post_id}, session=shared_sess))
        responses = await asyncio.gather(*tasks, return_exceptions=True)
    else:
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as sess:
            tasks = []
            for ep in samples[:max_samples]:
                tasks.append(_fetch_api_json("/downloads", {"post_id": ep.post_id}, session=sess))
                tasks.append(_fetch_api_json("/player", {"post_id": ep.post_id}, session=sess))
            responses = await asyncio.gather(*tasks, return_exceptions=True)

    for idx in range(0, len(responses), 2):
        dl_r = responses[idx]
        pl_r = responses[idx + 1] if (idx + 1) < len(responses) else None
        if isinstance(dl_r, dict) and not dl_r.get("error"):
            all_downloads.extend(_parse_download_items(dl_r.get("data")))
        if isinstance(pl_r, dict) and not pl_r.get("error"):
            all_players.extend(_parse_player_items(pl_r.get("data")))

    size_by_height: dict[int, list[int]] = {}
    untagged_sizes: list[int] = []
    heights_seen: set[int] = set()

    for dl in all_downloads:
        if dl.height > 0:
            heights_seen.add(dl.height)
            if dl.size_bytes > 0:
                size_by_height.setdefault(dl.height, []).append(dl.size_bytes)
        elif dl.size_bytes > 0:
            untagged_sizes.append(dl.size_bytes)

    for ps in all_players:
        if ps.height > 0:
            heights_seen.add(ps.height)

    sorted_heights = sorted(heights_seen, reverse=True)
    resolutions = [f"{h}p" for h in sorted_heights]

    def _fmt_gb_mb(num_bytes: int) -> str:
        if num_bytes >= 1024**3:
            return f"{num_bytes / (1024**3):.2f} GB"
        return f"{max(1, round(num_bytes / (1024**2)))} MB"

    quality_notes: list[str] = []
    for h in sorted_heights[:4]:
        szs = sorted(size_by_height.get(h, []))
        if szs:
            typ_sz = szs[len(szs) // 2]
            quality_notes.append(f"{h}p (~{_fmt_gb_mb(typ_sz)}/cap)")
        else:
            quality_notes.append(f"{h}p")

    sample_episode_bytes = 0
    for h in sorted_heights:
        szs = sorted(size_by_height.get(h, []))
        if szs:
            sample_episode_bytes = szs[len(szs) // 2]
            break
    if sample_episode_bytes <= 0 and untagged_sizes:
        untagged_sizes.sort()
        sample_episode_bytes = untagged_sizes[len(untagged_sizes) // 2]

    estimated_total_bytes = (
        sample_episode_bytes * len(post.episodes) if sample_episode_bytes > 0 else 0
    )
    return {
        "resolutions": resolutions,
        "quality_notes": quality_notes,
        "sample_episode_bytes": sample_episode_bytes,
        "estimated_total_bytes": estimated_total_bytes,
    }


_PROVIDER_LABELS: dict[str, str] = {
    "pixeldrain": "Pixeldrain",
    "gofile": "GoFile",
    "mediafire": "MediaFire",
    "mega": "Mega",
    "transfer": "Transfer.it",
    "megaup": "MegaUp",
    "buzzheavier": "Buzzheavier",
    "gdrive": "Google Drive",
    "dropbox": "Dropbox",
    "krakenfiles": "KrakenFiles",
    "1fichier": "1Fichier",
    "bunkr": "Bunkr",
    "vimeos": "Vimeos",
    "videoapp": "VideoApp",
    "ok": "OK.ru",
    "filemoon": "Filemoon",
    "voe": "Voe",
    "magnet": "Magnet",
}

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
    "1fichier": 12,
}


def format_compucali_provider_label(provider: str, url: str = "") -> str:
    """Devuelve nombre legible del servidor a partir del proveedor o URL."""
    key = (provider or "").strip().lower()
    if not key and url:
        low_u = url.lower()
        if low_u.startswith("magnet:?"):
            key = "magnet"
        else:
            key = identify_file_host(url) or (urlparse(url).hostname or "").lower().removeprefix("www.")
    if key in _PROVIDER_LABELS:
        return _PROVIDER_LABELS[key]
    for tok, lbl in _PROVIDER_LABELS.items():
        if tok in key or (url and tok in url.lower()):
            return lbl
    if key:
        stem = key.split(".")[0]
        return stem.capitalize() if len(stem) >= 2 else key
    return "Servidor"


def _height_bucket_and_sort(h: int, max_height: int | None) -> tuple[int, int]:
    """Calcula (bucket, clave_altura) priorizando siempre exactitud y mayor resolución dentro del tope."""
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


_PART_RAR_RE = re.compile(r"^(.+?)\.part0*(\d+)\.rar$", re.IGNORECASE)
_PART_EXT_SEQ_RE = re.compile(r"^(.+?\.(?:zip|7z|rar|tar))\.0*(\d{1,3})$", re.IGNORECASE)
_PART_PLAIN_SEQ_RE = re.compile(r"^(.+?)\.0*(\d{3})$", re.IGNORECASE)
_PART_Z_RE = re.compile(r"^(.+?)\.z(\d{2})$", re.IGNORECASE)
_PART_R_RE = re.compile(r"^(.+?)\.r(\d{2})$", re.IGNORECASE)
_PART_WORD_RE = re.compile(r"^(.+?)[._\s-]+part(?:e)?[._\s-]*0*(\d{1,2})(\.(?:rar|zip|7z))$", re.IGNORECASE)


def extract_multipart_part_info(url: str, filename: str = "") -> tuple[str, int, str] | None:
    """Si la URL o nombre apunta a un volumen dividido, devuelve (stem_base, part_num, fname)."""
    parsed = urlparse((url or "").strip())
    raw_seg = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1])
    if raw_seg in {"", "file", "download"} and len([s for s in parsed.path.split("/") if s]) >= 2:
        raw_seg = unquote([s for s in parsed.path.split("/") if s][-2])
    if (not raw_seg or "." not in raw_seg) and filename:
        raw_seg = filename.strip().replace("\\", "/").rsplit("/", 1)[-1]
    if not raw_seg or "." not in raw_seg:
        return None
    for pat in (_PART_RAR_RE, _PART_EXT_SEQ_RE, _PART_PLAIN_SEQ_RE):
        m = pat.match(raw_seg)
        if m:
            return m.group(1).lower(), int(m.group(2)), raw_seg
    m_z = _PART_Z_RE.match(raw_seg)
    if m_z:
        return f"{m_z.group(1).lower()}.zip", int(m_z.group(2)) + 1, raw_seg
    m_r = _PART_R_RE.match(raw_seg)
    if m_r:
        return f"{m_r.group(1).lower()}.rar", int(m_r.group(2)) + 2, raw_seg
    m_w = _PART_WORD_RE.match(raw_seg)
    if m_w:
        return f"{m_w.group(1).lower()}{m_w.group(3).lower()}", int(m_w.group(2)), raw_seg
    low_seg = raw_seg.lower()
    if low_seg.endswith((".zip", ".rar")):
        return f"{low_seg}", 1, raw_seg
    return None


@dataclass(slots=True)
class CompucaliServerCandidate:
    index: int
    kind: str  # "host" | "embed" | "magnet"
    provider: str
    label: str
    url: str
    height: int = 0
    size_bytes: int = 0
    size_label: str = ""
    lang: str = ""
    quality: str = ""
    matches_height: bool = True
    button_label: str = ""
    part_urls: tuple[str, ...] = ()
    total_parts: int = 1


def group_compucalitv_host_sources(
    downloads: list[CompucaliDownloadSource],
) -> list[tuple[CompucaliDownloadSource, tuple[str, ...], int]]:
    """Agrupa enlaces multiparte (.part1/.part2, .001/.002) del mismo proveedor y altura."""
    raw_hosts: list[CompucaliDownloadSource] = [
        dl for dl in downloads
        if dl.url.strip().startswith(("http://", "https://"))
    ]
    groups: dict[tuple[str, str, int], list[tuple[int, CompucaliDownloadSource]]] = {}
    singles: list[tuple[int, CompucaliDownloadSource]] = []

    for pos, dl in enumerate(raw_hosts):
        u = dl.url.strip()
        fhost = (dl.provider or identify_file_host(u) or (urlparse(u).hostname or "")).lower()
        pinfo = extract_multipart_part_info(u)
        if pinfo is not None:
            stem_key, pnum, fname = pinfo
            low_fn = fname.lower()
            is_explicit_part = bool(
                _PART_RAR_RE.match(low_fn)
                or _PART_EXT_SEQ_RE.match(low_fn)
                or _PART_PLAIN_SEQ_RE.match(low_fn)
                or _PART_Z_RE.match(low_fn)
                or _PART_R_RE.match(low_fn)
                or _PART_WORD_RE.match(low_fn)
            )
            if is_explicit_part:
                groups.setdefault((fhost, stem_key, int(dl.height or 0)), []).append((pnum, dl))
                continue
            # .zip/.rar base: puede acompañar a .z01/.r00
            z_or_r_key = (fhost, low_fn, int(dl.height or 0))
            if z_or_r_key in groups:
                groups[z_or_r_key].append((1, dl))
                continue
        singles.append((pos, dl))

    # Reasignar archivos base .zip/.rar que tengan compañeros .z01/.r00 vistos después
    remaining_singles: list[tuple[int, CompucaliDownloadSource]] = []
    for pos, dl in singles:
        u = dl.url.strip()
        fhost = (dl.provider or identify_file_host(u) or (urlparse(u).hostname or "")).lower()
        pinfo = extract_multipart_part_info(u)
        if pinfo is not None:
            z_or_r_key = (fhost, pinfo[2].lower(), int(dl.height or 0))
            if z_or_r_key in groups:
                groups[z_or_r_key].append((1, dl))
                continue
        remaining_singles.append((pos, dl))

    out: list[tuple[CompucaliDownloadSource, tuple[str, ...], int]] = []
    for _, dl in remaining_singles:
        out.append((dl, (dl.url.strip(),), 1))

    for g_items in groups.values():
        g_items.sort(key=lambda item: item[0])
        urls_ordered: list[str] = []
        seen_u: set[str] = set()
        total_sz = 0
        for _, dl in g_items:
            u = dl.url.strip()
            if u not in seen_u:
                seen_u.add(u)
                urls_ordered.append(u)
                total_sz += int(dl.size_bytes or 0)
        head_dl = g_items[0][1]
        rep_dl = CompucaliDownloadSource(
            url=urls_ordered[0],
            quality=head_dl.quality,
            resolution=head_dl.resolution,
            size_label=head_dl.size_label if len(urls_ordered) == 1 else "",
            size_bytes=total_sz or head_dl.size_bytes,
            format_name=head_dl.format_name,
            provider=head_dl.provider,
            lang=head_dl.lang,
            height=head_dl.height,
        )
        out.append((rep_dl, tuple(urls_ordered), len(urls_ordered)))
    return out


def rank_compucalitv_sources(
    post: CompucaliPost,
    max_height: int | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Ordena (embed_urls, direct_host_urls, magnet_urls) priorizando estrictamente la resolución solicitada."""
    def _embed_priority(src: CompucaliPlayerSource) -> tuple[int, int, int]:
        low = src.url.lower()
        host_prio = 0 if "vimeos" in low else (1 if "videoapp" in low else 2)
        h = src.height or 0
        hb, hs = _height_bucket_and_sort(h, max_height)
        return (hb, hs, host_prio)

    embeds: list[str] = []
    for s in sorted(post.player_sources, key=_embed_priority):
        u = s.url.strip()
        if u and u not in embeds:
            embeds.append(u)

    direct_hosts: list[tuple[int, int, int, int, str]] = []
    magnets_ranked: list[tuple[int, int, int, str]] = []

    for dl, _purls, _nparts in group_compucalitv_host_sources(post.downloads):
        u = dl.url.strip()
        fhost = identify_file_host(u)
        if fhost == "1fichier":
            continue
        h_val = dl.height or 0
        hb, hs = _height_bucket_and_sort(h_val, max_height)
        prio = _HOST_PRIO_ORDER.get(fhost, 10) if fhost else 25
        low_u = u.lower()
        is_folder_link = 1 if ("/folder/" in low_u or "/dir/" in low_u) else 0
        direct_hosts.append((hb, hs, is_folder_link, prio, u))

    for dl in post.downloads:
        u = dl.url.strip()
        if not u or not u.lower().startswith("magnet:?"):
            continue
        h_val = dl.height or 0
        hb, hs = _height_bucket_and_sort(h_val, max_height)
        magnets_ranked.append((hb, hs, -int(dl.size_bytes or 0), u))

    direct_hosts.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
    seen_hosts: list[str] = []
    for _, _, _, _, u in direct_hosts:
        if u not in seen_hosts:
            seen_hosts.append(u)

    magnets_ranked.sort(key=lambda t: (t[0], t[1], t[2]))
    magnets: list[str] = []
    for _, _, _, u in magnets_ranked:
        if u not in magnets:
            magnets.append(u)

    return embeds, seen_hosts, magnets


def sort_compucalitv_hosts_by_health(
    host_urls: list[str],
    post: CompucaliPost,
    max_height: int | None = None,
) -> list[str]:
    """Reordena por salud de host SOLO dentro de cada grupo de resolución, sin bajar 1080p debajo de 720p."""
    url_height: dict[str, int] = {}
    for dl in post.downloads:
        u = dl.url.strip()
        if u and u not in url_height:
            url_height[u] = dl.height or 0

    buckets: dict[tuple[int, int], list[str]] = {}
    for u in host_urls:
        h = url_height.get(u, 0)
        key = _height_bucket_and_sort(h, max_height)
        buckets.setdefault(key, []).append(u)

    ordered: list[str] = []
    for bkey in sorted(buckets.keys()):
        ordered.extend(sort_urls_by_host_health(buckets[bkey]))
    return ordered


def list_compucalitv_server_candidates(
    post: CompucaliPost,
    max_height: int | None = None,
    *,
    exclude_urls: set[str] | None = None,
    sort_health: bool = True,
) -> list[CompucaliServerCandidate]:
    """Construye catálogo estructurado de servidores (directos, multiparte, embeds y magnets) ordenado por calidad."""
    embeds, host_urls, magnet_urls = rank_compucalitv_sources(post, max_height=max_height)
    if sort_health and host_urls:
        host_urls = sort_compucalitv_hosts_by_health(host_urls, post, max_height=max_height)

    excluded = {str(u).strip() for u in (exclude_urls or set()) if str(u).strip()}
    grouped_by_head: dict[str, tuple[CompucaliDownloadSource, tuple[str, ...], int]] = {}
    for rep_dl, purls, nparts in group_compucalitv_host_sources(post.downloads):
        u = rep_dl.url.strip()
        if u and u not in grouped_by_head:
            grouped_by_head[u] = (rep_dl, purls, nparts)

    dl_by_url: dict[str, CompucaliDownloadSource] = {}
    for dl in post.downloads:
        u = dl.url.strip()
        if u and u not in dl_by_url:
            dl_by_url[u] = dl
    ps_by_url: dict[str, CompucaliPlayerSource] = {}
    for ps in post.player_sources:
        u = ps.url.strip()
        if u and u not in ps_by_url:
            ps_by_url[u] = ps

    raw_entries: list[tuple[tuple[int, int, int, int], CompucaliServerCandidate]] = []
    seen: set[str] = set()

    def _is_match(h: int, is_embed: bool = False) -> bool:
        if not max_height or max_height <= 0:
            return True
        if h > 0:
            return h == max_height
        return False

    def _fmt_btn(kind: str, label: str, h: int, sz_lbl: str, sz_b: int, nparts: int = 1) -> str:
        res_t = f" · {h}p" if h > 0 else ""
        parts_t = f" · {nparts}p" if nparts > 1 else ""
        if nparts > 1:
            parts_t = f" · {nparts} partes"
        sz_t = ""
        if sz_lbl and nparts <= 1:
            sz_t = f" · {sz_lbl}"
        elif sz_b > 0:
            sz_t = f" · {sz_b / (1024**3):.1f} GB" if sz_b >= 1024**3 else f" · {max(1, round(sz_b / (1024**2)))} MB"
        if kind == "embed":
            return f"▶️ {label} (Embed){res_t}"[:46]
        if kind == "magnet":
            return f"🧲 Magnet{res_t}{sz_t}"[:46]
        return f"🟢 {label}{res_t}{parts_t}{sz_t}"[:46]

    for pos, u in enumerate(host_urls):
        ginfo = grouped_by_head.get(u)
        purls = ginfo[1] if ginfo else (u,)
        nparts = ginfo[2] if ginfo else 1
        if u in seen or any(pu in excluded for pu in purls):
            continue
        seen.add(u)
        dl = ginfo[0] if ginfo else dl_by_url.get(u)
        h = int(dl.height if dl else 0)
        hb, hs = _height_bucket_and_sort(h, max_height)
        prov = (dl.provider if dl else "") or identify_file_host(u) or (urlparse(u).hostname or "").lower()
        lbl = format_compucali_provider_label(prov, u)
        sz_b = int(dl.size_bytes if dl else 0)
        sz_l = str(dl.size_label if dl else "")
        cand = CompucaliServerCandidate(
            index=0,
            kind="host",
            provider=prov,
            label=lbl,
            url=u,
            height=h,
            size_bytes=sz_b,
            size_label=sz_l,
            lang=str(dl.lang if dl else ""),
            quality=str(dl.quality if dl else ""),
            matches_height=_is_match(h, False),
            button_label=_fmt_btn("host", lbl, h, sz_l, sz_b, nparts),
            part_urls=purls,
            total_parts=nparts,
        )
        raw_entries.append(((hb, hs, 0, pos), cand))

    for pos, u in enumerate(embeds):
        if u in excluded or u in seen:
            continue
        seen.add(u)
        ps = ps_by_url.get(u)
        h = int((ps.height if ps else 0) or 0)
        hb, hs = _height_bucket_and_sort(h, max_height)
        prov = (urlparse(u).hostname or "").lower().removeprefix("www.")
        lbl = format_compucali_provider_label(prov, u)
        cand = CompucaliServerCandidate(
            index=0,
            kind="embed",
            provider=prov,
            label=lbl,
            url=u,
            height=h,
            lang=str(ps.lang if ps else ""),
            quality=str(ps.quality if ps else ""),
            matches_height=_is_match(h, True),
            button_label=_fmt_btn("embed", lbl, h, "", 0),
        )
        raw_entries.append(((hb, hs, 1, pos), cand))

    for pos, u in enumerate(magnet_urls):
        if u in excluded or u in seen:
            continue
        seen.add(u)
        dl = dl_by_url.get(u)
        h = int(dl.height if dl else 0)
        hb, hs = _height_bucket_and_sort(h, max_height)
        sz_b = int(dl.size_bytes if dl else 0)
        sz_l = str(dl.size_label if dl else "")
        cand = CompucaliServerCandidate(
            index=0,
            kind="magnet",
            provider="magnet",
            label="Magnet (Torrent)",
            url=u,
            height=h,
            size_bytes=sz_b,
            size_label=sz_l,
            lang=str(dl.lang if dl else ""),
            quality=str(dl.quality if dl else ""),
            matches_height=_is_match(h, False),
            button_label=_fmt_btn("magnet", "Magnet", h, sz_l, sz_b),
        )
        raw_entries.append(((hb, hs, 2, pos), cand))

    raw_entries.sort(key=lambda item: item[0])
    out: list[CompucaliServerCandidate] = []
    for idx, (_, cand) in enumerate(raw_entries):
        cand.index = idx
        out.append(cand)
    return out


@dataclass(slots=True)
class CompucaliCatalogItem:
    post_id: int
    title: str
    original_title: str
    slug: str
    post_type: str
    url: str
    year: str = ""
    rating: str = ""
    poster_url: str = ""
    overview: str = ""
    genres: list[str] = field(default_factory=list)


async def fetch_compucalitv_estrenos(category: str = "all", page: int = 1) -> list[CompucaliCatalogItem]:
    """Obtiene los estrenos o listados por categoría desde los endpoints REST de CompucaliTV."""
    type_map = {
        "movies": "movies",
        "tvshows": "tvshows",
        "animes": "animes",
        "all": "movies",
    }
    pt = type_map.get(category.lower(), "movies")
    endpoint = "/sliders" if page == 1 and category == "featured" else "/listing"
    params = {"post_type": pt, "order": "latest", "page": page}
    if category == "featured":
        params = {"type": pt, "listing": 0}

    data = await _fetch_api_json(endpoint, params)
    if not isinstance(data, dict) or data.get("error"):
        data = await _fetch_api_json("/listing", {"post_type": pt, "order": "latest", "page": page})

    raw_posts = []
    if isinstance(data, dict):
        d_val = data.get("data")
        if isinstance(d_val, list):
            raw_posts = d_val
        elif isinstance(d_val, dict) and isinstance(d_val.get("posts"), list):
            raw_posts = d_val["posts"]

    out: list[CompucaliCatalogItem] = []
    for raw in raw_posts:
        if not isinstance(raw, dict):
            continue
        pid = _safe_int(raw.get("_id") or raw.get("id"))
        slug = str(raw.get("slug") or "").strip()
        title = str(raw.get("title") or "").strip()
        if pid <= 0 or not slug or not title:
            continue
        ptype = str(raw.get("type") or pt)
        rel = str(raw.get("release_date") or "")
        m_yr = re.search(r"((?:19|20)\d{2})", f"{title} {rel}")
        out.append(
            CompucaliCatalogItem(
                post_id=pid,
                title=html.unescape(title),
                original_title=html.unescape(str(raw.get("original_title") or "").strip()),
                slug=slug,
                post_type=ptype,
                url=build_compucalitv_url(ptype, slug),
                year=m_yr.group(1) if m_yr else "",
                rating=str(raw.get("rating") or "").strip(),
                poster_url=_extract_compucali_poster(raw),
                overview=html.unescape(re.sub(r"<[^>]+>", "", str(raw.get("overview") or ""))).strip(),
                genres=_resolve_genres(raw.get("genres")),
            )
        )
    return out


async def fetch_compucalitv_ranking(period: str = "week") -> list[CompucaliCatalogItem]:
    """Obtiene el ranking / tops de CompucaliTV (today, week, month)."""
    p = period.lower()
    if p not in {"today", "week", "month"}:
        p = "week"
    data = await _fetch_api_json("/tops", {"range": p})
    raw_posts = data.get("data") if isinstance(data, dict) and not data.get("error") else []
    if not isinstance(raw_posts, list):
        raw_posts = []

    out: list[CompucaliCatalogItem] = []
    for raw in raw_posts:
        if not isinstance(raw, dict):
            continue
        pid = _safe_int(raw.get("_id") or raw.get("id"))
        slug = str(raw.get("slug") or "").strip()
        title = str(raw.get("title") or "").strip()
        if pid <= 0 or not slug or not title:
            continue
        ptype = str(raw.get("type") or "movies")
        out.append(
            CompucaliCatalogItem(
                post_id=pid,
                title=html.unescape(title),
                original_title=html.unescape(str(raw.get("original_title") or "").strip()),
                slug=slug,
                post_type=ptype,
                url=build_compucalitv_url(ptype, slug),
                year=str(raw.get("year") or "").strip(),
                rating=str(raw.get("rating") or "").strip(),
                poster_url=_extract_compucali_poster(raw),
                overview=html.unescape(re.sub(r"<[^>]+>", "", str(raw.get("overview") or ""))).strip(),
                genres=_resolve_genres(raw.get("genres")),
            )
        )
    return out


def parse_compucalitv_catalog_route(url: str) -> str | None:
    """Identifica si una URL se refiere a la portada de CompucaliTV o rutas de catálogo por categoría."""
    parsed = urlparse((url or "").strip())
    if not is_compucalitv_url(url):
        return None
    segs = [s.lower() for s in parsed.path.split("/") if s.strip()]
    if not segs:
        return "estrenos"
    if len(segs) == 1:
        s0 = segs[0]
        if s0 in {"peliculas", "pelicula"}:
            return "movies"
        if s0 in {"series", "serie"}:
            return "tvshows"
        if s0 in {"animes", "anime"}:
            return "animes"
        if s0 in {"tops", "ranking", "top"}:
            return "ranking"
    return None
