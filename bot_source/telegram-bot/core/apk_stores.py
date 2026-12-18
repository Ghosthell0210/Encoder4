"""Conectores unificados para búsqueda, fichas, versiones y descarga de APKs/XAPKs en Uptodown y APKPure."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
import hashlib
import html as _html
import json
import logging
import os
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, quote, quote_plus, unquote, urljoin, urlparse

import aiohttp

from core import net_guard
from core.ffmpeg_bootstrap import (
    _disk_base_dir,
    _register_local_site_packages,
    build_disk_safe_env,
    ensure_playwright_chromium,
    find_missing_shared_libs,
    find_playwright_chromium_executable,
    has_curl_cffi,
)
from core.web_sniffer import _validate_external_url, is_playwright_available

logger = logging.getLogger("hydrocompress.apk_stores")

UPTODOWN_SEARCH_URL = "https://en.uptodown.com/android/search"
APKPURE_BASE_URL = "https://apkpure.com"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SEARCH_CACHE: dict[str, tuple[float, list[ApkSearchResult]]] = {}
_DETAILS_CACHE: dict[str, tuple[float, ApkAppDetails]] = {}
_SEARCH_TTL_SEC = 180.0
_DETAILS_TTL_SEC = 300.0
_MAX_CACHE_ENTRIES = 64

_APK_EXTS = frozenset({".apk", ".xapk", ".apkm", ".apks"})

_CF_CHALLENGE_MARKERS = (
    "just a moment",
    "cf-browser-verification",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
    "_cf_chl_opt",
)


@dataclass(slots=True)
class ApkSearchResult:
    """Resultado de búsqueda en Uptodown o APKPure."""

    store: Literal["uptodown", "apkpure"]
    item_id: str
    title: str
    url: str
    package_id: str = ""
    developer: str = ""
    version: str = ""
    icon_url: str = ""
    summary: str = ""

    @property
    def store_badge(self) -> str:
        return "🟢" if self.store == "uptodown" else "🔵"

    @property
    def store_label(self) -> str:
        return "Uptodown" if self.store == "uptodown" else "APKPure"


@dataclass(slots=True)
class ApkVersionOption:
    """Versión específica disponible para descarga en una tienda APK."""

    version_id: str
    version: str
    url: str
    package_type: str = "APK"
    size_text: str = ""
    size_bytes: int = 0
    date_text: str = ""
    android_req: str = ""


@dataclass(slots=True)
class ApkAppDetails:
    """Ficha detallada de aplicación Android con historial de versiones."""

    store: Literal["uptodown", "apkpure"]
    title: str
    url: str
    package_id: str = ""
    developer: str = ""
    version: str = ""
    size_text: str = ""
    size_bytes: int = 0
    package_type: str = "APK"
    android_req: str = ""
    updated_at: str = ""
    rating: str = ""
    icon_url: str = ""
    overview: str = ""
    latest_download_page: str = ""
    versions: list[ApkVersionOption] = field(default_factory=list)


@dataclass(slots=True)
class ApkDownloadTarget:
    """Destino final resuelto para descargar un paquete .apk / .xapk."""

    download_url: str
    filename: str
    package_type: str = "APK"
    size_bytes: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    cookies: list[dict[str, Any]] = field(default_factory=list)
    title: str = ""
    version: str = ""
    package_id: str = ""


def clear_apk_store_cache() -> None:
    _SEARCH_CACHE.clear()
    _DETAILS_CACHE.clear()


def _stable_id(prefix: str, key: str) -> str:
    digest = hashlib.md5((key or "").strip().lower().encode("utf-8")).hexdigest()[:10]
    return f"{prefix}_{digest}"


def _clean_text(raw: str) -> str:
    return " ".join(_html.unescape(raw or "").split()).strip()


def _clean_url(raw: str, base: str) -> str:
    txt = _html.unescape((raw or "").strip())
    if not txt or txt.startswith(("javascript:", "data:", "#")):
        return ""
    if txt.startswith("//"):
        return f"https:{txt}"
    return urljoin(base, txt)


def _looks_like_cf_challenge(text: str, status_code: int = 200) -> bool:
    low = (text or "").lower()
    if status_code in {403, 503} and any(m in low for m in _CF_CHALLENGE_MARKERS):
        return True
    return any(m in low for m in _CF_CHALLENGE_MARKERS)


def _parse_size_to_bytes(size_str: str) -> int:
    clean = _clean_text(size_str).replace(",", ".")
    m = re.search(r"(\d+(?:\.\d+)?)\s*(GB|GiB|MB|MiB|KB|KiB|B)\b", clean, re.IGNORECASE)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).lower()
    mult = {
        "b": 1,
        "kb": 1024,
        "kib": 1024,
        "mb": 1024**2,
        "mib": 1024**2,
        "gb": 1024**3,
        "gib": 1024**3,
    }.get(unit, 1)
    return max(0, int(val * mult))


def is_uptodown_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    if not host:
        return False
    if host.startswith("dw.uptodown."):
        return False
    return host == "uptodown.com" or host.endswith(".uptodown.com")


def is_apkpure_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    if not host:
        return False
    if host.startswith("d.apkpure."):
        return False
    return host == "apkpure.com" or host.endswith(".apkpure.com") or host == "apkpure.net" or host.endswith(".apkpure.net")


def is_apk_store_url(url: str) -> bool:
    return is_uptodown_url(url) or is_apkpure_url(url)


def normalize_package_type(raw_type: str = "", url_or_name: str = "") -> str:
    low = f"{raw_type} {url_or_name}".lower()
    if ".xapk" in low or "xapk" in low:
        return "XAPK"
    if ".apkm" in low or "apkm" in low:
        return "APKM"
    if ".apks" in low or "apks" in low:
        return "APKS"
    return "APK"


def _is_probable_banner_or_screenshot_url(url: str) -> bool:
    low = (url or "").lower()
    return any(
        tok in low
        for tok in (
            "/screen/",
            "/screens/",
            "/screenshot",
            "feature-graphic",
            "feature_graphic",
            "/banner",
            "_banner",
        )
    )


def _is_generic_ui_icon_url(url: str) -> bool:
    low = (url or "").lower().split("?", 1)[0]
    if not low:
        return True
    if low.endswith(".svg"):
        return True
    return any(
        tok in low
        for tok in (
            "favicon",
            "apple-touch-icon",
            "default-icon",
            "default_icon",
            "placeholder",
            "avatar",
            "no-icon",
            "no_icon",
            "/chrome.",
            "/chrome-",
            "chrome_icon",
            "chrome-icon",
            "google-chrome-icon",
            "browser-icon",
            "browser_icon",
            "/logo",
            "site-logo",
            "utd-logo",
            "uptodown-logo",
            "apkpure-logo",
            "/assets/images/",
            "/static/images/",
            "/ui/",
            "/badges/",
            "/badge/",
        )
    )


def _is_probable_app_icon_url(url: str) -> bool:
    low = (url or "").lower()
    if not low or _is_probable_banner_or_screenshot_url(low) or _is_generic_ui_icon_url(low):
        return False
    return "/icon/" in low or "/icons/" in low or "app-icon" in low or "icon." in low


def is_official_store_icon_url(url: str) -> bool:
    """Devuelve True si el icono proviene de la CDN oficial de Google Play o App Store."""
    low = (url or "").lower()
    return "play-lh.googleusercontent.com" in low or "mzstatic.com" in low


def _is_mismatched_chrome_icon(
    url: str,
    alt: str = "",
    app_title: str = "",
    package_id: str = "",
) -> bool:
    """Detecta iconos de Chrome/navegador colados en la ficha de otra app."""
    pkg_low = (package_id or "").lower()
    title_low = (app_title or "").lower()
    if "chrome" in pkg_low or "chrome" in title_low:
        return False
    low = (url or "").lower().split("?", 1)[0]
    alt_low = (alt or "").lower()
    chrome_url_tokens = (
        "/chrome.",
        "/chrome-",
        "chrome_icon",
        "chrome-icon",
        "chrome_logo",
        "chrome-logo",
        "google_chrome",
        "google-chrome",
        "com.android.chrome",
        "chrome_ext",
        "browser-icon",
        "browser_icon",
        "browser_logo",
        "browser-logo",
    )
    if any(tok in low for tok in chrome_url_tokens):
        return True
    if alt_low and ("google chrome" in alt_low or re.search(r"\bchrome\b", alt_low)):
        return True
    return False


_APP_ICON_FALLBACK_CACHE: dict[str, tuple[float, str]] = {}
_APP_ICON_FALLBACK_TTL_SEC = 3600.0


async def resolve_official_app_icon(
    package_id: str = "",
    title: str = "",
    *,
    allow_itunes: bool = True,
) -> str:
    """Obtiene el icono oficial de una app desde Google Play Store o App Store/iTunes sin API key."""
    pkg = (package_id or "").strip()
    clean_t = _clean_text(title)
    cache_key = f"{pkg.lower()}|{clean_t.lower()}|itunes={int(allow_itunes)}"
    now = time.monotonic()
    cached = _APP_ICON_FALLBACK_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _APP_ICON_FALLBACK_TTL_SEC:
        return cached[1]

    icon_out = ""
    # 1) Google Play Store (por package_id exacto -> og:image oficial 512px)
    if pkg and re.match(r"^[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z0-9_]+)+$", pkg):
        play_url = f"https://play.google.com/store/apps/details?id={quote(pkg)}&hl=es&gl=US"
        try:
            play_html = await _fetch_store_html(play_url, referer="https://play.google.com/")
            if play_html:
                m_og = re.search(
                    r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)["\']',
                    play_html,
                    re.IGNORECASE,
                )
                if not m_og:
                    m_og = re.search(
                        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\']',
                        play_html,
                        re.IGNORECASE,
                    )
                if m_og:
                    cand = _clean_url(m_og.group(1), "https://play.google.com")
                    if cand and not _is_generic_ui_icon_url(cand) and "play-lh.googleusercontent.com" in cand.lower():
                        icon_out = cand
        except Exception as exc:
            logger.warning("Respaldo icono Google Play falló (%s): %s", pkg, exc)

    # 2) Apple App Store / iTunes Search API (sin API key -> artworkUrl512)
    if allow_itunes and not icon_out and len(clean_t) >= 2:
        itunes_url = f"https://itunes.apple.com/search?term={quote_plus(clean_t)}&entity=software&limit=3"
        try:
            raw_json = await _fetch_store_html(itunes_url, referer="https://apps.apple.com/")
            if raw_json:
                payload = json.loads(raw_json)
                results = payload.get("results") if isinstance(payload, dict) else None
                if isinstance(results, list):
                    t_low = clean_t.lower()
                    best_url = ""
                    best_score = -1
                    for entry in results:
                        if not isinstance(entry, dict):
                            continue
                        track_name = _clean_text(str(entry.get("trackName") or "")).lower()
                        art = str(entry.get("artworkUrl512") or entry.get("artworkUrl100") or "").strip()
                        if not art.startswith(("http://", "https://")) or _is_generic_ui_icon_url(art):
                            continue
                        sc = 0
                        if track_name == t_low:
                            sc += 100
                        elif t_low in track_name or track_name in t_low:
                            sc += 55
                        q_toks = [w for w in re.split(r"[\W_]+", t_low) if len(w) >= 2]
                        if q_toks:
                            hits = sum(1 for w in q_toks if w in track_name)
                            if hits == 0 and sc == 0:
                                continue
                            sc += hits * 15
                        if sc > best_score:
                            best_score = sc
                            best_url = art
                    if best_url and best_score >= 30:
                        icon_out = best_url
        except Exception as exc:
            logger.warning("Respaldo icono iTunes falló (%s): %s", clean_t[:40], exc)

    if len(_APP_ICON_FALLBACK_CACHE) >= _MAX_CACHE_ENTRIES:
        _APP_ICON_FALLBACK_CACHE.pop(next(iter(_APP_ICON_FALLBACK_CACHE)), None)
    _APP_ICON_FALLBACK_CACHE[cache_key] = (now, icon_out)
    return icon_out


def clean_apk_version(version: str, title: str = "") -> str:
    """Elimina prefijos repetidos del nombre de la app y 'v' duplicadas en la versión."""
    ver = _clean_text(version)
    if not ver:
        return ""
    ver = re.sub(r"^(?:versión|version|ver\.?|v)\s*", "", ver, flags=re.IGNORECASE).strip()

    clean_title = _clean_text(title)
    if clean_title:
        title_words = [w for w in re.split(r"[\W_]+", clean_title) if w]
        if title_words:
            pattern = r"^\s*" + r"[\W_]*".join(re.escape(w) for w in title_words) + r"[\W_]*"
            stripped = re.sub(pattern, "", ver, flags=re.IGNORECASE).strip()
            if stripped and any(ch.isdigit() for ch in stripped):
                ver = stripped
            elif len(title_words[0]) >= 3:
                m_first = re.match(
                    rf"^{re.escape(title_words[0])}[\W_]+(\d[\w.\-+]*.*)$",
                    ver,
                    flags=re.IGNORECASE,
                )
                if m_first:
                    ver = m_first.group(1).strip()

    m_lead = re.match(
        r"^[a-zA-ZÀ-ÿ][a-zA-ZÀ-ÿ0-9\s:®™©\-_.]{1,48}?\s+(\d+(?:\.\d+)+[\w.\-+]*)$",
        ver,
    )
    if m_lead:
        ver = m_lead.group(1).strip()

    ver = re.sub(r"^(?:versión|version|ver\.?|v)\s*", "", ver, flags=re.IGNORECASE).strip()
    return ver


def build_apk_filename(
    title: str,
    version: str = "",
    package_id: str = "",
    package_type: str = "APK",
    fallback_name: str = "app.apk",
) -> str:
    """Construye un nombre de archivo legible y seguro conservando la extensión real (.apk/.xapk)."""
    pkg_ext = f".{(package_type or 'apk').strip('.').lower()}"
    if pkg_ext not in _APK_EXTS:
        pkg_ext = ".apk"
    base_title = _clean_text(title) or Path(fallback_name).stem or "app"
    # Eliminar si ya trae extensión al final
    for ext in _APK_EXTS:
        if base_title.lower().endswith(ext):
            base_title = base_title[: -len(ext)].strip()
            break
    base_title = re.sub(r"[®™©]+", "", base_title)
    base_title = re.sub(r"[:/\\|]+", " ", base_title)
    base_title = " ".join(base_title.split()).strip(" ._-") or "aplicacion"
    parts = [base_title]
    ver = clean_apk_version(version, base_title)
    if ver and ver.lower() not in base_title.lower():
        parts.append(f"v{ver}")
    pkg = _clean_text(package_id)
    if pkg and "." in pkg and pkg.lower() not in base_title.lower():
        parts.append(f"[{pkg}]")
    joined = " ".join(parts)
    safe = "".join(c if (c.isalnum() or c in " -_.()[]") else " " for c in joined)
    safe = re.sub(r"_+", "_", safe)
    safe = " ".join(safe.split()).strip(" ._")[:150].strip(" ._")
    if not safe:
        safe = "aplicacion"
    return f"{safe}{pkg_ext}"


async def _fetch_browser_html(
    url: str,
    *,
    bin_dir: Path | None = None,
    timeout_sec: float = 25.0,
) -> tuple[str, list[dict[str, Any]]]:
    """Obtiene HTML y cookies usando Playwright headless cuando la tienda exige desafío JS."""
    val_url = _validate_external_url(url)
    safe_env = build_disk_safe_env(bin_dir)
    _register_local_site_packages(_disk_base_dir(bin_dir))
    exe = find_playwright_chromium_executable(bin_dir)
    if not is_playwright_available() or exe is None or bool(find_missing_shared_libs(exe, safe_env)):
        ok, _msg = await asyncio.to_thread(ensure_playwright_chromium, bin_dir)
        if not ok:
            return "", []
        safe_env = build_disk_safe_env(bin_dir)
        exe = find_playwright_chromium_executable(bin_dir)
    if safe_env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = safe_env["LD_LIBRARY_PATH"]

    from playwright.async_api import async_playwright

    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "env": safe_env,
        "args": [
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--mute-audio",
            "--disable-blink-features=AutomationControlled",
        ],
    }
    if exe is not None and os.path.exists(exe):
        launch_kwargs["executable_path"] = str(exe)
    pw_proxy = net_guard.playwright_proxy_config(net_guard.get_active_proxy(val_url))
    if pw_proxy is not None:
        launch_kwargs["proxy"] = pw_proxy

    html_out = ""
    cookies_out: list[dict[str, Any]] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(**launch_kwargs)
        try:
            ctx = await browser.new_context(
                user_agent=_UA,
                locale="es-ES",
                viewport={"width": 1280, "height": 720},
                ignore_https_errors=True,
            )
            page = await ctx.new_page()
            with contextlib.suppress(Exception):
                await page.goto(val_url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
            for _ in range(10):
                html_out = await page.content()
                if html_out and not _looks_like_cf_challenge(html_out):
                    break
                await asyncio.sleep(0.8)
            cookies_out = await ctx.cookies()
        finally:
            with contextlib.suppress(Exception):
                await browser.close()
    return html_out or "", cookies_out


async def _fetch_store_html(
    url: str,
    *,
    referer: str = "",
    timeout_sec: float = 18.0,
    allow_browser_fallback: bool = True,
    bin_dir: Path | None = None,
) -> str:
    val_url = _validate_external_url(url)
    hdrs: dict[str, str] = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    if referer:
        hdrs["Referer"] = referer

    challenge_seen = False
    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=timeout_sec) as sess:
                resp = await sess.get(val_url, headers=hdrs, allow_redirects=True)
                txt = resp.text or ""
                if resp.status_code < 400 and txt and not _looks_like_cf_challenge(txt, resp.status_code):
                    return txt
                if _looks_like_cf_challenge(txt, resp.status_code) or resp.status_code in {403, 503}:
                    challenge_seen = True
        except Exception as exc:
            logger.debug("curl_cffi GET APK store falló (%s): %s", val_url[:80], exc)

    try:
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
            async with sess.get(val_url, allow_redirects=True) as resp:
                txt = await resp.text(errors="replace")
                if resp.status < 400 and txt and not _looks_like_cf_challenge(txt, resp.status):
                    return txt
                if _looks_like_cf_challenge(txt, resp.status) or resp.status in {403, 503}:
                    challenge_seen = True
    except Exception as exc:
        logger.debug("aiohttp GET APK store falló (%s): %s", val_url[:80], exc)

    if allow_browser_fallback and challenge_seen:
        try:
            pw_html, _cks = await _fetch_browser_html(val_url, bin_dir=bin_dir, timeout_sec=max(20.0, timeout_sec))
            if pw_html and not _looks_like_cf_challenge(pw_html):
                return pw_html
        except Exception as exc:
            logger.debug("Playwright HTML APK store falló (%s): %s", val_url[:80], exc)
    return ""


async def _fetch_store_json(
    url: str,
    *,
    referer: str = "",
    timeout_sec: float = 15.0,
) -> Any:
    val_url = _validate_external_url(url)
    hdrs: dict[str, str] = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    if referer:
        hdrs["Referer"] = referer

    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=timeout_sec) as sess:
                resp = await sess.get(val_url, headers=hdrs, allow_redirects=True)
                if resp.status_code < 400 and resp.text:
                    return json.loads(resp.text)
        except Exception as exc:
            logger.debug("curl_cffi JSON APK store falló (%s): %s", val_url[:80], exc)

    try:
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
            async with sess.get(val_url, allow_redirects=True) as resp:
                if resp.status < 400:
                    raw = await resp.text(errors="replace")
                    return json.loads(raw)
    except Exception as exc:
        logger.debug("aiohttp JSON APK store falló (%s): %s", val_url[:80], exc)
    return None


# ==============================================================================
# PARSERS Y CONECTOR UPTODOWN
# ==============================================================================


class _UptodownSearchParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.results: list[ApkSearchResult] = []
        self._in_card = False
        self._card_depth = 0
        self._in_name = False
        self._in_desc = False
        self._capture_link = False
        self._cur_url = ""
        self._cur_title: list[str] = []
        self._cur_title_attr = ""
        self._cur_desc: list[str] = []
        self._cur_icon = ""

    def _flush_card(self) -> None:
        title = _clean_text("".join(self._cur_title)) or _clean_text(self._cur_title_attr)
        url = _canonical_uptodown_app_url(self._cur_url)
        desc = _clean_text("".join(self._cur_desc))
        if title and url:
            self.results.append(
                ApkSearchResult(
                    store="uptodown",
                    item_id=_stable_id("ud", url),
                    title=title,
                    url=url,
                    icon_url=self._cur_icon,
                    summary=desc,
                )
            )
        self._in_card = False
        self._card_depth = 0
        self._in_name = False
        self._in_desc = False
        self._capture_link = False
        self._cur_url = ""
        self._cur_title.clear()
        self._cur_title_attr = ""
        self._cur_desc.clear()
        self._cur_icon = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls = amap.get("class", "")
        cls_tokens = set(cls.lower().split())

        if not self._in_card and tag == "div" and (
            "item" in cls_tokens or "search-result" in cls_tokens
        ):
            self._in_card = True
            self._card_depth = 1
            return

        if self._in_card:
            if tag == "div":
                self._card_depth += 1
            if tag == "div" and "name" in cls_tokens:
                self._in_name = True
            elif tag == "div" and "description" in cls_tokens:
                self._in_desc = True
            elif tag == "a":
                href = _clean_url(amap.get("href", ""), self.base_url)
                if href and ".uptodown.com/android" in href.lower():
                    if not self._cur_url:
                        self._cur_url = href
                    if self._in_name:
                        self._capture_link = True
                    if amap.get("title") and not self._cur_title_attr:
                        self._cur_title_attr = amap["title"]
            elif tag == "img" and not self._cur_icon:
                src = amap.get("data-src") or amap.get("src") or ""
                if src and not src.startswith("data:"):
                    self._cur_icon = _clean_url(src, self.base_url)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_card:
            return
        if tag == "a":
            self._capture_link = False
        if tag == "div":
            self._in_name = False
            self._in_desc = False
            self._card_depth -= 1
            if self._card_depth <= 0:
                self._flush_card()

    def handle_data(self, data: str) -> None:
        if not self._in_card or not data:
            return
        if self._capture_link or self._in_name:
            self._cur_title.append(data)
        elif self._in_desc:
            self._cur_desc.append(data)


class _UptodownAppParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self.developer = ""
        self.version = ""
        self.package_id = ""
        self.size_text = ""
        self.android_req = ""
        self.updated_at = ""
        self.rating = ""
        self.icon_url = ""
        self._og_icon_url = ""
        self._icon_locked = False
        self.overview = ""
        self.latest_download_page = ""
        self.app_code = ""
        self.package_type = "APK"

        self._in_h1 = False
        self._h1_buf: list[str] = []
        self._in_ver = False
        self._ver_buf: list[str] = []
        self._in_author = False
        self._author_buf: list[str] = []
        self._in_desc = False
        self._desc_depth = 0
        self._desc_buf: list[str] = []
        self._in_rating = False
        self._rating_buf: list[str] = []
        self._in_td = False
        self._td_buf: list[str] = []
        self._row_cells: list[str] = []
        self._in_tr = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls = amap.get("class", "")
        cls_tokens = set(cls.lower().split())
        eid = amap.get("id", "").lower()

        if amap.get("data-code") and not self.app_code:
            dc = amap["data-code"].strip()
            if dc.isdigit():
                self.app_code = dc

        if tag == "meta":
            prop = (amap.get("property") or amap.get("name") or "").lower()
            content = (amap.get("content") or "").strip()
            if prop in {"og:image", "twitter:image"} and content and not self._og_icon_url:
                cand_og = _clean_url(content, self.base_url)
                if cand_og and not _is_generic_ui_icon_url(cand_og):
                    self._og_icon_url = cand_og
            elif prop == "description" and content and not self.overview:
                self.overview = _clean_text(content)

        if tag == "h1" and (eid == "detail-app-name" or "name" in cls_tokens or not self.title):
            self._in_h1 = True
            self._h1_buf.clear()
        elif tag in {"div", "span"} and "version" in cls_tokens and not self.version:
            self._in_ver = True
            self._ver_buf.clear()
        elif tag in {"a", "div", "span"} and (
            eid in {"author-link", "detail-app-author"} or "autor" in cls_tokens or "author" in cls_tokens
        ):
            if not self.developer:
                self._in_author = True
                self._author_buf.clear()
        elif tag == "img":
            src = amap.get("data-original") or amap.get("data-src") or amap.get("src") or ""
            cleaned_src = _clean_url(src, self.base_url) if src and not src.startswith("data:") else ""
            if (
                cleaned_src
                and not _is_probable_banner_or_screenshot_url(cleaned_src)
                and not _is_generic_ui_icon_url(cleaned_src)
            ):
                is_exact_detail_icon = (
                    eid == "detail-app-icon"
                    or (amap.get("itemprop") == "image" and "/icon/" in cleaned_src.lower())
                )
                is_icon_attr = (
                    is_exact_detail_icon
                    or "app-icon" in cls_tokens
                    or "icon" in cls_tokens
                    or "icon" in eid
                    or _is_probable_app_icon_url(cleaned_src)
                )
                if is_exact_detail_icon:
                    self.icon_url = cleaned_src
                    self._icon_locked = True
                elif is_icon_attr and not self._icon_locked and not self.icon_url:
                    self.icon_url = cleaned_src
        elif tag == "div" and ("text-description" in cls_tokens or eid == "detail-description"):
            self._in_desc = True
            self._desc_depth = 1
        elif self._in_desc and tag == "div":
            self._desc_depth += 1
        elif tag in {"span", "div"} and (eid == "rating-inner-text" or "rating" in cls_tokens) and not self.rating:
            self._in_rating = True
            self._rating_buf.clear()
        elif tag == "a":
            href = _clean_url(amap.get("href", ""), self.base_url)
            if href and "/android/download" in href.lower() and not self.latest_download_page:
                self.latest_download_page = href
        elif tag == "tr":
            self._in_tr = True
            self._row_cells.clear()
        elif self._in_tr and tag in {"td", "th"}:
            self._in_td = True
            self._td_buf.clear()

    def handle_endtag(self, tag: str) -> None:
        if tag == "h1" and self._in_h1:
            self._in_h1 = False
            t = _clean_text("".join(self._h1_buf))
            if t and not self.title:
                self.title = t
        elif tag in {"div", "span"} and self._in_ver:
            self._in_ver = False
            v = _clean_text("".join(self._ver_buf))
            if v and not self.version:
                self.version = v
        elif tag in {"a", "div", "span"} and self._in_author:
            self._in_author = False
            a = _clean_text("".join(self._author_buf))
            if a and not self.developer:
                self.developer = a
        elif self._in_desc and tag == "div":
            self._desc_depth -= 1
            if self._desc_depth <= 0:
                self._in_desc = False
                d = _clean_text("".join(self._desc_buf))
                if d:
                    self.overview = d
        elif tag in {"span", "div"} and self._in_rating:
            self._in_rating = False
            r = _clean_text("".join(self._rating_buf))
            if r and re.search(r"\d", r):
                self.rating = r
        elif self._in_tr and tag in {"td", "th"} and self._in_td:
            self._in_td = False
            cell = _clean_text("".join(self._td_buf))
            if cell:
                self._row_cells.append(cell)
        elif self._in_tr and tag == "tr":
            self._in_tr = False
            if len(self._row_cells) >= 2:
                k = self._row_cells[0].lower()
                val = self._row_cells[1]
                if any(tok in k for tok in ("package", "paquete")) and "." in val:
                    self.package_id = val
                elif any(tok in k for tok in ("size", "tamaño")) and not self.size_text:
                    self.size_text = val
                elif any(tok in k for tok in ("requires", "requiere", "android")) and not self.android_req:
                    self.android_req = val
                elif any(tok in k for tok in ("date", "fecha", "updated")) and not self.updated_at:
                    self.updated_at = val

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_h1:
            self._h1_buf.append(data)
        if self._in_ver:
            self._ver_buf.append(data)
        if self._in_author:
            self._author_buf.append(data)
        if self._in_desc:
            self._desc_buf.append(data)
        if self._in_rating:
            self._rating_buf.append(data)
        if self._in_td:
            self._td_buf.append(data)


class _UptodownVersionsParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.versions: list[ApkVersionOption] = []
        self._in_row = False
        self._row_depth = 0
        self._cur_url = ""
        self._cur_type = "APK"
        self._in_ver = False
        self._ver_buf: list[str] = []
        self._in_date = False
        self._date_buf: list[str] = []
        self._in_size = False
        self._size_buf: list[str] = []
        self._in_sdk = False
        self._sdk_buf: list[str] = []

    def _flush(self) -> None:
        ver = _clean_text("".join(self._ver_buf))
        if ver and self._cur_url:
            sz_txt = _clean_text("".join(self._size_buf))
            self.versions.append(
                ApkVersionOption(
                    version_id=_stable_id("uv", self._cur_url),
                    version=ver,
                    url=self._cur_url,
                    package_type=self._cur_type,
                    size_text=sz_txt,
                    size_bytes=_parse_size_to_bytes(sz_txt),
                    date_text=_clean_text("".join(self._date_buf)),
                    android_req=_clean_text("".join(self._sdk_buf)),
                )
            )
        self._in_row = False
        self._row_depth = 0
        self._cur_url = ""
        self._cur_type = "APK"
        self._in_ver = False
        self._in_date = False
        self._in_size = False
        self._in_sdk = False
        self._ver_buf.clear()
        self._date_buf.clear()
        self._size_buf.clear()
        self._sdk_buf.clear()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls = amap.get("class", "")
        cls_tokens = set(cls.lower().split())

        if not self._in_row and tag == "div" and (amap.get("data-url") or "version-item" in cls_tokens):
            du = _clean_url(amap.get("data-url", ""), self.base_url)
            if du:
                self._in_row = True
                self._row_depth = 1
                self._cur_url = du
                return

        if not self._in_row:
            if tag == "a":
                href = _clean_url(amap.get("href", ""), self.base_url)
                if href and re.search(r"/android/download/\d+", href):
                    self._in_row = True
                    self._row_depth = 1
                    self._cur_url = href
            return

        if tag == "div":
            self._row_depth += 1
        if "version" in cls_tokens:
            self._in_ver = True
        elif "date" in cls_tokens:
            self._in_date = True
        elif "size" in cls_tokens:
            self._in_size = True
        elif "sdkversion" in cls_tokens or "sdk" in cls_tokens:
            self._in_sdk = True
        elif "type" in cls_tokens:
            pass
        elif tag == "a" and not self._cur_url:
            href = _clean_url(amap.get("href", ""), self.base_url)
            if href:
                self._cur_url = href

    def handle_endtag(self, tag: str) -> None:
        if not self._in_row:
            return
        if tag in {"span", "div"}:
            self._in_ver = False
            self._in_date = False
            self._in_size = False
            self._in_sdk = False
        if tag == "div":
            self._row_depth -= 1
            if self._row_depth <= 0:
                self._flush()
        elif tag == "a" and self._row_depth == 1:
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self._in_row or not data:
            return
        low = data.strip().lower()
        if low in {"xapk", "apk", "apkm", "apks"}:
            self._cur_type = low.upper()
        if self._in_ver:
            self._ver_buf.append(data)
        elif self._in_date:
            self._date_buf.append(data)
        elif self._in_size:
            self._size_buf.append(data)
        elif self._in_sdk:
            self._sdk_buf.append(data)


def _canonical_uptodown_app_url(raw_url: str) -> str:
    clean = (raw_url or "").split("#", 1)[0].split("?", 1)[0].strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    path = parsed.path or "/"
    m = re.match(r"^(/android)(?:/.*)?$", path, re.IGNORECASE)
    if m:
        return f"{parsed.scheme or 'https'}://{parsed.netloc}/android"
    return clean


def _parse_uptodown_download_page(html_text: str, page_url: str) -> tuple[str, str, str]:
    """Extrae (download_url, package_type, size_text) de una página de descarga de Uptodown."""
    pkg_type = "XAPK" if re.search(r">\s*XAPK\s*<|\bxapk\b", html_text[:60000], re.IGNORECASE) else "APK"
    sz_m = re.search(r"(\d+(?:[.,]\d+)?\s*(?:MB|GB|KB))", html_text, re.IGNORECASE)
    size_txt = sz_m.group(1) if sz_m else ""

    # 1. Enlace directo explícito a dw.uptodown.net / dw.utdstc.com
    m_dw = re.search(
        r'https?://dw\.(?:uptodown\.net|utdstc\.com)/[^\s"\'<>]+',
        html_text,
        re.IGNORECASE,
    )
    if m_dw:
        return _html.unescape(m_dw.group(0)), pkg_type, size_txt

    # 2. Botón #detail-download-button con atributo data-url
    m_btn = re.search(
        r'<button[^>]+(?:id=["\']detail-download-button["\']|class=["\'][^"\']*download[^"\']*["\'])[^>]*>',
        html_text,
        re.IGNORECASE,
    )
    if m_btn:
        m_du = re.search(r'data-url=["\']([^"\']+)["\']', m_btn.group(0), re.IGNORECASE)
        if m_du:
            du = _html.unescape(m_du.group(1)).strip()
            if du.startswith("http"):
                return du, pkg_type, size_txt
            if du.startswith("/"):
                return urljoin(page_url, du), pkg_type, size_txt
            return f"https://dw.uptodown.net/dwn/{du.lstrip('/')}", pkg_type, size_txt

    # 3. Cualquier data-url que no sea ruta de navegación interna
    for du in re.findall(r'data-url=["\']([^"\']+)["\']', html_text, re.IGNORECASE):
        clean_du = _html.unescape(du).strip()
        if not clean_du or clean_du.startswith("#"):
            continue
        if len(clean_du) >= 32 and "/" not in clean_du:
            return f"https://dw.uptodown.net/dwn/{clean_du}", pkg_type, size_txt
        if "dw.uptodown" in clean_du or "/post-download" in clean_du:
            return urljoin(page_url, clean_du), pkg_type, size_txt

    # 4. Formulario o enlace post-download
    m_pd = re.search(r'["\']([^"\']+/android/post-download/[^"\']+)["\']', html_text, re.IGNORECASE)
    if m_pd:
        return urljoin(page_url, _html.unescape(m_pd.group(1))), pkg_type, size_txt

    return "", pkg_type, size_txt


async def search_uptodown(query: str, *, limit: int = 0) -> list[ApkSearchResult]:
    clean_q = " ".join((query or "").split()).strip()
    if not clean_q:
        return []
    max_results = int(limit or 0)
    cache_key = f"ud:{clean_q.lower()}"
    now = time.monotonic()
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _SEARCH_TTL_SEC:
        return list(cached[1][:max_results] if max_results > 0 else cached[1])

    q_enc = quote_plus(clean_q)
    search_url = f"{UPTODOWN_SEARCH_URL}?q={q_enc}"
    html_text = await _fetch_store_html(search_url, referer="https://en.uptodown.com/android")
    if not html_text:
        return []
    parser = _UptodownSearchParser(search_url)
    parser.feed(html_text)
    all_parsed = list(parser.results)

    pg_nums = [int(m) for m in re.findall(r"(?:[?&]|&amp;)page=(\d+)", html_text, re.IGNORECASE)]
    max_pg = min(max(pg_nums), 15) if pg_nums else 1
    if max_pg > 1 and (max_results <= 0 or len(all_parsed) < max_results):
        for pg in range(2, max_pg + 1):
            more_html = await _fetch_store_html(f"{UPTODOWN_SEARCH_URL}?q={q_enc}&page={pg}", referer=search_url)
            if not more_html:
                break
            p2 = _UptodownSearchParser(search_url)
            p2.feed(more_html)
            if not p2.results:
                break
            all_parsed.extend(p2.results)

    seen: set[str] = set()
    out: list[ApkSearchResult] = []
    for item in all_parsed:
        norm = item.url.rstrip("/").lower()
        if norm in seen:
            continue
        seen.add(norm)
        out.append(item)
    if out:
        if len(_SEARCH_CACHE) >= _MAX_CACHE_ENTRIES:
            _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)), None)
        _SEARCH_CACHE[cache_key] = (now, list(out))
    return out[:max_results] if max_results > 0 else out


async def fetch_uptodown_details(url: str) -> ApkAppDetails | None:
    app_url = _canonical_uptodown_app_url(_validate_external_url(url))
    if not app_url:
        return None
    cache_key = f"ud_app:{app_url.lower()}"
    now = time.monotonic()
    cached = _DETAILS_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _DETAILS_TTL_SEC:
        return cached[1]

    html_text = await _fetch_store_html(app_url, referer="https://en.uptodown.com/android")
    if not html_text:
        return None
    parser = _UptodownAppParser(app_url)
    parser.feed(html_text)

    if not parser.package_id:
        m_pkg = re.search(
            r'<(?:td|span|div)[^>]*>\s*(?:Package Name|Nombre del paquete)\s*</(?:td|span|div)>\s*'
            r'<(?:td|span|div)[^>]*>\s*([a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+)\s*<',
            html_text,
            re.IGNORECASE,
        )
        if m_pkg:
            parser.package_id = m_pkg.group(1).strip()

    latest_dl = parser.latest_download_page or f"{app_url.rstrip('/')}/download"

    versions: list[ApkVersionOption] = []
    # Intentar API JSON de versiones de Uptodown si app_code está disponible
    if parser.app_code:
        parsed_u = urlparse(app_url)
        ver_api = f"{parsed_u.scheme}://{parsed_u.netloc}/android/apps/{parser.app_code}/versions"
        data = await _fetch_store_json(ver_api, referer=app_url)
        raw_list = data.get("data") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if isinstance(raw_list, list):
            for entry in raw_list[:24]:
                if not isinstance(entry, dict):
                    continue
                ver_lbl = clean_apk_version(
                    str(entry.get("version") or entry.get("versionName") or ""),
                    parser.title,
                )
                ver_url = _clean_url(
                    str(entry.get("versionURL") or entry.get("url") or entry.get("downloadURL") or ""),
                    app_url,
                )
                if not ver_lbl or not ver_url:
                    continue
                sz = _clean_text(str(entry.get("size") or ""))
                kind = normalize_package_type(str(entry.get("kind") or entry.get("fileType") or ""), ver_url)
                versions.append(
                    ApkVersionOption(
                        version_id=_stable_id("uv", ver_url),
                        version=ver_lbl,
                        url=ver_url,
                        package_type=kind,
                        size_text=sz,
                        size_bytes=_parse_size_to_bytes(sz),
                        date_text=_clean_text(str(entry.get("lastUpdate") or entry.get("date") or "")),
                        android_req=_clean_text(str(entry.get("sdkVersion") or "")),
                    )
                )

    if not versions:
        ver_html = await _fetch_store_html(f"{app_url.rstrip('/')}/versions", referer=app_url)
        if ver_html:
            vp = _UptodownVersionsParser(app_url)
            vp.feed(ver_html)
            for v_opt in vp.versions:
                v_opt.version = clean_apk_version(v_opt.version, parser.title) or v_opt.version
            versions = vp.versions[:24]

    cleaned_title = parser.title or urlparse(app_url).netloc.split(".")[0].replace("-", " ").title()
    cleaned_ver = clean_apk_version(parser.version, cleaned_title)
    if versions:
        parser.package_type = versions[0].package_type or parser.package_type
        if not cleaned_ver:
            cleaned_ver = clean_apk_version(versions[0].version, cleaned_title)
        if not parser.size_text and versions[0].size_text:
            parser.size_text = versions[0].size_text

    chosen_icon = parser.icon_url or parser._og_icon_url
    if _is_generic_ui_icon_url(chosen_icon) or _is_mismatched_chrome_icon(
        chosen_icon,
        app_title=cleaned_title,
        package_id=parser.package_id,
    ):
        chosen_icon = ""
    if parser.package_id:
        play_icon = await resolve_official_app_icon(
            package_id=parser.package_id,
            title=cleaned_title,
            allow_itunes=False,
        )
        if play_icon:
            chosen_icon = play_icon
    if not chosen_icon:
        fb_icon = await resolve_official_app_icon(
            package_id=parser.package_id,
            title=cleaned_title,
            allow_itunes=True,
        )
        if fb_icon:
            chosen_icon = fb_icon
    details = ApkAppDetails(
        store="uptodown",
        title=cleaned_title,
        url=app_url,
        package_id=parser.package_id,
        developer=parser.developer,
        version=cleaned_ver,
        size_text=parser.size_text,
        size_bytes=_parse_size_to_bytes(parser.size_text),
        package_type=parser.package_type,
        android_req=parser.android_req,
        updated_at=parser.updated_at,
        rating=parser.rating,
        icon_url=chosen_icon,
        overview=parser.overview,
        latest_download_page=latest_dl,
        versions=versions,
    )
    if len(_DETAILS_CACHE) >= _MAX_CACHE_ENTRIES:
        _DETAILS_CACHE.pop(next(iter(_DETAILS_CACHE)), None)
    _DETAILS_CACHE[cache_key] = (now, details)
    return details


async def resolve_uptodown_download(
    target_url: str,
    *,
    title: str = "",
    version: str = "",
    package_id: str = "",
    bin_dir: Path | None = None,
) -> ApkDownloadTarget:
    val_url = _validate_external_url(target_url)
    # Si pasaron la página raíz (/android), ir primero a /android/download
    parsed = urlparse(val_url)
    if parsed.path.rstrip("/").lower() == "/android":
        dl_page = f"{parsed.scheme}://{parsed.netloc}/android/download"
    else:
        dl_page = val_url

    # Extraer detalles si falta título/paquete
    if not title or not package_id:
        with contextlib.suppress(Exception):
            det = await fetch_uptodown_details(val_url)
            if det is not None:
                title = title or det.title
                version = version or det.version
                package_id = package_id or det.package_id

    html_text = await _fetch_store_html(dl_page, referer=val_url, bin_dir=bin_dir)
    resolved_u, pkg_type, sz_txt = _parse_uptodown_download_page(html_text, dl_page) if html_text else ("", "APK", "")

    cookies: list[dict[str, Any]] = []
    if not resolved_u and is_playwright_available():
        pw_html, cookies = await _fetch_browser_html(dl_page, bin_dir=bin_dir, timeout_sec=28.0)
        if pw_html:
            resolved_u, pkg_type, sz_txt = _parse_uptodown_download_page(pw_html, dl_page)

    if not resolved_u:
        raise RuntimeError("Uptodown no devolvió enlace de descarga directo en este momento.")

    resolved_u = _validate_external_url(resolved_u)
    fname = build_apk_filename(
        title or parsed.netloc.split(".")[0],
        version=version,
        package_id=package_id,
        package_type=pkg_type,
    )
    return ApkDownloadTarget(
        download_url=resolved_u,
        filename=fname,
        package_type=pkg_type,
        size_bytes=_parse_size_to_bytes(sz_txt),
        headers={"User-Agent": _UA, "Referer": dl_page},
        cookies=cookies,
        title=title,
        version=version,
        package_id=package_id,
    )


# ==============================================================================
# PARSERS Y CONECTOR APKPURE
# ==============================================================================


class _APKPureSearchParser(HTMLParser):
    def __init__(self, base_url: str = APKPURE_BASE_URL) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.results: list[ApkSearchResult] = []
        self._in_card = False
        self._card_depth = 0
        self._cur_url = ""
        self._cur_title = ""
        self._cur_dev = ""
        self._cur_icon = ""
        self._cur_pkg = ""
        self._capture_title = False
        self._title_buf: list[str] = []
        self._capture_dev = False
        self._dev_buf: list[str] = []

    def _flush(self) -> None:
        t = _clean_text(self._cur_title or "".join(self._title_buf))
        u = (self._cur_url or "").split("?", 1)[0].strip()
        if t and u and "apkpure." in u.lower():
            pkg = self._cur_pkg
            if not pkg:
                segs = [s for s in urlparse(u).path.split("/") if s]
                if len(segs) >= 2 and "." in segs[-1]:
                    pkg = segs[-1]
            self.results.append(
                ApkSearchResult(
                    store="apkpure",
                    item_id=_stable_id("ap", u),
                    title=t,
                    url=u,
                    package_id=pkg,
                    developer=_clean_text("".join(self._dev_buf) or self._cur_dev),
                    icon_url=self._cur_icon,
                )
            )
        self._in_card = False
        self._card_depth = 0
        self._cur_url = ""
        self._cur_title = ""
        self._cur_dev = ""
        self._cur_icon = ""
        self._cur_pkg = ""
        self._capture_title = False
        self._capture_dev = False
        self._title_buf.clear()
        self._dev_buf.clear()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls = amap.get("class", "")
        cls_tokens = set(cls.lower().split())

        if not self._in_card and tag in {"a", "li", "div"} and (
            "first-info" in cls_tokens
            or "search-dl" in cls_tokens
            or "apk_item" in cls_tokens
            or amap.get("data-dt-app")
        ):
            self._in_card = True
            self._card_depth = 1
            if amap.get("data-dt-app"):
                self._cur_pkg = amap["data-dt-app"].strip()
            if tag == "a":
                href = _clean_url(amap.get("href", ""), self.base_url)
                if href and re.match(r"https?://[^/]+/[^/]+/[a-zA-Z0-9_]+\.[a-zA-Z0-9_.]+$", href):
                    self._cur_url = href
                if amap.get("title"):
                    self._cur_title = amap["title"]
            return

        if not self._in_card:
            if tag == "a":
                href = _clean_url(amap.get("href", ""), self.base_url)
                if href and re.match(r"https?://[^/]+/[^/]+/[a-zA-Z0-9_]+\.[a-zA-Z0-9_.]+$", href):
                    title_attr = _clean_text(amap.get("title", ""))
                    if title_attr and len(title_attr) >= 2:
                        self.results.append(
                            ApkSearchResult(
                                store="apkpure",
                                item_id=_stable_id("ap", href),
                                title=title_attr,
                                url=href,
                                package_id=href.rstrip("/").rsplit("/", 1)[-1],
                            )
                        )
            return

        if tag in {"a", "li", "div"}:
            self._card_depth += 1

        if tag == "a" and not self._cur_url:
            href = _clean_url(amap.get("href", ""), self.base_url)
            if href and re.search(r"/[^/]+/[a-zA-Z0-9_]+\.[a-zA-Z0-9_.]+", href):
                self._cur_url = href
                if amap.get("title") and not self._cur_title:
                    self._cur_title = amap["title"]
        elif any(tok in cls_tokens for tok in ("p1", "title", "search-title", "app-name")):
            self._capture_title = True
        elif any(tok in cls_tokens for tok in ("p2", "developer", "author")):
            self._capture_dev = True
        elif tag == "img" and not self._cur_icon:
            src = amap.get("data-original") or amap.get("data-src") or amap.get("src") or ""
            if src and not src.startswith("data:"):
                cand_icon = _clean_url(src, self.base_url)
                if (
                    cand_icon
                    and not _is_probable_banner_or_screenshot_url(cand_icon)
                    and not _is_generic_ui_icon_url(cand_icon)
                    and not _is_mismatched_chrome_icon(
                        cand_icon,
                        alt=amap.get("alt", ""),
                        app_title=self._cur_title,
                        package_id=self._cur_pkg,
                    )
                ):
                    self._cur_icon = cand_icon

    def handle_endtag(self, tag: str) -> None:
        if not self._in_card:
            return
        self._capture_title = False
        self._capture_dev = False
        if tag in {"a", "li", "div"}:
            self._card_depth -= 1
            if self._card_depth <= 0:
                self._flush()

    def handle_data(self, data: str) -> None:
        if not self._in_card or not data:
            return
        if self._capture_title:
            self._title_buf.append(data)
        elif self._capture_dev:
            self._dev_buf.append(data)


class _APKPureAppParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self.developer = ""
        self.version = ""
        self.package_id = ""
        self.size_text = ""
        self.package_type = "APK"
        self.android_req = ""
        self.rating = ""
        self.icon_url = ""
        self._og_icon_url = ""
        self._icon_locked = False
        self.overview = ""
        self.latest_download_page = ""
        self.versions: list[ApkVersionOption] = []

        self._in_h1 = False
        self._h1_buf: list[str] = []
        self._in_ver = False
        self._ver_buf: list[str] = []
        self._in_dev = False
        self._dev_buf: list[str] = []
        self._in_desc = False
        self._desc_depth = 0
        self._desc_buf: list[str] = []
        self._in_ver_item = False
        self._ver_item_tag = ""
        self._ver_item_depth = 0
        self._in_dl_anchor = False
        self._dl_anchor_buf: list[str] = []
        self._in_icon_box = False
        self._icon_box_depth = 0
        self._vi_url = ""
        self._vi_ver = ""
        self._vi_type = "APK"
        self._vi_size = ""
        self._vi_date = ""
        self._vi_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls = amap.get("class", "")
        cls_tokens = set(cls.lower().split())

        if tag == "meta":
            prop = (amap.get("property") or amap.get("name") or "").lower()
            content = (amap.get("content") or "").strip()
            if prop in {"og:image", "twitter:image"} and content and not self._og_icon_url:
                cand_og = _clean_url(content, self.base_url)
                if cand_og and not _is_generic_ui_icon_url(cand_og):
                    self._og_icon_url = cand_og
            elif prop == "description" and content and not self.overview:
                self.overview = _clean_text(content)

        if tag == "div" and (
            "apk_info_icon" in cls_tokens
            or "app-icon" in cls_tokens
            or "icon-box" in cls_tokens
        ):
            self._in_icon_box = True
            self._icon_box_depth = 1
        elif self._in_icon_box and tag == "div":
            self._icon_box_depth += 1

        if tag == "img":
            src = amap.get("data-original") or amap.get("data-src") or amap.get("src") or ""
            alt = amap.get("alt", "")
            cleaned_src = _clean_url(src, self.base_url) if src and not src.startswith("data:") else ""
            if (
                cleaned_src
                and not _is_probable_banner_or_screenshot_url(cleaned_src)
                and not _is_generic_ui_icon_url(cleaned_src)
                and not _is_mismatched_chrome_icon(
                    cleaned_src,
                    alt=alt,
                    app_title=self.title,
                    package_id=self.package_id,
                )
            ):
                is_exact_icon = self._in_icon_box or amap.get("itemprop") == "image"
                if is_exact_icon:
                    if not self._icon_locked:
                        self.icon_url = cleaned_src
                        self._icon_locked = True
                elif (
                    "app-icon" in cls_tokens
                    or ("icon" in cls_tokens and bool(alt) and bool(self.title) and self.title.lower().split()[0] in alt.lower())
                    or _is_probable_app_icon_url(cleaned_src)
                ) and not self._icon_locked and not self.icon_url:
                    self.icon_url = cleaned_src

        if tag == "h1" and not self.title:
            self._in_h1 = True
            self._h1_buf.clear()
        elif "details_sdk" in cls_tokens or "version-name" in cls_tokens or "ver-name" in cls_tokens:
            self._in_ver = True
            self._ver_buf.clear()
        elif "developer" in cls_tokens and not self.developer:
            self._in_dev = True
            self._dev_buf.clear()
        elif tag == "div" and ("description" in cls_tokens or "translate-content" in cls_tokens):
            if not self.overview:
                self._in_desc = True
                self._desc_depth = 1
        elif self._in_desc and tag == "div":
            self._desc_depth += 1
        elif not self._in_ver_item and tag == "li" and "ver-item" in cls_tokens:
            self._in_ver_item = True
            self._ver_item_tag = "li"
            self._ver_item_depth = 1
            self._vi_url = ""
            self._vi_ver = ""
            self._vi_type = "APK"
            self._vi_size = ""
            self._vi_date = ""
            self._vi_buf.clear()
        elif not self._in_ver_item and tag == "a" and (
            "ver_download_link" in cls_tokens or "ver-item" in cls.lower()
        ):
            href = _clean_url(amap.get("href", ""), self.base_url)
            self._in_ver_item = True
            self._ver_item_tag = "a"
            self._ver_item_depth = 1
            self._vi_url = href
            self._vi_ver = _clean_text(amap.get("data-dt-version") or "")
            self._vi_type = "XAPK" if "xapk" in (amap.get("data-dt-file-type") or href).lower() else "APK"
            self._vi_size = ""
            self._vi_date = ""
            self._vi_buf.clear()
        elif self._in_ver_item:
            if tag == self._ver_item_tag:
                self._ver_item_depth += 1
            if tag == "a" and not self._vi_url:
                href = _clean_url(amap.get("href", ""), self.base_url)
                if href:
                    self._vi_url = href
        elif tag == "a":
            href = _clean_url(amap.get("href", ""), self.base_url)
            if amap.get("data-dt-version") and href:
                ver_v = _clean_text(amap["data-dt-version"])
                sz_b = int(amap.get("data-dt-filesize") or 0) if str(amap.get("data-dt-filesize") or "").isdigit() else 0
                pkg_t = normalize_package_type(amap.get("data-dt-file-type", ""), href)
                sz_t = f"{sz_b / (1024 ** 2):.1f} MB" if sz_b > 0 else ""
                self.versions.append(
                    ApkVersionOption(
                        version_id=_stable_id("av", href + ver_v),
                        version=ver_v,
                        url=href,
                        package_type=pkg_t,
                        size_text=sz_t,
                        size_bytes=sz_b,
                    )
                )
            elif href and "/download" in href.lower():
                self._in_dl_anchor = True
                self._dl_anchor_buf.clear()
                if "xapk" in href.lower():
                    self.package_type = "XAPK"
                if not self.latest_download_page:
                    self.latest_download_page = href

    def handle_endtag(self, tag: str) -> None:
        if tag == "h1" and self._in_h1:
            self._in_h1 = False
            self.title = _clean_text("".join(self._h1_buf))
        elif self._in_dl_anchor and tag == "a":
            self._in_dl_anchor = False
            dl_txt = _clean_text("".join(self._dl_anchor_buf)).lower()
            if "xapk" in dl_txt:
                self.package_type = "XAPK"
                if not self.size_text:
                    m_sz = re.search(r"(\d+(?:\.\d+)?\s*(?:GB|MB|KB))", dl_txt, re.IGNORECASE)
                    if m_sz:
                        self.size_text = m_sz.group(1).upper()
        elif self._in_ver and tag in {"div", "span"}:
            self._in_ver = False
            v = _clean_text("".join(self._ver_buf))
            if v and not self.version:
                self.version = v
        elif self._in_dev and tag in {"div", "span", "a"}:
            self._in_dev = False
            d = _clean_text("".join(self._dev_buf))
            if d and not self.developer:
                self.developer = d
        if self._in_icon_box and tag == "div":
            self._icon_box_depth -= 1
            if self._icon_box_depth <= 0:
                self._in_icon_box = False
        if self._in_desc and tag == "div":
            self._desc_depth -= 1
            if self._desc_depth <= 0:
                self._in_desc = False
                d = _clean_text("".join(self._desc_buf))
                if d:
                    self.overview = d
        elif self._in_ver_item and tag == self._ver_item_tag:
            self._ver_item_depth -= 1
            if self._ver_item_depth <= 0:
                self._in_ver_item = False
                txt = _clean_text("".join(self._vi_buf))
                m_v = re.search(r"\b(\d+(?:\.\d+)+)\b", txt)
                ver_lbl = self._vi_ver or (m_v.group(1) if m_v else "")
                m_sz = re.search(r"(\d+(?:\.\d+)?\s*(?:GB|MB|KB))", txt, re.IGNORECASE)
                sz_txt = self._vi_size or (m_sz.group(1) if m_sz else "")
                m_dt = re.search(r"(\d{4}-\d{2}-\d{2}|\w+\s+\d{1,2},\s*\d{4})", txt)
                dt_txt = m_dt.group(1) if m_dt else ""
                pkg_t = "XAPK" if "xapk" in f"{txt} {self._vi_url}".lower() else self._vi_type
                if ver_lbl and self._vi_url:
                    self.versions.append(
                        ApkVersionOption(
                            version_id=_stable_id("av", self._vi_url),
                            version=ver_lbl,
                            url=self._vi_url,
                            package_type=pkg_t,
                            size_text=sz_txt,
                            size_bytes=_parse_size_to_bytes(sz_txt),
                            date_text=dt_txt,
                        )
                    )

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_h1:
            self._h1_buf.append(data)
        if self._in_ver:
            self._ver_buf.append(data)
        if self._in_dev:
            self._dev_buf.append(data)
        if self._in_desc:
            self._desc_buf.append(data)
        if self._in_dl_anchor:
            self._dl_anchor_buf.append(data)
        if self._in_ver_item:
            self._vi_buf.append(f" {data} ")


def _extract_apkpure_package_from_url(url: str) -> str:
    segs = [s for s in urlparse((url or "").strip()).path.split("/") if s]
    for seg in segs:
        if "." in seg and not seg.endswith((".html", ".php", ".apk", ".xapk")) and re.match(r"^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)+$", seg):
            return seg
    return ""


async def search_apkpure(query: str, *, limit: int = 0) -> list[ApkSearchResult]:
    clean_q = " ".join((query or "").split()).strip()
    if not clean_q:
        return []
    max_results = int(limit or 0)
    cache_key = f"ap:{clean_q.lower()}"
    now = time.monotonic()
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _SEARCH_TTL_SEC:
        return list(cached[1][:max_results] if max_results > 0 else cached[1])

    out: list[ApkSearchResult] = []
    seen: set[str] = set()

    # 1. Endpoint HTML de búsqueda en APKPure (incluyendo páginas extra si existen)
    q_enc = quote_plus(clean_q)
    search_url = f"{APKPURE_BASE_URL}/search?q={q_enc}"
    html_text = await _fetch_store_html(search_url, referer=f"{APKPURE_BASE_URL}/")
    if html_text:
        parser = _APKPureSearchParser(APKPURE_BASE_URL)
        parser.feed(html_text)
        for item in parser.results:
            norm = (item.package_id or item.url).lower()
            if norm in seen:
                continue
            seen.add(norm)
            out.append(item)

        pg_nums = [int(m) for m in re.findall(r"(?:[?&]|&amp;)page=(\d+)", html_text, re.IGNORECASE)]
        max_pg = min(max(pg_nums), 15) if pg_nums else 1
        if max_pg > 1 and (max_results <= 0 or len(out) < max_results):
            for pg in range(2, max_pg + 1):
                more_html = await _fetch_store_html(f"{APKPURE_BASE_URL}/search?q={q_enc}&page={pg}", referer=search_url)
                if not more_html:
                    break
                p2 = _APKPureSearchParser(APKPURE_BASE_URL)
                p2.feed(more_html)
                added = 0
                for item in p2.results:
                    norm = (item.package_id or item.url).lower()
                    if norm in seen:
                        continue
                    seen.add(norm)
                    out.append(item)
                    added += 1
                if added == 0:
                    break

    # 2. Respaldo JSON suggestion API de APKPure si HTML vino bloqueado o escaso
    if len(out) < 3:
        sug_url = f"{APKPURE_BASE_URL}/api/v1/search_suggestion_new?key={q_enc}"
        sug_data = await _fetch_store_json(sug_url, referer=f"{APKPURE_BASE_URL}/")
        items = sug_data if isinstance(sug_data, list) else (sug_data.get("data") if isinstance(sug_data, dict) else [])
        if isinstance(items, list):
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                pkg = _clean_text(str(entry.get("packageName") or entry.get("package") or ""))
                title = _clean_text(str(entry.get("title") or entry.get("name") or pkg))
                full_url = _clean_url(str(entry.get("fullUrl") or entry.get("url") or ""), APKPURE_BASE_URL)
                if not full_url and pkg:
                    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "app"
                    full_url = f"{APKPURE_BASE_URL}/{slug}/{pkg}"
                if not title or not full_url:
                    continue
                norm = (pkg or full_url).lower()
                if norm in seen:
                    continue
                seen.add(norm)
                out.append(
                    ApkSearchResult(
                        store="apkpure",
                        item_id=_stable_id("ap", full_url),
                        title=title,
                        url=full_url,
                        package_id=pkg,
                        developer=_clean_text(str(entry.get("developer") or "")),
                        version=_clean_text(str(entry.get("version") or entry.get("versionName") or "")),
                        icon_url=_clean_url(str(entry.get("icon") or ""), APKPURE_BASE_URL),
                    )
                )

    if out:
        if len(_SEARCH_CACHE) >= _MAX_CACHE_ENTRIES:
            _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)), None)
        _SEARCH_CACHE[cache_key] = (now, list(out))
    return out[:max_results] if max_results > 0 else out


async def fetch_apkpure_details(url: str) -> ApkAppDetails | None:
    clean_u = (url or "").split("#", 1)[0].split("?", 1)[0].rstrip("/")
    if not clean_u:
        return None
    val_u = _validate_external_url(clean_u)
    # Normalizar si viene de /download o /versions hacia la ficha base
    for suffix in ("/download", "/versions"):
        if val_u.lower().endswith(suffix):
            val_u = val_u[: -len(suffix)]
            break

    cache_key = f"ap_app:{val_u.lower()}"
    now = time.monotonic()
    cached = _DETAILS_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _DETAILS_TTL_SEC:
        return cached[1]

    html_text = await _fetch_store_html(val_u, referer=f"{APKPURE_BASE_URL}/")
    if not html_text:
        return None

    parser = _APKPureAppParser(val_u)
    parser.feed(html_text)
    pkg_id = parser.package_id or _extract_apkpure_package_from_url(val_u)

    ver_html = await _fetch_store_html(f"{val_u}/versions", referer=val_u)
    if ver_html:
        vp = _APKPureAppParser(val_u)
        vp.feed(ver_html)
        if vp.versions:
            seen_v: set[str] = {v.url for v in parser.versions}
            for v in vp.versions:
                if v.url not in seen_v:
                    seen_v.add(v.url)
                    parser.versions.append(v)

    if not parser.versions and pkg_id:
        # Enlace directo de APKPure para la última versión si la ficha no listó versiones explícitas
        dl_fallback = f"{val_u}/download"
        parser.versions.append(
            ApkVersionOption(
                version_id=_stable_id("av", dl_fallback),
                version=parser.version or "Última",
                url=dl_fallback,
                package_type=parser.package_type,
                size_text=parser.size_text,
                size_bytes=_parse_size_to_bytes(parser.size_text),
            )
        )

    cleaned_title = parser.title or pkg_id or "APKPure App"
    for v_opt in parser.versions:
        v_opt.version = clean_apk_version(v_opt.version, cleaned_title) or v_opt.version

    cleaned_ver = clean_apk_version(parser.version, cleaned_title)
    if parser.versions:
        parser.package_type = parser.versions[0].package_type or parser.package_type
        if not cleaned_ver:
            cleaned_ver = clean_apk_version(parser.versions[0].version, cleaned_title)
        if not parser.size_text:
            parser.size_text = parser.versions[0].size_text

    # Si no hubo icono exacto (box/itemprop), preferir og:image de la propia ficha antes que un <img> suelto
    chosen_icon = (
        (parser.icon_url if parser._icon_locked else (parser._og_icon_url or parser.icon_url))
        or parser._og_icon_url
        or parser.icon_url
    )
    if _is_generic_ui_icon_url(chosen_icon) or _is_mismatched_chrome_icon(
        chosen_icon,
        app_title=cleaned_title,
        package_id=pkg_id,
    ):
        chosen_icon = ""
    if pkg_id:
        play_icon = await resolve_official_app_icon(
            package_id=pkg_id,
            title=cleaned_title,
            allow_itunes=False,
        )
        if play_icon:
            chosen_icon = play_icon
    if not chosen_icon:
        fb_icon = await resolve_official_app_icon(
            package_id=pkg_id,
            title=cleaned_title,
            allow_itunes=True,
        )
        if fb_icon:
            chosen_icon = fb_icon

    latest_dl = parser.latest_download_page or f"{val_u}/download"
    details = ApkAppDetails(
        store="apkpure",
        title=cleaned_title,
        url=val_u,
        package_id=pkg_id,
        developer=parser.developer,
        version=cleaned_ver,
        size_text=parser.size_text,
        size_bytes=_parse_size_to_bytes(parser.size_text),
        package_type=parser.package_type,
        android_req=parser.android_req,
        rating=parser.rating,
        icon_url=chosen_icon,
        overview=parser.overview,
        latest_download_page=latest_dl,
        versions=parser.versions[:24],
    )
    if len(_DETAILS_CACHE) >= _MAX_CACHE_ENTRIES:
        _DETAILS_CACHE.pop(next(iter(_DETAILS_CACHE)), None)
    _DETAILS_CACHE[cache_key] = (now, details)
    return details


def _parse_apkpure_download_link(html_text: str, page_url: str) -> tuple[str, str]:
    """Devuelve (direct_url, package_type) desde la página /download de APKPure."""
    pkg_type = "XAPK" if "xapk" in f"{page_url} {html_text[:40000]}".lower() else "APK"
    m_a = re.search(
        r'<a[^>]+id=["\']download_link["\'][^>]+href=["\']([^"\']+)["\']',
        html_text,
        re.IGNORECASE,
    )
    if m_a:
        return _clean_url(m_a.group(1), page_url), pkg_type
    m_cdn = re.search(
        r'https?://(?:d\.apkpure\.(?:com|net)|download\.apkpure\.com)/[^\s"\'<>]+',
        html_text,
        re.IGNORECASE,
    )
    if m_cdn:
        u = _html.unescape(m_cdn.group(0))
        if "xapk" in u.lower():
            pkg_type = "XAPK"
        return u, pkg_type
    return "", pkg_type


async def _probe_binary_redirect(
    url: str,
    *,
    referer: str,
    cookies: list[dict[str, Any]] | None = None,
) -> tuple[str, int, str]:
    """Comprueba con HEAD/GET range que la URL devuelva un binario válido y no HTML."""
    hdrs: dict[str, str] = {"User-Agent": _UA, "Referer": referer}
    if cookies:
        c_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name") and c.get("value"))
        if c_str:
            hdrs["Cookie"] = c_str

    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=15) as sess:
                resp = await sess.head(url, headers=hdrs, allow_redirects=True)
                ctype = (resp.headers.get("content-type") or "").lower()
                if resp.status_code < 400 and "text/html" not in ctype:
                    clen = int(resp.headers.get("content-length") or 0) if str(resp.headers.get("content-length") or "").isdigit() else 0
                    cdisp = resp.headers.get("content-disposition") or ""
                    return str(resp.url or url), clen, cdisp
        except Exception as curl_exc:
            logger.warning("HEAD curl_cffi en apk_stores falló: %s", curl_exc)
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
            async with sess.head(url, allow_redirects=True) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if resp.status < 400 and "text/html" not in ctype:
                    clen = int(resp.headers.get("Content-Length") or 0) if str(resp.headers.get("Content-Length") or "").isdigit() else 0
                    cdisp = resp.headers.get("Content-Disposition") or ""
                    return str(resp.url), clen, cdisp
    except Exception as aio_exc:
        logger.warning("HEAD aiohttp en apk_stores falló: %s", aio_exc)
    return "", 0, ""


async def resolve_apkpure_download(
    target_url: str,
    *,
    title: str = "",
    version: str = "",
    package_id: str = "",
    package_type: str = "",
    bin_dir: Path | None = None,
) -> ApkDownloadTarget:
    val_url = _validate_external_url(target_url)
    pkg_id = package_id or _extract_apkpure_package_from_url(val_url)

    if not title or not pkg_id:
        with contextlib.suppress(Exception):
            det = await fetch_apkpure_details(val_url)
            if det is not None:
                title = title or det.title
                version = version or det.version
                pkg_id = pkg_id or det.package_id
                package_type = package_type or det.package_type

    dl_page = val_url if "/download" in val_url.lower() else f"{val_u_base(val_url)}/download"
    html_text = await _fetch_store_html(dl_page, referer=val_url, bin_dir=bin_dir)
    direct_u, parsed_type = _parse_apkpure_download_link(html_text, dl_page) if html_text else ("", package_type or "APK")
    cookies: list[dict[str, Any]] = []

    if not direct_u and is_playwright_available():
        pw_html, cookies = await _fetch_browser_html(dl_page, bin_dir=bin_dir, timeout_sec=28.0)
        if pw_html:
            direct_u, parsed_type = _parse_apkpure_download_link(pw_html, dl_page)

    eff_type = normalize_package_type(package_type or parsed_type, direct_u or dl_page)
    candidates: list[str] = []
    if direct_u:
        candidates.append(direct_u)
    if pkg_id:
        # CDN oficial d.apkpure.com con respaldo XAPK <-> APK
        ver_q = parse_qs(urlparse(val_url).query).get("versionCode", [""])[0]
        v_param = f"versionCode={quote_plus(ver_q)}" if ver_q else "version=latest"
        order = ("XAPK", "APK") if eff_type == "XAPK" else ("APK", "XAPK")
        for t_kind in order:
            candidates.append(f"https://d.apkpure.com/b/{t_kind}/{pkg_id}?{v_param}")

    chosen_u = ""
    chosen_size = 0
    chosen_disp = ""
    for cand in candidates:
        safe_cand = _validate_external_url(cand)
        final_u, clen, cdisp = await _probe_binary_redirect(safe_cand, referer=dl_page, cookies=cookies)
        if final_u:
            chosen_u = _validate_external_url(final_u)
            chosen_size = clen
            chosen_disp = cdisp
            if "xapk" in f"{final_u} {cdisp}".lower():
                eff_type = "XAPK"
            elif "apkm" in f"{final_u} {cdisp}".lower():
                eff_type = "APKM"
            break

    if not chosen_u and candidates:
        chosen_u = _validate_external_url(candidates[0])

    if not chosen_u:
        raise RuntimeError("APKPure no devolvió enlace de descarga directo en este momento.")

    fname = build_apk_filename(
        title or pkg_id or "app",
        version=version,
        package_id=pkg_id,
        package_type=eff_type,
    )
    return ApkDownloadTarget(
        download_url=chosen_u,
        filename=fname,
        package_type=eff_type,
        size_bytes=chosen_size,
        headers={"User-Agent": _UA, "Referer": dl_page},
        cookies=cookies,
        title=title or pkg_id,
        version=version,
        package_id=pkg_id,
    )


def val_u_base(url: str) -> str:
    clean = (url or "").split("#", 1)[0].split("?", 1)[0].rstrip("/")
    for suffix in ("/download", "/versions"):
        if clean.lower().endswith(suffix):
            clean = clean[: -len(suffix)]
            break
    return clean


# ==============================================================================
# FACHADAS UNIFICADAS PARA BOT / UPLOADER
# ==============================================================================


async def search_apk_stores(query: str, *, limit_per_store: int = 0) -> list[ApkSearchResult]:
    """Busca en paralelo en Uptodown y APKPure e intercala los resultados."""
    ud_res, ap_res = await asyncio.gather(
        search_uptodown(query, limit=limit_per_store),
        search_apkpure(query, limit=limit_per_store),
        return_exceptions=True,
    )
    ud_list = ud_res if isinstance(ud_res, list) else []
    ap_list = ap_res if isinstance(ap_res, list) else []

    merged: list[ApkSearchResult] = []
    seen: set[str] = set()
    for idx in range(max(len(ud_list), len(ap_list))):
        for bucket in (ud_list, ap_list):
            if idx < len(bucket):
                item = bucket[idx]
                key = f"{item.store}:{item.url.rstrip('/').lower()}"
                if key not in seen:
                    seen.add(key)
                    merged.append(item)
    return merged


async def fetch_apk_app_details(url: str) -> ApkAppDetails | None:
    if is_uptodown_url(url):
        return await fetch_uptodown_details(url)
    if is_apkpure_url(url):
        return await fetch_apkpure_details(url)
    return None


async def resolve_apk_download_target(
    url: str,
    *,
    title: str = "",
    version: str = "",
    package_id: str = "",
    package_type: str = "",
    bin_dir: Path | None = None,
) -> ApkDownloadTarget:
    if is_uptodown_url(url):
        return await resolve_uptodown_download(
            url,
            title=title,
            version=version,
            package_id=package_id,
            bin_dir=bin_dir,
        )
    if is_apkpure_url(url):
        return await resolve_apkpure_download(
            url,
            title=title,
            version=version,
            package_id=package_id,
            package_type=package_type,
            bin_dir=bin_dir,
        )
    raise RuntimeError("La URL no pertenece a Uptodown ni a APKPure.")
