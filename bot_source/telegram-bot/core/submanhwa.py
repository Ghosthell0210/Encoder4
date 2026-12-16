"""Cliente, buscador, extractor de capítulos y empaquetador CBZ/ZIP para SubManhwa (submanhwa.com)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass, field
import html as html_lib
import logging
from pathlib import Path
import random
import re
import time
from typing import Any
from urllib.parse import quote_plus, unquote, urljoin, urlparse
import weakref
from xml.sax.saxutils import escape as xml_escape
import zipfile

from html.parser import HTMLParser

import aiohttp

from core import net_guard
from core.ffmpeg_bootstrap import (
    build_disk_safe_env,
    find_missing_shared_libs,
    find_playwright_chromium_executable,
    has_curl_cffi,
)
from core.web_sniffer import _validate_external_url, is_playwright_available

logger = logging.getLogger("hydrocompress.submanhwa")

SUBMANHWA_BASE = "https://submanhwa.com"
SUBMANHWA_HOSTS: frozenset[str] = frozenset({"submanhwa.com", "www.submanhwa.com"})

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CF_CHALLENGE_MARKERS = (
    "just a moment...",
    "cf-browser-verification",
    "cf_chl_opt",
    "challenge-platform",
    "enable javascript and cookies to continue",
    "checking your browser before accessing",
    "attention required! | cloudflare",
)

_NON_MANGA_PATH_PREFIXES = (
    "/wp-",
    "/category/",
    "/tag/",
    "/author/",
    "/manga-genre/",
    "/manga-tag/",
    "/genero/",
    "/biblioteca",
    "/page/",
    "/feed",
    "/comments",
    "/login",
    "/register",
    "/contact",
    "/dmca",
    "/privacy",
    "/terms",
)

_NON_PAGE_IMG_TOKENS = (
    "logo",
    "avatar",
    "favicon",
    "spinner",
    "loading",
    "loader",
    "banner",
    "ads/",
    "advert",
    "discord",
    "paypal",
    "kofi",
    "ko-fi",
    "patreon",
    "/themes/",
    "gravatar.com",
    "emoji",
)

_SEARCH_CACHE: dict[str, tuple[float, list[SubmanhwaSearchResult]]] = {}
_MANGA_CACHE: dict[str, tuple[float, SubmanhwaManga]] = {}
_SEARCH_TTL_SEC = 180.0
_MANGA_TTL_SEC = 450.0
_MAX_CACHE_ENTRIES = 64

_SHARED_CURL_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()
_SHARED_AIOHTTP_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)


@dataclass(slots=True)
class SubmanhwaSearchResult:
    """Resultado de búsqueda de una obra en SubManhwa."""

    title: str
    url: str
    slug: str = ""
    poster_url: str = ""
    latest_chapter: str = ""
    status: str = ""
    rating: str = ""
    genres: list[str] = field(default_factory=list)
    source_site: str = "submanhwa"


@dataclass(slots=True)
class SubmanhwaChapter:
    """Entrada individual de un capítulo en SubManhwa."""

    index: int
    label: str
    url: str
    chapter_num: float | None = None
    title: str = ""
    release_date: str = ""


@dataclass(slots=True)
class SubmanhwaManga:
    """Ficha completa de una serie/manhwa en SubManhwa con sus capítulos ordenados."""

    title: str
    url: str
    slug: str = ""
    poster_url: str = ""
    overview: str = ""
    status: str = ""
    author: str = ""
    rating: str = ""
    genres: list[str] = field(default_factory=list)
    chapters: list[SubmanhwaChapter] = field(default_factory=list)
    source_site: str = "submanhwa"


@dataclass(slots=True)
class SubmanhwaChapterImages:
    """Lista ordenada de páginas de imagen extraídas de un capítulo."""

    manga_title: str
    manga_url: str
    chapter_label: str
    chapter_url: str
    chapter_num: float | None = None
    images: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SubmanhwaPackResult:
    """Resultado de empaquetado de capítulos en CBZ o ZIP de CBZs."""

    output_path: Path
    mode: str  # "single_cbz" | "zip_pack"
    chapters_packed: int
    total_pages: int
    total_bytes: int
    cbz_names: list[str] = field(default_factory=list)
    skipped_chapters: list[str] = field(default_factory=list)


def clear_submanhwa_cache() -> None:
    _SEARCH_CACHE.clear()
    _MANGA_CACHE.clear()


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


def is_submanhwa_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if host not in SUBMANHWA_HOSTS:
        return False
    path = (parsed.path or "").lower().rstrip("/")
    if not path and "?s=" not in clean.lower():
        return False
    return True


def is_submanhwa_chapter_url(url: str) -> bool:
    if not is_submanhwa_url(url):
        return False
    path = (urlparse(url).path or "").lower().strip("/")
    parts = [p for p in path.split("/") if p]
    if not parts:
        return False
    if len(parts) >= 3 and parts[0] in {"serie", "manga", "webtoon", "manhwa", "comic"}:
        return True
    last = parts[-1]
    return bool(re.search(r"(?:capitulo|cap|chapter|ch|episodio|ep)[-_]?\d+", last, re.IGNORECASE))


def is_submanhwa_series_url(url: str) -> bool:
    if not is_submanhwa_url(url):
        return False
    if is_submanhwa_chapter_url(url):
        return False
    path = (urlparse(url).path or "").lower().strip("/")
    if not path:
        return False
    low_p = f"/{path}/"
    if any(low_p.startswith(pref) or pref in low_p for pref in _NON_MANGA_PATH_PREFIXES):
        return False
    parts = [p for p in path.split("/") if p]
    return len(parts) >= 2 and parts[0] in {"serie", "manga", "webtoon", "manhwa", "comic"}


def _clean_text(raw: str) -> str:
    txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    return " ".join(txt.split()).strip()


def _clean_manga_title(raw: str) -> str:
    t = _clean_text(raw)
    t = re.sub(r"\s*[-–|·]\s*Sub\s*Manhwa.*$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"^\s*Leer\s+(?:Manhwa|Manga|Webtoon|Comic)\s+", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s+(?:Online\s+)?Sub\s+Español\s*$", "", t, flags=re.IGNORECASE)
    return " ".join(t.split()).strip()


def _extract_slug_from_url(url: str) -> str:
    parts = [p for p in (urlparse(url).path or "").strip("/").split("/") if p]
    if len(parts) >= 2 and parts[0].lower() in {"serie", "manga", "webtoon", "manhwa", "comic"}:
        return parts[1]
    return parts[-1] if parts else ""


def _abs_url(raw_url: str, base_url: str = SUBMANHWA_BASE) -> str:
    clean = html_lib.unescape((raw_url or "").strip())
    if not clean or clean.startswith(("data:", "javascript:", "mailto:", "#")):
        return ""
    if clean.startswith("//"):
        return f"https:{clean}"
    return urljoin(base_url, clean)


def _best_img_url(tag: Any, base_url: str = SUBMANHWA_BASE) -> str:
    if tag is None:
        return ""
    for attr in ("data-src", "data-lazy-src", "data-cfsrc", "data-original", "data-bg", "src"):
        val = str(tag.get(attr) or "").strip()
        if not val or val.startswith("data:image"):
            continue
        resolved = _abs_url(val, base_url)
        if resolved:
            return resolved
    for attr in ("data-srcset", "srcset"):
        raw_ss = str(tag.get(attr) or "").strip()
        if raw_ss:
            first = raw_ss.split(",")[0].strip().split()[0]
            resolved = _abs_url(first, base_url)
            if resolved:
                return resolved
    return ""


def _parse_chapter_number(label: str, url: str = "") -> float | None:
    """Extrae el número de capítulo (incluyendo decimales como 12.5 o 10.1)."""
    for candidate in (label, unquote(urlparse(url).path.strip("/").rsplit("/", 1)[-1]) if url else ""):
        txt = _clean_text(candidate)
        if not txt:
            continue
        m = re.search(
            r"(?:cap(?:[íi]tulo)?|chapter|ch|ep(?:isodio)?)[.\s_-]*#?\s*(\d+(?:[.,]\d+)?)",
            txt,
            re.IGNORECASE,
        )
        if m:
            try:
                return float(m.group(1).replace(",", "."))
            except ValueError:
                pass
        m2 = re.match(r"^\s*#?\s*(\d+(?:[.,]\d+)?)\b", txt)
        if m2:
            try:
                return float(m2.group(1).replace(",", "."))
            except ValueError:
                pass
    return None


def format_chapter_num_tag(num: float | None, fallback_idx: int) -> str:
    """Formatea un número de capítulo para nombres de archivo ordenables (ej. 001, 012.5)."""
    if num is None:
        return f"{fallback_idx:03d}"
    if abs(num - round(num)) < 1e-6:
        return f"{int(round(num)):03d}"
    whole = int(num)
    frac = f"{num:.4f}".rstrip("0").split(".", 1)[1]
    return f"{whole:03d}.{frac}"


def _sanitize_filename_part(raw: str, max_len: int = 72, fallback: str = "Manga") -> str:
    clean = re.sub(r"[®™©]+", "", str(raw or ""))
    clean = re.sub(r"[:/\\|*?\"<>]+", " ", clean)
    clean = "".join(c if c.isalnum() or c in " -_.()[]" else " " for c in clean)
    clean = re.sub(r"\s+", " ", clean).strip(" ._")
    if not clean:
        clean = fallback
    return clean[:max_len].strip(" ._") or fallback


def build_cbz_filename(manga_title: str, chapter_label: str, chapter_num: float | None = None, index: int = 1) -> str:
    """Construye un nombre de archivo .cbz limpio y ordenable."""
    m_clean = _sanitize_filename_part(manga_title, max_len=64, fallback="Manga")
    tag = format_chapter_num_tag(chapter_num, index)
    if chapter_num is None and chapter_label:
        lbl_clean = _sanitize_filename_part(chapter_label, max_len=28, fallback=f"Cap {tag}")
        return f"{m_clean} - {lbl_clean}.cbz"
    return f"{m_clean} - Cap {tag}.cbz"


def build_manga_zip_filename(manga_title: str, selection_label: str = "Completo") -> str:
    """Construye un nombre de archivo .zip limpio para lotes de capítulos .cbz."""
    m_clean = _sanitize_filename_part(manga_title, max_len=64, fallback="Manga")
    sel_clean = _sanitize_filename_part(selection_label, max_len=32, fallback="Completo")
    return f"{m_clean} [{sel_clean}].zip"


def detect_image_extension(data: bytes, url: str = "", content_type: str = "") -> str | None:
    """Verifica firma binaria real de imagen y devuelve extensión segura (rechaza HTML o basura)."""
    if not data or len(data) < 32:
        return None
    low_head = data[:128].lstrip().lower()
    if low_head.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<?xml", b"{")):
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"BM"):
        return ".bmp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and any(t in data[8:16] for t in (b"avif", b"avis", b"heic")):
        return ".avif"
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype.startswith("image/"):
        sub = ctype.split("/", 1)[1]
        if sub in {"jpeg", "jpg"}:
            return ".jpg"
        if sub in {"png", "webp", "gif", "bmp", "avif"}:
            return f".{sub}"
    path_ext = Path(unquote(urlparse(url).path)).suffix.lower() if url else ""
    if path_ext in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}:
        if ctype and not ctype.startswith(("image/", "application/octet-stream")):
            return None
        return ".jpg" if path_ext == ".jpeg" else path_ext
    return None


def _is_cf_challenge(status: int, html_text: str) -> bool:
    low = (html_text or "").lower()
    if any(mk in low for mk in _CF_CHALLENGE_MARKERS):
        return True
    if status in {403, 429, 503} and len(low.strip()) < 3500:
        return True
    return False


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

    sess = AsyncSession(impersonate="chrome124", timeout=22)
    _SHARED_CURL_SESSIONS[loop] = sess
    return sess


async def close_shared_submanhwa_sessions() -> None:
    for loop in list(_SHARED_AIOHTTP_SESSIONS.keys()):
        sess = _SHARED_AIOHTTP_SESSIONS.pop(loop, None)
        if sess is not None and not getattr(sess, "closed", True):
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión aiohttp de SubManhwa: %s", exc)
    for loop in list(_SHARED_CURL_SESSIONS.keys()):
        sess = _SHARED_CURL_SESSIONS.pop(loop, None)
        if sess is not None:
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión curl_cffi de SubManhwa: %s", exc)


async def _fetch_via_chromium_and_cookies(url: str, *, timeout_sec: float = 28.0) -> str:
    """Resuelve desafío Cloudflare con Playwright Chromium y guarda cookies en net_guard."""
    if not is_playwright_available():
        return ""
    base = _disk_base_dir()
    import os

    os.environ.update(build_disk_safe_env(base / "bin"))
    exe_path = find_playwright_chromium_executable(base)
    if exe_path and find_missing_shared_libs(exe_path):
        return ""

    from playwright.async_api import async_playwright  # type: ignore

    proxy_cfg = net_guard.playwright_proxy_config(net_guard.get_active_proxy(url))
    async with async_playwright() as p:
        launch_kw: dict[str, Any] = {
            "headless": True,
            "args": [
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        }
        if exe_path:
            launch_kw["executable_path"] = str(exe_path)
        if proxy_cfg:
            launch_kw["proxy"] = proxy_cfg
        browser = await p.chromium.launch(**launch_kw)
        try:
            ctx = await browser.new_context(user_agent=_UA, locale="es-ES")
            saved_cookies = net_guard.get_cookie_list_for_url(url)
            if saved_cookies:
                pw_cookies = []
                for ck in saved_cookies:
                    if ck.get("name") and ck.get("value") is not None:
                        pw_cookies.append({
                            "name": str(ck["name"]),
                            "value": str(ck["value"]),
                            "domain": str(ck.get("domain") or "submanhwa.com"),
                            "path": str(ck.get("path") or "/"),
                        })
                if pw_cookies:
                    try:
                        await ctx.add_cookies(pw_cookies)
                    except Exception as exc:
                        logger.warning("No se pudieron inyectar cookies en Playwright SubManhwa: %s", exc)

            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
            for _ in range(8):
                content = await page.content()
                if content and not _is_cf_challenge(200, content):
                    break
                await asyncio.sleep(1.5)
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception as exc:
                logger.warning("Espera networkidle Playwright SubManhwa expiró: %s", exc)
            final_html = await page.content()
            try:
                ck_list = await ctx.cookies()
                if ck_list:
                    net_guard.update_cookies(url, ck_list)
            except Exception as exc:
                logger.warning("No se pudieron leer cookies Playwright SubManhwa: %s", exc)
            return final_html or ""
        finally:
            try:
                await browser.close()
            except Exception as exc:
                logger.warning("Error cerrando navegador Playwright SubManhwa: %s", exc)


def _cookie_header(url: str) -> str:
    ck = net_guard.get_cookies_for_url(url)
    return "; ".join(f"{k}={v}" for k, v in ck.items() if k)


async def _fetch_submanhwa_html(
    url: str,
    *,
    referer: str = SUBMANHWA_BASE,
    timeout_sec: float = 20.0,
) -> str:
    safe_u = _validate_external_url(url)
    await net_guard.acquire_domain_slot(safe_u, min_delay_override=0.35)
    proxy_u = net_guard.get_active_proxy(safe_u)
    hdrs = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Referer": referer or SUBMANHWA_BASE,
    }
    ck_hdr = _cookie_header(safe_u)
    if ck_hdr:
        hdrs["Cookie"] = ck_hdr

    status_code = 0
    html_text = ""

    curl_sess = await _get_shared_curl_session()
    if curl_sess is not None:
        try:
            req_kw: dict[str, Any] = {
                "headers": hdrs,
                "timeout": timeout_sec,
                "allow_redirects": True,
            }
            if proxy_u:
                req_kw["proxy"] = proxy_u
            resp = await curl_sess.get(safe_u, **req_kw)
            status_code = int(getattr(resp, "status_code", 0) or 0)
            html_text = str(getattr(resp, "text", "") or "")
            if getattr(resp, "cookies", None):
                try:
                    net_guard.update_cookies(safe_u, dict(resp.cookies))
                except Exception as exc:
                    logger.warning("No se pudieron guardar cookies curl_cffi SubManhwa: %s", exc)
            if status_code == 200 and html_text and not _is_cf_challenge(status_code, html_text):
                net_guard.report_domain_success(safe_u)
                return html_text
        except Exception as exc:
            logger.debug("curl_cffi GET %s falló: %s", safe_u[:80], exc)

    shared_sess = await _get_shared_aiohttp_session()
    try:
        get_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
        if proxy_u:
            get_kw["proxy"] = proxy_u
        if shared_sess is not None:
            async with shared_sess.get(safe_u, **get_kw) as resp:
                status_code = resp.status
                html_text = (await resp.read()).decode("utf-8", errors="replace")
        else:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(safe_u, **get_kw) as resp:
                    status_code = resp.status
                    html_text = (await resp.read()).decode("utf-8", errors="replace")
        if status_code == 200 and html_text and not _is_cf_challenge(status_code, html_text):
            net_guard.report_domain_success(safe_u)
            return html_text
    except Exception as exc:
        logger.debug("aiohttp GET %s falló: %s", safe_u[:80], exc)

    if is_playwright_available():
        try:
            pw_html = await _fetch_via_chromium_and_cookies(safe_u, timeout_sec=min(30.0, timeout_sec + 10.0))
            if pw_html and not _is_cf_challenge(200, pw_html):
                net_guard.report_domain_success(safe_u)
                return pw_html
        except Exception as exc:
            logger.warning("Playwright SubManhwa falló (%s): %s", safe_u[:80], exc)

    if status_code in {403, 429, 503}:
        net_guard.report_domain_block(safe_u, status_code=status_code, reason="SubManhwa HTTP block")
        if proxy_u:
            net_guard.rotate_proxy(proxy_u, reason=f"HTTP {status_code}")

    if html_text and not _is_cf_challenge(status_code or 200, html_text):
        return html_text
    if status_code >= 400:
        raise RuntimeError(f"SubManhwa devolvió HTTP {status_code} (bloqueo o protección Cloudflare activa).")
    raise RuntimeError("No se pudo obtener respuesta válida de SubManhwa.")


async def _post_submanhwa_form(
    url: str,
    data: dict[str, str],
    *,
    referer: str = SUBMANHWA_BASE,
    timeout_sec: float = 16.0,
) -> str:
    safe_u = _validate_external_url(url)
    await net_guard.acquire_domain_slot(safe_u, min_delay_override=0.3)
    proxy_u = net_guard.get_active_proxy(safe_u)
    hdrs = {
        "User-Agent": _UA,
        "Accept": "*/*",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Referer": referer or SUBMANHWA_BASE,
        "X-Requested-With": "XMLHttpRequest",
    }
    ck_hdr = _cookie_header(safe_u)
    if ck_hdr:
        hdrs["Cookie"] = ck_hdr

    curl_sess = await _get_shared_curl_session()
    if curl_sess is not None:
        try:
            req_kw: dict[str, Any] = {
                "data": data,
                "headers": hdrs,
                "timeout": timeout_sec,
                "allow_redirects": True,
            }
            if proxy_u:
                req_kw["proxy"] = proxy_u
            resp = await curl_sess.post(safe_u, **req_kw)
            code = int(getattr(resp, "status_code", 0) or 0)
            txt = str(getattr(resp, "text", "") or "")
            if code == 200 and txt and not _is_cf_challenge(code, txt):
                return txt
        except Exception as exc:
            logger.debug("curl_cffi POST %s falló: %s", safe_u[:80], exc)

    shared_sess = await _get_shared_aiohttp_session()
    try:
        post_kw: dict[str, Any] = {"data": data, "headers": hdrs, "allow_redirects": True}
        if proxy_u:
            post_kw["proxy"] = proxy_u
        if shared_sess is not None:
            async with shared_sess.post(safe_u, **post_kw) as resp:
                if resp.status == 200:
                    txt = (await resp.read()).decode("utf-8", errors="replace")
                    if not _is_cf_challenge(resp.status, txt):
                        return txt
        else:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.post(safe_u, **post_kw) as resp:
                    if resp.status == 200:
                        txt = (await resp.read()).decode("utf-8", errors="replace")
                        if not _is_cf_challenge(resp.status, txt):
                            return txt
    except Exception as exc:
        logger.debug("aiohttp POST %s falló: %s", safe_u[:80], exc)
    return ""


async def _fetch_submanhwa_binary(
    url: str,
    *,
    referer: str = SUBMANHWA_BASE,
    timeout_sec: float = 25.0,
) -> tuple[bytes, str]:
    """Descarga bytes de imagen/portada validando que no sea un reto HTML Cloudflare."""
    safe_u = _validate_external_url(url)
    proxy_u = net_guard.get_active_proxy(safe_u)
    hdrs = {
        "User-Agent": _UA,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Referer": referer or SUBMANHWA_BASE,
    }
    ck_hdr = _cookie_header(safe_u) or _cookie_header(SUBMANHWA_BASE)
    if ck_hdr:
        hdrs["Cookie"] = ck_hdr

    curl_sess = await _get_shared_curl_session()
    if curl_sess is not None:
        try:
            req_kw: dict[str, Any] = {
                "headers": hdrs,
                "timeout": timeout_sec,
                "allow_redirects": True,
            }
            if proxy_u:
                req_kw["proxy"] = proxy_u
            resp = await curl_sess.get(safe_u, **req_kw)
            code = int(getattr(resp, "status_code", 0) or 0)
            content = bytes(getattr(resp, "content", b"") or b"")
            ctype = str((getattr(resp, "headers", {}) or {}).get("content-type") or "")
            if code < 400 and detect_image_extension(content, safe_u, ctype):
                return content, ctype
        except Exception as exc:
            logger.debug("curl_cffi bin %s falló: %s", safe_u[:80], exc)

    shared_sess = await _get_shared_aiohttp_session()
    get_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
    if proxy_u:
        get_kw["proxy"] = proxy_u
    try:
        if shared_sess is not None:
            async with shared_sess.get(safe_u, **get_kw) as resp:
                data = await resp.read()
                ctype = str(resp.headers.get("Content-Type") or "")
                if resp.status < 400 and detect_image_extension(data, safe_u, ctype):
                    return data, ctype
                if resp.status in {403, 503}:
                    raise RuntimeError(f"HTTP {resp.status} descargando imagen")
        else:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(safe_u, **get_kw) as resp:
                    data = await resp.read()
                    ctype = str(resp.headers.get("Content-Type") or "")
                    if resp.status < 400 and detect_image_extension(data, safe_u, ctype):
                        return data, ctype
                    if resp.status in {403, 503}:
                        raise RuntimeError(f"HTTP {resp.status} descargando imagen")
    except RuntimeError:
        raise
    except Exception as exc:
        logger.debug("aiohttp bin %s falló: %s", safe_u[:80], exc)
    raise RuntimeError(f"No se pudo descargar imagen válida desde {safe_u[:80]}")


async def download_submanhwa_poster(poster_url: str, dest_path: Path) -> Path | None:
    """Descarga la portada de un manga usando cookies/headers de SubManhwa."""
    clean_u = (poster_url or "").strip()
    if not clean_u.startswith(("http://", "https://")):
        return None
    try:
        data, ctype = await _fetch_submanhwa_binary(clean_u, referer=SUBMANHWA_BASE, timeout_sec=18.0)
        ext = detect_image_extension(data, clean_u, ctype)
        if not ext:
            return None
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(data)
        return dest_path
    except Exception as exc:
        logger.debug("No se pudo descargar portada SubManhwa (%s): %s", clean_u[:80], exc)
        return None


_VOID_HTML_TAGS: frozenset[str] = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

_SIMPLE_SEL_TOKEN_RE = re.compile(
    r"(\.[A-Za-z0-9_-]+|#[A-Za-z0-9_-]+|\[[^\[\]]+\]|[A-Za-z0-9_-]+)"
)


class _DOMNode:
    __slots__ = ("tag", "attrs", "classes", "children", "parent", "text_parts")

    def __init__(self, tag: str, attrs: dict[str, str], parent: _DOMNode | None = None) -> None:
        self.tag = tag.lower()
        self.attrs = attrs
        cls_raw = attrs.get("class") or ""
        self.classes: frozenset[str] = frozenset(cls_raw.split()) if cls_raw else frozenset()
        self.children: list[_DOMNode] = []
        self.parent = parent
        self.text_parts: list[str] = []

    def get(self, attr: str, default: Any = None) -> Any:
        return self.attrs.get(attr.lower(), default)

    def get_text(self, sep: str = "", strip: bool = False) -> str:
        buf: list[str] = []
        self._collect_text(buf)
        joined = sep.join(t for t in buf if t)
        if strip:
            return " ".join(joined.split()).strip()
        return joined

    def _collect_text(self, out: list[str]) -> None:
        for tp in self.text_parts:
            if tp:
                out.append(tp)
        for ch in self.children:
            ch._collect_text(out)

    def find_parent(self, tag_name: str) -> _DOMNode | None:
        target = tag_name.lower()
        cur = self.parent
        while cur is not None:
            if cur.tag == target:
                return cur
            cur = cur.parent
        return None

    def _matches_part(self, part: str) -> bool:
        tokens = _SIMPLE_SEL_TOKEN_RE.findall(part)
        if not tokens:
            return False
        for tok in tokens:
            if tok.startswith("."):
                if tok[1:] not in self.classes:
                    return False
            elif tok.startswith("#"):
                if self.attrs.get("id") != tok[1:]:
                    return False
            elif tok.startswith("[") and tok.endswith("]"):
                inner = tok[1:-1].strip()
                if "*=" in inner:
                    attr_k, val_raw = inner.split("*=", 1)
                    attr_val = self.attrs.get(attr_k.strip().lower(), "")
                    needle = val_raw.strip().strip("'\"")
                    if needle not in attr_val:
                        return False
                elif "=" in inner:
                    attr_k, val_raw = inner.split("=", 1)
                    attr_val = self.attrs.get(attr_k.strip().lower())
                    if attr_val is None or attr_val != val_raw.strip().strip("'\""):
                        return False
                else:
                    if inner.lower() not in self.attrs:
                        return False
            else:
                if self.tag != tok.lower():
                    return False
        return True

    def _matches_chain(self, parts: list[str]) -> bool:
        if not parts or not self._matches_part(parts[-1]):
            return False
        if len(parts) == 1:
            return True
        idx = len(parts) - 2
        cur = self.parent
        while cur is not None and idx >= 0:
            if cur._matches_part(parts[idx]):
                idx -= 1
            cur = cur.parent
        return idx < 0

    def _iter_descendants(self) -> list[_DOMNode]:
        out: list[_DOMNode] = []
        stack = list(reversed(self.children))
        while stack:
            node = stack.pop()
            out.append(node)
            if node.children:
                stack.extend(reversed(node.children))
        return out

    def select(self, selector: str) -> list[_DOMNode]:
        chains = [
            [p for p in alt.strip().split() if p]
            for alt in (selector or "").split(",")
            if alt.strip()
        ]
        if not chains:
            return []
        matched: list[_DOMNode] = []
        for node in self._iter_descendants():
            if any(node._matches_chain(chain) for chain in chains):
                matched.append(node)
        return matched

    def select_one(self, selector: str) -> _DOMNode | None:
        chains = [
            [p for p in alt.strip().split() if p]
            for alt in (selector or "").split(",")
            if alt.strip()
        ]
        if not chains:
            return None
        for node in self._iter_descendants():
            if any(node._matches_chain(chain) for chain in chains):
                return node
        return None


class _MiniDOMParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _DOMNode("document", {}, None)
        self.stack: list[_DOMNode] = [self.root]
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style"}:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        attr_map = {str(k).lower(): ("" if v is None else str(v)) for k, v in attrs}
        parent = self.stack[-1]
        node = _DOMNode(t, attr_map, parent)
        parent.children.append(node)
        if t not in _VOID_HTML_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style"} or self._skip_depth > 0:
            return
        attr_map = {str(k).lower(): ("" if v is None else str(v)) for k, v in attrs}
        parent = self.stack[-1]
        parent.children.append(_DOMNode(t, attr_map, parent))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style"}:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        for idx in range(len(self.stack) - 1, 0, -1):
            if self.stack[idx].tag == t:
                del self.stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self.stack[-1].text_parts.append(data)


def _parse_html_tree(html_text: str) -> _DOMNode:
    parser = _MiniDOMParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception as exc:
        logger.debug("Parseo HTML parcial en SubManhwa: %s", exc)
    return parser.root


def parse_submanhwa_search_html(html_text: str, *, base_url: str = SUBMANHWA_BASE) -> list[SubmanhwaSearchResult]:
    """Parsea una página de resultados de búsqueda Madara/WordPress de SubManhwa."""
    soup = _parse_html_tree(html_text)
    cards = soup.select(
        ".c-tabs-item__content, .page-item-detail, .manga__item, article.post, .bsx"
    )
    results: list[SubmanhwaSearchResult] = []
    seen: set[str] = set()

    for card in cards:
        title_link = (
            card.select_one(".post-title h3 a, .post-title h4 a, .post-title h2 a, .post-title a")
            or card.select_one("h3 a, h4 a, h2 a, .tt a")
            or card.select_one("a[href]")
        )
        if title_link is None:
            continue
        href = _abs_url(str(title_link.get("href") or ""), base_url)
        if not href or not is_submanhwa_url(href):
            continue
        norm_u = href.rstrip("/").lower()
        if norm_u in seen:
            continue

        raw_title = _clean_manga_title(
            title_link.get_text(" ", strip=True)
            or str(title_link.get("title") or "")
        )
        if not raw_title or len(raw_title) < 2:
            continue
        seen.add(norm_u)

        img_tag = card.select_one(".tab-thumb img, .item-thumb img, img")
        poster_url = _best_img_url(img_tag, base_url)

        latest_el = card.select_one(".latest-chap .chapter a, .latest-chap .chapter, .meta-item.latest-chap")
        latest_ch = _clean_text(latest_el.get_text(" ", strip=True)) if latest_el else ""

        status_el = card.select_one(".mg_status .summary-content, .post-status .summary-content")
        status_txt = _clean_text(status_el.get_text(" ", strip=True)) if status_el else ""

        rating_el = card.select_one(".score, .total_votes, .post-total-rating .score")
        rating_txt = _clean_text(rating_el.get_text(" ", strip=True)) if rating_el else ""

        genres = [
            _clean_text(g.get_text(" ", strip=True))
            for g in card.select(".mg_genres .summary-content a, .genres-content a")
            if _clean_text(g.get_text(" ", strip=True))
        ]

        results.append(
            SubmanhwaSearchResult(
                title=raw_title,
                url=href,
                slug=_extract_slug_from_url(href),
                poster_url=poster_url,
                latest_chapter=latest_ch,
                status=status_txt,
                rating=rating_txt,
                genres=genres,
            )
        )
    return results


def _has_next_search_page(html_text: str, current_page: int) -> bool:
    soup = _parse_html_tree(html_text)
    if soup.select_one("a.next.page-numbers, .wp-pagenavi a.nextpostslink, .nav-previous a, link[rel='next']"):
        return True
    next_marker = f"/page/{current_page + 1}/"
    for a in soup.select(".pagination a, .wp-pagenavi a, .nav-links a"):
        href = str(a.get("href") or "")
        if next_marker in href or f"paged={current_page + 1}" in href:
            return True
    return False


async def search_submanhwa(query: str, *, limit: int = 0) -> list[SubmanhwaSearchResult]:
    """Busca mangas/manhwas en SubManhwa recorriendo todas las páginas disponibles."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []

    cache_key = f"{clean_q.lower()}::{int(limit or 0)}"
    _prune_cache(_SEARCH_CACHE, _SEARCH_TTL_SEC)
    cached = _SEARCH_CACHE.get(cache_key)
    if cached is not None:
        return list(cached[1])

    q_enc = quote_plus(clean_q)
    max_results = int(limit or 0)
    all_results: list[SubmanhwaSearchResult] = []
    seen_urls: set[str] = set()

    for page_num in range(1, 26):
        if page_num == 1:
            search_url = f"{SUBMANHWA_BASE}/?s={q_enc}&post_type=wp-manga"
        else:
            search_url = f"{SUBMANHWA_BASE}/page/{page_num}/?s={q_enc}&post_type=wp-manga"

        try:
            html_text = await _fetch_submanhwa_html(search_url, referer=SUBMANHWA_BASE)
        except Exception as exc:
            if page_num == 1:
                logger.warning("Búsqueda en SubManhwa falló (%s): %s", clean_q, exc)
                break
            logger.debug("Paginación SubManhwa detenida en página %d: %s", page_num, exc)
            break

        page_items = parse_submanhwa_search_html(html_text, base_url=SUBMANHWA_BASE)
        if not page_items and page_num == 1:
            # Reintento sin filtro post_type por si el tema usa búsqueda WP general
            try:
                alt_html = await _fetch_submanhwa_html(f"{SUBMANHWA_BASE}/?s={q_enc}", referer=SUBMANHWA_BASE)
                page_items = parse_submanhwa_search_html(alt_html, base_url=SUBMANHWA_BASE)
                if page_items:
                    html_text = alt_html
            except Exception as alt_exc:
                logger.debug("Reintento búsqueda WP general SubManhwa falló (%s): %s", clean_q, alt_exc)

        added_here = 0
        for item in page_items:
            nu = item.url.rstrip("/").lower()
            if nu in seen_urls:
                continue
            seen_urls.add(nu)
            all_results.append(item)
            added_here += 1
            if max_results > 0 and len(all_results) >= max_results:
                _SEARCH_CACHE[cache_key] = (time.monotonic(), list(all_results))
                return all_results

        if added_here == 0 or not _has_next_search_page(html_text, page_num):
            break

    _SEARCH_CACHE[cache_key] = (time.monotonic(), list(all_results))
    return all_results


def _extract_chapters_from_soup(soup: _DOMNode, base_url: str) -> list[SubmanhwaChapter]:
    raw_links = soup.select(
        "li.wp-manga-chapter a, .listing-chapters_wrap li a, .version-chap li a, #chapterlist li a, .eplister li a"
    )
    entries: list[tuple[str, str, str]] = []
    seen_u: set[str] = set()

    for a in raw_links:
        href = _abs_url(str(a.get("href") or ""), base_url)
        if not href or not is_submanhwa_url(href):
            continue
        nu = href.rstrip("/").lower()
        if nu in seen_u:
            continue
        seen_u.add(nu)
        lbl = _clean_text(a.get_text(" ", strip=True) or str(a.get("title") or ""))
        if not lbl:
            lbl = _extract_slug_from_url(href) or "Capítulo"
        li_parent = a.find_parent("li")
        date_el = li_parent.select_one(".chapter-release-date, .chapterdate") if li_parent else None
        rel_date = _clean_text(date_el.get_text(" ", strip=True)) if date_el else ""
        entries.append((lbl, href, rel_date))

    if not entries:
        return []

    # Madara lista capítulos del más reciente al más antiguo; invertimos si vienen descendentes
    parsed_nums = [_parse_chapter_number(lbl, href) for lbl, href, _ in entries]
    valid_nums = [n for n in parsed_nums if n is not None]
    if len(valid_nums) >= 2 and valid_nums[0] > valid_nums[-1]:
        entries.reverse()
        parsed_nums.reverse()

    chapters: list[SubmanhwaChapter] = []
    for idx, ((lbl, href, rel_date), ch_num) in enumerate(zip(entries, parsed_nums), start=1):
        chapters.append(
            SubmanhwaChapter(
                index=idx,
                label=lbl,
                url=href,
                chapter_num=ch_num,
                title=lbl,
                release_date=rel_date,
            )
        )
    return chapters


def parse_submanhwa_manga_html(html_text: str, manga_url: str) -> SubmanhwaManga:
    """Parsea la ficha de una obra en SubManhwa y su listado de capítulos."""
    soup = _parse_html_tree(html_text)
    title_el = soup.select_one(".post-title h1, h1.entry-title, h1")
    title = _clean_manga_title(title_el.get_text(" ", strip=True) if title_el else "")
    if not title:
        og_t = soup.select_one("meta[property='og:title']")
        title = _clean_manga_title(str(og_t.get("content") or "") if og_t else "")
    if not title:
        title = _extract_slug_from_url(manga_url).replace("-", " ").title() or "Manga SubManhwa"

    poster_el = soup.select_one(".summary_image img, .tab-summary img, .thumb img")
    poster_url = _best_img_url(poster_el, manga_url)
    if not poster_url:
        og_i = soup.select_one("meta[property='og:image']")
        if og_i:
            poster_url = _abs_url(str(og_i.get("content") or ""), manga_url)

    overview_el = soup.select_one(".summary__content p, .description-summary .summary__content, .entry-content p")
    overview = _clean_text(overview_el.get_text(" ", strip=True)) if overview_el else ""
    if not overview:
        og_d = soup.select_one("meta[property='og:description'], meta[name='description']")
        if og_d:
            overview = _clean_text(str(og_d.get("content") or ""))

    genres = [
        _clean_text(a.get_text(" ", strip=True))
        for a in soup.select(".genres-content a, .mgen a")
        if _clean_text(a.get_text(" ", strip=True))
    ]
    author_el = soup.select_one(".author-content a, .author-content")
    author = _clean_text(author_el.get_text(" ", strip=True)) if author_el else ""

    status = ""
    for row in soup.select(".post-status .post-content_item, .post-content_item"):
        h = row.select_one(".summary-heading, h5")
        val = row.select_one(".summary-content")
        h_txt = _clean_text(h.get_text(" ", strip=True)).lower() if h else ""
        if any(k in h_txt for k in ("estado", "status")):
            status = _clean_text(val.get_text(" ", strip=True)) if val else ""
            break

    rating_el = soup.select_one("#averagerate, .post-total-rating .score")
    rating = _clean_text(rating_el.get_text(" ", strip=True)) if rating_el else ""

    chapters = _extract_chapters_from_soup(soup, manga_url)

    return SubmanhwaManga(
        title=title,
        url=manga_url,
        slug=_extract_slug_from_url(manga_url),
        poster_url=poster_url,
        overview=overview,
        status=status,
        author=author,
        rating=rating,
        genres=genres,
        chapters=chapters,
    )


def _extract_madara_manga_id(html_text: str) -> str:
    for pat in (
        r'data-id=["\'](\d+)["\']',
        r'manga_id["\']?\s*[:=]\s*["\']?(\d+)',
        r'<link[^>]+rel=["\']shortlink["\'][^>]+href=["\'][^"\']*[?&]p=(\d+)',
        r'id=["\']manga-chapters-holder["\'][^>]+data-id=["\'](\d+)["\']',
    ):
        m = re.search(pat, html_text or "", re.IGNORECASE)
        if m:
            return m.group(1)
    return ""


async def fetch_submanhwa_manga(url: str) -> SubmanhwaManga:
    """Obtiene la ficha de una obra de SubManhwa con todos sus capítulos (HTML o AJAX Madara)."""
    safe_u = _validate_external_url(url)
    cache_key = safe_u.rstrip("/").lower()
    _prune_cache(_MANGA_CACHE, _MANGA_TTL_SEC)
    cached = _MANGA_CACHE.get(cache_key)
    if cached is not None:
        return cached[1]

    # Si pasaron la URL de un capítulo directamente, primero intentamos subir a la serie padre
    target_url = safe_u
    if is_submanhwa_chapter_url(safe_u):
        ch_info = await fetch_submanhwa_chapter_images(safe_u)
        if ch_info.manga_url and not is_submanhwa_chapter_url(ch_info.manga_url):
            target_url = ch_info.manga_url

    html_text = await _fetch_submanhwa_html(target_url, referer=SUBMANHWA_BASE)
    manga = parse_submanhwa_manga_html(html_text, target_url)

    if not manga.chapters:
        # Fallback AJAX típico de Madara: POST <serie>/ajax/chapters/ o admin-ajax.php
        ajax_html = await _post_submanhwa_form(
            f"{target_url.rstrip('/')}/ajax/chapters/",
            {},
            referer=target_url,
        )
        if ajax_html:
            manga.chapters = _extract_chapters_from_soup(_parse_html_tree(ajax_html), target_url)
        if not manga.chapters:
            manga_id = _extract_madara_manga_id(html_text)
            if manga_id:
                ajax_html2 = await _post_submanhwa_form(
                    f"{SUBMANHWA_BASE}/wp-admin/admin-ajax.php",
                    {"action": "manga_get_chapters", "manga": manga_id},
                    referer=target_url,
                )
                if ajax_html2:
                    manga.chapters = _extract_chapters_from_soup(
                        _parse_html_tree(ajax_html2), target_url
                    )

    if manga.chapters:
        _MANGA_CACHE[cache_key] = (time.monotonic(), manga)
        _MANGA_CACHE[target_url.rstrip("/").lower()] = (time.monotonic(), manga)
    return manga


def parse_submanhwa_chapter_html(html_text: str, chapter_url: str) -> SubmanhwaChapterImages:
    """Extrae las imágenes de páginas ordenadas de un capítulo de SubManhwa."""
    soup = _parse_html_tree(html_text)

    manga_url = ""
    manga_title = ""
    back_link = soup.select_one(
        ".c-btn_back a[href], .breadcrumb a[href*='/serie/'], .breadcrumb a[href*='/manga/'], a.btn-back[href]"
    )
    if back_link is not None:
        manga_url = _abs_url(str(back_link.get("href") or ""), chapter_url)
        manga_title = _clean_manga_title(back_link.get_text(" ", strip=True))

    if not manga_url:
        parsed = urlparse(chapter_url)
        segs = [s for s in parsed.path.strip("/").split("/") if s]
        if len(segs) >= 3 and segs[0].lower() in {"serie", "manga", "webtoon", "manhwa", "comic"}:
            manga_url = f"{parsed.scheme}://{parsed.netloc}/{segs[0]}/{segs[1]}/"

    heading = soup.select_one("#chapter-heading, h1.entry-title, h1")
    h_txt = _clean_text(heading.get_text(" ", strip=True)) if heading else ""
    if not manga_title and " - " in h_txt:
        manga_title = _clean_manga_title(h_txt.rsplit(" - ", 1)[0])
    if not manga_title:
        manga_title = _extract_slug_from_url(manga_url or chapter_url).replace("-", " ").title()

    ch_label = ""
    active_opt = soup.select_one("select.single-chapter-select option[selected], .chapter-select option[selected]")
    if active_opt is not None:
        ch_label = _clean_text(active_opt.get_text(" ", strip=True))
    if not ch_label and " - " in h_txt:
        ch_label = h_txt.rsplit(" - ", 1)[-1].strip()
    if not ch_label:
        ch_label = h_txt or unquote(urlparse(chapter_url).path.strip("/").rsplit("/", 1)[-1])
    ch_num = _parse_chapter_number(ch_label, chapter_url)

    img_tags = soup.select(
        ".reading-content img, .page-break img, #readerarea img, img.wp-manga-chapter-img"
    )
    images: list[str] = []
    seen_imgs: set[str] = set()
    for img in img_tags:
        img_u = _best_img_url(img, chapter_url)
        if not img_u:
            continue
        low_u = img_u.lower()
        if any(tok in low_u for tok in _NON_PAGE_IMG_TOKENS):
            continue
        if img_u not in seen_imgs:
            seen_imgs.add(img_u)
            images.append(img_u)

    return SubmanhwaChapterImages(
        manga_title=manga_title or "Manga SubManhwa",
        manga_url=manga_url,
        chapter_label=ch_label or "Capítulo",
        chapter_url=chapter_url,
        chapter_num=ch_num,
        images=images,
    )


async def fetch_submanhwa_chapter_images(chapter_url: str) -> SubmanhwaChapterImages:
    """Descarga y extrae las imágenes ordenadas de un capítulo específico."""
    safe_u = _validate_external_url(chapter_url)
    html_text = await _fetch_submanhwa_html(safe_u, referer=SUBMANHWA_BASE)
    return parse_submanhwa_chapter_html(html_text, safe_u)


def parse_manga_chapter_selection(
    raw_text: str,
    chapters: list[SubmanhwaChapter],
) -> tuple[list[int], list[str]]:
    """Convierte texto ('1,3,5-10', '12.5', 'todos', 'ultimos 5') en índices de chapters."""
    clean = " ".join((raw_text or "").strip().split()).lower()
    if not clean or not chapters:
        return [], []

    if clean in {"todos", "all", "todo", "*"}:
        return list(range(len(chapters))), []

    m_last = re.match(r"^(?:ultimos?|últimos?|last)\s+(\d+)$", clean)
    if m_last:
        cnt = max(1, min(len(chapters), int(m_last.group(1))))
        start = max(0, len(chapters) - cnt)
        return list(range(start, len(chapters))), []

    m_first = re.match(r"^(?:primeros?|first)\s+(\d+)$", clean)
    if m_first:
        cnt = max(1, min(len(chapters), int(m_first.group(1))))
        return list(range(0, cnt)), []

    num_map: dict[float, int] = {}
    for idx, ch in enumerate(chapters):
        key_num = ch.chapter_num if ch.chapter_num is not None else float(idx + 1)
        num_map.setdefault(round(key_num, 4), idx)

    matched: list[int] = []
    matched_set: set[int] = set()
    invalid: list[str] = []

    tokens = [tok.strip() for tok in re.split(r"[,\s;]+", clean) if tok.strip()]
    for tok in tokens:
        m_range = re.match(r"^(\d+(?:[.,]\d+)?)\s*[-–]\s*(\d+(?:[.,]\d+)?)$", tok)
        if m_range:
            a_val = float(m_range.group(1).replace(",", "."))
            b_val = float(m_range.group(2).replace(",", "."))
            lo, hi = min(a_val, b_val), max(a_val, b_val)
            range_hits = [
                idx
                for idx, ch in enumerate(chapters)
                if lo - 1e-6 <= (ch.chapter_num if ch.chapter_num is not None else float(idx + 1)) <= hi + 1e-6
            ]
            if not range_hits:
                invalid.append(tok)
                continue
            for idx in range_hits:
                if idx not in matched_set:
                    matched_set.add(idx)
                    matched.append(idx)
            continue

        m_single = re.match(r"^(\d+(?:[.,]\d+)?)$", tok)
        if not m_single:
            invalid.append(tok)
            continue
        target_num = round(float(m_single.group(1).replace(",", ".")), 4)
        idx_hit = num_map.get(target_num)
        if idx_hit is None and abs(target_num - round(target_num)) < 1e-6:
            # Fallback por posición 1-based si los capítulos no coinciden con número
            ord_idx = int(round(target_num)) - 1
            if 0 <= ord_idx < len(chapters):
                idx_hit = ord_idx
        if idx_hit is None:
            invalid.append(tok)
            continue
        if idx_hit not in matched_set:
            matched_set.add(idx_hit)
            matched.append(idx_hit)

    return sorted(matched), invalid


def _build_comic_info_xml(manga_title: str, chapter_label: str, chapter_num: float | None, page_count: int) -> bytes:
    num_str = (
        str(int(round(chapter_num)))
        if (chapter_num is not None and abs(chapter_num - round(chapter_num)) < 1e-6)
        else (str(chapter_num) if chapter_num is not None else "")
    )
    xml_str = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<ComicInfo>\n"
        f"  <Series>{xml_escape(manga_title or '')}</Series>\n"
        f"  <Title>{xml_escape(chapter_label or '')}</Title>\n"
        f"  <Number>{xml_escape(num_str)}</Number>\n"
        f"  <PageCount>{int(page_count)}</PageCount>\n"
        "  <LanguageISO>es</LanguageISO>\n"
        "</ComicInfo>\n"
    )
    return xml_str.encode("utf-8")


async def download_chapter_to_cbz(
    manga_title: str,
    chapter: SubmanhwaChapter,
    dest_dir: Path,
    *,
    cancel_event: asyncio.Event | None = None,
    on_page_progress: Callable[[int, int, int], Awaitable[None]] | None = None,
    concurrency: int = 4,
) -> tuple[Path, int]:
    """Descarga todas las páginas de un capítulo y las empaqueta en un archivo .cbz."""
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("Descarga cancelada por el usuario.")

    dest_dir.mkdir(parents=True, exist_ok=True)
    ch_data = await fetch_submanhwa_chapter_images(chapter.url)
    if not ch_data.images:
        raise RuntimeError(f"El capítulo {chapter.label} no devolvió imágenes legibles.")

    total_pages = len(ch_data.images)
    sem = asyncio.Semaphore(max(1, min(6, concurrency)))
    done_pages = 0
    bytes_done = 0
    progress_lock = asyncio.Lock()
    downloaded_pages: list[tuple[int, str, bytes] | None] = [None] * total_pages
    cf_refresh_lock = asyncio.Lock()

    async def _fetch_one(page_idx: int, img_url: str) -> None:
        nonlocal done_pages, bytes_done
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Descarga cancelada por el usuario.")

        async with sem:
            last_exc: Exception | None = None
            for attempt in range(3):
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError("Descarga cancelada por el usuario.")
                try:
                    raw_bytes, ctype = await _fetch_submanhwa_binary(
                        img_url,
                        referer=chapter.url,
                        timeout_sec=28.0,
                    )
                    ext = detect_image_extension(raw_bytes, img_url, ctype)
                    if not ext:
                        raise RuntimeError("Respuesta no válida como imagen")
                    downloaded_pages[page_idx] = (page_idx + 1, ext, raw_bytes)
                    async with progress_lock:
                        done_pages += 1
                        bytes_done += len(raw_bytes)
                        if on_page_progress is not None:
                            await on_page_progress(done_pages, total_pages, bytes_done)
                    return
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0 and is_playwright_available():
                        async with cf_refresh_lock:
                            try:
                                await _fetch_via_chromium_and_cookies(chapter.url, timeout_sec=24.0)
                            except Exception as cf_exc:
                                logger.debug("Refresco Cloudflare Playwright falló (%s): %s", chapter.url[:60], cf_exc)
                    await asyncio.sleep(0.8 * (attempt + 1))

            raise RuntimeError(f"Error descargando página {page_idx + 1} de {chapter.label}: {last_exc}")

    tasks = [asyncio.create_task(_fetch_one(i, u)) for i, u in enumerate(ch_data.images)]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        raise

    cbz_name = build_cbz_filename(manga_title, chapter.label, chapter.chapter_num, chapter.index)
    cbz_path = dest_dir / cbz_name
    tmp_path = dest_dir / f"{cbz_name}.tmp"

    def _write_cbz() -> None:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for item in downloaded_pages:
                if item is None:
                    continue
                p_num, ext, raw_bytes = item
                zf.writestr(f"{p_num:04d}{ext}", raw_bytes)
            zf.writestr(
                "ComicInfo.xml",
                _build_comic_info_xml(manga_title, chapter.label, chapter.chapter_num, total_pages),
            )
        tmp_path.replace(cbz_path)

    await asyncio.to_thread(_write_cbz)
    return cbz_path, total_pages


async def download_chapters_to_zip_pack(
    manga_title: str,
    chapters: list[SubmanhwaChapter],
    dest_dir: Path,
    *,
    selection_label: str = "",
    cancel_event: asyncio.Event | None = None,
    on_progress: Callable[[str, int, int, int, int, int], Awaitable[None]] | None = None,
) -> SubmanhwaPackResult:
    """Descarga capítulos seleccionados a .cbz individuales y los empaqueta en un .zip único."""
    if not chapters:
        raise ValueError("No hay capítulos seleccionados para descargar.")

    dest_dir.mkdir(parents=True, exist_ok=True)
    if len(chapters) == 1:
        ch = chapters[0]

        async def _single_prog(done_p: int, total_p: int, b_done: int) -> None:
            if on_progress is not None:
                await on_progress(ch.label, 0, 1, done_p, total_p, b_done)

        cbz_path, p_cnt = await download_chapter_to_cbz(
            manga_title,
            ch,
            dest_dir,
            cancel_event=cancel_event,
            on_page_progress=_single_prog,
        )
        return SubmanhwaPackResult(
            output_path=cbz_path,
            mode="single_cbz",
            chapters_packed=1,
            total_pages=p_cnt,
            total_bytes=cbz_path.stat().st_size,
            cbz_names=[cbz_path.name],
        )

    cbz_stage_dir = dest_dir / "cbz_items"
    cbz_stage_dir.mkdir(parents=True, exist_ok=True)
    cbz_paths: list[Path] = []
    skipped: list[str] = []
    total_pages = 0
    total_ch = len(chapters)
    cumulative_bytes = 0

    for idx, ch in enumerate(chapters, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Descarga cancelada por el usuario.")

        ch_bytes = 0

        async def _ch_prog(done_p: int, total_p: int, b_done: int) -> None:
            nonlocal ch_bytes
            ch_bytes = b_done
            if on_progress is not None:
                await on_progress(ch.label, idx - 1, total_ch, done_p, total_p, cumulative_bytes + b_done)

        try:
            cbz_file, p_cnt = await download_chapter_to_cbz(
                manga_title,
                ch,
                cbz_stage_dir,
                cancel_event=cancel_event,
                on_page_progress=_ch_prog,
            )
            cbz_paths.append(cbz_file)
            total_pages += p_cnt
            cumulative_bytes += cbz_file.stat().st_size
            if on_progress is not None:
                await on_progress(ch.label, idx, total_ch, p_cnt, p_cnt, cumulative_bytes)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Capítulo omitido en lote SubManhwa (%s): %s", ch.label, exc)
            skipped.append(ch.label)

        if idx < total_ch:
            await asyncio.sleep(random.uniform(0.6, 1.2))

    if not cbz_paths:
        raise RuntimeError("No se pudo descargar ningún capítulo válido para empaquetar en ZIP.")

    if not selection_label:
        first_tag = format_chapter_num_tag(chapters[0].chapter_num, chapters[0].index)
        last_tag = format_chapter_num_tag(chapters[-1].chapter_num, chapters[-1].index)
        selection_label = f"Caps {first_tag}-{last_tag}"

    zip_name = build_manga_zip_filename(manga_title, selection_label)
    zip_path = dest_dir / zip_name
    tmp_zip = dest_dir / f"{zip_name}.tmp"

    def _pack_zip() -> None:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            used_names: set[str] = set()
            for cp in cbz_paths:
                arc_name = cp.name
                if arc_name in used_names:
                    arc_name = f"{cp.stem}_{len(used_names) + 1}{cp.suffix}"
                used_names.add(arc_name)
                zf.write(cp, arcname=arc_name)
        tmp_zip.replace(zip_path)

    await asyncio.to_thread(_pack_zip)
    for cp in cbz_paths:
        with contextlib.suppress(OSError):
            cp.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        cbz_stage_dir.rmdir()

    return SubmanhwaPackResult(
        output_path=zip_path,
        mode="zip_pack",
        chapters_packed=len(cbz_paths),
        total_pages=total_pages,
        total_bytes=zip_path.stat().st_size,
        cbz_names=[p.name for p in cbz_paths],
        skipped_chapters=skipped,
    )
