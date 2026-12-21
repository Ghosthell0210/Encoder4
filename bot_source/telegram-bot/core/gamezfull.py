"""Buscador, ficha técnica y extractor de enlaces de juegos PC desde Gamezfull."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from dataclasses import dataclass, field
import hashlib
import html as _html
import logging
import re
import time
import weakref
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

import aiohttp

from core import net_guard
from core.compucalitv import extract_archive_passwords_from_text
from core.ffmpeg_bootstrap import (
    _disk_base_dir,
    _register_local_site_packages,
    build_disk_safe_env,
    find_missing_shared_libs,
    find_playwright_chromium_executable,
    has_curl_cffi,
)
from core.host_extractors import identify_file_host
from core.web_sniffer import _validate_external_url, is_playwright_available

logger = logging.getLogger("hydrocompress.gamezfull")

GAMEZFULL_BASE = "https://www.gamezfull.com"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CF_CHALLENGE_MARKERS = (
    "just a moment",
    "cf-browser-verification",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
    "_cf_chl_opt",
)

_PASTE_HOST_TOKENS = (
    "gratispaste.com",
    "controlc.com",
    "justpaste.it",
    "pastebin.com",
    "paste2.org",
    "rentry.co",
    "dpaste.org",
)

GAMEZFULL_DEFAULT_PASSWORDS: tuple[str, ...] = (
    "www.gamezfull.com",
    "gamezfull.com",
    "gamezfull",
)

_SEARCH_CACHE: dict[str, tuple[float, list[GamezfullSearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, GamezfullPost]] = {}
_SEARCH_TTL_SEC = 180.0
_POST_TTL_SEC = 900.0
_MAX_CACHE_ENTRIES = 64

_SHARED_AIOHTTP_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)
_SHARED_CURL_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()


@dataclass(slots=True)
class GamezfullSearchResult:
    """Resultado de búsqueda en Gamezfull."""

    title: str
    url: str
    poster_url: str = ""
    size_text: str = ""
    release_tag: str = ""
    summary: str = ""


@dataclass(slots=True)
class GamezfullDownloadOption:
    """Grupo de enlaces de descarga (1 link, multiparte o torrent/magnet) en Gamezfull."""

    option_id: str
    provider: str
    label: str
    kind: str  # torrent | single | multipart
    urls: list[str] = field(default_factory=list)
    part_count: int = 1
    size_text: str = ""
    release_tag: str = ""


@dataclass(slots=True)
class GamezfullPost:
    """Ficha completa de un juego de PC en Gamezfull."""

    title: str
    url: str
    poster_url: str = ""
    overview: str = ""
    genres: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    size_text: str = ""
    release_tag: str = ""
    platform: str = "PC"
    requirements: str = ""
    passwords: list[str] = field(default_factory=list)
    downloads: list[GamezfullDownloadOption] = field(default_factory=list)
    paste_urls: list[str] = field(default_factory=list)


def clear_gamezfull_cache() -> None:
    _SEARCH_CACHE.clear()
    _POST_CACHE.clear()


def _is_real_aiohttp_client_session() -> bool:
    cls = getattr(aiohttp, "ClientSession", None)
    return bool(cls is not None and getattr(cls, "__module__", "").startswith("aiohttp"))


async def _get_shared_aiohttp_session() -> aiohttp.ClientSession | None:
    if not _is_real_aiohttp_client_session():
        return None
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
        timeout=aiohttp.ClientTimeout(total=20, connect=10, sock_read=14),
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

    sess = AsyncSession(impersonate="chrome124", timeout=20)
    _SHARED_CURL_SESSIONS[loop] = sess
    return sess


async def close_shared_gamezfull_sessions() -> None:
    for loop in list(_SHARED_AIOHTTP_SESSIONS.keys()):
        sess = _SHARED_AIOHTTP_SESSIONS.pop(loop, None)
        if sess is not None and not getattr(sess, "closed", True):
            with contextlib.suppress(Exception):
                await sess.close()
    for loop in list(_SHARED_CURL_SESSIONS.keys()):
        sess = _SHARED_CURL_SESSIONS.pop(loop, None)
        if sess is not None:
            with contextlib.suppress(Exception):
                await sess.close()


def is_gamezfull_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    host = (urlparse(clean).hostname or "").lower()
    if host not in {"gamezfull.com", "www.gamezfull.com"}:
        return False
    path = (urlparse(clean).path or "").lower().rstrip("/")
    if path in {"", "/"} and "?s=" not in clean.lower():
        return False
    return True


def _is_paste_container_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    host = (urlparse(clean).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return any(host == ph or host.endswith(f".{ph}") for ph in _PASTE_HOST_TOKENS)


def _unwrap_gamezfull_exit_url(url: str) -> str:
    clean = _html.unescape((url or "").strip())
    if not clean:
        return ""
    if clean.startswith("/"):
        clean = urljoin(GAMEZFULL_BASE, clean)
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if host in {"gamezfull.com", "www.gamezfull.com"} and path.endswith("/exit.php"):
        qs = parse_qs(parsed.query or "")
        for key in ("url", "u", "link", "target", "go"):
            vals = qs.get(key)
            if vals and vals[0].strip():
                unwrapped = unquote(vals[0].strip())
                if unwrapped.startswith(("http://", "https://", "magnet:?")):
                    return unwrapped
    return clean


def build_gamezfull_filename(title: str, *, release_tag: str = "", ext: str = ".rar") -> str:
    """Construye un nombre limpio y seguro para guardar un juego de Gamezfull."""
    clean_t = re.sub(r"[®™©]+", "", str(title or "Juego_PC"))
    clean_t = re.sub(r"[:/\\|]+", " ", clean_t)
    clean_t = " ".join(clean_t.split())
    rel = re.sub(r"[®™©:/\\|]+", " ", str(release_tag or "")).strip()
    rel = " ".join(rel.split())
    if rel and rel.lower() not in clean_t.lower():
        base = f"{clean_t} [{rel}]"
    else:
        base = clean_t
    safe_base = "".join(c if c.isalnum() or c in " -_.()[]" else " " for c in base)
    safe_base = re.sub(r"_+", "_", safe_base)
    safe_base = " ".join(safe_base.split()).strip(" ._")[:96] or "Juego_PC"
    clean_ext = ext if str(ext or "").startswith(".") else f".{ext or 'rar'}"
    return f"{safe_base}{clean_ext.lower()}"


def _is_cf_challenge(status: int, html_text: str) -> bool:
    low = (html_text or "").lower()
    if status in {403, 429, 503}:
        return any(mk in low for mk in _CF_CHALLENGE_MARKERS) or len(low.strip()) < 1500
    return any(mk in low for mk in _CF_CHALLENGE_MARKERS)


async def _fetch_html_resilient(
    url: str,
    *,
    referer: str = GAMEZFULL_BASE,
    timeout_sec: float = 18.0,
    site_label: str = "Gamezfull",
) -> str:
    safe_u = _validate_external_url(url)
    hdrs = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Referer": referer or GAMEZFULL_BASE,
    }
    html_text = ""
    status_code = 0

    curl_sess = await _get_shared_curl_session()
    if curl_sess is not None:
        with contextlib.suppress(Exception):
            r = await curl_sess.get(safe_u, headers=hdrs, timeout=timeout_sec, allow_redirects=True)
            cf_code = int(getattr(r, "status_code", 0) or 0)
            cf_html = str(getattr(r, "text", "") or "")
            if cf_code == 200 and cf_html and not _is_cf_challenge(cf_code, cf_html):
                return cf_html
            if cf_html and len(cf_html) > len(html_text):
                html_text = cf_html
                status_code = cf_code
    elif has_curl_cffi():
        def _curl_sync() -> tuple[int, str]:
            from curl_cffi import requests as cf_req  # type: ignore

            r = cf_req.get(safe_u, headers=hdrs, impersonate="chrome124", timeout=int(timeout_sec), allow_redirects=True)
            return int(r.status_code), str(r.text or "")

        with contextlib.suppress(Exception):
            cf_code, cf_html = await asyncio.to_thread(_curl_sync)
            if cf_code == 200 and cf_html and not _is_cf_challenge(cf_code, cf_html):
                return cf_html
            if cf_html and len(cf_html) > len(html_text):
                html_text = cf_html
                status_code = cf_code

    shared_sess = await _get_shared_aiohttp_session()
    try:
        if shared_sess is not None:
            async with shared_sess.get(safe_u, headers=hdrs, allow_redirects=True) as resp:
                status_code = resp.status
                raw = await resp.read()
                html_text = raw.decode("utf-8", errors="replace")
        else:
            connector = net_guard.build_aiohttp_connector(limit=8)
            timeout = aiohttp.ClientTimeout(total=timeout_sec, connect=10, sock_read=12)
            async with aiohttp.ClientSession(connector=connector, timeout=timeout, headers=hdrs) as sess:
                async with sess.get(safe_u, allow_redirects=True) as resp:
                    status_code = resp.status
                    raw = await resp.read()
                    html_text = raw.decode("utf-8", errors="replace")
    except Exception as exc:
        logger.debug("aiohttp %s falló (%s): %s", site_label, safe_u[:80], exc)

    if status_code == 200 and html_text and not _is_cf_challenge(status_code, html_text):
        return html_text

    if is_playwright_available():
        with contextlib.suppress(Exception):
            pw_html = await _fetch_via_chromium(safe_u, timeout_sec=min(28.0, timeout_sec + 8.0))
            if pw_html and not _is_cf_challenge(200, pw_html):
                return pw_html

    if html_text and not _is_cf_challenge(status_code or 200, html_text):
        return html_text
    if status_code >= 400:
        raise RuntimeError(f"{site_label} devolvió HTTP {status_code}.")
    raise RuntimeError(f"No se pudo obtener respuesta válida de {site_label}.")


async def _fetch_gamezfull_html(url: str, *, referer: str = GAMEZFULL_BASE, timeout_sec: float = 18.0) -> str:
    return await _fetch_html_resilient(url, referer=referer, timeout_sec=timeout_sec, site_label="Gamezfull")


async def _fetch_external_paste_html(url: str, *, referer: str = GAMEZFULL_BASE, timeout_sec: float = 16.0) -> str:
    return await _fetch_html_resilient(url, referer=referer, timeout_sec=timeout_sec, site_label="Paste")


async def _fetch_via_chromium(url: str, *, timeout_sec: float = 25.0) -> str:
    base = _disk_base_dir()
    _register_local_site_packages(base)
    import os

    os.environ.update(build_disk_safe_env(base / "bin"))
    exe_path = find_playwright_chromium_executable(base)
    if exe_path and find_missing_shared_libs(exe_path):
        return ""
    from playwright.async_api import async_playwright  # type: ignore

    async with async_playwright() as p:
        launch_kw: dict[str, Any] = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"],
        }
        if exe_path:
            launch_kw["executable_path"] = exe_path
        browser = await p.chromium.launch(**launch_kw)
        try:
            ctx = await browser.new_context(user_agent=_UA, locale="es-ES")
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
            with contextlib.suppress(Exception):
                await page.wait_for_load_state("networkidle", timeout=6000)
            return await page.content()
        finally:
            with contextlib.suppress(Exception):
                await browser.close()


def _clean_text(raw: str) -> str:
    txt = _html.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    return " ".join(txt.split()).strip()


def _clean_gamezfull_title(raw: str) -> str:
    t = _clean_text(raw)
    t = re.sub(r"\s*[-–|]\s*Gamezfull.*$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"^\s*Descargar\s+", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s+(?:PC\s+Full|Full\s+PC|PC|Full)\s+Español(?:\s+Gratis)?.*$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s+Gratis(?:\s+en\s+Español)?\s*$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s+\d+\s+Comentarios\s*$", "", t, flags=re.IGNORECASE)
    return " ".join(t.split()).strip()


def _extract_release_tag(text: str) -> str:
    m = re.search(
        r"\b(ElAmigos|GOG|RUNE|TENOKE|CODEX|SKIDROW|FLT|P2P|GoldBerg|DARKSiDERS|DODI|FitGirl|PROPHET|CPY|PLAZA|KaOs|Repack)\b",
        str(text or ""),
        re.IGNORECASE,
    )
    return m.group(1) if m else ""


def _extract_size_text(text: str) -> str:
    m = re.search(r"(\d+(?:[.,]\d+)?\s*(?:GB|GiB|MB|MiB|TB))", str(text or ""), re.IGNORECASE)
    if not m:
        return ""
    val = m.group(1).upper().replace(",", ".")
    return re.sub(r"(\d)(GB|GIB|MB|MIB|TB)", r"\1 \2", val)


def _is_non_game_post_url(url: str) -> bool:
    low = (url or "").lower()
    if not is_gamezfull_url(url):
        return True
    parsed = urlparse(low)
    path = parsed.path.strip("/")
    if not path:
        return True
    bad_prefixes = (
        "category/",
        "tag/",
        "page/",
        "author/",
        "wp-",
        "news/",
        "video-galery/",
        "video-gallery/",
        "collection/",
        "clandlan/",
        "recomps",
        "ayuda",
        "terminos",
        "sitemap",
        "top-",
        "politica",
        "aviso-legal",
        "contacto",
        "como-descargar",
        "dmca",
        "privacidad",
        "exit.php",
    )
    if path in {"news", "collection", "clandlan", "recomps"}:
        return True
    return any(path.startswith(p) or f"/{p}" in f"/{path}" for p in bad_prefixes)


class _GamezfullSearchParser(HTMLParser):
    def __init__(self, base_url: str = GAMEZFULL_BASE) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.results: list[GamezfullSearchResult] = []
        self._in_card = False
        self._card_depth = 0
        self._card_tag = ""
        self._in_link = False
        self._link_is_title = False
        self._cur_href = ""
        self._title_link_buf: list[str] = []
        self._any_link_buf: list[str] = []
        self._cur_img_alt = ""
        self._cur_poster = ""
        self._cur_text_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls = attr_map.get("class", "").lower()
        t_low = tag.lower()

        if not self._in_card and t_low in {"article", "div", "li"} and (
            t_low == "article"
            or any(
                tok in cls
                for tok in ("gaming-card", "post-item", "post ", "item-game", "game-item", "entry", "search-item")
            )
        ):
            self._in_card = True
            self._card_tag = t_low
            self._card_depth = 1
            self._cur_href = ""
            self._title_link_buf = []
            self._any_link_buf = []
            self._cur_img_alt = ""
            self._cur_poster = ""
            self._cur_text_buf = []
            return

        if self._in_card:
            if t_low == self._card_tag:
                self._card_depth += 1
            if t_low == "a":
                href = urljoin(self.base_url, attr_map.get("href", "").strip())
                if href and not _is_non_game_post_url(href):
                    if not self._cur_href or "gaming-title" in cls:
                        self._cur_href = href
                    title_attr = attr_map.get("title", "").strip()
                    if "gaming-title" in cls:
                        self._link_is_title = True
                        if title_attr and not self._title_link_buf:
                            self._title_link_buf.append(title_attr)
                    else:
                        self._link_is_title = False
                        if title_attr and not self._any_link_buf:
                            self._any_link_buf.append(title_attr)
                    self._in_link = True
            elif t_low == "img":
                img_u = (
                    attr_map.get("data-lazy-src")
                    or attr_map.get("data-src")
                    or attr_map.get("data-original")
                    or attr_map.get("src")
                    or ""
                ).strip()
                if img_u and not img_u.startswith("data:") and not self._cur_poster:
                    self._cur_poster = urljoin(self.base_url, img_u)
                alt_u = attr_map.get("alt", "").strip()
                if alt_u and not self._cur_img_alt:
                    self._cur_img_alt = alt_u

    def handle_endtag(self, tag: str) -> None:
        t_low = tag.lower()
        if t_low == "a":
            self._in_link = False
            self._link_is_title = False
        if self._in_card and t_low == self._card_tag:
            self._card_depth -= 1
            if self._card_depth <= 0:
                self._flush_card()
                self._in_card = False

    def handle_data(self, data: str) -> None:
        if not self._in_card:
            return
        txt = " ".join(data.split())
        if not txt:
            return
        self._cur_text_buf.append(txt)
        if self._in_link:
            if self._link_is_title:
                self._title_link_buf.append(txt)
            else:
                self._any_link_buf.append(txt)

    def _flush_card(self) -> None:
        href = self._cur_href.strip()
        if not href or _is_non_game_post_url(href):
            return
        raw_title = (
            " ".join(self._title_link_buf).strip()
            or " ".join(self._any_link_buf).strip()
            or self._cur_img_alt.strip()
        )
        full_txt = " ".join(self._cur_text_buf).strip()
        title = _clean_gamezfull_title(raw_title or full_txt[:90])
        if not title:
            return
        self.results.append(
            GamezfullSearchResult(
                title=title,
                url=href,
                poster_url=self._cur_poster,
                size_text=_extract_size_text(full_txt),
                release_tag=_extract_release_tag(f"{raw_title} {full_txt}"),
                summary=full_txt[:180],
            )
        )


def parse_gamezfull_search_html(html_text: str) -> list[GamezfullSearchResult]:
    """Extrae lista limpia de resultados de búsqueda desde HTML de Gamezfull."""
    parser = _GamezfullSearchParser()
    parser.feed(html_text or "")
    parser.close()

    dedup: list[GamezfullSearchResult] = []
    seen_urls: set[str] = set()
    for item in parser.results:
        norm_u = item.url.rstrip("/").lower()
        if norm_u in seen_urls:
            continue
        seen_urls.add(norm_u)
        dedup.append(item)

    if dedup:
        return dedup

    # Respaldo acotado a zona principal de búsqueda si la plantilla cambia clases
    scope_m = re.search(
        r'<(?:main|div)[^>]+(?:id=["\'](?:search-results|main|primary)["\']|class=["\'][^"\']*(?:gaming-grid|search-results)[^"\']*["\'])[^>]*>(.*?)</main>',
        html_text or "",
        re.IGNORECASE | re.DOTALL,
    )
    fallback_html = scope_m.group(1) if scope_m else (html_text or "")
    fallback: list[GamezfullSearchResult] = []
    for m in re.finditer(
        r'<a[^>]+href=["\'](https?://(?:www\.)?gamezfull\.com/[^"\'#?]+/?)["\'][^>]*>(.*?)</a>',
        fallback_html,
        re.IGNORECASE | re.DOTALL,
    ):
        u = m.group(1).strip()
        t = _clean_gamezfull_title(m.group(2))
        if not t or len(t) < 3 or _is_non_game_post_url(u):
            continue
        nu = u.rstrip("/").lower()
        if nu in seen_urls:
            continue
        seen_urls.add(nu)
        fallback.append(GamezfullSearchResult(title=t, url=u))
    return fallback


async def search_gamezfull(query: str, *, limit: int = 0) -> list[GamezfullSearchResult]:
    """Busca juegos de PC en Gamezfull recorriendo todas las páginas disponibles."""
    clean_q = " ".join((query or "").split()).strip()
    if not clean_q:
        return []
    max_results = int(limit or 0)
    key = clean_q.lower()
    now = time.monotonic()
    cached = _SEARCH_CACHE.get(key)
    if cached and (now - cached[0]) < _SEARCH_TTL_SEC:
        return cached[1][:max_results] if max_results > 0 else list(cached[1])

    q_enc = quote_plus(clean_q)
    search_url = f"{GAMEZFULL_BASE}/?s={q_enc}"
    html_text = await _fetch_gamezfull_html(search_url)
    all_items = list(parse_gamezfull_search_html(html_text))

    pg_nums = [int(m) for m in re.findall(r"/page/(\d+)/?", html_text or "", re.IGNORECASE)]
    max_pg = min(max(pg_nums), 25) if pg_nums else 1
    if max_pg > 1 and (max_results <= 0 or len(all_items) < max_results):
        sem = asyncio.Semaphore(5)

        async def _fetch_pg(pg: int) -> str:
            async with sem:
                return await _fetch_gamezfull_html(f"{GAMEZFULL_BASE}/page/{pg}/?s={q_enc}")

        more_htmls = await asyncio.gather(*[_fetch_pg(pg) for pg in range(2, max_pg + 1)], return_exceptions=True)
        for doc in more_htmls:
            if isinstance(doc, str) and doc:
                all_items.extend(parse_gamezfull_search_html(doc))

    dedup: list[GamezfullSearchResult] = []
    seen_urls: set[str] = set()
    for it in all_items:
        nu = it.url.rstrip("/").lower()
        if nu not in seen_urls:
            seen_urls.add(nu)
            dedup.append(it)

    if len(_SEARCH_CACHE) >= _MAX_CACHE_ENTRIES:
        _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)))
    _SEARCH_CACHE[key] = (now, dedup)
    return dedup[:max_results] if max_results > 0 else dedup


def _normalize_provider_name(raw_host: str, context_text: str = "", url: str = "") -> str:
    h = (raw_host or "").lower().strip()
    if h == "gdrive":
        return "gdrive"
    if h == "transfer":
        return "transferit"
    if h:
        return h
    low = f"{context_text} {url}".lower()
    if url.lower().startswith("magnet:?") or url.lower().endswith(".torrent") or "torrent" in low:
        return "torrent"
    if "megaup" in low:
        return "megaup"
    if "mediafire" in low:
        return "mediafire"
    if "vikingfile" in low:
        return "vikingfile"
    if "mega" in low:
        return "mega"
    if "drive.google" in low or "google drive" in low or "gdrive" in low:
        return "gdrive"
    if "gofile" in low:
        return "gofile"
    if "buzzheavier" in low:
        return "buzzheavier"
    if "1fichier" in low:
        return "1fichier"
    if "pixeldrain" in low:
        return "pixeldrain"
    if "krakenfiles" in low:
        return "krakenfiles"
    if "rapidgator" in low:
        return "rapidgator"
    if "transfer.it" in low or "transfer.sh" in low:
        return "transferit"
    return "directo"


def _provider_display_label(provider: str) -> str:
    labels = {
        "torrent": "🧲 Torrent / Magnet",
        "mediafire": "🔥 MediaFire",
        "mega": "☁️ MEGA",
        "gdrive": "📁 Google Drive",
        "gofile": "⚡ GoFile",
        "buzzheavier": "🐝 Buzzheavier",
        "pixeldrain": "💧 Pixeldrain",
        "1fichier": "📦 1Fichier",
        "vikingfile": "🛡️ VikingFile",
        "krakenfiles": "🐙 Krakenfiles",
        "rapidgator": "🐊 Rapidgator",
        "megaup": "⬆️ MegaUp",
        "transferit": "🔁 Transfer.it",
        "directo": "🌐 Enlace Directo",
    }
    return labels.get(provider, f"🌐 {provider.title()}")


def _extract_meta_field(plain_text: str, labels: tuple[str, ...]) -> str:
    for lbl in labels:
        m = re.search(
            rf"(?:^|\n)\s*{re.escape(lbl)}\s*:\s*([^\n\r]{{1,120}})",
            plain_text,
            re.IGNORECASE,
        )
        if m:
            val = " ".join(m.group(1).split()).strip(" -–|")
            if val:
                return val
    return ""


def _is_supported_game_download_url(url: str) -> bool:
    u = (url or "").strip()
    if not u:
        return False
    low = u.lower()
    if low.startswith("magnet:?xt=urn:btih:"):
        return True
    if not u.startswith(("http://", "https://")):
        return False
    if is_gamezfull_url(u) or _is_paste_container_url(u):
        return False
    host = (urlparse(low).hostname or "").lower()
    skip_hosts = (
        "facebook.com", "twitter.com", "x.com", "instagram.com", "youtube.com",
        "youtu.be", "t.me", "telegram.me", "discord.gg", "discord.com",
        "steampowered.com", "store.steampowered.com", "epicgames.com",
        "store.rockstargames.com", "gog.com", "todo4pc.com",
        "fonts.googleapis.com", "gravatar.com", "wp.com", "w.org",
    )
    if any(host == sh or host.endswith("." + sh) for sh in skip_hosts):
        return False
    if low.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".css", ".js", ".svg", ".ico")):
        return False
    if low.endswith(".torrent"):
        return True
    if identify_file_host(u):
        return True
    if any(
        tok in host
        for tok in (
            "drive.google.com", "docs.google.com", "uptobox", "qiwi.gg", "vikingfile",
            "send.cm", "mixdrop", "filecrypt", "ouo.io",
        )
    ):
        return True
    return False


def _split_urls_from_blob(blob: str) -> list[str]:
    norm = re.sub(r"(?=(?:https?://|magnet:\?xt=))", "\n", str(blob or ""))
    out: list[str] = []
    for m in re.finditer(r'(?:https?://|magnet:\?xt=)[^\s<>"\'\)\]]+', norm, re.IGNORECASE):
        u = m.group(0).strip().rstrip(".,;")
        if u and u not in out:
            out.append(u)
    return out


def parse_paste_container_html(
    html_text: str,
    paste_url: str,
    context_hint: str = "",
) -> list[tuple[str, str]]:
    """Extrae enlaces y contexto por pestaña desde GratisPaste u otros contenedores paste."""
    raw = html_text or ""
    if not raw.strip():
        return []

    raw_links: list[tuple[str, str]] = []
    tab_titles: dict[str, str] = {}

    for m_tab in re.finditer(
        r'<(?:a|div|button|li)[^>]+(?:href|data-tab|data-target)=["\']#?(tab\d+)["\'][^>]*>(.*?)</(?:a|div|button|li)>',
        raw,
        re.IGNORECASE | re.DOTALL,
    ):
        tid = m_tab.group(1).strip().lower()
        t_lbl = _clean_text(m_tab.group(2))
        if tid and t_lbl and tid not in tab_titles:
            tab_titles[tid] = t_lbl[:64]

    tab_segments = re.split(r'(?=<div\b[^>]*\bid=["\']tab\d+["\'])', raw, flags=re.IGNORECASE)
    matched_tab_segment = False
    for seg in tab_segments:
        m_head = re.match(r'^<div\b([^>]*\bid=["\'](tab\d+)["\'][^>]*)>(.*)$', seg, re.IGNORECASE | re.DOTALL)
        if not m_head:
            continue
        matched_tab_segment = True
        attrs_s = m_head.group(1)
        tid = m_head.group(2).strip().lower()
        # Cortar antes de pie de página o scripts de cierre del sitio paste
        inner = re.split(r'<footer\b|<div[^>]+class=["\'][^"\']*(?:footer|sidebar|ads|share)[^"\']*["\']', m_head.group(3), maxsplit=1, flags=re.IGNORECASE)[0]
        tab_lbl = tab_titles.get(tid, "")
        if "gp-vip-locked" in inner.lower() or "backup accounts" in tab_lbl.lower():
            continue
        base_ctx = f"{context_hint} {tab_lbl}".strip()

        cur_host_lbl = ""
        # Captura pares de etiqueta inline + enlace (ej. <strong>Vikingfile</strong> <a href="...">)
        for m_tok in re.finditer(r"<(strong|b|a)\b([^>]*)>(.*?)</\1>", inner, re.IGNORECASE | re.DOTALL):
            tn = m_tok.group(1).lower()
            a_s = m_tok.group(2)
            in_t = _clean_text(m_tok.group(3))
            if tn in {"strong", "b"}:
                if in_t:
                    cur_host_lbl = in_t[:48]
                continue
            mh = re.search(r'href=["\']([^"\']+)["\']', a_s, re.IGNORECASE)
            if mh:
                u_val = _unwrap_gamezfull_exit_url(mh.group(1))
                ctx = f"{base_ctx} {cur_host_lbl} {in_t}".strip()
                raw_links.append((u_val, ctx))

        for m_b64 in re.finditer(r'data-gp-links=["\']([^"\']+)["\']', f"{attrs_s} {inner}", re.IGNORECASE):
            with contextlib.suppress(Exception):
                dec = base64.b64decode(m_b64.group(1).strip()).decode("utf-8", errors="replace")
                for u_b64 in _split_urls_from_blob(dec):
                    raw_links.append((_unwrap_gamezfull_exit_url(u_b64), base_ctx))

    # También capturar bloques data-gp-links sueltos si no hubo match exacto por id="tabN"
    if not matched_tab_segment:
        for m_b64_any in re.finditer(r'data-gp-links=["\']([^"\']+)["\']', raw, re.IGNORECASE):
            with contextlib.suppress(Exception):
                dec = base64.b64decode(m_b64_any.group(1).strip()).decode("utf-8", errors="replace")
                for u_b64 in _split_urls_from_blob(dec):
                    raw_links.append((_unwrap_gamezfull_exit_url(u_b64), context_hint))

    # Respaldo genérico para pastes simples (controlc, justpaste, pastebin)
    if not raw_links:
        body_m = re.search(
            r'<(?:div|pre|textarea|section)[^>]+(?:id|class)=["\'][^"\']*(?:paste|content|entry|code|text)[^"\']*["\'][^>]*>(.*)',
            raw,
            re.IGNORECASE | re.DOTALL,
        )
        scope_html = body_m.group(1) if body_m else raw
        for m_a in re.finditer(r'<a[^>]+href=["\']((?:https?://|magnet:\?xt=)[^"\']+)["\'][^>]*>(.*?)</a>', scope_html, re.IGNORECASE | re.DOTALL):
            u_a = _unwrap_gamezfull_exit_url(m_a.group(1))
            if u_a.rstrip("/") == paste_url.rstrip("/"):
                continue
            raw_links.append((u_a, f"{context_hint} {_clean_text(m_a.group(2))}".strip()))
        plain_scope = _html.unescape(re.sub(r"<[^>]+>", "\n", scope_html))
        for u_txt in _split_urls_from_blob(plain_scope):
            if u_txt.rstrip("/") != paste_url.rstrip("/"):
                raw_links.append((_unwrap_gamezfull_exit_url(u_txt), context_hint))

    return raw_links


def _group_download_links(
    raw_links: list[tuple[str, str]],
    default_size: str = "",
    default_release: str = "",
) -> list[GamezfullDownloadOption]:
    """Agrupa enlaces por servidor y modalidad (torrent, 1 link o multiparte)."""
    torrents: list[str] = []
    by_bucket: dict[tuple[str, str], list[str]] = {}
    url_ctx_map: dict[str, str] = {}

    for raw_u, ctx in raw_links:
        u = _unwrap_gamezfull_exit_url(raw_u)
        if not u or not _is_supported_game_download_url(u):
            continue
        prev_ctx = url_ctx_map.get(u, "")
        if len((ctx or "").strip()) > len(prev_ctx):
            url_ctx_map[u] = (ctx or "").strip()

    explicit_single_urls: set[str] = set()
    aux_by_provider: dict[str, list[str]] = {}

    for u, ctx in url_ctx_map.items():
        low_u = u.lower()
        low_ctx = ctx.lower()

        if low_u.startswith("magnet:?") or low_u.endswith(".torrent"):
            torrents.append(u)
            continue

        fhost = identify_file_host(u) or ("gdrive" if "drive.google.com" in low_u else "")
        prov = _normalize_provider_name(fhost, ctx, u)
        if prov == "directo" and not low_u.endswith((".rar", ".zip", ".7z", ".iso", ".exe", ".bin")):
            if not any(tok in low_ctx for tok in ("descargar", "parte", "part", "link", "mirror", "mega", "drive")):
                continue

        decoded_u = unquote(low_u)
        is_explicit_single = bool(
            "1 link" in low_ctx or "un link" in low_ctx or "solo link" in low_ctx
        )
        if is_explicit_single:
            explicit_single_urls.add(u)

        is_part = bool(
            re.search(
                r"(?:part|parte)[._\s-]*0*\d+|(?:\.part0*\d+|\.r\d{2}|\.z\d{2}|\.\d{3})(?:$|/file|\?)",
                f"{low_ctx} {decoded_u}",
                re.IGNORECASE,
            )
        )
        is_aux_file = bool(
            re.search(
                r"(?:^|[/\W_])(crack|crackfix|fix|parche|patch|trainer|update|updates|hotfix|actualizaci[oó]n|dlc)(?:$|[/\W_])",
                f"{decoded_u} {low_ctx}",
                re.IGNORECASE,
            )
            and not is_part
        )

        if is_aux_file:
            aux_by_provider.setdefault(prov, []).append(u)
            continue

        if is_explicit_single and not is_part:
            mode = "single"
        elif is_part or "partes" in low_ctx or "por partes" in low_ctx:
            mode = "multipart"
        else:
            mode = "single"

        by_bucket.setdefault((prov, mode), []).append(u)

    # Adjuntar archivos auxiliares (ej. Crack+by+... en pestaña multiparte) al paquete multiparte
    # del mismo servidor si existe, o como entrada auxiliar explícita para no simular un "1 Link" completo.
    aux_single_entries: dict[str, list[str]] = {}
    for aux_prov, aux_urls in aux_by_provider.items():
        if (aux_prov, "multipart") in by_bucket:
            by_bucket[(aux_prov, "multipart")].extend(aux_urls)
        elif (aux_prov, "single") in by_bucket and len(by_bucket[(aux_prov, "single")]) >= 2:
            by_bucket[(aux_prov, "single")].extend(aux_urls)
        else:
            aux_single_entries[aux_prov] = aux_urls

    options: list[GamezfullDownloadOption] = []

    prio_order = {
        "mediafire": 1,
        "gofile": 2,
        "buzzheavier": 3,
        "mega": 4,
        "gdrive": 5,
        "pixeldrain": 6,
        "megaup": 7,
        "transferit": 8,
        "vikingfile": 9,
        "krakenfiles": 10,
        "1fichier": 11,
        "directo": 12,
        "rapidgator": 13,
    }
    sorted_keys = sorted(
        by_bucket.keys(),
        key=lambda k: (prio_order.get(k[0], 99), 0 if k[1] == "single" else 1, len(by_bucket[k])),
    )
    for prov, mode in sorted_keys:
        urls = by_bucket[(prov, mode)]
        if len(urls) > 1 and mode == "single":
            part_hits = sum(
                1 for u in urls if re.search(r"part0*\d+|\.\d{3}(?:$|/file|\?)", unquote(u), re.IGNORECASE)
            )
            has_explicit_single = any(u in explicit_single_urls for u in urls)
            # En MEGA/Google Drive las URLs no incluyen '.part01' en la ruta; si vienen varias
            # dentro de una pestaña normal (no "1 Link"), representan las partes del juego.
            if part_hits >= 2 or (not has_explicit_single and prov in {"mega", "gdrive"}):
                eff_kind = "multipart"
            else:
                eff_kind = "single"
        else:
            eff_kind = "multipart" if len(urls) > 1 and mode == "multipart" else "single"

        if eff_kind == "multipart" and len(urls) > 1:
            def _part_sort_key(item: tuple[int, str]) -> tuple[int, int, int]:
                orig_idx, u_str = item
                dec = unquote(u_str)
                m_pn = re.search(
                    r"(?:part|parte)[._\s-]*0*(\d+)|\.0*(\d{2,3})(?:$|/file|\?)|\.r(\d{2})(?:$|/file|\?)|\.z(\d{2})(?:$|/file|\?)",
                    dec,
                    re.IGNORECASE,
                )
                if m_pn:
                    for g in m_pn.groups():
                        if g is not None and g.isdigit():
                            return (0, int(g), orig_idx)
                if re.search(r"(?:^|[/\W_])(crack|fix|parche|patch|trainer)(?:$|[/\W_])", dec, re.IGNORECASE):
                    return (1, 999999, orig_idx)
                return (0, 999999, orig_idx)

            urls = [u for _, u in sorted(enumerate(urls), key=_part_sort_key)]

        if eff_kind == "single" and len(urls) > 1:
            for idx_s, single_u in enumerate(urls[:3], 1):
                suffix = f" #{idx_s}" if len(urls) > 1 else ""
                oid = hashlib.sha1(single_u.encode("utf-8", "ignore")).hexdigest()[:8]
                options.append(
                    GamezfullDownloadOption(
                        option_id=oid,
                        provider=prov,
                        label=f"{_provider_display_label(prov)} · 1 Link{suffix}",
                        kind="single",
                        urls=[single_u],
                        part_count=1,
                        size_text=default_size,
                        release_tag=default_release,
                    )
                )
        else:
            cnt = len(urls)
            oid = hashlib.sha1("|".join(urls[:3]).encode("utf-8", "ignore")).hexdigest()[:8]
            mode_lbl = f"{cnt} partes" if cnt > 1 else "1 Link"
            options.append(
                GamezfullDownloadOption(
                    option_id=oid,
                    provider=prov,
                    label=f"{_provider_display_label(prov)} · {mode_lbl}",
                    kind=eff_kind,
                    urls=urls,
                    part_count=cnt,
                    size_text=default_size,
                    release_tag=default_release,
                )
            )

    for aux_prov, aux_urls in aux_single_entries.items():
        for aux_u in aux_urls[:2]:
            oid = hashlib.sha1(aux_u.encode("utf-8", "ignore")).hexdigest()[:8]
            options.append(
                GamezfullDownloadOption(
                    option_id=oid,
                    provider=aux_prov,
                    label=f"{_provider_display_label(aux_prov)} · Update / Crack",
                    kind="single",
                    urls=[aux_u],
                    part_count=1,
                    size_text="",
                    release_tag=default_release,
                )
            )
    return options


def _extract_gamebox_metadata(body_html: str) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "box_title": "",
        "genres": [],
        "languages": [],
        "size_text": "",
        "platform": "",
    }
    m_gb = re.search(
        r'<div[^>]+class=["\'][^"\']*gameboxinfo[^"\']*["\'][^>]*>(.*?)</table>',
        body_html,
        re.IGNORECASE | re.DOTALL,
    )
    if not m_gb:
        return meta
    box = m_gb.group(1)

    m_t = re.search(
        r"T[íi]tulo\s*:.*?</td>\s*<td[^>]*>(.*?)</td>",
        box,
        re.IGNORECASE | re.DOTALL,
    )
    if m_t:
        meta["box_title"] = _clean_text(m_t.group(1))

    m_g = re.search(
        r"G[ée]nero\s*:.*?</td>\s*<td[^>]*>(.*?)</td>",
        box,
        re.IGNORECASE | re.DOTALL,
    )
    if m_g:
        g_cell = m_g.group(1)
        badges = [_clean_text(x) for x in re.findall(r'<span[^>]+class=["\'][^"\']*gf-badge[^"\']*["\'][^>]*>(.*?)</span>', g_cell, re.I | re.S)]
        badges = [b for b in badges if b and b.lower() not in {"juegos pc", "pc"}]
        if not badges:
            badges = [x.strip() for x in re.split(r"[,/|›]+", _clean_text(g_cell)) if x.strip() and x.strip().lower() not in {"juegos pc", "pc"}]
        meta["genres"] = badges[:5]

    m_lang = re.search(
        r'<td[^>]+class=["\'][^"\']*imgtextos[^"\']*["\'][^>]*>(.*?)</td>',
        box,
        re.IGNORECASE | re.DOTALL,
    )
    if m_lang:
        alts = [_html.unescape(a).strip() for a in re.findall(r'alt=["\']([^"\']+)["\']', m_lang.group(1), re.IGNORECASE)]
        seen_l: list[str] = []
        for a in alts:
            if a and a.lower() not in {x.lower() for x in seen_l}:
                seen_l.append(a)
        meta["languages"] = seen_l[:6]

    m_sz = re.search(
        r"Tama[ñn]o(?:\s*/\s*Formato)?\s*:.*?</td>\s*<td[^>]*>(.*?)</td>",
        box,
        re.IGNORECASE | re.DOTALL,
    )
    if m_sz:
        meta["size_text"] = _extract_size_text(_clean_text(m_sz.group(1)))

    m_plat = re.search(
        r"Plataforma\s*:.*?</td>\s*<td[^>]*>(.*?)</td>",
        box,
        re.IGNORECASE | re.DOTALL,
    )
    if m_plat:
        meta["platform"] = _clean_text(m_plat.group(1))

    return meta


def parse_gamezfull_post_html(html_text: str, url: str) -> GamezfullPost:
    """Extrae ficha detallada, contraseñas, pastes externos y enlaces de un post de Gamezfull."""
    raw = html_text or ""

    # Título
    title = ""
    for pat in (
        r"<h1[^>]*>(.*?)</h1>",
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        r"<title[^>]*>(.*?)</title>",
    ):
        m_t = re.search(pat, raw, re.IGNORECASE | re.DOTALL)
        if m_t:
            cand = _clean_gamezfull_title(m_t.group(1))
            if cand:
                title = cand
                break
    if not title:
        title = "Juego PC"

    # Carátula
    poster_url = ""
    for pat_p in (
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<img[^>]+class=["\'][^"\']*imgcover[^"\']*["\'][^>]+(?:data-lazy-src|data-src|src)=["\']([^"\']+)["\']',
        r'<div[^>]+class=["\'][^"\']*(?:post-thumbnail|cover|caratula|poster)[^"\']*["\'][^>]*>.*?<img[^>]+(?:data-lazy-src|data-src|src)=["\']([^"\']+)["\']',
        r'<img[^>]+class=["\'][^"\']*(?:wp-post-image|attachment-)[^"\']*["\'][^>]+(?:data-lazy-src|data-src|src)=["\']([^"\']+)["\']',
    ):
        m_p = re.search(pat_p, raw, re.IGNORECASE | re.DOTALL)
        if m_p:
            cand_p = urljoin(url, _html.unescape(m_p.group(1).strip()))
            if cand_p.startswith(("http://", "https://")) and not cand_p.startswith("data:") and "icon-buy" not in cand_p.lower():
                poster_url = cand_p
                break

    # Cuerpo principal de contenido para metadata y enlaces
    body_match = re.search(
        r'<div[^>]+(?:id=["\'](?:contenido-principal|contenido)["\']|class=["\'][^"\']*(?:entry-content|post-content|single-content|contenido)[^"\']*["\'])[^>]*>(.*)',
        raw,
        re.IGNORECASE | re.DOTALL,
    )
    body_html = body_match.group(1) if body_match else raw
    # Cortar sección de utilidades (todo4pc) y comentarios posteriores al post
    body_html = re.split(
        r'<(?:div|section|footer)[^>]+(?:id|class)=["\'][^"\']*(?:programasuti|comments|related|yarpp|sidebar|footer)[^"\']*["\']',
        body_html,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    body_html = re.sub(
        r'<div[^>]+class=["\'][^"\']*botonesads[^"\']*["\'][^>]*>.*?</div>',
        "",
        body_html,
        flags=re.IGNORECASE | re.DOTALL,
    )

    box_meta = _extract_gamebox_metadata(body_html)

    plain = re.sub(r"<(?:br|/?p|/?div|/?li|/?tr|/?h[1-6])[^>]*>", "\n", body_html, flags=re.IGNORECASE)
    plain = _html.unescape(re.sub(r"<[^>]+>", " ", plain))
    plain = "\n".join(" ".join(ln.split()) for ln in plain.splitlines() if ln.strip())

    size_text = box_meta["size_text"] or _extract_size_text(_extract_meta_field(plain, ("Tamaño", "Tamaño / Formato", "Peso", "Size")) or plain)
    release_tag = _extract_release_tag(f"{box_meta['box_title']}\n{title}\n{plain[:2000]}")
    if box_meta["languages"]:
        languages = box_meta["languages"]
    else:
        lang_raw = _extract_meta_field(plain, ("Idioma", "Idiomas / Sub", "Idiomas", "Voces", "Textos", "Language"))
        languages = [x.strip() for x in re.split(r"[,/|]+", lang_raw) if x.strip()][:5] if lang_raw else []
    if box_meta["genres"]:
        genres = box_meta["genres"]
    else:
        genre_raw = _extract_meta_field(plain, ("Género", "Genero", "Géneros", "Genre"))
        genres = [x.strip() for x in re.split(r"[,/|]+", genre_raw) if x.strip()][:5] if genre_raw else []
    platform = box_meta["platform"] or _extract_meta_field(plain, ("Plataforma", "Platform")) or "PC"

    # Sinopsis resumida
    overview = ""
    for para in plain.splitlines():
        if len(para) >= 65 and not re.match(
            r"^(?:Título|Peso|Tamaño|Idioma|Idiomas|Doblaje|Género|Plataforma|Lanzamiento|Fecha|Requisitos|SO|Procesador|Memoria|Gráficos|Contraseña|Descargar|Comprar Juego|Requiere un procesador)\b",
            para,
            re.IGNORECASE,
        ):
            overview = para[:280]
            break

    # Requisitos mínimos resumidos
    req_parts: list[str] = []
    for lbl in ("SO", "OS", "Procesador", "CPU", "Memoria", "RAM", "Gráficos", "GPU", "Almacenamiento"):
        val = _extract_meta_field(plain, (lbl,))
        if val:
            req_parts.append(f"{lbl}: {val[:52]}")
        if len(req_parts) >= 4:
            break
    requirements = " · ".join(req_parts)

    # Contraseñas RAR (incluyendo <span id="enlace">...</span> de Gamezfull)
    _ui_pw_noise = {
        "copiar", "copy", "mostrar", "ver", "enlace", "click", "haz clic",
        "copiar contraseña", "copiar contrasena", "ver contraseña", "ver contrasena",
        "mostrar contraseña", "mostrar contrasena", "contraseña", "contrasena",
        "password", "clave", "pass", "cargando", "loading", "none", "null", "n/a",
        "sin contraseña", "sin contrasena", "ninguna",
    }
    passwords: list[str] = []
    m_pw_span = re.search(r'<span[^>]+id=["\']enlace["\'][^>]*>(.*?)</span>', body_html, re.IGNORECASE | re.DOTALL)
    if m_pw_span:
        pw_cand = _clean_text(m_pw_span.group(1)).strip("`\"'.,;()[]<>")
        low_pw = pw_cand.lower()
        if (
            pw_cand
            and 2 <= len(pw_cand) <= 64
            and not low_pw.startswith(("http://", "https://"))
            and low_pw not in _ui_pw_noise
            and len(pw_cand.split()) <= 2
        ):
            passwords.append(pw_cand)
    for pw in extract_archive_passwords_from_text(body_html):
        if pw.lower() not in {p.lower() for p in passwords}:
            passwords.append(pw)
    for def_pw in GAMEZFULL_DEFAULT_PASSWORDS:
        if def_pw.lower() not in {p.lower() for p in passwords}:
            passwords.append(def_pw)

    # Enlaces directos, magnet y exit.php?url= hacia pastes externos
    raw_links: list[tuple[str, str]] = []
    paste_urls: list[str] = []
    seen_pastes: set[str] = set()
    cur_section_hint = ""
    for m_tok in re.finditer(
        r'<(h[1-6]|legend|strong|b|a)\b([^>]*)>(.*?)</\1>',
        body_html,
        re.IGNORECASE | re.DOTALL,
    ):
        tag_n = m_tok.group(1).lower()
        attrs_s = m_tok.group(2)
        inner_t = _clean_text(m_tok.group(3))
        if tag_n in {"h1", "h2", "h3", "h4", "h5", "h6", "legend", "strong", "b"}:
            if any(
                k in inner_t.lower()
                for k in (
                    "mega", "mediafire", "drive", "torrent", "gofile", "buzzheavier",
                    "1fichier", "vikingfile", "link", "parte", "elamigos", "gog", "update", "versión", "version",
                )
            ):
                cur_section_hint = inner_t[:80]
            continue
        m_href = re.search(r'href=["\']([^"\']+)["\']', attrs_s, re.IGNORECASE)
        if m_href:
            href_raw = _html.unescape(m_href.group(1).strip())
            href_val = _unwrap_gamezfull_exit_url(href_raw)
            ctx = f"{cur_section_hint} {inner_t}".strip()
            if _is_paste_container_url(href_val):
                p_norm = href_val.strip()
                if p_norm not in seen_pastes:
                    seen_pastes.add(p_norm)
                    paste_urls.append(p_norm)
            else:
                raw_links.append((href_val, ctx))

    # Capturar href / magnet simples fuera de etiquetas anidadas complejas
    for m_a in re.finditer(r'href=["\']((?:https?://|magnet:\?xt=)[^"\']+)["\']', body_html, re.IGNORECASE):
        u_unwrapped = _unwrap_gamezfull_exit_url(m_a.group(1))
        if _is_paste_container_url(u_unwrapped):
            if u_unwrapped not in seen_pastes:
                seen_pastes.add(u_unwrapped)
                paste_urls.append(u_unwrapped)
        else:
            raw_links.append((u_unwrapped, ""))

    options = _group_download_links(raw_links, default_size=size_text, default_release=release_tag)
    return GamezfullPost(
        title=title,
        url=url,
        poster_url=poster_url,
        overview=overview,
        genres=genres,
        languages=languages,
        size_text=size_text,
        release_tag=release_tag,
        platform=platform,
        requirements=requirements,
        passwords=passwords,
        downloads=options,
        paste_urls=paste_urls,
    )


async def fetch_gamezfull_post(url: str) -> GamezfullPost | None:
    """Descarga y parsea la ficha de un juego en Gamezfull (resolviendo GratisPaste en paralelo)."""
    clean_u = (url or "").strip()
    if not is_gamezfull_url(clean_u):
        return None
    key = clean_u.rstrip("/").lower()
    now = time.monotonic()
    cached = _POST_CACHE.get(key)
    if cached and (now - cached[0]) < _POST_TTL_SEC:
        return cached[1]

    html_text = await _fetch_gamezfull_html(clean_u)
    post = parse_gamezfull_post_html(html_text, clean_u)

    if post.paste_urls:
        async def _load_paste(p_url: str) -> tuple[list[tuple[str, str]], list[str]]:
            try:
                p_html = await _fetch_external_paste_html(p_url, referer=clean_u, timeout_sec=16.0)
                return (
                    parse_paste_container_html(p_html, p_url),
                    extract_archive_passwords_from_text(p_html),
                )
            except Exception as exc:
                logger.debug("No se pudo resolver paste Gamezfull (%s): %s", p_url[:80], exc)
                return ([], [])

        paste_batches = await asyncio.gather(*(_load_paste(pu) for pu in post.paste_urls[:4]))
        merged_links: list[tuple[str, str]] = []
        paste_pws: list[str] = []
        for link_batch, pw_batch in paste_batches:
            merged_links.extend(link_batch)
            paste_pws.extend(pw_batch)
        if paste_pws:
            default_lower = {dp.lower() for dp in GAMEZFULL_DEFAULT_PASSWORDS}
            explicit_prev = [p for p in post.passwords if p.lower() not in default_lower]
            merged_pws: list[str] = []
            seen_pw_low: set[str] = set()
            for cand_pw in [*explicit_prev, *paste_pws, *GAMEZFULL_DEFAULT_PASSWORDS]:
                clean_pw = (cand_pw or "").strip()
                if clean_pw and clean_pw.lower() not in seen_pw_low:
                    seen_pw_low.add(clean_pw.lower())
                    merged_pws.append(clean_pw)
            post.passwords = merged_pws
        # Añadir enlaces directos ya presentes en la ficha como respaldo
        for opt in post.downloads:
            for existing_u in opt.urls:
                merged_links.append((existing_u, opt.label))
        resolved_opts = _group_download_links(
            merged_links,
            default_size=post.size_text,
            default_release=post.release_tag,
        )
        if resolved_opts:
            post.downloads = resolved_opts

    if len(_POST_CACHE) >= _MAX_CACHE_ENTRIES:
        _POST_CACHE.pop(next(iter(_POST_CACHE)))
    _POST_CACHE[key] = (now, post)
    return post
