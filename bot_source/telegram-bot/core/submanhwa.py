"""Cliente, buscador, extractor de capítulos y empaquetador CBZ/ZIP para SubManhwa (submanhwa.com)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import html as html_lib
import logging
from pathlib import Path
import os
import random
import re
import shutil
import subprocess
import time
from typing import Any
import unicodedata
from urllib.parse import quote_plus, unquote, urljoin, urlparse
import weakref
from xml.sax.saxutils import escape as xml_escape
import zipfile

from html.parser import HTMLParser

import aiohttp

from core import net_guard
from core.ffmpeg_bootstrap import (
    _register_local_site_packages,
    build_disk_safe_env,
    ensure_patchright_full_chromium,
    find_full_chromium_executable,
    find_missing_shared_libs,
    find_playwright_chromium_executable,
    has_curl_cffi,
    is_patchright_available,
)
from core.web_sniffer import _validate_external_url, is_playwright_available

logger = logging.getLogger("hydrocompress.submanhwa")

SUBMANHWA_BASE = "https://submanhwa.com"
SUBMANHWA_HOSTS: frozenset[str] = frozenset({"submanhwa.com", "www.submanhwa.com"})

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ACTIVE_UA: str = _UA
_CHROMIUM_UA_CACHED: str = ""
_PATCHRIGHT_INIT_LOCK: asyncio.Lock | None = None
_PATCHRIGHT_INIT_ATTEMPTED: bool = False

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
_SITEMAP_CATALOG_CACHE: tuple[float, list[tuple[str, str]]] | None = None
_SITEMAP_CATALOG_TTL_SEC = 900.0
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
    global _SITEMAP_CATALOG_CACHE
    _SEARCH_CACHE.clear()
    _MANGA_CACHE.clear()
    _SITEMAP_CATALOG_CACHE = None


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
    """Extrae el número de capítulo (incluyendo decimales como 12.5, 12-5 o 10.1)."""
    for candidate in (label, unquote(urlparse(url).path.strip("/").rsplit("/", 1)[-1]) if url else ""):
        txt = _clean_text(candidate)
        if not txt:
            continue
        m = re.search(
            r"(?:cap(?:[íi]tulo)?|chapter|ch|ep(?:isodio)?)[.\s_-]*#?\s*(\d+(?:[.,-]\d+)?)",
            txt,
            re.IGNORECASE,
        )
        if m:
            raw_num = m.group(1).replace(",", ".").replace("-", ".")
            if raw_num.count(".") <= 1:
                try:
                    return float(raw_num)
                except ValueError:
                    pass
        m2 = re.match(r"^\s*#?\s*(\d+(?:[.,-]\d+)?)(?:\s|$)", txt)
        if m2:
            raw_num = m2.group(1).replace(",", ".").replace("-", ".")
            if raw_num.count(".") <= 1:
                try:
                    return float(raw_num)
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

    for imp in ("chrome", "chrome124"):
        try:
            try:
                sess = AsyncSession(impersonate=imp, timeout=22, default_headers=False)
            except TypeError:
                sess = AsyncSession(impersonate=imp, timeout=22)
            _SHARED_CURL_SESSIONS[loop] = sess
            return sess
        except Exception as exc:
            logger.debug("curl_cffi impersonate=%s falló: %s", imp, exc)
    return None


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


_STEALTH_INIT_JS = """
(() => {
  try {
    if (navigator.webdriver === true) {
      Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => false, configurable: true });
    }
    if (!window.chrome) {
      window.chrome = { runtime: {} };
    }
    if (!navigator.languages || !navigator.languages.length) {
      Object.defineProperty(Navigator.prototype, 'languages', {
        get: () => ['es-ES', 'es', 'en-US', 'en'],
        configurable: true,
      });
    }
  } catch (_) {}
})();
"""


async def _apply_cdp_user_agent(ctx: Any, page: Any, clean_ua: str) -> None:
    """Alinea User-Agent, Sec-CH-UA y navigator.userAgentData vía CDP sin rastro de HeadlessChrome."""
    m = re.search(r"Chrome/(\d+)(?:\.([\d.]+))?", clean_ua or "")
    major_ver = m.group(1) if m else "131"
    full_ver = f"{major_ver}.{m.group(2)}" if (m and m.group(2)) else f"{major_ver}.0.0.0"
    try:
        cdp = await ctx.new_cdp_session(page)
        await cdp.send(
            "Emulation.setUserAgentOverride",
            {
                "userAgent": clean_ua,
                "acceptLanguage": "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7",
                "platform": "Linux x86_64",
                "userAgentMetadata": {
                    "brands": [
                        {"brand": "Chromium", "version": major_ver},
                        {"brand": "Google Chrome", "version": major_ver},
                        {"brand": "Not_A Brand", "version": "24"},
                    ],
                    "fullVersionList": [
                        {"brand": "Chromium", "version": full_ver},
                        {"brand": "Google Chrome", "version": full_ver},
                        {"brand": "Not_A Brand", "version": "24.0.0.0"},
                    ],
                    "platform": "Linux",
                    "platformVersion": "6.1.0",
                    "architecture": "x86",
                    "model": "",
                    "mobile": False,
                    "bitness": "64",
                    "wow64": False,
                },
            },
        )
    except Exception as exc:
        logger.debug("Emulation.setUserAgentOverride opcional falló: %s", exc)


async def _try_click_cf_turnstile(page: Any) -> bool:
    """Busca un iframe visible de Cloudflare Turnstile, mueve el cursor y hace clic en el checkbox."""
    try:
        for frame in getattr(page, "frames", []):
            f_url = str(getattr(frame, "url", "") or "").lower()
            if "challenges.cloudflare.com" not in f_url and "turnstile" not in f_url:
                continue
            frame_el = await frame.frame_element()
            if not frame_el:
                continue
            try:
                await frame_el.scroll_into_view_if_needed(timeout=1500)
            except Exception as scroll_exc:
                logger.debug("Scroll Turnstile opcional: %s", scroll_exc)
            box = await frame_el.bounding_box()
            if box and box.get("width", 0) >= 60 and box.get("height", 0) >= 30:
                cx = box["x"] + min(30.0, max(16.0, box["width"] * 0.14))
                cy = box["y"] + box["height"] * 0.5
                await page.mouse.move(cx - 18, cy + 7, steps=6)
                await asyncio.sleep(0.18)
                await page.mouse.move(cx, cy, steps=8)
                await asyncio.sleep(0.08)
                await page.mouse.click(cx, cy)
                logger.debug("Clic aplicado en iframe Turnstile (%.0fx%.0f)", box["width"], box["height"])
                return True
    except Exception as exc:
        logger.debug("Interacción Turnstile opcional falló: %s", exc)
    return False


def _has_browser_runtime() -> bool:
    return bool(is_patchright_available() or is_playwright_available())


async def _ensure_patchright_ready_once(base: Path) -> tuple[bool, Path | None]:
    """Garantiza bajo un solo intento lazy que Patchright + Chromium completo estén disponibles."""
    global _PATCHRIGHT_INIT_LOCK, _PATCHRIGHT_INIT_ATTEMPTED
    bin_dir = base / "bin"
    _register_local_site_packages(base)
    has_pr = is_patchright_available(bin_dir)
    full_exe = find_full_chromium_executable(bin_dir)
    if has_pr and full_exe is not None:
        return True, full_exe
    if _PATCHRIGHT_INIT_ATTEMPTED:
        return has_pr, full_exe
    if _PATCHRIGHT_INIT_LOCK is None:
        _PATCHRIGHT_INIT_LOCK = asyncio.Lock()
    async with _PATCHRIGHT_INIT_LOCK:
        if not _PATCHRIGHT_INIT_ATTEMPTED:
            _PATCHRIGHT_INIT_ATTEMPTED = True
            has_pr = is_patchright_available(bin_dir)
            full_exe = find_full_chromium_executable(bin_dir)
            if not (has_pr and full_exe is not None):
                try:
                    ok, msg = await asyncio.to_thread(ensure_patchright_full_chromium, bin_dir)
                    logger.info("Bootstrap lazy Patchright: ok=%s | %s", ok, msg)
                except Exception as exc:
                    logger.warning("No se pudo preparar Patchright + Chromium completo: %s", exc)
        has_pr = is_patchright_available(bin_dir)
        full_exe = find_full_chromium_executable(bin_dir)
        return has_pr, full_exe


def _select_browser_engine(
    base: Path,
    safe_env: dict[str, str],
    *,
    prefer_patchright: bool = True,
) -> tuple[str, Path | None, bool]:
    """Elige el motor ('patchright' o 'playwright'), ejecutable y si es Chromium completo."""
    bin_dir = base / "bin"
    _register_local_site_packages(base)
    full_exe = find_full_chromium_executable(bin_dir)
    shell_exe = find_playwright_chromium_executable(bin_dir)

    candidates: list[tuple[str, Path | None]] = []
    if prefer_patchright and is_patchright_available(bin_dir):
        candidates.append(("patchright", full_exe or shell_exe))
    if is_playwright_available():
        candidates.append(("playwright", full_exe or shell_exe))
    if not prefer_patchright and is_patchright_available(bin_dir):
        candidates.append(("patchright", full_exe or shell_exe))

    for engine, exe_path in candidates:
        if exe_path is not None and find_missing_shared_libs(exe_path, safe_env):
            alt_exe = shell_exe if (shell_exe is not None and shell_exe != exe_path) else None
            if alt_exe is not None and not find_missing_shared_libs(alt_exe, safe_env):
                exe_path = alt_exe
            else:
                continue
        is_full = bool(
            (exe_path is not None and "headless_shell" not in str(exe_path).lower())
            or (exe_path is None and engine == "patchright")
        )
        return engine, exe_path, is_full
    return "", None, False


def _start_ephemeral_xvfb(safe_env: dict[str, str]) -> tuple[subprocess.Popen[bytes] | None, str]:
    """Arranca un servidor Xvfb efímero si existe en el sistema y no hay DISPLAY activo."""
    if os.environ.get("DISPLAY"):
        return None, os.environ["DISPLAY"]
    xvfb_bin = shutil.which("Xvfb")
    if not xvfb_bin:
        return None, ""
    disp_num = random.randint(91, 149)
    disp = f":{disp_num}"
    try:
        proc = subprocess.Popen(
            [xvfb_bin, disp, "-screen", "0", "1280x720x24", "-nolisten", "tcp"],
            env=safe_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.35)
        if proc.poll() is None:
            return proc, disp
    except Exception as exc:
        logger.debug("No se pudo iniciar Xvfb %s: %s", disp, exc)
    return None, ""


async def _fetch_via_chromium_and_cookies(
    url: str,
    *,
    timeout_sec: float = 34.0,
) -> str:
    """Resuelve desafío Cloudflare con Patchright/Chromium completo y guarda cookies + UA real."""
    global _ACTIVE_UA, _CHROMIUM_UA_CACHED
    base = _disk_base_dir()
    _register_local_site_packages(base)
    safe_env = build_disk_safe_env(base / "bin")
    os.environ.update(safe_env)

    await _ensure_patchright_ready_once(base)
    engine, exe_path, is_full_chrome = _select_browser_engine(base, safe_env, prefer_patchright=True)
    if not engine:
        return ""

    if engine == "patchright":
        from patchright.async_api import async_playwright  # type: ignore
        profile_name = "pr_submanhwa_profile"
    else:
        from playwright.async_api import async_playwright  # type: ignore
        profile_name = "pw_submanhwa_profile"

    user_data_dir = Path(safe_env["TMPDIR"]) / profile_name
    user_data_dir.mkdir(parents=True, exist_ok=True)
    proxy_cfg = net_guard.playwright_proxy_config(net_guard.get_active_proxy(url))

    xvfb_proc: subprocess.Popen[bytes] | None = None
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

            if engine != "patchright":
                if not _CHROMIUM_UA_CACHED:
                    probe_ctx = await p.chromium.launch_persistent_context(str(user_data_dir), **launch_kw)
                    try:
                        probe_page = probe_ctx.pages[0] if probe_ctx.pages else await probe_ctx.new_page()
                        raw_ua = str(await probe_page.evaluate("navigator.userAgent") or "")
                        if raw_ua:
                            _CHROMIUM_UA_CACHED = raw_ua.replace("HeadlessChrome/", "Chrome/")
                            _ACTIVE_UA = _CHROMIUM_UA_CACHED
                    except Exception as ua_exc:
                        logger.debug("No se pudo detectar UA real de Chromium: %s", ua_exc)
                    finally:
                        try:
                            await probe_ctx.close()
                        except Exception as close_exc:
                            logger.debug("Error cerrando sonda UA Chromium: %s", close_exc)
                if _CHROMIUM_UA_CACHED:
                    launch_kw["user_agent"] = _CHROMIUM_UA_CACHED
                    _ACTIVE_UA = _CHROMIUM_UA_CACHED

            ctx = await p.chromium.launch_persistent_context(str(user_data_dir), **launch_kw)
            try:
                if engine != "patchright":
                    await ctx.add_init_script(_STEALTH_INIT_JS)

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
                            logger.warning("No se pudieron inyectar cookies en %s SubManhwa: %s", engine, exc)

                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                if engine != "patchright":
                    await _apply_cdp_user_agent(ctx, page, _ACTIVE_UA)
                await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
                started_at = time.monotonic()
                deadline = started_at + max(20.0, timeout_sec - 4.0)
                turnstile_clicks = 0
                last_click_ts = 0.0
                cleared = False
                final_html = ""
                last_content_len = 0
                while time.monotonic() < deadline:
                    try:
                        content = await page.content()
                    except Exception as nav_exc:
                        logger.debug("Lectura DOM durante redirección Cloudflare: %s", nav_exc)
                        await asyncio.sleep(0.8)
                        continue
                    last_content_len = len(content or "")
                    if content and not _is_cf_challenge(200, content):
                        final_html = content
                        cleared = True
                        break
                    elapsed = time.monotonic() - started_at
                    if (
                        elapsed >= 2.2
                        and turnstile_clicks < 3
                        and (time.monotonic() - last_click_ts) >= 4.0
                    ):
                        if await _try_click_cf_turnstile(page):
                            turnstile_clicks += 1
                            last_click_ts = time.monotonic()
                    await asyncio.sleep(1.1)

                if cleared:
                    try:
                        await page.wait_for_load_state("networkidle", timeout=2500)
                    except Exception as exc:
                        logger.debug("Espera breve networkidle SubManhwa: %s", exc)
                    try:
                        final_html = await page.content()
                    except Exception as exc:
                        logger.debug("Relectura final DOM SubManhwa falló: %s", exc)
                    try:
                        real_ua = str(await page.evaluate("navigator.userAgent") or "")
                        if real_ua:
                            clean_real_ua = real_ua.replace("HeadlessChrome/", "Chrome/")
                            _CHROMIUM_UA_CACHED = clean_real_ua
                            _ACTIVE_UA = clean_real_ua
                    except Exception as ua_exc:
                        logger.debug("Lectura navigator.userAgent tras Cloudflare opcional: %s", ua_exc)
                else:
                    diag_title = ""
                    try:
                        diag_title = str(await page.title() or "")[:60]
                    except Exception as t_exc:
                        logger.debug("No se pudo leer título diagnóstico SubManhwa: %s", t_exc)
                    parsed_diag = urlparse(url)
                    safe_path = f"{parsed_diag.scheme}://{parsed_diag.netloc}{parsed_diag.path}"
                    logger.warning(
                        "%s SubManhwa no superó Cloudflare (%s): title=%r, frames=%d, clics=%d, html_len=%d",
                        engine.capitalize(),
                        safe_path[:80],
                        diag_title,
                        len(getattr(page, "frames", [])),
                        turnstile_clicks,
                        last_content_len,
                    )

                try:
                    ck_list = await ctx.cookies()
                    if ck_list:
                        net_guard.update_cookies(url, ck_list)
                except Exception as exc:
                    logger.warning("No se pudieron leer cookies %s SubManhwa: %s", engine, exc)
                return final_html or ""
            finally:
                try:
                    await ctx.close()
                except Exception as exc:
                    logger.warning("Error cerrando contexto %s SubManhwa: %s", engine, exc)
    finally:
        if xvfb_proc is not None and xvfb_proc.poll() is None:
            try:
                xvfb_proc.terminate()
                xvfb_proc.wait(timeout=3)
            except Exception as x_exc:
                logger.debug("Cierre Xvfb SubManhwa: %s", x_exc)


async def _fetch_binary_via_chromium(
    url: str,
    *,
    referer: str = SUBMANHWA_BASE,
    timeout_sec: float = 25.0,
) -> tuple[bytes, str] | None:
    """Descarga una imagen usando la sesión persistente de Patchright/Chromium si Cloudflare bloquea HTTP directo."""
    base = _disk_base_dir()
    _register_local_site_packages(base)
    safe_env = build_disk_safe_env(base / "bin")
    os.environ.update(safe_env)

    engine, exe_path, is_full_chrome = _select_browser_engine(base, safe_env, prefer_patchright=True)
    if not engine:
        return None

    if engine == "patchright":
        from patchright.async_api import async_playwright  # type: ignore
        profile_name = "pr_submanhwa_profile"
    else:
        from playwright.async_api import async_playwright  # type: ignore
        profile_name = "pw_submanhwa_profile"

    user_data_dir = Path(safe_env["TMPDIR"]) / profile_name
    user_data_dir.mkdir(parents=True, exist_ok=True)
    proxy_cfg = net_guard.playwright_proxy_config(net_guard.get_active_proxy(url))

    chrome_args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--disable-crash-reporter",
        "--disable-breakpad",
    ]
    if is_full_chrome:
        chrome_args.append("--headless=new")
    if engine != "patchright":
        chrome_args.append("--disable-blink-features=AutomationControlled")

    async with async_playwright() as p:
        launch_kw: dict[str, Any] = {
            "headless": True,
            "env": safe_env,
            "ignore_https_errors": True,
            "args": chrome_args,
        }
        if exe_path is not None:
            launch_kw["executable_path"] = str(exe_path)
        if proxy_cfg:
            launch_kw["proxy"] = proxy_cfg
        if engine != "patchright" and _CHROMIUM_UA_CACHED:
            launch_kw["user_agent"] = _CHROMIUM_UA_CACHED
        ctx = await p.chromium.launch_persistent_context(str(user_data_dir), **launch_kw)
        try:
            resp = await ctx.request.get(
                url,
                headers={"Referer": referer or SUBMANHWA_BASE, "User-Agent": _ACTIVE_UA},
                timeout=int(timeout_sec * 1000),
            )
            if resp.status < 400:
                data = await resp.body()
                ctype = str((resp.headers or {}).get("content-type") or "")
                if detect_image_extension(data, url, ctype):
                    return data, ctype
        except Exception as exc:
            logger.debug("%s binary GET %s falló: %s", engine, url[:80], exc)
        finally:
            try:
                await ctx.close()
            except Exception as exc:
                logger.warning("Error cerrando contexto binario %s SubManhwa: %s", engine, exc)
    return None


def _cookie_header(url: str) -> str:
    ck = net_guard.get_cookies_for_url(url)
    return "; ".join(f"{k}={v}" for k, v in ck.items() if k)


async def _fetch_submanhwa_html(
    url: str,
    *,
    referer: str = SUBMANHWA_BASE,
    timeout_sec: float = 20.0,
    allow_playwright: bool = True,
    report_block: bool = True,
) -> str:
    safe_u = _validate_external_url(url)
    await net_guard.acquire_domain_slot(safe_u, min_delay_override=0.35)
    proxy_u = net_guard.get_active_proxy(safe_u)
    hdrs = {
        "User-Agent": _ACTIVE_UA,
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

    if allow_playwright and _has_browser_runtime():
        try:
            pw_html = await _fetch_via_chromium_and_cookies(safe_u, timeout_sec=min(34.0, timeout_sec + 12.0))
            if pw_html and not _is_cf_challenge(200, pw_html):
                net_guard.report_domain_success(safe_u)
                return pw_html
        except Exception as exc:
            logger.warning("Navegador anti-detección SubManhwa falló (%s): %s", safe_u[:80], exc)

    if report_block and status_code in {403, 429, 503}:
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
        "User-Agent": _ACTIVE_UA,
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
        "User-Agent": _ACTIVE_UA,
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
    blocked_status = 0
    try:
        if shared_sess is not None:
            async with shared_sess.get(safe_u, **get_kw) as resp:
                data = await resp.read()
                ctype = str(resp.headers.get("Content-Type") or "")
                if resp.status < 400 and detect_image_extension(data, safe_u, ctype):
                    return data, ctype
                if resp.status in {403, 503}:
                    blocked_status = resp.status
        else:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(safe_u, **get_kw) as resp:
                    data = await resp.read()
                    ctype = str(resp.headers.get("Content-Type") or "")
                    if resp.status < 400 and detect_image_extension(data, safe_u, ctype):
                        return data, ctype
                    if resp.status in {403, 503}:
                        blocked_status = resp.status
    except Exception as exc:
        logger.debug("aiohttp bin %s falló: %s", safe_u[:80], exc)

    if _has_browser_runtime():
        pw_bin = await _fetch_binary_via_chromium(safe_u, referer=referer, timeout_sec=timeout_sec)
        if pw_bin is not None:
            return pw_bin

    if blocked_status:
        raise RuntimeError(f"HTTP {blocked_status} descargando imagen")
    raise RuntimeError(f"No se pudo descargar imagen válida desde {safe_u[:80]}")


async def download_submanhwa_poster(poster_url: str, dest_path: Path) -> Path | None:
    """Descarga la portada de un manga usando cookies/headers adecuados según la fuente."""
    clean_u = (poster_url or "").strip()
    if not clean_u.startswith(("http://", "https://")):
        return None
    referer = SUBMANHWA_BASE
    host = (urlparse(clean_u).hostname or "").lower()
    if "olympus" in host or "imolbl" in host:
        referer = "https://olympusbiblioteca.com/"
    try:
        data, ctype = await _fetch_submanhwa_binary(clean_u, referer=referer, timeout_sec=18.0)
        ext = detect_image_extension(data, clean_u, ctype)
        if not ext:
            return None
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(data)
        return dest_path
    except Exception as exc:
        logger.debug("No se pudo descargar portada manga (%s): %s", clean_u[:80], exc)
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


_SPANISH_STOPWORDS: frozenset[str] = frozenset({
    "de", "del", "la", "el", "los", "las", "un", "una", "unos", "unas",
    "y", "e", "o", "u", "a", "en", "con", "por", "para", "al", "lo", "su",
})


def _norm_ascii_tokens(raw: str) -> list[str]:
    norm = unicodedata.normalize("NFD", raw or "")
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return [tok for tok in re.split(r"[^a-z0-9]+", stripped.lower()) if tok]


def _slug_to_display_title(slug: str) -> str:
    words = [w for w in (slug or "").split("-") if w]
    if not words:
        return "Manga SubManhwa"
    return " ".join(w if w.isdigit() else w.capitalize() for w in words)


async def _fetch_sitemap_xml(url: str, *, timeout_sec: float = 12.0) -> str:
    """Descarga sitemaps XML de SubManhwa vía HTTP directo sin disparar cooldown anti-bloqueo."""
    safe_u = _validate_external_url(url)
    hdrs = {
        "User-Agent": _ACTIVE_UA,
        "Accept": "application/xml,text/xml,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    proxy_u = net_guard.get_active_proxy(safe_u)
    shared_sess = await _get_shared_aiohttp_session()
    get_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
    if proxy_u:
        get_kw["proxy"] = proxy_u
    try:
        if shared_sess is not None:
            async with shared_sess.get(safe_u, **get_kw) as resp:
                if resp.status == 200:
                    txt = (await resp.read()).decode("utf-8", errors="replace")
                    if "<sitemap" in txt or "<urlset" in txt:
                        return txt
        else:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(safe_u, **get_kw) as resp:
                    if resp.status == 200:
                        txt = (await resp.read()).decode("utf-8", errors="replace")
                        if "<sitemap" in txt or "<urlset" in txt:
                            return txt
    except Exception as exc:
        logger.debug("Sitemap GET %s falló: %s", safe_u[:80], exc)
    return ""


_SUBMANHWA_SITEMAP_ENTRY_RE = re.compile(
    r"<sitemap>\s*<loc>https://submanhwa\.com/([^<]+)/sitemap\.xml</loc>(?:\s*<lastmod>([^<]*)</lastmod>)?",
    re.IGNORECASE,
)


async def _get_sitemap_catalog() -> list[tuple[str, str]]:
    """Obtiene y cachea el catálogo completo de mangas desde sitemap.xml (sin Cloudflare)."""
    global _SITEMAP_CATALOG_CACHE
    now = time.monotonic()
    if _SITEMAP_CATALOG_CACHE is not None and now - _SITEMAP_CATALOG_CACHE[0] < _SITEMAP_CATALOG_TTL_SEC:
        return _SITEMAP_CATALOG_CACHE[1]

    idx_xml = await _fetch_sitemap_xml(f"{SUBMANHWA_BASE}/sitemap.xml")
    if not idx_xml:
        return []
    sub_urls = re.findall(
        r"<loc>(https://submanhwa\.com/manga_page_\d+/sitemap\.xml)</loc>",
        idx_xml,
        re.IGNORECASE,
    )
    if not sub_urls:
        return []

    sem = asyncio.Semaphore(8)

    async def _fetch_sub(sm_url: str) -> str:
        async with sem:
            return await _fetch_sitemap_xml(sm_url)

    pages_xml = await asyncio.gather(*(_fetch_sub(u) for u in sub_urls), return_exceptions=True)
    catalog: list[tuple[str, str]] = []
    seen_slugs: set[str] = set()
    for page_res in pages_xml:
        if not isinstance(page_res, str) or not page_res:
            continue
        for slug, lastmod in _SUBMANHWA_SITEMAP_ENTRY_RE.findall(page_res):
            clean_slug = slug.strip().strip("/")
            if not clean_slug or "/" in clean_slug or clean_slug in seen_slugs:
                continue
            seen_slugs.add(clean_slug)
            catalog.append((clean_slug, (lastmod or "").strip()))

    if catalog:
        _SITEMAP_CATALOG_CACHE = (time.monotonic(), catalog)
    return catalog


def _score_sitemap_match(
    q_slug_phrase: str,
    content_tokens: list[str],
    slug: str,
) -> tuple[int, int, int, int] | None:
    slug_low = slug.lower()
    slug_tokens = _norm_ascii_tokens(slug_low)
    if not slug_tokens:
        return None
    slug_set = set(slug_tokens)

    exact_phrase = 1 if (q_slug_phrase and q_slug_phrase in slug_low) else 0
    matched = 0
    stem_hits = 0
    for tok in content_tokens:
        if tok in slug_set:
            matched += 1
        elif len(tok) >= 4 and any(st == tok or st.startswith(tok[:-1]) for st in slug_tokens):
            stem_hits += 1

    effective_hits = matched + (0.85 * stem_hits)
    if effective_hits <= 0 and not exact_phrase:
        return None

    total_ct = len(content_tokens)
    if total_ct == 1:
        if matched == 0 and stem_hits == 0:
            return None
    elif total_ct >= 2:
        min_needed = 2 if total_ct <= 3 else max(2, (total_ct + 1) // 2)
        if not exact_phrase and (matched + stem_hits) < min_needed:
            return None

    all_matched = 1 if (matched == total_ct and total_ct > 0) else 0
    return (
        exact_phrase,
        all_matched,
        int(round(effective_hits * 100)),
        -len(slug_tokens),
    )


async def _search_submanhwa_via_sitemap(
    clean_q: str, *, limit: int = 0
) -> tuple[bool, list[SubmanhwaSearchResult]]:
    catalog = await _get_sitemap_catalog()
    if not catalog:
        return False, []

    all_q_tokens = _norm_ascii_tokens(clean_q)
    if not all_q_tokens:
        return True, []
    content_tokens = [t for t in all_q_tokens if t not in _SPANISH_STOPWORDS] or all_q_tokens
    q_slug_phrase = "-".join(all_q_tokens)

    scored: list[tuple[tuple[int, int, int, int, str], SubmanhwaSearchResult]] = []
    for slug, lastmod in catalog:
        sc = _score_sitemap_match(q_slug_phrase, content_tokens, slug)
        if sc is None:
            continue
        item = SubmanhwaSearchResult(
            title=_slug_to_display_title(slug),
            url=f"{SUBMANHWA_BASE}/serie/{slug}",
            slug=slug,
            status=f"Act. {lastmod[:10]}" if lastmod else "",
        )
        scored.append(((*sc, lastmod), item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    results = [item for _, item in scored]
    if limit > 0:
        return True, results[:limit]
    return True, results


async def _fetch_manga_chapters_from_sitemap(slug: str) -> tuple[str, list[SubmanhwaChapter]]:
    """Extrae la URL de serie y todos sus capítulos desde https://submanhwa.com/<slug>/sitemap.xml."""
    clean_slug = (slug or "").strip().strip("/")
    if not clean_slug or "/" in clean_slug:
        return "", []
    xml_txt = await _fetch_sitemap_xml(f"{SUBMANHWA_BASE}/{clean_slug}/sitemap.xml")
    if not xml_txt:
        return "", []

    entries = re.findall(
        r"<url>\s*<loc>(https://submanhwa\.com/[^<]+)</loc>(?:.*?<lastmod>([^<]*)</lastmod>)?",
        xml_txt,
        re.IGNORECASE | re.DOTALL,
    )
    series_url = f"{SUBMANHWA_BASE}/serie/{clean_slug}"
    raw_chaps: list[tuple[float, int, str, str, float | None, str]] = []
    seen_u: set[str] = set()
    for order_idx, (loc_u, lastmod) in enumerate(entries):
        u_clean = loc_u.strip().rstrip("/")
        if not u_clean:
            continue
        if u_clean.lower().endswith(f"/serie/{clean_slug.lower()}"):
            series_url = u_clean
            continue
        nu = u_clean.lower()
        if nu in seen_u:
            continue
        seen_u.add(nu)
        tail = unquote(urlparse(u_clean).path.strip("/").rsplit("/", 1)[-1])
        ch_num = _parse_chapter_number(tail, u_clean)
        lbl = (
            f"Capítulo {int(round(ch_num))}"
            if (ch_num is not None and abs(ch_num - round(ch_num)) < 1e-6)
            else (f"Capítulo {ch_num:g}" if ch_num is not None else tail)
        )
        rel_date = (lastmod or "").strip()[:10]
        sort_num = ch_num if ch_num is not None else float(100000 + order_idx)
        raw_chaps.append((sort_num, -order_idx, lbl, u_clean, ch_num, rel_date))

    if not raw_chaps:
        return series_url, []

    raw_chaps.sort(key=lambda t: (t[0], t[1]))
    chapters = [
        SubmanhwaChapter(
            index=idx,
            label=lbl,
            url=u_clean,
            chapter_num=ch_num,
            title=lbl,
            release_date=rel_date,
        )
        for idx, (_sn, _oi, lbl, u_clean, ch_num, rel_date) in enumerate(raw_chaps, start=1)
    ]
    return series_url, chapters


async def search_submanhwa(query: str, *, limit: int = 0) -> list[SubmanhwaSearchResult]:
    """Busca mangas/manhwas en SubManhwa (vía catálogo sitemap sin Cloudflare + fallback HTML)."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []

    cache_key = f"{clean_q.lower()}::{int(limit or 0)}"
    _prune_cache(_SEARCH_CACHE, _SEARCH_TTL_SEC)
    cached = _SEARCH_CACHE.get(cache_key)
    if cached is not None:
        return list(cached[1])

    max_results = int(limit or 0)
    catalog_loaded, sitemap_results = await _search_submanhwa_via_sitemap(clean_q, limit=max_results)
    if catalog_loaded:
        _SEARCH_CACHE[cache_key] = (time.monotonic(), list(sitemap_results))
        return sitemap_results

    q_enc = quote_plus(clean_q)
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
    """Obtiene la ficha de una obra de SubManhwa con todos sus capítulos (sitemap + HTML/AJAX)."""
    safe_u = _validate_external_url(url)
    cache_key = safe_u.rstrip("/").lower()
    _prune_cache(_MANGA_CACHE, _MANGA_TTL_SEC)
    cached = _MANGA_CACHE.get(cache_key)
    if cached is not None:
        return cached[1]

    slug = _extract_slug_from_url(safe_u)
    target_url = safe_u
    if is_submanhwa_chapter_url(safe_u):
        parsed_u = urlparse(safe_u)
        segs = [s for s in parsed_u.path.strip("/").split("/") if s]
        if len(segs) >= 3 and segs[0].lower() in {"serie", "manga", "webtoon", "manhwa", "comic"}:
            target_url = f"{parsed_u.scheme}://{parsed_u.netloc}/{segs[0]}/{segs[1]}"
        else:
            ch_info = await fetch_submanhwa_chapter_images(safe_u)
            if ch_info.manga_url and not is_submanhwa_chapter_url(ch_info.manga_url):
                target_url = ch_info.manga_url
                slug = _extract_slug_from_url(target_url)

    sm_series_url, sm_chapters = await _fetch_manga_chapters_from_sitemap(slug)
    if sm_series_url and not is_submanhwa_chapter_url(sm_series_url):
        target_url = sm_series_url

    html_text = ""
    html_exc: Exception | None = None
    try:
        if sm_chapters:
            html_text = await _fetch_submanhwa_html(
                target_url,
                referer=SUBMANHWA_BASE,
                timeout_sec=8.0,
                allow_playwright=False,
                report_block=False,
            )
        else:
            html_text = await _fetch_submanhwa_html(target_url, referer=SUBMANHWA_BASE)
    except Exception as exc:
        html_exc = exc
        if not sm_chapters:
            raise
        logger.debug("Enriquecimiento HTML omitido para %s (usando sitemap): %s", target_url[:70], exc)

    if html_text:
        manga = parse_submanhwa_manga_html(html_text, target_url)
    else:
        manga = SubmanhwaManga(
            title=_slug_to_display_title(slug),
            url=target_url,
            slug=slug,
            chapters=sm_chapters,
        )

    if not manga.chapters and html_text:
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

    if not manga.chapters and sm_chapters:
        manga.chapters = sm_chapters
    elif not manga.chapters and html_exc is not None:
        raise html_exc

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
        ".reading-content img, .page-break img, #readerarea img, img.wp-manga-chapter-img, "
        ".reader-content img, #reader img, .chapter-content img, #chapter-images img, "
        ".chapter-images img, .container-reader img, main img"
    )
    if not img_tags:
        img_tags = soup.select("img")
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
    host_low = (urlparse(chapter.url).hostname or "").lower()
    is_olympus_ch = host_low in {"olympusbiblioteca.com", "www.olympusbiblioteca.com", "olympusxyz.com", "www.olympusxyz.com"}
    if is_olympus_ch:
        from core.olympus_manga import fetch_olympus_chapter_images

        ch_data = await fetch_olympus_chapter_images(chapter.url)
        img_referer = chapter.url
    else:
        ch_data = await fetch_submanhwa_chapter_images(chapter.url)
        img_referer = chapter.url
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
                        referer=img_referer,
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
                    if not is_olympus_ch and attempt == 0 and _has_browser_runtime():
                        async with cf_refresh_lock:
                            try:
                                await _fetch_via_chromium_and_cookies(chapter.url, timeout_sec=24.0)
                            except Exception as cf_exc:
                                logger.debug("Refresco Cloudflare navegador falló (%s): %s", chapter.url[:60], cf_exc)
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

    consecutive_cf_blocks = 0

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
            consecutive_cf_blocks = 0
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
            low_err = str(exc).lower()
            if "403" in low_err or "cloudflare" in low_err:
                consecutive_cf_blocks += 1
                if not cbz_paths and consecutive_cf_blocks >= 3:
                    raise RuntimeError(
                        "SubManhwa bloqueó 3 capítulos seguidos con Cloudflare HTTP 403. "
                        "Puedes elegir la misma obra desde 📚 Olympus Scanlation en /manga o /buscar (sin bloqueo), "
                        "o configurar un proxy residencial con /proxy."
                    ) from exc
            else:
                consecutive_cf_blocks = 0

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
        try:
            cp.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("No se pudo borrar CBZ temporal %s: %s", cp.name, exc)
    try:
        cbz_stage_dir.rmdir()
    except OSError as exc:
        logger.debug("No se pudo limpiar carpeta temporal %s: %s", cbz_stage_dir.name, exc)

    return SubmanhwaPackResult(
        output_path=zip_path,
        mode="zip_pack",
        chapters_packed=len(cbz_paths),
        total_pages=total_pages,
        total_bytes=zip_path.stat().st_size,
        cbz_names=[p.name for p in cbz_paths],
        skipped_chapters=skipped,
    )
