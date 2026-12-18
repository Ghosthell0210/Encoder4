"""Cliente, buscador y extractor anti-403 para Cuevana3w (cuevana3w.lat)."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import html as _html
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import time
from typing import TYPE_CHECKING, Any
import unicodedata
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse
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
    _is_cf_challenge,
    _select_browser_engine,
    _start_ephemeral_xvfb,
    _try_click_cf_turnstile,
)
from core.web_sniffer import _validate_external_url, is_playwright_available

if TYPE_CHECKING:
    from core.series_extractor import SeriesCatalog

logger = logging.getLogger("hydrocompress.cuevana3w")

CUEVANA3W_BASE = "https://cuevana3w.lat"
CUEVANA3W_HOSTS: frozenset[str] = frozenset({"cuevana3w.lat", "www.cuevana3w.lat"})

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ACTIVE_UA: str = _UA

_SEARCH_CACHE: dict[str, tuple[float, list[CuevanaSearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, CuevanaPost]] = {}
_SEARCH_TTL_SEC = 180.0
_POST_TTL_SEC = 450.0
_MAX_CACHE_ENTRIES = 64

_SHARED_CURL_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()
_SHARED_AIOHTTP_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)

_AUDIO_LANG_ORDER: dict[str, int] = {
    "lat": 0,
    "cast": 1,
    "sub": 2,
}

_AUDIO_LANG_LABELS: dict[str, str] = {
    "lat": "Latino",
    "cast": "Castellano",
    "sub": "Subtitulado",
}

_IGNORED_EMBED_HOSTS = (
    "cuevana3w.lat",
    "www.cuevana3w.lat",
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "tiktok.com",
    "discord.gg",
    "discord.com",
    "t.me",
    "telegram.me",
    "youtube.com",
    "youtu.be",
    "google.com",
    "googletagmanager.com",
    "googlesyndication.com",
    "doubleclick.net",
    "cloudflare.com",
    "challenges.cloudflare.com",
    "disqus.com",
    "gravatar.com",
    "w3.org",
)


@dataclass(slots=True)
class CuevanaSearchResult:
    post_id: str
    title: str
    slug: str
    url: str
    post_type: str = "movies"  # "movies" | "tvshows"
    year: str = ""
    rating: str = ""
    overview: str = ""
    poster_url: str = ""


@dataclass(slots=True)
class CuevanaPlayerSource:
    url: str
    quality: str = ""
    height: int = 0
    label: str = ""
    server: str = ""
    audio_lang: str = ""
    audio_label: str = ""
    is_direct: bool = False


@dataclass(slots=True)
class CuevanaEpisodeInfo:
    title: str
    slug: str
    season_number: int
    episode_number: int
    url: str
    poster_url: str = ""


@dataclass(slots=True)
class CuevanaPost:
    post_id: str
    title: str
    original_title: str = ""
    slug: str = ""
    post_type: str = "movies"  # "movies" | "tvshows" | "episodes"
    url: str = ""
    runtime_min: int = 0
    rating: str = ""
    overview: str = ""
    year: str = ""
    poster_url: str = ""
    backdrop_url: str = ""
    season_number: int = 0
    episode_number: int = 0
    series_title: str = ""
    series_url: str = ""
    genres: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    audio_options: list[tuple[str, str]] = field(default_factory=list)
    servers: list[str] = field(default_factory=list)
    player_sources: list[CuevanaPlayerSource] = field(default_factory=list)
    episodes: list[CuevanaEpisodeInfo] = field(default_factory=list)


class Cuevana3wBlockedError(RuntimeError):
    """Error específico cuando Cloudflare / WAF bloquea el acceso a Cuevana3w (Access denied / 403)."""


_HARD_WAF_MARKERS: tuple[str, ...] = (
    "<title>access denied",
    ">access denied<",
    "access denied |",
    "used cloudflare to restrict access",
    "you have been blocked",
    "sorry, you have been blocked",
    "error 1020",
    "error 1015",
    "error 1009",
    "cf-error-details",
    "cf-wrapper",
    "access to cuevana3w",
)


def is_cuevana3w_blocked_html(status: int, html_text: str) -> bool:
    """Detecta desafíos Cloudflare o bloqueos WAF ('Access denied' / Error 1020 / HTTP 403)."""
    if _is_cf_challenge(status, html_text):
        return True
    low = (html_text or "").lower()
    if any(mk in low for mk in _HARD_WAF_MARKERS):
        return True
    if status in {403, 429, 503} and not any(
        tok in low for tok in ("#cv-player", "tplayernv", "__next_data__", "class=\"tpost\"")
    ):
        return True
    return False


def _is_hard_waf_block_html(status: int, html_text: str) -> bool:
    low = (html_text or "").lower()
    if any(mk in low for mk in _HARD_WAF_MARKERS):
        return not any(
            js_mk in low
            for js_mk in ("just a moment...", "cf-browser-verification", "cf_chl_opt", "challenge-platform")
        )
    return status == 403 and len(low.strip()) < 10000 and not any(
        js_mk in low for js_mk in ("just a moment...", "cf_chl_opt", "challenge-platform", "iframe")
    )


def clear_cuevana3w_cache() -> None:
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


def is_cuevana3w_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    host = (urlparse(clean).hostname or "").lower()
    return host in CUEVANA3W_HOSTS


def parse_cuevana3w_url(url: str) -> tuple[str, str]:
    parsed = urlparse((url or "").strip())
    segs = [s.strip() for s in (parsed.path or "").split("/") if s.strip()]
    if not segs:
        return "", ""
    first = segs[0].lower()
    if first in {"peliculas", "pelicula", "movie", "movies"}:
        slug = segs[1] if len(segs) >= 2 else first
        return "movies", slug
    if first in {"series", "serie", "tvshows", "tv"}:
        if len(segs) >= 3 and re.search(r"temporada|season|episodio|ep", segs[-1], re.IGNORECASE):
            return "episodes", segs[-1]
        if len(segs) >= 2 and re.search(r"(?:temporada|season)[-_]?\d+[-_]*(?:episodio|ep|capitulo|x)[-_]?\d+", segs[1], re.IGNORECASE):
            return "episodes", segs[1]
        slug = segs[1] if len(segs) >= 2 else first
        return "tvshows", slug
    if first in {"episodios", "episodio", "episode", "episodes"}:
        slug = segs[1] if len(segs) >= 2 else first
        return "episodes", slug
    joined = "/".join(segs).lower()
    if re.search(r"(?:temporada|season)[-_]?\d+[-_]*(?:episodio|ep|capitulo|x)[-_]?\d+|\d+x\d+", joined):
        return "episodes", segs[-1]
    return "", segs[-1]


def is_cuevana3w_series_url(url: str) -> bool:
    if not is_cuevana3w_url(url):
        return False
    ptype, _ = parse_cuevana3w_url(url)
    return ptype == "tvshows"


def is_cuevana3w_episode_url(url: str) -> bool:
    if not is_cuevana3w_url(url):
        return False
    ptype, _ = parse_cuevana3w_url(url)
    return ptype == "episodes"


def _clean_text(raw: str) -> str:
    txt = _html.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    return " ".join(txt.split()).strip()


def _clean_cuevana_title(raw: str) -> str:
    t = _clean_text(raw)
    if not t:
        return ""
    t = re.sub(r"\s*[-–|·]\s*Cuevana\s*3w?.*$", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"^\s*Ver\s+(?:Pel[íi]cula|Serie)?\s*", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s+Online\s+Gratis.*$", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s+en\s+(?:Latino|Castellano|HD).*$", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", t).strip()
    return " ".join(t.split()).strip()


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")


def _clean_url_attr(raw: str, base_url: str = CUEVANA3W_BASE) -> str:
    clean = _html.unescape(re.sub(r"[\r\n\t]+", "", str(raw or ""))).strip()
    if not clean:
        return ""
    low = clean.lower()
    if low in {"about:blank", "#"} or low.startswith(("javascript:", "data:", "mailto:")):
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    return urljoin(base_url, clean)


def _normalize_audio_lang(raw: str) -> tuple[str, str]:
    low = _strip_accents((raw or "").lower())
    if re.search(r"\b(?:lat|latino|latam|es-mx|mx|audio\s+latino)\b", low) or low in {"lat", "mx", "l"}:
        return "lat", "Latino"
    if re.search(r"\b(?:cast|castellano|esp|es-es|espanol\s+espana|spain)\b", low) or low in {"cast", "esp", "es"}:
        return "cast", "Castellano"
    if re.search(r"\b(?:sub|subtitulado|sub\s+espanol|vose)\b", low) or low in {"sub", "vose"}:
        return "sub", "Subtitulado"
    return "", ""


def _parse_resolution_height(raw: str) -> int:
    txt = (raw or "").lower()
    if "2160" in txt or "4k" in txt or "uhd" in txt:
        return 2160
    if "1080" in txt or "fhd" in txt or "fullhd" in txt or "full hd" in txt:
        return 1080
    if "720" in txt:
        return 720
    if "480" in txt:
        return 480
    if "360" in txt:
        return 360
    m = re.search(r"\b(\d{3,4})p\b", txt)
    if m:
        try:
            val = int(m.group(1))
            if 240 <= val <= 2160:
                return val
        except ValueError as exc:
            logger.debug("Resolución numérica no válida en Cuevana3w: %s", exc)
    return 0


def _stable_post_id(url: str) -> str:
    clean_u = url.split("#", 1)[0].strip().rstrip("/").lower()
    return hashlib.sha1(clean_u.encode("utf-8", errors="ignore")).hexdigest()[:10]


def _is_direct_video_url(url: str) -> bool:
    low = (url or "").lower().split("?", 1)[0]
    return low.endswith((".mp4", ".mkv", ".webm", ".m3u8", ".mpd"))


def _maybe_unwrap_embed_url(raw_url: str, base_url: str) -> str:
    u = _clean_url_attr(raw_url, base_url)
    if not u:
        return ""
    parsed = urlparse(u)
    qs = parse_qs(parsed.query)
    for key in ("url", "u", "src", "link", "embed", "v", "r", "data"):
        vals = qs.get(key)
        if not vals:
            continue
        cand = vals[0].strip()
        if cand.startswith(("http://", "https://")):
            return cand
        if re.fullmatch(r"[A-Za-z0-9+/=_-]{12,}", cand):
            try:
                pad = "=" * (-len(cand) % 4)
                decoded = base64.urlsafe_b64decode(cand + pad).decode("utf-8", errors="ignore").strip()
                if decoded.startswith(("http://", "https://")):
                    return decoded
            except Exception as exc:
                logger.debug("Decodificación base64 de parámetro embed falló: %s", exc)
    return u


def _should_ignore_embed_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return True
    try:
        _validate_external_url(url)
    except ValueError:
        return True
    host = (urlparse(url).hostname or "").lower()
    return any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_EMBED_HOSTS)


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
            logger.debug("curl_cffi impersonate=%s falló en Cuevana3w: %s", imp, exc)
    return None


async def close_shared_cuevana3w_sessions() -> None:
    for loop in list(_SHARED_AIOHTTP_SESSIONS.keys()):
        sess = _SHARED_AIOHTTP_SESSIONS.pop(loop, None)
        if sess is not None and not getattr(sess, "closed", True):
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión aiohttp de Cuevana3w: %s", exc)
    for loop in list(_SHARED_CURL_SESSIONS.keys()):
        sess = _SHARED_CURL_SESSIONS.pop(loop, None)
        if sess is not None:
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión curl_cffi de Cuevana3w: %s", exc)


async def _fetch_via_patchright_cuevana(
    url: str,
    *,
    timeout_sec: float = 34.0,
    click_players: bool = True,
) -> tuple[str, list[dict[str, str]]]:
    """Abre Cuevana3w con Patchright/Chromium anti-403, supera Cloudflare y captura embeds de #cv-player."""
    global _ACTIVE_UA
    base = _disk_base_dir()
    _register_local_site_packages(base)
    safe_env = build_disk_safe_env(base / "bin")
    os.environ.update(safe_env)

    await _ensure_patchright_ready_once(base)
    engine, exe_path, is_full_chrome = _select_browser_engine(base, safe_env, prefer_patchright=True)
    if not engine:
        return "", []

    if engine == "patchright":
        from patchright.async_api import async_playwright  # type: ignore
        profile_name = "pr_cuevana3w_profile"
    else:
        from playwright.async_api import async_playwright  # type: ignore
        profile_name = "pw_cuevana3w_profile"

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
        "--window-size=1280,720",
        "--dns-result-order=ipv4first",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if use_headless and is_full_chrome:
        chrome_args.append("--headless=new")
    if engine != "patchright":
        chrome_args.append("--disable-blink-features=AutomationControlled")

    captured_embeds: list[dict[str, str]] = []
    seen_embed_keys: set[str] = set()

    def _record_embed(cand_u: str, label: str = "", lang_hint: str = "") -> None:
        resolved = _maybe_unwrap_embed_url(cand_u, url)
        if _should_ignore_embed_url(resolved):
            return
        k = f"{lang_hint}|{resolved}"
        if k in seen_embed_keys:
            return
        seen_embed_keys.add(k)
        captured_embeds.append({
            "url": resolved,
            "label": label.strip() or "Embed",
            "lang_hint": lang_hint.strip(),
        })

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

                saved_cookies = net_guard.get_cookie_list_for_url(url)
                if saved_cookies:
                    pw_cookies = [
                        {
                            "name": str(ck["name"]),
                            "value": str(ck["value"]),
                            "domain": str(ck.get("domain") or "cuevana3w.lat"),
                            "path": str(ck.get("path") or "/"),
                        }
                        for ck in saved_cookies
                        if ck.get("name") and ck.get("value") is not None
                    ]
                    if pw_cookies:
                        try:
                            await ctx.add_cookies(pw_cookies)
                        except Exception as exc:
                            logger.warning("No se pudieron inyectar cookies en Cuevana3w: %s", exc)

                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                if engine != "patchright":
                    await _apply_cdp_user_agent(ctx, page, _ACTIVE_UA)

                nav_status = 200

                async def _on_frame_nav(frame: Any) -> None:
                    try:
                        f_url = str(getattr(frame, "url", "") or "")
                        if f_url and frame != page.main_frame:
                            _record_embed(f_url, label="Player")
                    except Exception as exc:
                        logger.debug("Lectura frame Cuevana3w opcional: %s", exc)

                def _on_response(resp: Any) -> None:
                    nonlocal nav_status
                    try:
                        req = getattr(resp, "request", None)
                        if req is not None and getattr(req, "resource_type", "") == "document":
                            r_url = str(getattr(resp, "url", "") or "")
                            if is_cuevana3w_url(r_url):
                                st_r = int(getattr(resp, "status", 0) or 0)
                                if st_r > 0:
                                    nav_status = st_r
                    except Exception as exc:
                        logger.debug("Lectura status respuesta Cuevana3w: %s", exc)

                frame_tasks: set[asyncio.Task[Any]] = set()

                def _on_frame_nav_evt(fr: Any) -> None:
                    t = asyncio.create_task(_on_frame_nav(fr))
                    frame_tasks.add(t)

                    def _done(done_t: asyncio.Task[Any]) -> None:
                        frame_tasks.discard(done_t)
                        if not done_t.cancelled():
                            exc = done_t.exception()
                            if exc is not None:
                                logger.warning("Tarea frame Cuevana3w falló: %s", exc)

                    t.add_done_callback(_done)

                page.on("framenavigated", _on_frame_nav_evt)
                page.on("response", _on_response)

                nav_resp = await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
                if nav_resp is not None:
                    st_init = int(getattr(nav_resp, "status", 0) or 0)
                    if st_init > 0:
                        nav_status = st_init

                started_at = time.monotonic()
                deadline = started_at + max(20.0, timeout_sec - 4.0)
                turnstile_clicks = 0
                last_click_ts = 0.0
                cleared = False
                final_html = ""
                hard_waf_seen = False

                while time.monotonic() < deadline:
                    try:
                        content = await page.content()
                    except Exception as nav_exc:
                        logger.debug("Lectura DOM Cuevana3w durante espera Cloudflare: %s", nav_exc)
                        await asyncio.sleep(0.8)
                        continue
                    if content and not is_cuevana3w_blocked_html(nav_status, content):
                        final_html = content
                        cleared = True
                        break
                    elapsed = time.monotonic() - started_at
                    if content and _is_hard_waf_block_html(nav_status, content):
                        hard_waf_seen = True
                        if elapsed >= 3.2:
                            logger.warning(
                                "Cuevana3w devolvió bloqueo Cloudflare WAF (status=%s, 'Access denied') en navegador.",
                                nav_status,
                            )
                            break
                    elif (
                        elapsed >= 2.2
                        and turnstile_clicks < 3
                        and (time.monotonic() - last_click_ts) >= 4.0
                    ):
                        if await _try_click_cf_turnstile(page):
                            turnstile_clicks += 1
                            last_click_ts = time.monotonic()
                    await asyncio.sleep(1.0)

                if cleared:
                    try:
                        await page.wait_for_load_state("networkidle", timeout=3500)
                    except Exception as exc:
                        logger.debug("Espera breve networkidle Cuevana3w: %s", exc)

                    if click_players:
                        tab_selectors = (
                            "#cv-player button",
                            "#cv-player li",
                            "#cv-player [role='tab']",
                            ".TPlayerNv li",
                            "[data-tplayernv]",
                            ".player-tabs button",
                            ".player-tabs li",
                            ".server-list button",
                            ".server-list li",
                        )
                        clicked = 0
                        for sel in tab_selectors:
                            if clicked >= 10:
                                break
                            try:
                                loc = page.locator(sel)
                                cnt = min(await loc.count(), 10)
                                for i in range(cnt):
                                    if clicked >= 10:
                                        break
                                    try:
                                        el = loc.nth(i)
                                        tab_txt = str(await el.inner_text(timeout=800) or "").strip()
                                        await el.click(timeout=1200, force=True)
                                        clicked += 1
                                        await asyncio.sleep(0.65)
                                        dom_iframes = await page.evaluate(
                                            """() => Array.from(document.querySelectorAll('#cv-player iframe, .TPlayer iframe, iframe'))
                                                .map(f => f.src || f.getAttribute('data-src') || '')
                                                .filter(Boolean)"""
                                        )
                                        for ifr_u in dom_iframes or []:
                                            _record_embed(str(ifr_u), label=tab_txt or "Embed", lang_hint=tab_txt)
                                    except Exception as click_exc:
                                        logger.debug("Clic opcional en pestaña #cv-player (%s): %s", sel, click_exc)
                            except Exception as sel_exc:
                                logger.debug("Selector #cv-player (%s) opcional: %s", sel, sel_exc)

                    try:
                        final_html = await page.content()
                    except Exception as exc:
                        logger.debug("Relectura DOM final Cuevana3w falló: %s", exc)
                    if is_cuevana3w_blocked_html(nav_status, final_html):
                        cleared = False
                        final_html = ""
                    else:
                        try:
                            real_ua = str(await page.evaluate("navigator.userAgent") or "")
                            if real_ua:
                                _ACTIVE_UA = real_ua.replace("HeadlessChrome/", "Chrome/")
                        except Exception as ua_exc:
                            logger.debug("Lectura navigator.userAgent Cuevana3w opcional: %s", ua_exc)

                if cleared and final_html:
                    try:
                        ck_list = await ctx.cookies()
                        if ck_list:
                            net_guard.update_cookies(url, ck_list)
                    except Exception as exc:
                        logger.warning("No se pudieron leer cookies de Cuevana3w: %s", exc)
                    return final_html, captured_embeds
                if hard_waf_seen:
                    return "", []
                return "", []
            finally:
                try:
                    await ctx.close()
                except Exception as exc:
                    logger.warning("Error cerrando contexto navegador Cuevana3w: %s", exc)
    finally:
        if xvfb_proc is not None and xvfb_proc.poll() is None:
            try:
                xvfb_proc.terminate()
                xvfb_proc.wait(timeout=3)
            except Exception as x_exc:
                logger.debug("Cierre Xvfb Cuevana3w: %s", x_exc)


async def _fetch_cuevana3w_html(
    url: str,
    *,
    click_players: bool = False,
) -> tuple[str, list[dict[str, str]]]:
    val_url = _validate_external_url(url)
    base_url = val_url.split("#", 1)[0]
    await net_guard.acquire_domain_slot(base_url)

    cookie_map = net_guard.get_cookies_for_url(base_url)
    cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookie_map.items())
    hdrs: dict[str, str] = {
        "User-Agent": _ACTIVE_UA,
        "Referer": f"{CUEVANA3W_BASE}/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    if cookie_hdr:
        hdrs["Cookie"] = cookie_hdr

    active_proxy = net_guard.get_active_proxy(base_url)
    html_text = ""
    blocked_seen = False
    has_browser_fallback = is_patchright_available() or is_playwright_available()

    # Evita quemar la reputación de la IP con dos 403 HTTP antes de lanzar Patchright cuando aún no hay cookies.
    if cookie_map or not has_browser_fallback:
        if has_curl_cffi():
            sess_c = await _get_shared_curl_session()
            if sess_c is not None:
                try:
                    kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
                    if active_proxy:
                        kw["proxy"] = active_proxy
                    resp = await sess_c.get(base_url, **kw)
                    body = str(getattr(resp, "text", "") or "")
                    st = int(getattr(resp, "status_code", 0) or 0)
                    if 200 <= st < 400 and body and not is_cuevana3w_blocked_html(st, body):
                        net_guard.report_domain_success(base_url)
                        html_text = body
                    elif st in {403, 429, 503} or is_cuevana3w_blocked_html(st, body):
                        blocked_seen = True
                        net_guard.report_domain_block(base_url, status_code=st, reason="Cuevana3w CF/HTTP block")
                except Exception as exc:
                    logger.debug("curl_cffi GET Cuevana3w falló (%s): %s", base_url[:60], exc)

        if not html_text and not blocked_seen:
            sess_a = await _get_shared_aiohttp_session()
            if sess_a is not None:
                try:
                    aiohttp_proxy = (
                        active_proxy
                        if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
                        else None
                    )
                    kw_a: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
                    if aiohttp_proxy:
                        kw_a["proxy"] = aiohttp_proxy
                    async with sess_a.get(base_url, **kw_a) as resp:
                        body = await resp.text(errors="replace")
                        if 200 <= resp.status < 400 and body and not is_cuevana3w_blocked_html(resp.status, body):
                            net_guard.report_domain_success(base_url)
                            html_text = body
                        elif resp.status in {403, 429, 503} or is_cuevana3w_blocked_html(resp.status, body):
                            blocked_seen = True
                            net_guard.report_domain_block(base_url, status_code=resp.status, reason="Cuevana3w HTTP block")
                except Exception as exc:
                    logger.debug("aiohttp GET Cuevana3w falló (%s): %s", base_url[:60], exc)

    needs_browser = (not html_text) or (
        click_players
        and "#cv-player" in val_url.lower()
        and "iframe" not in html_text.lower()
    )
    if needs_browser and has_browser_fallback:
        attempts = 2 if len(net_guard.get_net_guard().list_proxies()) > 1 else 1
        for attempt_idx in range(attempts):
            br_html, captured_embeds = await _fetch_via_patchright_cuevana(
                val_url, click_players=click_players
            )
            if br_html and not is_cuevana3w_blocked_html(200, br_html):
                net_guard.report_domain_success(base_url)
                return br_html, captured_embeds
            if captured_embeds and html_text and not is_cuevana3w_blocked_html(200, html_text):
                return html_text, captured_embeds
            blocked_seen = True
            if attempt_idx + 1 < attempts:
                net_guard.rotate_proxy(active_proxy, reason="Cuevana3w Access denied")
                active_proxy = net_guard.get_active_proxy(base_url)
        if blocked_seen:
            net_guard.report_domain_block(base_url, status_code=403, reason="Cuevana3w Access denied (WAF/Cloudflare)")
            raise Cuevana3wBlockedError(
                "Cuevana3w bloqueó la IP de este servidor con Cloudflare 'Access denied' (HTTP 403). "
                "Configura un proxy residencial con /proxy o busca el título en /buscar (CompucaliTV / Mega-MKV)."
            )
    if blocked_seen and not html_text:
        raise Cuevana3wBlockedError(
            "Cuevana3w devolvió HTTP 403 ('Access denied'). Configura un proxy residencial con /proxy "
            "o busca el título en /buscar."
        )
    return html_text, []


class _CuevanaSearchParser(HTMLParser):
    """Extrae tarjetas y enlaces de búsqueda desde HTML de Cuevana3w."""

    def __init__(self, base_url: str = CUEVANA3W_BASE) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.items: list[CuevanaSearchResult] = []
        self._seen_urls: set[str] = set()
        self._in_card = False
        self._card_depth = 0
        self._card_tag = ""
        self._card_url = ""
        self._card_poster = ""
        self._card_title = ""
        self._card_year = ""
        self._card_rating = ""
        self._in_title_tag = False
        self._title_parts: list[str] = []
        self._in_a = False
        self._cur_href = ""
        self._cur_a_parts: list[str] = []
        self._cur_a_poster = ""
        self._cur_a_title_attr = ""

    def _commit_item(self, raw_url: str, title: str, poster: str = "", year: str = "", rating: str = "") -> None:
        clean_u = _clean_url_attr(raw_url, self.base_url).split("#", 1)[0]
        if not is_cuevana3w_url(clean_u):
            return
        ptype, slug = parse_cuevana3w_url(clean_u)
        if ptype not in {"movies", "tvshows"} or not slug:
            return
        norm_u = clean_u.rstrip("/").lower()
        if norm_u in self._seen_urls:
            return
        clean_t = _clean_cuevana_title(title) or slug.replace("-", " ").title()
        if len(clean_t) < 2:
            return
        self._seen_urls.add(norm_u)
        self.items.append(
            CuevanaSearchResult(
                post_id=_stable_post_id(clean_u),
                title=clean_t,
                slug=slug,
                url=clean_u,
                post_type=ptype,
                year=year,
                rating=rating,
                poster_url=_clean_url_attr(poster, self.base_url),
            )
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}
        cls = attr.get("class", "").lower()

        if not self._in_card and (
            t == "article"
            or any(tok in cls for tok in ("tpost", "movie-card", "item-pelicula", "card-movie", "result-item"))
        ):
            self._in_card = True
            self._card_depth = 1
            self._card_tag = t
            self._card_url = ""
            self._card_poster = ""
            self._card_title = ""
            self._card_year = ""
            self._card_rating = ""
        elif self._in_card and t == self._card_tag:
            self._card_depth += 1

        if t == "a":
            href = attr.get("href", "").strip()
            self._in_a = True
            self._cur_href = href
            self._cur_a_parts = []
            self._cur_a_poster = ""
            self._cur_a_title_attr = attr.get("title", "").strip()
            if self._in_card and href and not self._card_url:
                abs_h = _clean_url_attr(href, self.base_url)
                ptype, _ = parse_cuevana3w_url(abs_h)
                if ptype in {"movies", "tvshows"}:
                    self._card_url = abs_h

        if t == "img":
            src = (
                attr.get("data-src")
                or attr.get("data-lazy-src")
                or attr.get("src")
                or ""
            ).strip()
            if src and not src.startswith("data:image"):
                if self._in_card and not self._card_poster:
                    self._card_poster = src
                if self._in_a and not self._cur_a_poster:
                    self._cur_a_poster = src
                if self._in_card and not self._card_title and attr.get("alt"):
                    self._card_title = attr["alt"].strip()

        if self._in_card and (t in {"h2", "h3", "h4"} or "title" in cls):
            self._in_title_tag = True
            self._title_parts = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_title_tag and (t in {"h2", "h3", "h4", "span", "div", "p"}):
            cand_t = _clean_text("".join(self._title_parts))
            if cand_t and len(cand_t) >= 2 and not self._card_title:
                self._card_title = cand_t
            self._in_title_tag = False
            self._title_parts = []

        if t == "a" and self._in_a:
            a_text = _clean_text("".join(self._cur_a_parts)) or self._cur_a_title_attr
            if not self._in_card and self._cur_href:
                self._commit_item(self._cur_href, a_text, poster=self._cur_a_poster)
            elif self._in_card and not self._card_title and a_text:
                self._card_title = a_text
            self._in_a = False
            self._cur_href = ""
            self._cur_a_parts = []

        if self._in_card and t == self._card_tag:
            self._card_depth -= 1
            if self._card_depth <= 0:
                if self._card_url:
                    self._commit_item(
                        self._card_url,
                        self._card_title,
                        poster=self._card_poster,
                        year=self._card_year,
                        rating=self._card_rating,
                    )
                self._in_card = False

    def handle_data(self, data: str) -> None:
        if self._in_title_tag:
            self._title_parts.append(data)
        if self._in_a:
            self._cur_a_parts.append(data)
        if self._in_card and not self._card_year:
            ym = re.search(r"\b((?:19|20)\d{2})\b", data or "")
            if ym:
                self._card_year = ym.group(1)


class _CuevanaPostParser(HTMLParser):
    """Extrae metadatos, iframes, pestañas #cv-player y episodios de una ficha Cuevana3w."""

    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.doc_title = ""
        self.h1_title = ""
        self.poster_url = ""
        self.backdrop_url = ""
        self.overview = ""
        self.year = ""
        self.rating = ""
        self.runtime_min = 0
        self.genres: list[str] = []
        self.tab_labels: dict[str, str] = {}
        self.raw_embeds: list[dict[str, str]] = []
        self.episodes: list[CuevanaEpisodeInfo] = []
        self.series_url = ""

        self._in_title = False
        self._title_parts: list[str] = []
        self._in_h1 = False
        self._h1_parts: list[str] = []
        self._in_desc = False
        self._desc_parts: list[str] = []
        self._desc_tag = ""
        self._in_genre = False
        self._genre_parts: list[str] = []
        self._cur_tab_id = ""
        self._cur_tab_parts: list[str] = []
        self._active_opt_id = ""
        self._tab_container_depth = 0
        self._in_ep_a = False
        self._ep_href = ""
        self._ep_parts: list[str] = []
        self._seen_eps: set[str] = set()
        self._active_lang_hint = ""

    def _add_embed(self, raw_u: str, label: str = "", lang_hint: str = "", container_id: str = "") -> None:
        cand = _maybe_unwrap_embed_url(raw_u, self.page_url)
        if not cand:
            return
        self.raw_embeds.append({
            "url": cand,
            "label": label,
            "lang_hint": lang_hint or self._active_lang_hint,
            "container_id": container_id,
        })

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}
        cls = attr.get("class", "").lower()
        el_id = attr.get("id", "").strip()

        if t == "title":
            self._in_title = True
            self._title_parts = []
        elif t == "h1":
            self._in_h1 = True
            self._h1_parts = []
        elif t == "meta":
            prop = (attr.get("property") or attr.get("name") or "").lower()
            content = (attr.get("content") or "").strip()
            if content:
                if prop == "og:image" and not self.poster_url:
                    self.poster_url = _clean_url_attr(content, self.page_url)
                elif prop in {"og:description", "description"} and not self.overview:
                    self.overview = _clean_text(content)
                elif prop == "og:title" and not self.doc_title:
                    self.doc_title = _clean_text(content)

        if t == "img":
            src = (
                attr.get("data-src")
                or attr.get("data-lazy-src")
                or attr.get("src")
                or ""
            ).strip()
            if src and not src.startswith("data:image"):
                abs_src = _clean_url_attr(src, self.page_url)
                if "poster" in cls or ("tmdb.org/t/p" in abs_src and not self.poster_url):
                    if not self.poster_url:
                        self.poster_url = abs_src

        if any(tok in cls for tok in ("description", "sinopsis", "overview", "entry-content")):
            if not self._in_desc and not self.overview:
                self._in_desc = True
                self._desc_parts = []
                self._desc_tag = t

        # Detectar contenedor de idioma/pestaña de reproductor
        for cand_txt in (cls, el_id, attr.get("data-lang", ""), attr.get("data-idioma", "")):
            a_code, _ = _normalize_audio_lang(cand_txt)
            if a_code:
                self._active_lang_hint = a_code
                break

        tab_id = (
            attr.get("data-tplayernv")
            or attr.get("data-tab")
            or attr.get("aria-controls")
            or ""
        ).strip().lstrip("#")
        if tab_id:
            self._cur_tab_id = tab_id
            self._cur_tab_parts = []

        if el_id and el_id.lower().startswith("opt"):
            self._active_opt_id = el_id
            if self._tab_container_depth == 0:
                self._tab_container_depth = 1

        if t == "iframe":
            src = (
                attr.get("src")
                or attr.get("data-src")
                or attr.get("data-litespeed-src")
                or attr.get("data-lazy-src")
                or ""
            ).strip()
            if src:
                self._add_embed(
                    src,
                    label=attr.get("title") or "Embed",
                    lang_hint=attr.get("data-lang") or attr.get("data-idioma") or self._active_lang_hint,
                    container_id=el_id or self._active_opt_id,
                )

        for d_attr in ("data-embed", "data-url", "data-video", "data-player", "data-src"):
            if t == "iframe" and d_attr == "data-src":
                continue
            val = attr.get(d_attr, "").strip()
            if val and t not in {"img", "source"} and (val.startswith(("http", "//")) or "embed" in val.lower()):
                self._add_embed(
                    val,
                    label=attr.get("data-server") or attr.get("title") or "Embed",
                    lang_hint=attr.get("data-lang") or attr.get("data-idioma") or self._active_lang_hint,
                    container_id=tab_id or el_id or self._active_opt_id,
                )

        if t == "a":
            href = attr.get("href", "").strip()
            abs_h = _clean_url_attr(href, self.page_url)
            if abs_h:
                low_h = abs_h.lower()
                if any(g in low_h for g in ("/genero/", "/category/", "/genre/")):
                    self._in_genre = True
                    self._genre_parts = []
                elif is_cuevana3w_url(abs_h):
                    pt, _ = parse_cuevana3w_url(abs_h)
                    if pt == "tvshows" and not self.series_url:
                        self.series_url = abs_h.split("#", 1)[0]
                    elif pt == "episodes":
                        self._in_ep_a = True
                        self._ep_href = abs_h.split("#", 1)[0]
                        self._ep_parts = []
                elif re.search(r"temporada[-_]\d+[-_]episodio[-_]\d+|\b\d+x\d+\b", low_h):
                    self._in_ep_a = True
                    self._ep_href = abs_h.split("#", 1)[0]
                    self._ep_parts = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title" and self._in_title:
            self.doc_title = _clean_text("".join(self._title_parts))
            self._in_title = False
        elif t == "h1" and self._in_h1:
            self.h1_title = _clean_text("".join(self._h1_parts))
            self._in_h1 = False
        elif self._in_desc and t == self._desc_tag:
            cand = _clean_text("".join(self._desc_parts))
            if cand and len(cand) > len(self.overview):
                self.overview = cand[:600]
            self._in_desc = False
        elif t == "a" and self._in_genre:
            g = _clean_text("".join(self._genre_parts))
            if g and len(g) <= 32 and g not in self.genres:
                self.genres.append(g)
            self._in_genre = False
        elif t == "a" and self._in_ep_a:
            ep_txt = _clean_text("".join(self._ep_parts))
            ep_u = self._ep_href
            self._in_ep_a = False
            self._ep_href = ""
            if ep_u and ep_u.rstrip("/").lower() not in self._seen_eps:
                s_num, e_num = _extract_season_episode_nums(ep_txt, ep_u)
                if e_num > 0:
                    self._seen_eps.add(ep_u.rstrip("/").lower())
                    self.episodes.append(
                        CuevanaEpisodeInfo(
                            title=ep_txt or f"Temporada {s_num} · Episodio {e_num}",
                            slug=ep_u.rstrip("/").rsplit("/", 1)[-1],
                            season_number=max(1, s_num),
                            episode_number=e_num,
                            url=ep_u,
                        )
                    )
        if self._cur_tab_id and t in {"li", "button", "a", "div", "span"}:
            lbl = _clean_text("".join(self._cur_tab_parts))
            if lbl:
                self.tab_labels[self._cur_tab_id] = lbl
            self._cur_tab_id = ""
            self._cur_tab_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        if self._in_h1:
            self._h1_parts.append(data)
        if self._in_desc:
            self._desc_parts.append(data)
        if self._in_genre:
            self._genre_parts.append(data)
        if self._cur_tab_id:
            self._cur_tab_parts.append(data)
        if self._in_ep_a:
            self._ep_parts.append(data)
        if not self.rating:
            rm = re.search(r"\b(\d\.\d)\s*/\s*10\b", data or "")
            if rm:
                self.rating = rm.group(1)
        if not self.runtime_min:
            dm = re.search(r"\b(\d{2,3})\s*min\b", data or "", re.IGNORECASE)
            if dm:
                try:
                    self.runtime_min = int(dm.group(1))
                except ValueError as exc:
                    logger.debug("Duración numérica inválida en Cuevana3w: %s", exc)


def _extract_season_episode_nums(text: str, url: str) -> tuple[int, int]:
    for src in (url, text):
        m = re.search(r"temporada[-_\s]*(\d+)[-_\s]*(?:episodio|ep|capitulo|x)[-_\s]*(\d+)", src, re.IGNORECASE)
        if m:
            return int(m.group(1)), int(m.group(2))
        m2 = re.search(r"\b(\d{1,2})\s*[xX]\s*(\d{1,3})\b", src)
        if m2:
            return int(m2.group(1)), int(m2.group(2))
        m3 = re.search(r"(?:episodio|ep|capitulo)[-\s]*(\d{1,3})\b", src, re.IGNORECASE)
        if m3:
            return 1, int(m3.group(1))
    return 1, 0


def _extract_next_data_json(html_text: str) -> dict[str, Any] | None:
    m = re.search(
        r"<script[^>]+id=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>",
        html_text or "",
        re.DOTALL | re.IGNORECASE,
    )
    if not m:
        return None
    try:
        data = json.loads(m.group(1).strip())
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def _collect_next_data_players_and_episodes(
    next_data: dict[str, Any], page_url: str
) -> tuple[dict[str, Any], list[dict[str, str]], list[CuevanaEpisodeInfo]]:
    meta: dict[str, Any] = {}
    players: list[dict[str, str]] = []
    episodes: list[CuevanaEpisodeInfo] = []
    seen_ep_u: set[str] = set()

    def _walk(node: Any, ctx_lang: str = "") -> None:
        if isinstance(node, dict):
            if not meta.get("title") and isinstance(node.get("title"), (str, dict)):
                t_val = node.get("title")
                if isinstance(t_val, dict):
                    meta["title"] = str(t_val.get("name") or t_val.get("original") or "").strip()
                    meta["original_title"] = str(t_val.get("original") or "").strip()
                elif isinstance(t_val, str) and len(t_val) >= 2:
                    meta["title"] = t_val.strip()
            if not meta.get("overview") and isinstance(node.get("overview"), str):
                meta["overview"] = node["overview"].strip()
            if not meta.get("poster") and isinstance(node.get("images"), dict):
                imgs = node["images"]
                for k in ("poster", "backdrop"):
                    if isinstance(imgs.get(k), str) and imgs[k].strip():
                        meta[k] = _clean_url_attr(imgs[k], page_url)
            if not meta.get("year") and node.get("releaseDate"):
                ym = re.search(r"\b((?:19|20)\d{2})\b", str(node["releaseDate"]))
                if ym:
                    meta["year"] = ym.group(1)

            # Idiomas en estructura videos: {latino: [...], spanish: [...], english: [...]}
            for lang_k in ("latino", "spanish", "castellano", "english", "subtitulado", "vose"):
                if isinstance(node.get(lang_k), list):
                    for item in node[lang_k]:
                        _walk(item, ctx_lang=lang_k)

            # Reproductor individual {result/embed/url, server/cyberlocker}
            raw_u = str(node.get("result") or node.get("embed") or node.get("url") or "").strip()
            srv_lbl = str(node.get("server") or node.get("cyberlocker") or node.get("quality") or "").strip()
            if raw_u.startswith(("http://", "https://")) and not is_cuevana3w_url(raw_u):
                players.append({
                    "url": raw_u,
                    "label": srv_lbl or "Embed",
                    "lang_hint": str(node.get("lang") or node.get("language") or ctx_lang or ""),
                    "quality": str(node.get("quality") or ""),
                })

            # Episodios
            if "episodes" in node and isinstance(node["episodes"], list):
                for ep in node["episodes"]:
                    if not isinstance(ep, dict):
                        continue
                    s_n = int(ep.get("season") or node.get("number") or 1)
                    e_n = int(ep.get("number") or ep.get("episode") or 0)
                    ep_slug = str(ep.get("slug") or "").strip()
                    raw_ep_u = str(ep.get("url") or "").strip()
                    if not raw_ep_u and ep_slug:
                        raw_ep_u = urljoin(CUEVANA3W_BASE, f"/{ep_slug.lstrip('/')}")
                    if raw_ep_u and e_n > 0:
                        abs_ep = _clean_url_attr(raw_ep_u, page_url)
                        nu = abs_ep.rstrip("/").lower()
                        if nu not in seen_ep_u:
                            seen_ep_u.add(nu)
                            episodes.append(
                                CuevanaEpisodeInfo(
                                    title=str(ep.get("title") or f"T{s_n:02d}E{e_n:02d}"),
                                    slug=ep_slug or f"t{s_n}e{e_n}",
                                    season_number=max(1, s_n),
                                    episode_number=e_n,
                                    url=abs_ep,
                                )
                            )

            for k, v in node.items():
                if k in {"latino", "spanish", "castellano", "english", "subtitulado", "vose"}:
                    continue
                _walk(v, ctx_lang=ctx_lang)
        elif isinstance(node, list):
            for item in node:
                _walk(item, ctx_lang=ctx_lang)

    _walk(next_data)
    return meta, players, episodes


def parse_cuevana3w_search_html(
    html_text: str,
    base_url: str = CUEVANA3W_BASE,
    query: str = "",
) -> list[CuevanaSearchResult]:
    """Parsea resultados de búsqueda desde HTML o __NEXT_DATA__ de Cuevana3w."""
    if not html_text:
        return []
    items: list[CuevanaSearchResult] = []
    seen: set[str] = set()

    next_data = _extract_next_data_json(html_text)
    if next_data:
        def _walk_search(node: Any) -> None:
            if isinstance(node, dict):
                slug_obj = node.get("slug")
                raw_slug = ""
                if isinstance(slug_obj, dict):
                    raw_slug = str(slug_obj.get("name") or slug_obj.get("slug") or "").strip()
                elif isinstance(slug_obj, str):
                    raw_slug = slug_obj.strip()
                raw_url = str(node.get("url") or "").strip()
                title_obj = node.get("titles") or node.get("title")
                title_str = ""
                if isinstance(title_obj, dict):
                    title_str = str(title_obj.get("name") or title_obj.get("title") or "").strip()
                elif isinstance(title_obj, str):
                    title_str = title_obj.strip()

                if not raw_url and raw_slug and title_str:
                    is_tv = bool(node.get("seasons") or node.get("type") in {"serie", "tvshows", "series"})
                    pref = "series" if is_tv else "peliculas"
                    raw_url = f"{base_url.rstrip('/')}/{pref}/{raw_slug.lstrip('/')}"
                if raw_url and title_str:
                    abs_u = _clean_url_attr(raw_url, base_url).split("#", 1)[0]
                    pt, slug_parsed = parse_cuevana3w_url(abs_u)
                    nu = abs_u.rstrip("/").lower()
                    if is_cuevana3w_url(abs_u) and pt in {"movies", "tvshows"} and nu not in seen:
                        seen.add(nu)
                        poster = ""
                        imgs = node.get("images")
                        if isinstance(imgs, dict):
                            poster = _clean_url_attr(str(imgs.get("poster") or ""), base_url)
                        ym = re.search(r"\b((?:19|20)\d{2})\b", str(node.get("releaseDate") or ""))
                        items.append(
                            CuevanaSearchResult(
                                post_id=_stable_post_id(abs_u),
                                title=_clean_cuevana_title(title_str) or title_str,
                                slug=slug_parsed or raw_slug,
                                url=abs_u,
                                post_type=pt,
                                year=ym.group(1) if ym else "",
                                overview=str(node.get("overview") or "")[:300],
                                poster_url=poster,
                            )
                        )
                for v in node.values():
                    _walk_search(v)
            elif isinstance(node, list):
                for el in node:
                    _walk_search(el)

        _walk_search(next_data)

    parser = _CuevanaSearchParser(base_url=base_url)
    parser.feed(html_text)
    parser.close()
    for it in parser.items:
        nu = it.url.rstrip("/").lower()
        if nu not in seen:
            seen.add(nu)
            items.append(it)

    clean_q = " ".join((query or "").split()).strip()
    if clean_q and items:
        from core.imdb_meta import _norm_text as _imdb_norm, significant_query_tokens

        q_norm = _imdb_norm(clean_q)
        q_toks = significant_query_tokens(clean_q)
        if q_toks:
            exact_or_all: list[tuple[int, CuevanaSearchResult]] = []
            partials: list[tuple[int, CuevanaSearchResult]] = []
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


def parse_cuevana3w_post_html(
    html_text: str,
    page_url: str,
    *,
    captured_embeds: list[dict[str, str]] | None = None,
) -> CuevanaPost:
    """Parsea una ficha de película, serie o episodio de Cuevana3w."""
    val_url = _validate_external_url(page_url).split("#", 1)[0]
    ptype, slug = parse_cuevana3w_url(val_url)
    ptype = ptype or "movies"
    slug = slug or "cuevana3w"

    parser = _CuevanaPostParser(val_url)
    if html_text:
        parser.feed(html_text)
        parser.close()

    next_data = _extract_next_data_json(html_text) if html_text else None
    nd_meta: dict[str, Any] = {}
    nd_players: list[dict[str, str]] = []
    nd_episodes: list[CuevanaEpisodeInfo] = []
    if next_data:
        nd_meta, nd_players, nd_episodes = _collect_next_data_players_and_episodes(next_data, val_url)

    raw_title = (
        parser.h1_title
        or str(nd_meta.get("title") or "")
        or parser.doc_title
        or slug.replace("-", " ").title()
    )
    title = _clean_cuevana_title(raw_title) or slug.replace("-", " ").title()
    year = str(nd_meta.get("year") or parser.year or "")
    if not year:
        ym = re.search(r"\b((?:19|20)\d{2})\b", f"{raw_title} {parser.doc_title}")
        if ym:
            year = ym.group(1)

    player_sources: list[CuevanaPlayerSource] = []
    seen_sources: set[str] = set()
    seen_url_langs: dict[str, set[str]] = {}
    audio_options: list[tuple[str, str]] = []
    seen_audio: set[str] = set()
    servers: list[str] = []

    raw_embed_pool: list[dict[str, str]] = [
        *(captured_embeds or []),
        *nd_players,
        *parser.raw_embeds,
    ]
    # Escaneo adicional de iframes inline escapados en HTML/JS (e.g. \/)
    if html_text:
        for m in re.finditer(r"""https?:\\/\\/[^\s"'<>]+|https?://[^\s"'<>]*(?:embed|player|stream|fembed|dood|filemoon|streamwish|vidhide|voe|uqload|ok\.ru|mega\.nz)[^\s"'<>]*""", html_text, re.IGNORECASE):
            cand_raw = m.group(0).replace("\\/", "/")
            raw_embed_pool.append({"url": cand_raw, "label": "Embed", "lang_hint": ""})

    for entry in raw_embed_pool:
        cand_u = _maybe_unwrap_embed_url(str(entry.get("url") or ""), val_url)
        if _should_ignore_embed_url(cand_u):
            continue
        cid = str(entry.get("container_id") or "").strip()
        tab_lbl = parser.tab_labels.get(cid, "") if cid else ""
        raw_lbl = str(entry.get("label") or tab_lbl or "").strip()
        lang_blob = " ".join(x for x in (str(entry.get("lang_hint") or ""), tab_lbl, raw_lbl) if x)
        a_code, a_lbl = _normalize_audio_lang(lang_blob)
        host = (urlparse(cand_u).hostname or "").lower().removeprefix("www.")
        fhost = identify_file_host(cand_u)
        srv_name = format_compucali_provider_label(fhost or host, cand_u)
        if not raw_lbl or raw_lbl.lower() in {"embed", "player"}:
            raw_lbl = srv_name
        h_val = _parse_resolution_height(f"{raw_lbl} {entry.get('quality') or ''} {cand_u}") or 1080
        sk = f"{a_code}|{cand_u}"
        if sk in seen_sources:
            continue
        prev_langs = seen_url_langs.get(cand_u)
        if prev_langs and not a_code:
            continue
        seen_sources.add(sk)
        seen_url_langs.setdefault(cand_u, set()).add(a_code)
        if a_code and a_code not in seen_audio:
            seen_audio.add(a_code)
            audio_options.append((a_code, a_lbl))
        if srv_name and srv_name not in servers:
            servers.append(srv_name)
        player_sources.append(
            CuevanaPlayerSource(
                url=cand_u,
                quality=f"{h_val}p",
                height=h_val,
                label=raw_lbl,
                server=srv_name,
                audio_lang=a_code,
                audio_label=a_lbl,
                is_direct=_is_direct_video_url(cand_u),
            )
        )

    audio_options.sort(key=lambda item: _AUDIO_LANG_ORDER.get(item[0], 99))
    languages = [lbl for _, lbl in audio_options if lbl]

    merged_episodes = list(nd_episodes or parser.episodes)
    merged_episodes.sort(key=lambda e: (e.season_number, e.episode_number, e.url))

    s_num, e_num = _extract_season_episode_nums(title, val_url)
    return CuevanaPost(
        post_id=_stable_post_id(val_url),
        title=title,
        original_title=str(nd_meta.get("original_title") or ""),
        slug=slug,
        post_type=ptype,
        url=val_url,
        runtime_min=parser.runtime_min,
        rating=parser.rating,
        overview=str(nd_meta.get("overview") or parser.overview or ""),
        year=year,
        poster_url=str(nd_meta.get("poster") or parser.poster_url or ""),
        backdrop_url=str(nd_meta.get("backdrop") or parser.backdrop_url or ""),
        season_number=s_num if ptype == "episodes" else 0,
        episode_number=e_num if ptype == "episodes" else 0,
        series_url=parser.series_url if ptype == "episodes" else "",
        genres=list(parser.genres),
        languages=languages,
        audio_options=audio_options,
        servers=servers,
        player_sources=player_sources,
        episodes=merged_episodes,
    )


async def search_cuevana3w(query: str, limit: int = 12) -> list[CuevanaSearchResult]:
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
    items: list[CuevanaSearchResult] = []
    for search_url in (f"{CUEVANA3W_BASE}/?s={q_enc}", f"{CUEVANA3W_BASE}/search/{q_enc}"):
        try:
            html_text, _ = await _fetch_cuevana3w_html(search_url, click_players=False)
        except Exception as exc:
            logger.warning("Búsqueda Cuevana3w falló (%s): %s", search_url, exc)
            continue
        parsed = parse_cuevana3w_search_html(html_text, base_url=CUEVANA3W_BASE, query=clean_q)
        if parsed:
            items = parsed
            break

    if items:
        _SEARCH_CACHE[cache_key] = (time.monotonic(), items)
    return items[:limit] if limit > 0 else items


async def fetch_cuevana3w_post(url: str) -> CuevanaPost | None:
    if not is_cuevana3w_url(url):
        return None
    val_url = _validate_external_url(url)
    cache_key = val_url.split("#", 1)[0].strip().rstrip("/").lower()
    _prune_cache(_POST_CACHE, _POST_TTL_SEC)
    cached = _POST_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _POST_TTL_SEC:
        return cached[1]

    ptype, _ = parse_cuevana3w_url(val_url)
    html_text, captured_embeds = await _fetch_cuevana3w_html(
        val_url,
        click_players=(ptype != "tvshows"),
    )
    if html_text and is_cuevana3w_blocked_html(200, html_text) and not captured_embeds:
        raise Cuevana3wBlockedError(
            "Cuevana3w bloqueó la IP de este servidor con Cloudflare 'Access denied' (HTTP 403). "
            "Configura un proxy residencial con /proxy o busca el título en /buscar (CompucaliTV / Mega-MKV)."
        )
    if not html_text and not captured_embeds:
        return None

    post = parse_cuevana3w_post_html(html_text, val_url, captured_embeds=captured_embeds)
    if (
        (post.title or "").strip().lower() in {"access denied", "attention required! | cloudflare", "just a moment..."}
        and not post.player_sources
        and not post.episodes
    ):
        raise Cuevana3wBlockedError(
            "Cuevana3w devolvió una página de bloqueo Cloudflare ('Access denied'). "
            "Configura un proxy residencial con /proxy o busca el título en /buscar."
        )
    if post.player_sources or post.episodes:
        _POST_CACHE[cache_key] = (time.monotonic(), post)
    return post


def build_cuevana3w_series_catalog(post: CuevanaPost) -> SeriesCatalog | None:
    """Convierte un CuevanaPost de serie en un SeriesCatalog interactivo agrupado por temporada."""
    if not post.episodes:
        return None
    from core.series_extractor import SeasonInfo, SeriesCatalog, SeriesEpisode

    by_season: dict[int, list[SeriesEpisode]] = {}
    for ep in post.episodes:
        s_num = max(1, int(ep.season_number or 1))
        e_num = max(1, int(ep.episode_number or 1))
        by_season.setdefault(s_num, []).append(
            SeriesEpisode(
                series_title=post.title,
                season=s_num,
                episode=e_num,
                episode_label=f"T{s_num:02d}E{e_num:02d}",
                title=f"{post.title} - T{s_num:02d}E{e_num:02d}",
                url=ep.url,
            )
        )
    seasons: list[SeasonInfo] = []
    for s_num in sorted(by_season):
        eps = sorted(by_season[s_num], key=lambda item: (item.episode, item.url))
        seasons.append(
            SeasonInfo(
                season_number=s_num,
                label=f"Temporada {s_num}",
                season_url=post.url,
                episodes=eps,
            )
        )
    return SeriesCatalog(
        series_title=post.title,
        series_url=post.url,
        seasons=seasons,
    )


def rank_cuevana3w_sources(
    post: CuevanaPost,
    max_height: int | None = None,
    audio_lang: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Ordena (embed_urls, direct_host_urls, magnets) priorizando idioma pedido y salud de servidores."""
    pref_lang = (audio_lang or "").strip().lower()
    if pref_lang:
        pref_lang, _ = _normalize_audio_lang(pref_lang)

    def _lang_score(code: str) -> int:
        if pref_lang:
            if code == pref_lang:
                return 0
            if not code:
                return 1
            return 2
        return _AUDIO_LANG_ORDER.get(code, 5)

    def _height_score(h: int) -> tuple[int, int]:
        if max_height and max_height > 0:
            if h == max_height:
                return (0, -h)
            if 0 < h < max_height:
                return (1, -h)
            if h > max_height:
                return (2, h)
            return (3, 0)
        return (0, -(h or 0))

    sorted_ps = sorted(
        post.player_sources,
        key=lambda ps: (
            _lang_score(ps.audio_lang),
            0 if ps.is_direct else 1,
            *_height_score(ps.height),
        ),
    )

    host_urls: list[str] = []
    embed_urls: list[str] = []
    seen_h: set[str] = set()
    seen_e: set[str] = set()

    for ps in sorted_ps:
        u = ps.url.strip()
        if not u:
            continue
        fhost = identify_file_host(u)
        if ps.is_direct or fhost in {"mega", "pixeldrain", "gofile", "mediafire", "gdrive"}:
            if u not in seen_h:
                seen_h.add(u)
                host_urls.append(u)
        else:
            if u not in seen_e:
                seen_e.add(u)
                embed_urls.append(u)

    if host_urls:
        host_urls = sort_urls_by_host_health(host_urls)
    return embed_urls, host_urls, []


def list_cuevana3w_server_candidates(
    post: CuevanaPost,
    max_height: int | None = None,
    *,
    audio_lang: str | None = None,
    exclude_urls: set[str] | None = None,
    sort_health: bool = True,
) -> list[CompucaliServerCandidate]:
    """Construye catálogo estructurado de servidores de Cuevana3w compatible con `build_server_select_keyboard`."""
    embeds, host_urls, _ = rank_cuevana3w_sources(post, max_height=max_height, audio_lang=audio_lang)
    excluded = {str(u).strip() for u in (exclude_urls or set()) if str(u).strip()}
    ps_by_url = {ps.url.strip(): ps for ps in post.player_sources if ps.url.strip()}
    out: list[CompucaliServerCandidate] = []
    seen: set[str] = set()

    def _add(u: str, kind: str) -> None:
        if u in excluded or u in seen:
            return
        seen.add(u)
        ps = ps_by_url.get(u)
        h = int((ps.height if ps else 0) or 0)
        lang_lbl = (ps.audio_label if ps else "") or ""
        prov = (urlparse(u).hostname or "").lower().removeprefix("www.")
        srv_lbl = (ps.server if ps else "") or format_compucali_provider_label(prov, u)
        res_t = f" · {h}p" if h > 0 else ""
        lang_t = f" · {lang_lbl}" if lang_lbl else ""
        icon = "🟢" if kind == "host" else "▶️"
        btn_lbl = f"{icon} {srv_lbl}{lang_t}{res_t}"[:46]
        out.append(
            CompucaliServerCandidate(
                index=len(out),
                kind=kind,
                provider=prov,
                label=srv_lbl,
                url=u,
                height=h,
                lang=(ps.audio_lang if ps else ""),
                quality=(ps.quality if ps else ""),
                matches_height=bool(not max_height or h == 0 or h == max_height),
                button_label=btn_lbl,
            )
        )

    for hu in host_urls:
        _add(hu, "host")
    for eu in embeds:
        _add(eu, "embed")
    return out


def plan_cuevana3w_download_candidates(
    post: CuevanaPost,
    max_height: int | None = None,
    audio_lang: str | None = None,
) -> list[tuple[str, str]]:
    embeds, host_urls, _ = rank_cuevana3w_sources(post, max_height=max_height, audio_lang=audio_lang)
    planned: list[tuple[str, str]] = [("host", u) for u in host_urls]
    planned.extend(("embed", u) for u in embeds)
    return planned
