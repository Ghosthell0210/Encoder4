"""Cliente y extractor HLS/agenda en vivo para Fútbol Libre (agenda de partidos y canales 24/7)."""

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
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse
import weakref

import aiohttp

from core import net_guard
from core.ffmpeg_bootstrap import (
    _register_local_site_packages,
    build_disk_safe_env,
    has_curl_cffi,
)
from core.submanhwa import (
    _STEALTH_INIT_JS,
    _apply_cdp_user_agent,
    _ensure_patchright_ready_once,
    _is_cf_challenge,
    _select_browser_engine,
    _start_ephemeral_xvfb,
    _try_click_cf_turnstile,
)
from core.web_sniffer import _validate_external_url, sniff_web_media

logger = logging.getLogger("hydrocompress.futbollibre")

DEFAULT_FUTBOL_BASE = "https://futbol-libre.tv"
FUTBOL_FALLBACK_BASES: tuple[str, ...] = (
    "https://futbol-libre.tv",
    "https://librefutboltv.su",
    "https://futbollibretv.pe",
)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_DRM_HINT_TOKENS: tuple[str, ...] = (
    "drm",
    "widevine",
    "clearkey",
    "playready",
    ".mpd",
    "dash+xml",
    "fairplay",
)

_SHARED_CURL_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()
_SHARED_AIOHTTP_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)


@dataclass(slots=True)
class FutbolChannelOption:
    """Opción de canal / reproductor para un partido o señal 24/7."""

    name: str
    quality: str = "HD"
    raw_url: str = ""
    target_url: str = ""
    is_drm: bool = False
    drm_reason: str = ""


@dataclass(slots=True)
class FutbolMatch:
    """Evento deportivo de la agenda diaria de Fútbol Libre."""

    match_id: str
    sport: str
    title: str
    time_str: str = ""
    channels: list[FutbolChannelOption] = field(default_factory=list)
    is_live: bool = False


@dataclass(slots=True)
class FutbolLiveStream:
    """Flujo HLS resuelto y listo para retransmisión RTMP o grabación DVR."""

    channel_name: str
    match_title: str
    page_url: str
    embed_url: str
    stream_url: str
    headers: dict[str, str] = field(default_factory=dict)
    is_drm: bool = False
    drm_reason: str = ""


def normalize_futbol_domain(raw_url: str) -> str:
    """Normaliza y valida un dominio personalizado de Fútbol Libre (solo origen http/https)."""
    clean = (raw_url or "").strip()
    if not clean:
        return DEFAULT_FUTBOL_BASE
    if "://" not in clean:
        clean = f"https://{clean.lstrip('/')}"
    validated = _validate_external_url(clean)
    parsed = urlparse(validated)
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def is_drm_stream_hint(channel_name: str, url: str = "") -> tuple[bool, str]:
    """Detecta indicios de transmisión protegida con DRM (Widevine/DASH)."""
    blob = f"{channel_name or ''} {url or ''}".lower()
    for tok in _DRM_HINT_TOKENS:
        if tok in blob:
            return True, f"Canal/reproductor protegido con DRM ({tok.strip('.')})"
    return False, ""


def decode_futbol_target_url(raw_url: str, base_url: str = DEFAULT_FUTBOL_BASE) -> str:
    """Resuelve rutas `/eventos.html?r=<base64>` hasta su URL de reproductor validada."""
    clean = _html.unescape((raw_url or "").strip())
    if not clean or clean.startswith(("javascript:", "mailto:", "data:", "#")):
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    abs_u = urljoin(base_url.rstrip("/") + "/", clean)
    parsed = urlparse(abs_u)
    qs = parse_qs(parsed.query)
    for key in ("r", "get", "url", "u", "src", "link"):
        vals = qs.get(key)
        if not vals:
            continue
        raw_val = vals[0].strip()
        if raw_val.startswith(("http://", "https://")):
            return _validate_external_url(raw_val)
        if raw_val.startswith("//"):
            return _validate_external_url(f"https:{raw_val}")
        if raw_val.startswith("/"):
            return _validate_external_url(urljoin(base_url.rstrip("/") + "/", raw_val))
        if re.fullmatch(r"[A-Za-z0-9+/=_-]{8,}", raw_val):
            decoded = ""
            try:
                pad = "=" * (-len(raw_val) % 4)
                decoded = base64.urlsafe_b64decode(raw_val + pad).decode("utf-8", errors="ignore").strip()
            except Exception as exc:
                logger.debug("Decodificación base64 de canal Fútbol Libre falló: %s", exc)
            if decoded:
                if decoded.startswith("//"):
                    decoded = f"https:{decoded}"
                elif decoded.startswith("/"):
                    decoded = urljoin(base_url.rstrip("/") + "/", decoded)
                if decoded.startswith(("http://", "https://")):
                    return _validate_external_url(decoded)
    return _validate_external_url(abs_u)


def _disk_base_dir() -> Path:
    if Path("/home/container").exists():
        return Path("/home/container")
    return Path(__file__).resolve().parent.parent


async def _get_shared_aiohttp_session() -> aiohttp.ClientSession | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _SHARED_AIOHTTP_SESSIONS.get(loop)
    if sess is not None and not getattr(sess, "closed", True):
        return sess
    connector = net_guard.build_aiohttp_connector(limit=10)
    sess = aiohttp.ClientSession(
        connector=connector,
        timeout=aiohttp.ClientTimeout(total=18, connect=8, sock_read=12),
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
                sess = AsyncSession(impersonate=imp, timeout=18, default_headers=False)
            except TypeError:
                sess = AsyncSession(impersonate=imp, timeout=18)
            _SHARED_CURL_SESSIONS[loop] = sess
            return sess
        except Exception as exc:
            logger.debug("curl_cffi impersonate=%s falló en Fútbol Libre: %s", imp, exc)
    return None


async def close_shared_futbol_sessions() -> None:
    for loop in list(_SHARED_AIOHTTP_SESSIONS.keys()):
        sess = _SHARED_AIOHTTP_SESSIONS.pop(loop, None)
        if sess is not None and not getattr(sess, "closed", True):
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión aiohttp de Fútbol Libre: %s", exc)
    for loop in list(_SHARED_CURL_SESSIONS.keys()):
        sess = _SHARED_CURL_SESSIONS.pop(loop, None)
        if sess is not None:
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión curl_cffi de Fútbol Libre: %s", exc)


async def _fetch_futbol_via_patchright(url: str, *, timeout_sec: float = 28.0) -> str:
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
        profile_name = "pr_futbollibre_profile"
    else:
        from playwright.async_api import async_playwright  # type: ignore
        profile_name = "pw_futbollibre_profile"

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
                await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
                deadline = time.monotonic() + max(15.0, timeout_sec - 4.0)
                clicks = 0
                last_click = 0.0
                while time.monotonic() < deadline:
                    try:
                        body = await page.content()
                    except Exception as exc:
                        logger.debug("Lectura DOM Fútbol Libre durante espera: %s", exc)
                        await asyncio.sleep(0.7)
                        continue
                    if body and not _is_cf_challenge(200, body):
                        try:
                            ck_list = await ctx.cookies()
                            if ck_list:
                                net_guard.update_cookies(url, ck_list)
                        except Exception as ck_exc:
                            logger.debug("Lectura cookies Fútbol Libre opcional: %s", ck_exc)
                        return body
                    if clicks < 2 and (time.monotonic() - last_click) >= 4.0:
                        if await _try_click_cf_turnstile(page):
                            clicks += 1
                            last_click = time.monotonic()
                    await asyncio.sleep(1.0)
                return ""
            finally:
                try:
                    await ctx.close()
                except Exception as exc:
                    logger.warning("Error cerrando navegador Fútbol Libre: %s", exc)
    finally:
        if xvfb_proc is not None and xvfb_proc.poll() is None:
            try:
                xvfb_proc.terminate()
                xvfb_proc.wait(timeout=3)
            except Exception as x_exc:
                logger.debug("Cierre Xvfb Fútbol Libre: %s", x_exc)


async def _fetch_futbol_text(url: str, referer: str = "") -> str:
    val_url = _validate_external_url(url)
    await net_guard.acquire_domain_slot(val_url)
    hdrs: dict[str, str] = {
        "User-Agent": _UA,
        "Referer": referer or val_url,
        "Accept": "*/*",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    cookie_map = net_guard.get_cookies_for_url(val_url)
    cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookie_map.items())
    if cookie_hdr:
        hdrs["Cookie"] = cookie_hdr
    active_proxy = net_guard.get_active_proxy(val_url)

    if has_curl_cffi():
        sess_c = await _get_shared_curl_session()
        if sess_c is not None:
            try:
                kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
                if active_proxy:
                    kw["proxy"] = active_proxy
                resp = await sess_c.get(val_url, **kw)
                body = str(getattr(resp, "text", "") or "")
                st = int(getattr(resp, "status_code", 0) or 0)
                if 200 <= st < 400 and body and not _is_cf_challenge(st, body):
                    net_guard.report_domain_success(val_url)
                    return body
            except Exception as exc:
                logger.debug("curl_cffi GET Fútbol Libre falló (%s): %s", val_url[:60], exc)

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
            async with sess_a.get(val_url, **kw_a) as resp:
                body = await resp.text(errors="replace")
                if 200 <= resp.status < 400 and body and not _is_cf_challenge(resp.status, body):
                    net_guard.report_domain_success(val_url)
                    return body
                if resp.status in {403, 429, 503} or _is_cf_challenge(resp.status, body):
                    net_guard.report_domain_block(val_url, status_code=resp.status, reason="FutbolLibre HTTP block")
        except Exception as exc:
            logger.debug("aiohttp GET Fútbol Libre falló (%s): %s", val_url[:60], exc)

    return await _fetch_futbol_via_patchright(val_url)


def _extract_js_array_literal(js_text: str, var_name: str = "EVENTOS_DATA") -> str:
    m = re.search(rf"\b{re.escape(var_name)}\s*=\s*(\[)", js_text or "")
    if not m:
        return ""
    start_idx = m.start(1)
    depth = 0
    in_str: str | None = None
    escaped = False
    for idx in range(start_idx, len(js_text)):
        ch = js_text[idx]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return js_text[start_idx : idx + 1]
    return ""


def _parse_relaxed_json_array(raw_literal: str) -> list[dict[str, Any]]:
    if not raw_literal:
        return []
    try:
        data = json.loads(raw_literal)
        return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []
    except json.JSONDecodeError as exc:
        logger.debug("JSON estricto EVENTOS_DATA requiere normalización: %s", exc)
    # Normaliza claves sin comillas ({ titulo: "..." }) y comas colgantes
    normalized = re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:', r'\1"\2":', raw_literal)
    normalized = re.sub(r",(\s*[}\]])", r"\1", normalized)
    try:
        data = json.loads(normalized)
        return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def parse_futbol_eventos_js(
    js_text: str,
    base_url: str = DEFAULT_FUTBOL_BASE,
) -> list[FutbolMatch]:
    """Parsea `EVENTOS_DATA` desde `eventos.js` de Fútbol Libre."""
    raw_arr = _extract_js_array_literal(js_text, "EVENTOS_DATA")
    if not raw_arr:
        raw_arr = _extract_js_array_literal(js_text, "eventos")
    rows = _parse_relaxed_json_array(raw_arr)
    matches: list[FutbolMatch] = []
    for idx, row in enumerate(rows):
        title = _html.unescape(str(row.get("titulo") or row.get("title") or "").strip())
        if not title:
            continue
        sport = str(row.get("clase") or row.get("sport") or row.get("categoria") or "FUT").strip().upper()
        time_str = str(row.get("hora") or row.get("time") or "").strip()
        is_live = bool(row.get("vivo") or row.get("live") or "en vivo" in title.lower())
        raw_channels = row.get("canales") or row.get("channels") or []
        channels: list[FutbolChannelOption] = []
        if isinstance(raw_channels, list):
            for ch in raw_channels:
                if not isinstance(ch, dict):
                    continue
                ch_name = _html.unescape(str(ch.get("nombre") or ch.get("name") or "Canal").strip())
                ch_qual = str(ch.get("calidad") or ch.get("quality") or "HD").strip()
                raw_u = str(ch.get("url") or "").strip()
                if not raw_u:
                    continue
                try:
                    target_u = decode_futbol_target_url(raw_u, base_url=base_url)
                except ValueError:
                    continue
                if not target_u:
                    continue
                is_drm, drm_reason = is_drm_stream_hint(ch_name, f"{raw_u} {target_u}")
                channels.append(
                    FutbolChannelOption(
                        name=ch_name,
                        quality=ch_qual or "HD",
                        raw_url=raw_u,
                        target_url=target_u,
                        is_drm=is_drm,
                        drm_reason=drm_reason,
                    )
                )
        if not channels:
            continue
        mid = hashlib.sha1(f"{idx}|{time_str}|{title}".encode("utf-8", errors="ignore")).hexdigest()[:8]
        matches.append(
            FutbolMatch(
                match_id=mid,
                sport=sport,
                title=title,
                time_str=time_str,
                channels=channels,
                is_live=is_live,
            )
        )
    return matches


class _FutbolHomeParser(HTMLParser):
    """Extrae script de agenda (`eventos.js`) y canales 24/7 desde el HTML de inicio."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.eventos_js_url = ""
        self.channels: list[FutbolChannelOption] = []
        self._seen_targets: set[str] = set()
        self._in_a = False
        self._cur_href = ""
        self._cur_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}
        if t == "script":
            src = attr.get("src", "").strip()
            if src and "eventos" in src.lower() and src.lower().endswith(".js"):
                self.eventos_js_url = urljoin(self.base_url.rstrip("/") + "/", src)
        elif t == "a":
            href = attr.get("href", "").strip()
            if href:
                self._in_a = True
                self._cur_href = href
                self._cur_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._in_a:
            txt = " ".join("".join(self._cur_parts).split()).strip()
            href = self._cur_href
            self._in_a = False
            self._cur_href = ""
            self._cur_parts = []
            low_h = href.lower()
            if any(tok in low_h for tok in ("/en-vivo/", "/eventos.html?r=", "/canal/", "stream")):
                try:
                    target_u = decode_futbol_target_url(href, base_url=self.base_url)
                except ValueError:
                    return
                if not target_u:
                    return
                norm_t = target_u.lower()
                if norm_t in self._seen_targets:
                    return
                label = txt or urlparse(href).path.strip("/").rsplit("/", 1)[-1].replace("-", " ").title()
                if not label or len(label) < 2:
                    return
                self._seen_targets.add(norm_t)
                is_drm, drm_reason = is_drm_stream_hint(label, f"{href} {target_u}")
                self.channels.append(
                    FutbolChannelOption(
                        name=label[:48],
                        quality="24/7",
                        raw_url=href,
                        target_url=target_u,
                        is_drm=is_drm,
                        drm_reason=drm_reason,
                    )
                )

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._cur_parts.append(data)


def parse_futbol_channels_html(
    html_text: str,
    base_url: str = DEFAULT_FUTBOL_BASE,
) -> tuple[str, list[FutbolChannelOption]]:
    """Devuelve `(eventos_js_url, channels_247)` desde la portada HTML."""
    parser = _FutbolHomeParser(base_url=base_url)
    if html_text:
        parser.feed(html_text)
        parser.close()
    return parser.eventos_js_url, parser.channels


async def fetch_futbol_agenda(
    preferred_base_url: str = "",
) -> tuple[str, list[FutbolMatch], list[FutbolChannelOption]]:
    """Obtiene la agenda de partidos del día y canales 24/7 desde Fútbol Libre."""
    candidates: list[str] = []
    if preferred_base_url.strip():
        candidates.append(normalize_futbol_domain(preferred_base_url))
    for fb in FUTBOL_FALLBACK_BASES:
        norm_fb = normalize_futbol_domain(fb)
        if norm_fb not in candidates:
            candidates.append(norm_fb)

    last_err: str = ""
    for base_u in candidates:
        try:
            home_html = await _fetch_futbol_text(base_u, referer=f"{base_u}/")
            js_url, channels_247 = parse_futbol_channels_html(home_html, base_url=base_u)
            if not js_url:
                js_url = f"{base_u}/eventos.js"
            matches: list[FutbolMatch] = []
            try:
                js_text = await _fetch_futbol_text(js_url, referer=f"{base_u}/")
                matches = parse_futbol_eventos_js(js_text, base_url=base_u)
            except Exception as js_exc:
                logger.warning("Fallo leyendo %s: %s", js_url, js_exc)
            if matches or channels_247:
                return base_u, matches, channels_247
        except Exception as exc:
            last_err = str(exc)
            logger.warning("Espejo Fútbol Libre falló (%s): %s", base_u, exc)

    if last_err:
        raise RuntimeError(f"No se pudo conectar con Fútbol Libre ({last_err}).")
    return candidates[0], [], []


def _select_best_hls_url(media_urls: list[str]) -> tuple[str, str]:
    """Elige el mejor `.m3u8` vivo; devuelve `(hls_url, drm_warning)`."""
    hls_cands: list[str] = []
    mpd_cands: list[str] = []
    for u in media_urls:
        low = (u or "").lower()
        if any(bad in low for bad in ("audio-only", "only_audio", ".jpg", ".png", ".css")):
            continue
        if ".m3u8" in low or "playlist" in low or "master.txt" in low:
            hls_cands.append(u)
        elif ".mpd" in low:
            mpd_cands.append(u)
    if hls_cands:
        # Priorizar index/master/mono HLS
        hls_cands.sort(key=lambda u: (0 if ".m3u8" in u.lower() else 1, len(u)))
        return hls_cands[0], ""
    if mpd_cands:
        return "", "El reproductor entrega DASH/Widevine (.mpd), incompatible con retransmisión RTMP directa."
    return "", ""


async def resolve_futbol_stream(
    channel: FutbolChannelOption,
    *,
    match_title: str = "",
    base_url: str = DEFAULT_FUTBOL_BASE,
    bin_dir: Path | None = None,
) -> FutbolLiveStream:
    """Sniffea el stream HLS real (`.m3u8` + cabeceras Referer/Origin/UA) de un canal de Fútbol Libre."""
    if channel.is_drm:
        return FutbolLiveStream(
            channel_name=channel.name,
            match_title=match_title or channel.name,
            page_url=base_url,
            embed_url=channel.target_url,
            stream_url="",
            headers={},
            is_drm=True,
            drm_reason=channel.drm_reason or "Este canal utiliza DRM (Widevine) y no puede retransmitirse.",
        )

    target_u = _validate_external_url(
        channel.target_url or decode_futbol_target_url(channel.raw_url, base_url=base_url)
    )
    is_drm_u, drm_msg_u = is_drm_stream_hint(channel.name, target_u)
    if is_drm_u:
        return FutbolLiveStream(
            channel_name=channel.name,
            match_title=match_title or channel.name,
            page_url=base_url,
            embed_url=target_u,
            stream_url="",
            headers={},
            is_drm=True,
            drm_reason=drm_msg_u,
        )

    visited: set[str] = set()
    cur_embed = target_u
    for _hop in range(2):
        if cur_embed in visited:
            break
        visited.add(cur_embed)
        sniff = await sniff_web_media(cur_embed, bin_dir=bin_dir, timeout_sec=28.0)
        stream_u, drm_warn = _select_best_hls_url(list(sniff.media_urls or []))
        if stream_u:
            validated_hls = _validate_external_url(stream_u)
            parsed_e = urlparse(cur_embed)
            hdrs = dict(sniff.media_headers.get(stream_u) or sniff.headers or {})
            if not any(k.lower() == "referer" for k in hdrs):
                hdrs["Referer"] = cur_embed
            if not any(k.lower() == "origin" for k in hdrs) and parsed_e.scheme and parsed_e.netloc:
                hdrs["Origin"] = f"{parsed_e.scheme}://{parsed_e.netloc}"
            if not any(k.lower() == "user-agent" for k in hdrs):
                hdrs["User-Agent"] = _UA
            return FutbolLiveStream(
                channel_name=channel.name,
                match_title=match_title or channel.name,
                page_url=base_url,
                embed_url=cur_embed,
                stream_url=validated_hls,
                headers=hdrs,
                is_drm=False,
            )
        if drm_warn:
            return FutbolLiveStream(
                channel_name=channel.name,
                match_title=match_title or channel.name,
                page_url=base_url,
                embed_url=cur_embed,
                stream_url="",
                headers={},
                is_drm=True,
                drm_reason=drm_warn,
            )
        next_embeds = [eu for eu in (sniff.embed_urls or []) if eu not in visited]
        if next_embeds:
            cur_embed = _validate_external_url(next_embeds[0])
            continue
        break

    raise RuntimeError(
        f"No se pudo capturar un flujo HLS (.m3u8) activo para '{channel.name}'. "
        "El canal puede estar caído o fuera de transmisión aún."
    )
