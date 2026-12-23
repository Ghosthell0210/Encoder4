"""Cliente, buscador y parser para Gatonplayseries (gatonplayseries.com)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import html as _html
from html.parser import HTMLParser
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import unicodedata
from urllib.parse import quote_plus, urljoin, urlparse
import weakref

import aiohttp

from core import net_guard
from core.compucalitv import CompucaliServerCandidate, format_compucali_provider_label
from core.ffmpeg_bootstrap import (
    _register_local_site_packages,
    build_disk_safe_env,
    has_curl_cffi,
    is_patchright_available,
)
from core.host_extractors import identify_file_host, sort_urls_by_host_health
from core.submanhwa import (
    _STEALTH_INIT_JS,
    _apply_cdp_user_agent,
    _ensure_patchright_ready_once,
    _select_browser_engine,
    _start_ephemeral_xvfb,
)
from core.web_sniffer import _validate_external_url, is_playwright_available

logger = logging.getLogger("hydrocompress.gatonplay")

GATONPLAY_BASE = "https://www.gatonplayseries.com"
GATONPLAY_HOSTS: frozenset[str] = frozenset({
    "gatonplayseries.com",
    "www.gatonplayseries.com",
})
GATONPLAY_PASTE_HOSTS: frozenset[str] = frozenset({
    "pastes.gatonplayseries.com",
})
GATONPLAY_FREE_PASTE_HOSTS: frozenset[str] = frozenset({
    "pastepel.gatonplayseries.com",
})
GATONPLAY_SHORTENER_HOSTS: frozenset[str] = frozenset({
    "zflexlink.com",
    "www.zflexlink.com",
    "zflexlinks.com",
    "www.zflexlinks.com",
    "r2short.com",
    "www.r2short.com",
    "xl.gl",
    "www.xl.gl",
    "g.xl.gl",
})

_DIRECT_HOSTS: frozenset[str] = frozenset({
    "mega",
    "mediafire",
    "pixeldrain",
    "gofile",
    "gdrive",
})

_IGNORED_LINK_HOSTS: tuple[str, ...] = (
    "gatonplayseries.com",
    "www.gatonplayseries.com",
    "facebook.com",
    "twitter.com",
    "x.com",
    "pinterest.com",
    "instagram.com",
    "tiktok.com",
    "discord.gg",
    "discord.com",
    "t.me",
    "telegram.me",
    "youtube.com",
    "youtu.be",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "cdnjs.cloudflare.com",
    "s.w.org",
    "w3.org",
    "schema.org",
    "wordpress.org",
    "image.tmdb.org",
    "themoviedb.org",
    "imdb.com",
    "outcontrol.net",
)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SEARCH_CACHE: dict[str, tuple[float, list[GatonplaySearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, GatonplayPost]] = {}
_SEARCH_TTL_SEC = 180.0
_POST_TTL_SEC = 450.0
_MAX_CACHE_ENTRIES = 64

_SHARED_AIOHTTP_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)
_SHARED_CURL_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()

_AUDIO_LANG_ORDER: dict[str, int] = {
    "lat": 0,
    "cast": 1,
    "sub": 2,
}


class GatonplayVipRequiredError(RuntimeError):
    """Error cuando el enlace de pastes.gatonplayseries.com requiere cuenta VIP."""


class GatonplayShortenerError(RuntimeError):
    """Error cuando el acortador público (zflexlink/r2short/xl.gl) no se pudo resolver automáticamente."""


@dataclass(slots=True)
class GatonplaySearchResult:
    post_id: str
    title: str
    slug: str
    url: str
    post_type: str = "movies"  # "movies" | "tvshows" | "games"
    year: str = ""
    rating: str = ""
    overview: str = ""
    poster_url: str = ""


@dataclass(slots=True)
class GatonplayLinkCandidate:
    url: str
    kind: str  # "host" | "free_paste" | "shortener" | "vip_paste"
    label: str = ""
    host: str = ""
    password: str = ""


@dataclass(slots=True)
class GatonplayPost:
    post_id: str
    title: str
    original_title: str = ""
    slug: str = ""
    post_type: str = "movies"  # "movies" | "tvshows" | "games"
    url: str = ""
    runtime_min: int = 0
    rating: str = ""
    overview: str = ""
    year: str = ""
    poster_url: str = ""
    backdrop_url: str = ""
    genres: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    audio_options: list[tuple[str, str]] = field(default_factory=list)
    size_text: str = ""
    password: str = ""
    servers: list[str] = field(default_factory=list)
    direct_host_urls: list[str] = field(default_factory=list)
    free_paste_urls: list[str] = field(default_factory=list)
    public_shortener_urls: list[str] = field(default_factory=list)
    vip_paste_urls: list[str] = field(default_factory=list)
    links: list[GatonplayLinkCandidate] = field(default_factory=list)


def clear_gatonplay_cache() -> None:
    _SEARCH_CACHE.clear()
    _POST_CACHE.clear()


def _prune_cache(cache: dict[str, tuple[float, Any]], ttl_sec: float) -> None:
    now = time.monotonic()
    for k in [key for key, (ts, _) in cache.items() if now - ts > ttl_sec]:
        cache.pop(k, None)
    if len(cache) > _MAX_CACHE_ENTRIES:
        oldest = sorted(cache.items(), key=lambda kv: kv[1][0])
        for k, _ in oldest[: len(cache) - _MAX_CACHE_ENTRIES]:
            cache.pop(k, None)


def _disk_base_dir() -> Path:
    if Path("/home/container").exists():
        return Path("/home/container")
    return Path(__file__).resolve().parent.parent


def _safe_log_url(url: str) -> str:
    """Devuelve esquema+host+ruta sin query string para no filtrar tokens en logs."""
    try:
        parsed = urlparse((url or "").strip())
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    except ValueError as exc:
        logger.debug("URL no parseable para log: %s", exc)
    return (url or "").split("?", 1)[0][:80]


def is_gatonplay_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    host = (urlparse(clean).hostname or "").lower()
    return host in GATONPLAY_HOSTS


def is_gatonplay_paste_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    host = (urlparse(clean).hostname or "").lower()
    return host in GATONPLAY_PASTE_HOSTS


def is_gatonplay_free_paste_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    host = (urlparse(clean).hostname or "").lower()
    return host in GATONPLAY_FREE_PASTE_HOSTS


def is_gatonplay_shortener_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    host = (urlparse(clean).hostname or "").lower()
    return host in GATONPLAY_SHORTENER_HOSTS


def is_gatonplay_vip_paste_html(html_text: str) -> bool:
    low = (html_text or "").lower()
    return (
        "este contenido es exclusivo" in low
        or "cuenta vip" in low
        or "pastes.gatonplayseries.com/login" in low
    )


def _detect_gatonplay_shortener_gate(html_text: str, page_url: str = "") -> str:
    """Detecta bloqueos no automatizables (anuncio obligatorio, Turnstile o CAPTCHA)."""
    _ = page_url
    low = (html_text or "").lower()
    if any(
        mk in low
        for mk in (
            "click any ad",
            "wait 10 sec",
            "scroll down fore next step",
            "scroll down for next step",
        )
    ):
        return "ad_click"
    if any(mk in low for mk in ("cf-turnstile", "challenges.cloudflare.com")):
        return "turnstile"
    if any(mk in low for mk in ("g-recaptcha", "h-captcha")):
        return "captcha"
    return ""


def parse_gatonplay_free_paste_html(html_text: str, page_url: str = "") -> list[str]:
    """Extrae enlaces de MediaFire/Mega/etc. desde un paste gratuito (pastepel.gatonplayseries.com)."""
    base_u = page_url or "https://pastepel.gatonplayseries.com/"
    raw = html_text or ""
    found: list[str] = []
    seen: set[str] = set()
    candidates = re.findall(
        r'(?:href|data-href|data-url)\s*=\s*["\'](https?://[^"\']+)["\']',
        raw,
        re.I,
    )
    candidates.extend(
        re.findall(r'location\.href\s*=\s*["\'](https?://[^"\']+)["\']', raw, re.I)
    )
    for raw_u in candidates:
        u = _clean_url_attr(raw_u, base_u)
        if not u or u in seen or _is_ignored_external_host(u):
            continue
        if identify_file_host(u) in _DIRECT_HOSTS:
            seen.add(u)
            found.append(u)
    return sort_urls_by_host_health(found) if found else []


def parse_gatonplay_url(url: str) -> tuple[str, str]:
    parsed = urlparse((url or "").strip())
    segs = [s.strip() for s in (parsed.path or "").split("/") if s.strip()]
    if not segs:
        return "", ""
    first = segs[0].lower()
    if first in {"peliculas", "pelicula", "movies", "movie"}:
        if len(segs) < 2:
            return "", ""
        return "movies", segs[1]
    if first in {"series", "serie", "tvshows"}:
        if len(segs) < 2:
            return "", ""
        slug = segs[1]
        if re.search(r"-pc-(?:full|emulado|repack)", slug, re.IGNORECASE):
            return "games", slug
        return "tvshows", slug
    return "", ""


def is_gatonplay_series_url(url: str) -> bool:
    if not is_gatonplay_url(url):
        return False
    ptype, _ = parse_gatonplay_url(url)
    return ptype == "tvshows"


def _clean_text(raw: str) -> str:
    txt = _html.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    return " ".join(txt.split()).strip()


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")


def _clean_gatonplay_title(raw: str) -> str:
    t = _clean_text(raw)
    if not t:
        return ""
    t = re.sub(r"\s*[-–|·]\s*GATONPLAYSERIES.*$", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s*\bMEDIAFIRE\b\s*$", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s*\bMEGA\b\s*$", "", t, flags=re.IGNORECASE).strip()
    return " ".join(t.split()).strip()


def _clean_url_attr(raw: str, base_url: str = GATONPLAY_BASE) -> str:
    clean = _html.unescape(re.sub(r"[\r\n\t]+", "", str(raw or ""))).strip()
    if not clean:
        return ""
    low = clean.lower()
    if low in {"about:blank", "#"} or low.startswith(("javascript:", "data:", "mailto:", "whatsapp:")):
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    return urljoin(base_url, clean)


def _stable_post_id(url: str) -> str:
    clean_u = url.split("#", 1)[0].strip().rstrip("/").lower()
    return hashlib.sha1(clean_u.encode("utf-8", errors="ignore")).hexdigest()[:10]


def _extract_audio_languages(text: str) -> tuple[list[tuple[str, str]], list[str]]:
    low = _strip_accents((text or "").lower())
    opts: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(code: str, label: str) -> None:
        if code not in seen:
            seen.add(code)
            opts.append((code, label))

    if re.search(r"\blatino\b|\blatam\b|\bdual\b", low):
        _add("lat", "Latino")
    if re.search(r"\bcastellano\b|\bespanol\s+espana\b|\besp\b", low):
        _add("cast", "Castellano")
    if re.search(r"\bsub\s*espanol\b|\bsubespanol\b|\bsubtitulad[oa]\b|\bvose\b", low):
        _add("sub", "Subtitulado")
    opts.sort(key=lambda item: _AUDIO_LANG_ORDER.get(item[0], 99))
    return opts, [lbl for _, lbl in opts]


def _is_ignored_external_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return True
    return any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_LINK_HOSTS)


async def _get_shared_aiohttp_session() -> aiohttp.ClientSession | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _SHARED_AIOHTTP_SESSIONS.get(loop)
    if sess is not None and not getattr(sess, "closed", True):
        return sess
    connector = net_guard.build_aiohttp_connector(limit=12)
    sess = aiohttp.ClientSession(
        connector=connector,
        timeout=aiohttp.ClientTimeout(total=22, connect=10, sock_read=15),
    )
    _SHARED_AIOHTTP_SESSIONS[loop] = sess
    return sess


async def _get_shared_curl_session() -> Any | None:
    if not has_curl_cffi():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _SHARED_CURL_SESSIONS.get(loop)
    if sess is not None and not getattr(sess, "_closed", False):
        return sess
    from curl_cffi.requests import AsyncSession  # type: ignore

    for imp in ("chrome", "chrome124"):
        try:
            try:
                sess = AsyncSession(impersonate=imp, timeout=22, default_headers=False)
            except TypeError:
                sess = AsyncSession(impersonate=imp, timeout=22)
            _SHARED_CURL_SESSIONS[loop] = sess
            return sess
        except Exception as exc:
            logger.warning("curl_cffi impersonate=%s falló en Gatonplayseries: %s", imp, exc)
    return None


async def close_shared_gatonplay_sessions() -> None:
    for loop in list(_SHARED_AIOHTTP_SESSIONS.keys()):
        sess = _SHARED_AIOHTTP_SESSIONS.pop(loop, None)
        if sess is not None and not getattr(sess, "closed", True):
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión aiohttp de Gatonplayseries: %s", exc)
    for loop in list(_SHARED_CURL_SESSIONS.keys()):
        sess = _SHARED_CURL_SESSIONS.pop(loop, None)
        if sess is not None:
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión curl_cffi de Gatonplayseries: %s", exc)


async def _fetch_gatonplay_html(url: str) -> str:
    val_url = _validate_external_url(url)
    base_url = val_url.split("#", 1)[0]
    await net_guard.acquire_domain_slot(base_url)

    cookie_map = net_guard.get_cookies_for_url(base_url)
    hdrs: dict[str, str] = {
        "User-Agent": _UA,
        "Referer": f"{GATONPLAY_BASE}/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    if cookie_map:
        hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookie_map.items())

    active_proxy = net_guard.get_active_proxy(base_url)
    sess_a = await _get_shared_aiohttp_session()
    if sess_a is not None:
        try:
            aiohttp_proxy = (
                active_proxy
                if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
                else None
            )
            kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
            if aiohttp_proxy:
                kw["proxy"] = aiohttp_proxy
            async with sess_a.get(base_url, **kw) as resp:
                body = await resp.text(errors="replace")
                if 200 <= resp.status < 400 and body:
                    net_guard.report_domain_success(base_url)
                    return body
                if resp.status in {403, 429, 503}:
                    net_guard.report_domain_block(base_url, status_code=resp.status, reason="Gatonplay HTTP block")
                logger.warning("Gatonplayseries devolvió HTTP %s en %s", resp.status, _safe_log_url(base_url))
        except Exception as exc:
            logger.warning("aiohttp GET Gatonplayseries falló (%s): %s", _safe_log_url(base_url), exc)

    if has_curl_cffi():
        sess_c = await _get_shared_curl_session()
        if sess_c is not None:
            try:
                kw_c: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
                if active_proxy:
                    kw_c["proxy"] = active_proxy
                resp_c = await sess_c.get(base_url, **kw_c)
                body_c = str(getattr(resp_c, "text", "") or "")
                st_c = int(getattr(resp_c, "status_code", 0) or 0)
                if 200 <= st_c < 400 and body_c:
                    net_guard.report_domain_success(base_url)
                    return body_c
                logger.warning("curl_cffi GET Gatonplayseries HTTP %s en %s", st_c, _safe_log_url(base_url))
            except Exception as exc:
                logger.warning("curl_cffi GET Gatonplayseries falló (%s): %s", _safe_log_url(base_url), exc)

    return ""


class _GatonplaySearchParser(HTMLParser):
    """Parsea tarjetas de búsqueda y catálogo DooPlay en Gatonplayseries."""

    def __init__(self, base_url: str = GATONPLAY_BASE) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.items: list[GatonplaySearchResult] = []
        self._seen_urls: set[str] = set()

        self._in_article = False
        self._article_depth = 0
        self._card_url = ""
        self._card_title = ""
        self._card_poster = ""
        self._card_year = ""
        self._card_rating = ""
        self._card_overview = ""
        self._card_type = ""

        self._in_title = False
        self._title_parts: list[str] = []
        self._in_rating = False
        self._rating_parts: list[str] = []
        self._in_year = False
        self._year_parts: list[str] = []
        self._in_desc = False
        self._desc_parts: list[str] = []

    def _commit(self) -> None:
        clean_u = _clean_url_attr(self._card_url, self.base_url).split("#", 1)[0]
        if not is_gatonplay_url(clean_u):
            return
        ptype, slug = parse_gatonplay_url(clean_u)
        if ptype not in {"movies", "tvshows", "games"} or not slug:
            return
        norm_u = clean_u.rstrip("/").lower()
        if norm_u in self._seen_urls:
            return
        title = _clean_gatonplay_title(self._card_title) or slug.replace("-", " ").title()
        if len(title) < 2:
            return
        year = self._card_year
        if not year:
            ym = re.search(r"\b((?:19|20)\d{2})\b", f"{title} {slug}")
            if ym:
                year = ym.group(1)
        rating = self._card_rating
        rm = re.search(r"\b(\d+(?:\.\d+)?)\b", rating or "")
        rating = rm.group(1) if rm else ""
        self._seen_urls.add(norm_u)
        self.items.append(
            GatonplaySearchResult(
                post_id=_stable_post_id(clean_u),
                title=title,
                slug=slug,
                url=clean_u,
                post_type=self._card_type or ptype,
                year=year,
                rating=rating,
                overview=_clean_text(self._card_overview)[:320],
                poster_url=_clean_url_attr(self._card_poster, self.base_url),
            )
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}
        cls = attr.get("class", "").lower()

        if t == "article":
            if not self._in_article:
                self._in_article = True
                self._article_depth = 1
                self._card_url = ""
                self._card_title = ""
                self._card_poster = ""
                self._card_year = ""
                self._card_rating = ""
                self._card_overview = ""
                self._card_type = ""
            else:
                self._article_depth += 1
            return

        if not self._in_article:
            return

        if t == "a":
            href = attr.get("href", "").strip()
            abs_h = _clean_url_attr(href, self.base_url)
            if abs_h and not self._card_url and is_gatonplay_url(abs_h):
                pt, _ = parse_gatonplay_url(abs_h)
                if pt in {"movies", "tvshows", "games"}:
                    self._card_url = abs_h
                    self._card_type = pt
        elif t == "img":
            src = (
                attr.get("data-src")
                or attr.get("data-lazy-src")
                or attr.get("src")
                or ""
            ).strip()
            if src and not src.startswith("data:image") and not self._card_poster:
                self._card_poster = src
            alt = (attr.get("alt") or "").strip()
            if alt and not self._card_title:
                self._card_title = alt
        elif (t in {"h2", "h3", "h4"} or "title" in cls) and not self._in_title:
            self._in_title = True
            self._title_parts = []
        elif t == "span" and "rating" in cls:
            self._in_rating = True
            self._rating_parts = []
        elif t == "span" and "year" in cls:
            self._in_year = True
            self._year_parts = []
        elif t == "p" and not self._in_desc:
            self._in_desc = True
            self._desc_parts = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_title and t in {"h2", "h3", "h4", "div", "span"}:
            cand = _clean_text("".join(self._title_parts))
            if cand and len(cand) >= 2:
                self._card_title = cand
            self._in_title = False
            self._title_parts = []
        if self._in_rating and t == "span":
            self._card_rating = _clean_text("".join(self._rating_parts))
            self._in_rating = False
            self._rating_parts = []
        if self._in_year and t == "span":
            self._card_year = _clean_text("".join(self._year_parts))
            self._in_year = False
            self._year_parts = []
        if self._in_desc and t == "p":
            cand_d = _clean_text("".join(self._desc_parts))
            if cand_d and len(cand_d) > len(self._card_overview):
                self._card_overview = cand_d
            self._in_desc = False
            self._desc_parts = []

        if t == "article" and self._in_article:
            self._article_depth -= 1
            if self._article_depth <= 0:
                if self._card_url:
                    self._commit()
                self._in_article = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        if self._in_rating:
            self._rating_parts.append(data)
        if self._in_year:
            self._year_parts.append(data)
        if self._in_desc:
            self._desc_parts.append(data)


def parse_gatonplay_search_html(
    html_text: str,
    base_url: str = GATONPLAY_BASE,
    query: str = "",
) -> list[GatonplaySearchResult]:
    if not html_text:
        return []
    parser = _GatonplaySearchParser(base_url=base_url)
    parser.feed(html_text)
    parser.close()
    items = parser.items

    clean_q = " ".join((query or "").split()).strip()
    if clean_q and items:
        from core.imdb_meta import _norm_text as _imdb_norm, significant_query_tokens

        q_norm = _imdb_norm(clean_q)
        q_toks = significant_query_tokens(clean_q)
        if q_toks:
            exact_or_all: list[tuple[int, GatonplaySearchResult]] = []
            partials: list[tuple[int, GatonplaySearchResult]] = []
            min_partial = 1 if len(q_toks) <= 2 else max(2, (len(q_toks) + 1) // 2)
            for it in items:
                hay = f"{_imdb_norm(it.title)} {_imdb_norm((it.slug or '').replace('-', ' '))}"
                full_hit = q_norm in hay
                hits = sum(1 for tok in q_toks if tok in hay)
                score = (60 if full_hit else 0) + (40 if hits == len(q_toks) else 0) + hits * 15
                if full_hit or hits == len(q_toks):
                    exact_or_all.append((score, it))
                elif hits >= min_partial:
                    partials.append((score, it))
            chosen = exact_or_all if exact_or_all else partials
            chosen.sort(key=lambda pair: pair[0], reverse=True)
            items = [it for _, it in chosen]

    return items


def parse_gatonplay_post_html(html_text: str, page_url: str) -> GatonplayPost:
    """Parsea una ficha de película o serie DooPlay de Gatonplayseries."""
    val_url = _validate_external_url(page_url).split("#", 1)[0]
    ptype, slug = parse_gatonplay_url(val_url)
    ptype = ptype or "movies"
    slug = slug or "gatonplayseries"

    raw = html_text or ""

    # Título dentro de <div class="data"><h1>...</h1> (evita el logo <h1>gatonplayseries</h1>)
    raw_title = ""
    data_h1 = re.search(r'<div[^>]*class=["\'][^"\']*\bdata\b[^"\']*["\'][^>]*>[\s\S]{0,600}?<h1[^>]*>(.*?)</h1>', raw, re.I)
    if data_h1:
        raw_title = _clean_text(data_h1.group(1))
    if not raw_title:
        tm = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
        if tm:
            raw_title = _clean_text(tm.group(1))
    title = _clean_gatonplay_title(raw_title) or slug.replace("-", " ").title()

    # Poster / og:image
    poster_url = ""
    og_img = re.search(r'property=["\']og:image["\']\s+content=["\']([^"\']+)', raw, re.I)
    if og_img:
        poster_url = _clean_url_attr(og_img.group(1), val_url)
    if not poster_url:
        tmdb_m = re.search(r'https?://image\.tmdb\.org/t/p/(?:w\d+|original)/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|webp)', raw, re.I)
        if tmdb_m:
            poster_url = tmdb_m.group(0)

    # Año, duración, calificación
    year = ""
    date_m = re.search(r'class=["\'][^"\']*\bdate\b[^"\']*["\'][^>]*>([^<]+)', raw, re.I)
    if date_m:
        ym = re.search(r"\b((?:19|20)\d{2})\b", date_m.group(1))
        if ym:
            year = ym.group(1)
    if not year:
        ym = re.search(r"\b((?:19|20)\d{2})\b", f"{raw_title} {slug}")
        if ym:
            year = ym.group(1)

    runtime_min = 0
    rt_m = re.search(r'class=["\'][^"\']*\bruntime\b[^"\']*["\'][^>]*>([^<]+)', raw, re.I)
    if rt_m:
        nm = re.search(r"(\d{2,3})\s*min", rt_m.group(1), re.I)
        if nm:
            runtime_min = int(nm.group(1))

    rating = ""
    rat_m = re.search(r'class=["\'][^"\']*\bdt_rating_vgs\b[^"\']*["\'][^>]*>([^<]+)', raw, re.I)
    if rat_m:
        rating = _clean_text(rat_m.group(1))

    # Géneros (ignora chrome como Recientes / Películas / Series / ♥)
    genres: list[str] = []
    sg_m = re.search(r'class=["\'][^"\']*\bsgeneros\b[^"\']*["\'][^>]*>([\s\S]*?)</div>', raw, re.I)
    if sg_m:
        skip_g = {"recientes", "peliculas", "películas", "series", "anime", "juegos", "♥"}
        for g_txt in re.findall(r"<a[^>]*>(.*?)</a>", sg_m.group(1), re.S | re.I):
            cg = _clean_text(g_txt)
            if cg and cg.lower() not in skip_g and cg not in genres:
                genres.append(cg)

    # Contenido principal wp-content: sinopsis, título original, peso, contraseña
    overview = ""
    original_title = ""
    size_text = ""
    password = ""
    wp_m = re.search(r'<div[^>]*class=["\'][^"\']*\bwp-content\b[^"\']*["\'][^>]*>([\s\S]*?)</div>', raw, re.I)
    wp_html = wp_m.group(1) if wp_m else raw

    if wp_m:
        for p_raw in re.findall(r"<p[^>]*>([\s\S]*?)</p>", wp_html, re.I):
            p_txt = _clean_text(p_raw)
            if not p_txt:
                continue
            low_p = _strip_accents(p_txt.lower())
            if not original_title:
                ot_m = re.search(r"titulo\s+original\s*:\s*(.+)$", p_txt, re.I)
                if ot_m:
                    original_title = ot_m.group(1).strip()
                    continue
            if not size_text:
                sz_m = re.search(r"\bpeso\s*:\s*([0-9.,]+\s*(?:gb|mb|tb))", p_txt, re.I)
                if sz_m:
                    size_text = sz_m.group(1).strip()
                    continue
            if not password:
                pw_m = re.search(r"contrasena\s*:\s*(\S+)", _strip_accents(p_txt), re.I)
                if pw_m:
                    password = pw_m.group(1).strip()
                    continue
            if (
                not overview
                and len(p_txt) >= 35
                and not any(tok in low_p for tok in ("formato:", "duracion:", "calidad:", "audio:", "importante:", "programas necesarios", "peso:", "contrasena:"))
            ):
                overview = p_txt[:600]

    if not password:
        pw_fallback = re.search(r"Contrase[ñn]a\s*:\s*(?:<[^>]+>\s*)*([^<\s]+)", raw, re.I)
        if pw_fallback:
            password = _clean_text(pw_fallback.group(1))

    if not size_text:
        sz_fallback = re.search(r"Peso\s*:\s*(?:<[^>]+>\s*)*([0-9.,]+\s*(?:GB|MB|TB))", raw, re.I)
        if sz_fallback:
            size_text = _clean_text(sz_fallback.group(1))

    # Clasificación de enlaces externos
    direct_host_urls: list[str] = []
    free_paste_urls: list[str] = []
    public_shortener_urls: list[str] = []
    vip_paste_urls: list[str] = []
    links: list[GatonplayLinkCandidate] = []
    servers: list[str] = []
    seen_u: set[str] = set()

    # Detecta cualquier acortador envuelto en el botón ENLACES-PUBLICOS.png (incluso dominios futuros)
    public_button_urls: set[str] = set()
    for btn_href, btn_inner in re.findall(
        r'<a[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>([\s\S]*?)</a>',
        wp_html,
        re.I,
    ):
        if re.search(r"ENLACES[-_ ]?PUBLICOS", btn_inner, re.I):
            bu = _clean_url_attr(btn_href, val_url)
            if bu and not is_gatonplay_paste_url(bu) and not _is_ignored_external_host(bu):
                public_button_urls.add(bu)

    for href_raw in re.findall(r'href=["\'](https?://[^"\']+)["\']', wp_html, re.I):
        u = _clean_url_attr(href_raw, val_url)
        if not u or u in seen_u:
            continue
        if is_gatonplay_free_paste_url(u):
            seen_u.add(u)
            free_paste_urls.append(u)
            if "Paste Free" not in servers:
                servers.append("Paste Free")
            links.append(
                GatonplayLinkCandidate(
                    url=u,
                    kind="free_paste",
                    label="Paste Free (sin VIP)",
                    host="pastepel.gatonplayseries.com",
                    password=password,
                )
            )
            continue
        if is_gatonplay_paste_url(u):
            seen_u.add(u)
            vip_paste_urls.append(u)
            links.append(
                GatonplayLinkCandidate(
                    url=u,
                    kind="vip_paste",
                    label="Paste VIP (requiere cuenta)",
                    host="pastes.gatonplayseries.com",
                    password=password,
                )
            )
            continue
        if is_gatonplay_shortener_url(u) or u in public_button_urls:
            seen_u.add(u)
            public_shortener_urls.append(u)
            s_host = (urlparse(u).hostname or "").lower().removeprefix("www.")
            srv_lbl = format_compucali_provider_label(s_host, u)
            if srv_lbl and srv_lbl not in servers:
                servers.append(srv_lbl)
            links.append(
                GatonplayLinkCandidate(
                    url=u,
                    kind="shortener",
                    label=f"Enlaces Públicos ({s_host})",
                    host=s_host,
                    password=password,
                )
            )
            continue
        if _is_ignored_external_host(u):
            continue
        fhost = identify_file_host(u)
        if fhost in _DIRECT_HOSTS:
            seen_u.add(u)
            direct_host_urls.append(u)
            srv_lbl = format_compucali_provider_label(fhost, u)
            if srv_lbl and srv_lbl not in servers:
                servers.append(srv_lbl)
            links.append(
                GatonplayLinkCandidate(
                    url=u,
                    kind="host",
                    label=srv_lbl,
                    host=fhost,
                    password=password,
                )
            )

    audio_options, languages = _extract_audio_languages(f"{raw_title} {slug}")
    if direct_host_urls:
        direct_host_urls = sort_urls_by_host_health(direct_host_urls)

    return GatonplayPost(
        post_id=_stable_post_id(val_url),
        title=title,
        original_title=original_title,
        slug=slug,
        post_type=ptype,
        url=val_url,
        runtime_min=runtime_min,
        rating=rating,
        overview=overview,
        year=year,
        poster_url=poster_url,
        genres=genres,
        languages=languages,
        audio_options=audio_options,
        size_text=size_text,
        password=password,
        servers=servers,
        direct_host_urls=direct_host_urls,
        free_paste_urls=free_paste_urls,
        public_shortener_urls=public_shortener_urls,
        vip_paste_urls=vip_paste_urls,
        links=links,
    )


async def search_gatonplay(query: str, limit: int = 12) -> list[GatonplaySearchResult]:
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []
    cache_key = clean_q.lower()
    _prune_cache(_SEARCH_CACHE, _SEARCH_TTL_SEC)
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _SEARCH_TTL_SEC:
        rows = cached[1]
        return rows[:limit] if limit > 0 else list(rows)

    q_enc = quote_plus(clean_q)
    search_url = f"{GATONPLAY_BASE}/?s={q_enc}"
    try:
        html_text = await _fetch_gatonplay_html(search_url)
    except Exception as exc:
        logger.warning("Búsqueda Gatonplayseries falló (%s): %s", _safe_log_url(search_url), exc)
        return []

    items = parse_gatonplay_search_html(html_text, base_url=GATONPLAY_BASE, query=clean_q)
    if items:
        _SEARCH_CACHE[cache_key] = (time.monotonic(), items)
    return items[:limit] if limit > 0 else items


async def fetch_gatonplay_free_paste_links(url: str) -> list[str]:
    """Obtiene enlaces de MediaFire/Mega desde una página pastepel.gatonplayseries.com sin VIP."""
    if not is_gatonplay_free_paste_url(url):
        return []
    val_url = _validate_external_url(url)
    html_text = await _fetch_gatonplay_html(val_url)
    if not html_text:
        return []
    if is_gatonplay_vip_paste_html(html_text):
        raise GatonplayVipRequiredError(
            "Este enlace de paste exige una cuenta VIP. Pega directamente el enlace de MediaFire/Mega."
        )
    return parse_gatonplay_free_paste_html(html_text, val_url)


async def fetch_gatonplay_post(url: str) -> GatonplayPost | None:
    if is_gatonplay_paste_url(url):
        raise GatonplayVipRequiredError(
            "Este enlace de pastes.gatonplayseries.com requiere una cuenta VIP. "
            "Usa el botón de 'Enlaces Públicos' de la ficha o pega el enlace de pastepel.gatonplayseries.com / MediaFire / Mega."
        )
    if not is_gatonplay_url(url):
        return None
    val_url = _validate_external_url(url)
    cache_key = val_url.split("#", 1)[0].strip().rstrip("/").lower()
    _prune_cache(_POST_CACHE, _POST_TTL_SEC)
    cached = _POST_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _POST_TTL_SEC:
        return cached[1]

    html_text = await _fetch_gatonplay_html(val_url)
    if not html_text:
        return None
    post = parse_gatonplay_post_html(html_text, val_url)
    if post.direct_host_urls or post.free_paste_urls or post.public_shortener_urls or post.vip_paste_urls:
        _POST_CACHE[cache_key] = (time.monotonic(), post)
    return post


def format_gatonplay_manual_hint(post: GatonplayPost) -> str:
    """Mensaje claro con enlace público, aviso VIP y contraseña RAR si no hay enlace directo."""
    lines = [f"'{post.title}' en Gatonplayseries:"]
    if post.size_text:
        lines.append(f"Peso: {post.size_text}")
    if post.password:
        lines.append(f"Contraseña RAR: {post.password}")
    if post.free_paste_urls:
        lines.append(f"Paste Free: {post.free_paste_urls[0]}")
    if post.public_shortener_urls:
        lines.append(f"Enlaces públicos: {post.public_shortener_urls[0]}")
    if post.vip_paste_urls and not post.public_shortener_urls and not post.free_paste_urls:
        lines.append("El enlace de esta ficha requiere cuenta VIP en pastes.gatonplayseries.com.")
    lines.append(
        "Ábrelo en tu navegador y pega aquí el enlace de pastepel.gatonplayseries.com o MediaFire/Mega para descargarlo."
    )
    return " | ".join(lines)


async def resolve_gatonplay_shortener_via_browser(
    short_url: str,
    *,
    timeout_sec: float = 75.0,
) -> list[str]:
    """Intenta resolver un acortador público zflexlink/r2short con navegador y tiempo acotado."""
    val_url = _validate_external_url(short_url)
    base = _disk_base_dir()
    _register_local_site_packages(base)
    safe_env = build_disk_safe_env(base / "bin")
    os.environ.update(safe_env)

    await _ensure_patchright_ready_once(base)
    engine, exe_path, is_full_chrome = _select_browser_engine(base, safe_env, prefer_patchright=True)
    if not engine:
        raise GatonplayShortenerError(
            "No hay navegador disponible en el servidor para resolver el acortador público. "
            f"Ábrelo manualmente: {short_url}"
        )

    if engine == "patchright":
        from patchright.async_api import async_playwright  # type: ignore
        profile_name = "pr_gatonplay_profile"
    else:
        from playwright.async_api import async_playwright  # type: ignore
        profile_name = "pw_gatonplay_profile"

    user_data_dir = Path(safe_env["TMPDIR"]) / profile_name
    user_data_dir.mkdir(parents=True, exist_ok=True)
    proxy_cfg = net_guard.playwright_proxy_config(net_guard.get_active_proxy(val_url))

    xvfb_proc = None
    launch_env = dict(safe_env)
    use_headless = True
    if is_full_chrome:
        xvfb_proc, active_disp = _start_ephemeral_xvfb(launch_env)
        if active_disp:
            launch_env["DISPLAY"] = active_disp
            use_headless = False

    chrome_args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--disable-crash-reporter",
        "--disable-breakpad",
        "--window-size=1280,720",
        "--dns-result-order=ipv4first",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if use_headless and is_full_chrome:
        chrome_args.append("--headless=new")
    if engine != "patchright":
        chrome_args.append("--disable-blink-features=AutomationControlled")

    found_hosts: list[str] = []

    def _collect_host_urls(candidates: list[str]) -> None:
        for cand in candidates:
            clean_c = (cand or "").strip()
            if not clean_c.startswith(("http://", "https://")):
                continue
            fhost = identify_file_host(clean_c)
            if fhost in _DIRECT_HOSTS and clean_c not in found_hosts:
                found_hosts.append(clean_c)

    try:
        async with async_playwright() as p:
            launch_kw: dict[str, Any] = {
                "headless": use_headless,
                "env": launch_env,
                "locale": "es-ES",
                "viewport": {"width": 1280, "height": 720},
                "ignore_https_errors": True,
                "args": chrome_args,
            }
            if exe_path is not None:
                launch_kw["executable_path"] = str(exe_path)
            if proxy_cfg:
                launch_kw["proxy"] = proxy_cfg

            ctx = await p.chromium.launch_persistent_context(str(user_data_dir), **launch_kw)
            try:
                if engine != "patchright":
                    await ctx.add_init_script(_STEALTH_INIT_JS)
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                if engine != "patchright":
                    await _apply_cdp_user_agent(ctx, page, _UA)

                await page.goto(val_url, wait_until="domcontentloaded", timeout=25000)
                deadline = time.monotonic() + max(20.0, float(timeout_sec))
                clicks = 0
                gate_seen = ""
                seen_free_pastes: set[str] = set()

                while time.monotonic() < deadline and clicks < 18:
                    cur_url = str(getattr(page, "url", "") or "")
                    _collect_host_urls([cur_url])
                    if found_hosts:
                        return found_hosts

                    if is_gatonplay_free_paste_url(cur_url) and cur_url not in seen_free_pastes:
                        seen_free_pastes.add(cur_url)
                        try:
                            fp_links = await fetch_gatonplay_free_paste_links(cur_url)
                            if fp_links:
                                return fp_links
                        except GatonplayVipRequiredError:
                            raise
                        except Exception as exc:
                            logger.warning("Lectura Paste Free desde navegador falló (%s): %s", _safe_log_url(cur_url), exc)

                    try:
                        body_html = await page.content()
                    except Exception as exc:
                        logger.warning("Lectura DOM durante resolución Gatonplayseries: %s", exc)
                        await asyncio.sleep(1.5)
                        continue

                    if is_gatonplay_vip_paste_html(body_html):
                        raise GatonplayVipRequiredError(
                            "El enlace público redirigió a un paste que exige cuenta VIP."
                        )

                    if is_gatonplay_free_paste_url(cur_url):
                        fp_dom = parse_gatonplay_free_paste_html(body_html, cur_url)
                        if fp_dom:
                            return fp_dom

                    gate = _detect_gatonplay_shortener_gate(body_html, cur_url)
                    if gate:
                        gate_seen = gate
                        break

                    hrefs = re.findall(r'href=["\'](https?://[^"\']+)["\']', body_html, re.I)
                    _collect_host_urls(hrefs)
                    if found_hosts:
                        return found_hosts

                    for href_c in hrefs:
                        if is_gatonplay_free_paste_url(href_c) and href_c not in seen_free_pastes:
                            seen_free_pastes.add(href_c)
                            try:
                                fp_links = await fetch_gatonplay_free_paste_links(href_c)
                                if fp_links:
                                    return fp_links
                            except GatonplayVipRequiredError:
                                raise
                            except Exception as exc:
                                logger.warning("Fallo obteniendo enlaces de Paste Free (%s): %s", _safe_log_url(href_c), exc)

                    # Avanzar botones conocidos de blogs safelink (step1 / nextPost / get link)
                    for sel in (
                        "#startImg",
                        "#nextPostLink",
                        "#nextPostWrap a",
                        "a#get-link",
                        "a.get-link",
                        "button#get-link",
                        "a:has-text('Get Link')",
                        "a:has-text('Continue')",
                        "button:has-text('Continue')",
                    ):
                        try:
                            loc = page.locator(sel).first
                            if await loc.count() > 0 and await loc.is_visible(timeout=400):
                                await loc.click(timeout=1500)
                                clicks += 1
                                await asyncio.sleep(1.5)
                                break
                        except Exception as exc:
                            logger.debug("Botón safelink opcional (%s): %s", sel, exc)

                    await asyncio.sleep(2.5)

                if gate_seen == "ad_click":
                    raise GatonplayShortenerError(
                        "El acortador público exige hacer clic en un anuncio (espera de 10 s) para avanzar. "
                        f"Ábrelo en tu navegador y pega aquí el enlace de pastepel.gatonplayseries.com o MediaFire/Mega: {short_url}"
                    )
                if gate_seen == "turnstile":
                    raise GatonplayShortenerError(
                        "El acortador público solicitó verificación Cloudflare Turnstile. "
                        f"Ábrelo en tu navegador y pega aquí el enlace de pastepel.gatonplayseries.com o MediaFire/Mega: {short_url}"
                    )
                if gate_seen == "captcha":
                    raise GatonplayShortenerError(
                        "El acortador público solicitó verificación humana (CAPTCHA). "
                        f"Ábrelo manualmente: {short_url}"
                    )
                raise GatonplayShortenerError(
                    "El acortador público no terminó antes del tiempo límite. "
                    f"Ábrelo manualmente: {short_url}"
                )
            finally:
                try:
                    await ctx.close()
                except Exception as exc:
                    logger.warning("Error cerrando contexto navegador Gatonplayseries: %s", exc)
    finally:
        if xvfb_proc is not None and xvfb_proc.poll() is None:
            try:
                xvfb_proc.terminate()
                xvfb_proc.wait(timeout=3)
            except Exception as x_exc:
                logger.warning("Error cerrando Xvfb Gatonplayseries: %s", x_exc)


def rank_gatonplay_sources(
    post: GatonplayPost,
    max_height: int | None = None,
    audio_lang: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Ordena (shortener_urls, direct_host_urls, magnets) priorizando enlaces directos."""
    _ = (max_height, audio_lang)
    direct = list(post.direct_host_urls)
    if direct:
        direct = sort_urls_by_host_health(direct)
    shorteners = list(post.public_shortener_urls)
    return shorteners, direct, []


def list_gatonplay_server_candidates(
    post: GatonplayPost,
    max_height: int | None = None,
    *,
    audio_lang: str | None = None,
    exclude_urls: set[str] | None = None,
    sort_health: bool = True,
) -> list[CompucaliServerCandidate]:
    """Construye candidatos de descarga compatibles con `build_server_select_keyboard`."""
    _ = (max_height, audio_lang, sort_health)
    shorteners, direct_urls, _ = rank_gatonplay_sources(post)
    excluded = {str(u).strip() for u in (exclude_urls or set()) if str(u).strip()}
    out: list[CompucaliServerCandidate] = []
    seen: set[str] = set()

    def _add(u: str, kind: str, icon: str, prefix: str = "") -> None:
        if u in excluded or u in seen:
            return
        seen.add(u)
        prov = identify_file_host(u) or (urlparse(u).hostname or "").lower().removeprefix("www.")
        srv_lbl = prefix or format_compucali_provider_label(prov, u)
        pwd_t = " · clave" if post.password else ""
        btn_lbl = f"{icon} {srv_lbl}{pwd_t}"[:46]
        out.append(
            CompucaliServerCandidate(
                index=len(out),
                kind=kind,
                provider=prov,
                label=srv_lbl,
                url=u,
                height=1080,
                lang=(post.audio_options[0][0] if post.audio_options else ""),
                quality="1080p",
                matches_height=True,
                button_label=btn_lbl,
            )
        )

    for du in direct_urls:
        _add(du, "host", "🟢")
    for fp in getattr(post, "free_paste_urls", None) or []:
        _add(fp, "embed", "🟡", prefix="Paste Free")
    for su in shorteners:
        s_host = (urlparse(su).hostname or "").lower().removeprefix("www.")
        _add(su, "embed", "🔗", prefix=f"Público ({s_host})")
    return out


def plan_gatonplay_download_candidates(
    post: GatonplayPost,
    max_height: int | None = None,
    audio_lang: str | None = None,
) -> list[tuple[str, str]]:
    shorteners, direct_urls, _ = rank_gatonplay_sources(
        post, max_height=max_height, audio_lang=audio_lang
    )
    planned: list[tuple[str, str]] = [("host", u) for u in direct_urls]
    planned.extend(("free_paste", u) for u in (getattr(post, "free_paste_urls", None) or []))
    planned.extend(("shortener", u) for u in shorteners)
    return planned
