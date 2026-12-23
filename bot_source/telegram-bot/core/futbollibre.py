"""Cliente y extractor HLS/agenda en vivo para Fútbol Libre (agenda de partidos y canales 24/7)."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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
from zoneinfo import ZoneInfo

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

DEFAULT_FUTBOL_BASE = "https://futbollibretvhd.org"
FUTBOL_FALLBACK_BASES: tuple[str, ...] = (
    "https://futbollibretvhd.org",
    "https://futbollibrehoy.org",
    "https://futbol-libre.tv",
    "https://librefutboltv.su",
    "https://futbollibretv.pe",
)
DEFAULT_FUTBOL_TIMEZONE = "America/Caracas"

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


@dataclass(slots=True)
class HLSQualityOption:
    """Variante HLS real (playlist maestra) o perfil de salida para señales fijas."""

    key: str
    label: str
    url: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    bandwidth: int = 0
    source: str = "preset"  # "auto" | "hls_real" | "preset"


@dataclass(slots=True)
class SignalProbeInfo:
    """Metadatos reales de una señal HLS obtenidos por playlist maestra y/o ffprobe."""

    stream_url: str
    headers: dict[str, str] = field(default_factory=dict)
    is_master: bool = False
    native_width: int = 0
    native_height: int = 0
    native_fps: float = 0.0
    variants: list[HLSQualityOption] = field(default_factory=list)
    error: str = ""
    probed_at: float = 0.0

    def badge(self) -> str:
        """Etiqueta corta honesta (ej. '720p · 60fps', '540p · 30fps', 'HLS' o 'sin señal')."""
        if self.error and not self.native_height and not self.variants:
            return "sin señal"
        h = self.native_height
        fps = self.native_fps
        if not h and self.variants:
            top = max(self.variants, key=lambda v: (v.height, v.fps, v.bandwidth))
            h = top.height
            fps = top.fps
        if h > 0:
            fps_txt = f" · {int(round(fps))}fps" if fps > 0 else ""
            return f"{h}p{fps_txt}"
        return "HLS"


_SIGNAL_PROBE_CACHE: dict[str, SignalProbeInfo] = {}
_SIGNAL_PROBE_TTL_SEC = 90.0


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


def _resolve_tz(tz_name: str) -> ZoneInfo | timezone:
    clean = (tz_name or DEFAULT_FUTBOL_TIMEZONE).strip()
    try:
        return ZoneInfo(clean)
    except Exception:
        if clean in {"America/Caracas", "VET", "UTC-4"}:
            return timezone(timedelta(hours=-4))
        if clean in {"America/Lima", "PET", "UTC-5"}:
            return timezone(timedelta(hours=-5))
        return timezone(timedelta(hours=-4))


def convert_futbol_time(
    raw_time: str,
    raw_date: str = "",
    *,
    source_tz: str = "America/Lima",
    target_tz: str = DEFAULT_FUTBOL_TIMEZONE,
    now_utc: datetime | None = None,
) -> str:
    """Convierte horarios de agenda (ej. `America/Lima`) a la zona horaria destino (por defecto Venezuela UTC-4)."""
    t_clean = (raw_time or "").strip()
    if not t_clean:
        return ""
    dst_tz = _resolve_tz(target_tz)
    src_tz = _resolve_tz(source_tz)
    ref_utc = now_utc or datetime.now(timezone.utc)
    try:
        if "T" in t_clean or t_clean.endswith("Z"):
            iso_val = t_clean[:-1] + "+00:00" if t_clean.endswith("Z") else t_clean
            dt = datetime.fromisoformat(iso_val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=src_tz)
            return dt.astimezone(dst_tz).strftime("%H:%M")

        m_t = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?", t_clean)
        if not m_t:
            return t_clean
        hh, mm, ss = int(m_t.group(1)), int(m_t.group(2)), int(m_t.group(3) or 0)
        d_clean = (raw_date or "").strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", d_clean):
            yy, mo, dd = (int(x) for x in d_clean.split("-"))
            dt = datetime(yy, mo, dd, hh, mm, ss, tzinfo=src_tz)
        else:
            ref_src = ref_utc.astimezone(src_tz)
            dt = datetime(ref_src.year, ref_src.month, ref_src.day, hh, mm, ss, tzinfo=src_tz)
        return dt.astimezone(dst_tz).strftime("%H:%M")
    except Exception as exc:
        logger.debug("Conversión horaria Fútbol Libre falló (%s): %s", t_clean, exc)
        return t_clean[:5] if len(t_clean) >= 5 else t_clean


def _is_match_live_window(
    raw_time: str,
    raw_date: str = "",
    *,
    source_tz: str = "America/Lima",
    now_utc: datetime | None = None,
) -> bool:
    t_clean = (raw_time or "").strip()
    if not t_clean:
        return False
    src_tz = _resolve_tz(source_tz)
    ref_utc = now_utc or datetime.now(timezone.utc)
    try:
        if "T" in t_clean or t_clean.endswith("Z"):
            iso_val = t_clean[:-1] + "+00:00" if t_clean.endswith("Z") else t_clean
            dt = datetime.fromisoformat(iso_val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=src_tz)
        else:
            m_t = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?", t_clean)
            if not m_t:
                return False
            hh, mm, ss = int(m_t.group(1)), int(m_t.group(2)), int(m_t.group(3) or 0)
            d_clean = (raw_date or "").strip()
            if re.match(r"^\d{4}-\d{2}-\d{2}$", d_clean):
                yy, mo, dd = (int(x) for x in d_clean.split("-"))
                dt = datetime(yy, mo, dd, hh, mm, ss, tzinfo=src_tz)
            else:
                ref_src = ref_utc.astimezone(src_tz)
                dt = datetime(ref_src.year, ref_src.month, ref_src.day, hh, mm, ss, tzinfo=src_tz)
        delta_sec = (ref_utc - dt.astimezone(timezone.utc)).total_seconds()
        return -300 <= delta_sec <= 9600
    except Exception:
        return False


def parse_futbol_config_js(js_text: str) -> str:
    """Extrae `AGENDA_URL` desde `js/config.js` de Fútbol Libre."""
    m = re.search(r"""\bAGENDA_URL\s*=\s*["']([^"']+)["']""", js_text or "")
    if not m:
        return ""
    try:
        return _validate_external_url(m.group(1).strip())
    except ValueError:
        return ""


def parse_futbol_diaries_json(
    raw_json: str | dict[str, Any] | list[Any],
    base_url: str = DEFAULT_FUTBOL_BASE,
    *,
    target_tz: str = DEFAULT_FUTBOL_TIMEZONE,
    now_utc: datetime | None = None,
) -> list[FutbolMatch]:
    """Parsea la agenda Strapi (`api.wqxag.com/diaries.json`) usada por `futbollibretvhd.org`."""
    data_obj: Any = raw_json
    if isinstance(raw_json, str):
        try:
            data_obj = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            logger.warning("JSON inválido en diaries.json: %s", exc)
            return []

    rows = data_obj.get("data", []) if isinstance(data_obj, dict) else data_obj
    if not isinstance(rows, list):
        return []

    matches: list[FutbolMatch] = []
    for idx, item in enumerate(rows):
        if not isinstance(item, dict):
            continue
        attr = item.get("attributes") if isinstance(item.get("attributes"), dict) else item
        raw_desc = str(attr.get("diary_description") or attr.get("description") or attr.get("title") or "").strip()
        title = " ".join(_html.unescape(raw_desc).replace("\r", " ").replace("\n", " ").split()).strip()
        if not title:
            continue

        raw_hour = str(attr.get("diary_hour") or attr.get("hour") or attr.get("hora") or "").strip()
        raw_date = str(attr.get("date_diary") or attr.get("date") or "").strip()
        time_str = convert_futbol_time(
            raw_hour,
            raw_date,
            source_tz="America/Lima",
            target_tz=target_tz,
            now_utc=now_utc,
        )
        is_live = bool(attr.get("vivo") or attr.get("live") or "en vivo" in title.lower()) or _is_match_live_window(
            raw_hour,
            raw_date,
            source_tz="America/Lima",
            now_utc=now_utc,
        )

        country_name = ""
        country_obj = attr.get("country")
        if isinstance(country_obj, dict):
            c_data = country_obj.get("data") if isinstance(country_obj.get("data"), dict) else country_obj
            c_attr = c_data.get("attributes") if isinstance(c_data.get("attributes"), dict) else c_data
            if isinstance(c_attr, dict):
                country_name = str(c_attr.get("name") or "").strip()

        raw_embeds: list[Any] = []
        for field_name in ("embeds", "channels"):
            cont = attr.get(field_name)
            if isinstance(cont, dict) and isinstance(cont.get("data"), list):
                raw_embeds.extend(cont["data"])
            elif isinstance(cont, list):
                raw_embeds.extend(cont)

        channels: list[FutbolChannelOption] = []
        seen_urls: set[str] = set()
        for em in raw_embeds:
            if not isinstance(em, dict):
                continue
            em_attr = em.get("attributes") if isinstance(em.get("attributes"), dict) else em
            ch_name = _html.unescape(
                str(
                    em_attr.get("embed_name")
                    or em_attr.get("channel_name")
                    or em_attr.get("name")
                    or "Canal"
                ).strip()
            )
            raw_u = str(
                em_attr.get("embed_iframe")
                or em_attr.get("channel_iframe")
                or em_attr.get("iframe")
                or em_attr.get("url")
                or ""
            ).strip()
            if not raw_u:
                continue
            try:
                target_u = decode_futbol_target_url(raw_u, base_url=base_url)
            except ValueError:
                continue
            if not target_u or target_u in seen_urls:
                continue
            seen_urls.add(target_u)
            ch_qual = "HD" if "hd" in ch_name.lower() or "hd.php" in target_u.lower() else "LIVE"
            is_drm, drm_reason = is_drm_stream_hint(ch_name, f"{raw_u} {target_u}")
            channels.append(
                FutbolChannelOption(
                    name=ch_name[:48],
                    quality=ch_qual,
                    raw_url=raw_u,
                    target_url=target_u,
                    is_drm=is_drm,
                    drm_reason=drm_reason,
                )
            )
        if not channels:
            continue
        sport = country_name.upper() if country_name else "FUT"
        mid = str(item.get("id") or hashlib.sha1(f"{idx}|{raw_hour}|{title}".encode("utf-8", errors="ignore")).hexdigest()[:8])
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
    """Extrae scripts de agenda (`eventos.js`, `js/index.js`, `js/config.js`) y canales 24/7."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.eventos_js_url = ""
        self.index_js_url = ""
        self.config_js_url = ""
        self.canonical_base = ""
        self.channels: list[FutbolChannelOption] = []
        self._seen_targets: set[str] = set()
        self._in_a = False
        self._cur_href = ""
        self._cur_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}
        if t == "link" and "canonical" in attr.get("rel", "").lower():
            href = attr.get("href", "").strip()
            if href.startswith(("http://", "https://")):
                try:
                    self.canonical_base = normalize_futbol_domain(href)
                except ValueError:
                    pass
        elif t == "script":
            src = attr.get("src", "").strip()
            low_s = src.lower()
            if src:
                abs_js = urljoin(self.base_url.rstrip("/") + "/", src)
                if "eventos" in low_s and ".js" in low_s:
                    self.eventos_js_url = abs_js
                elif "config.js" in low_s:
                    self.config_js_url = abs_js
                elif "index.js" in low_s:
                    self.index_js_url = abs_js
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
    *,
    target_tz: str = DEFAULT_FUTBOL_TIMEZONE,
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
            parser = _FutbolHomeParser(base_url=base_u)
            if home_html:
                parser.feed(home_html)
                parser.close()
            active_base = parser.canonical_base or base_u
            if active_base != base_u:
                parser = _FutbolHomeParser(base_url=active_base)
                parser.feed(home_html)
                parser.close()

            channels_247 = parser.channels
            matches: list[FutbolMatch] = []

            # 1) Esquema moderno (futbollibretvhd.org / futbollibrehoy.org): js/index.js -> js/config.js -> diaries.json
            config_cands: list[str] = []
            if parser.config_js_url:
                config_cands.append(parser.config_js_url)
            if parser.index_js_url:
                try:
                    idx_js = await _fetch_futbol_text(parser.index_js_url, referer=f"{active_base}/")
                    m_imp = re.search(r"""from\s+["']([^"']*config\.js[^"']*)["']""", idx_js)
                    if m_imp:
                        config_cands.insert(0, urljoin(parser.index_js_url, m_imp.group(1)))
                except Exception as idx_exc:
                    logger.debug("Lectura index.js de Fútbol Libre falló: %s", idx_exc)
            config_cands.append(f"{active_base}/js/config.js")

            agenda_api_url = ""
            for cfg_u in config_cands:
                if agenda_api_url:
                    break
                try:
                    cfg_js = await _fetch_futbol_text(cfg_u, referer=f"{active_base}/")
                    agenda_api_url = parse_futbol_config_js(cfg_js)
                except Exception as cfg_exc:
                    logger.debug("Lectura config.js (%s) falló: %s", cfg_u, cfg_exc)

            if agenda_api_url:
                try:
                    diaries_raw = await _fetch_futbol_text(agenda_api_url, referer=f"{active_base}/")
                    matches = parse_futbol_diaries_json(
                        diaries_raw,
                        base_url=active_base,
                        target_tz=target_tz,
                    )
                except Exception as api_exc:
                    logger.warning("Fallo leyendo agenda JSON %s: %s", agenda_api_url, api_exc)

            # 2) Respaldo clásico: eventos.js
            if not matches:
                js_url = parser.eventos_js_url or f"{active_base}/eventos.js"
                try:
                    js_text = await _fetch_futbol_text(js_url, referer=f"{active_base}/")
                    matches = parse_futbol_eventos_js(js_text, base_url=active_base)
                    for m in matches:
                        if m.time_str and target_tz:
                            m.time_str = convert_futbol_time(
                                m.time_str,
                                source_tz="America/Lima",
                                target_tz=target_tz,
                            )
                except Exception as js_exc:
                    logger.warning("Fallo leyendo %s: %s", js_url, js_exc)

            if matches or channels_247:
                return active_base, matches, channels_247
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


def _extract_html_stream_or_iframes(html_text: str, page_url: str) -> tuple[list[str], list[str], str]:
    """Extrae candidatos `.m3u8`, iframes anidados y detección DRM desde HTML de reproductor."""
    raw = (html_text or "").replace("\\/", "/")
    media_cands: list[str] = []
    for pat in (
        r"""["'](?:src|source|file|hls|streamUrl|url)["']\s*[:=]\s*["'](https?://[^"'\s<>]+\.m3u8[^"'\s<>]*)["']""",
        r"""(https?://[^\s"'<>\\]+\.m3u8[^\s"'<>\\]*)""",
    ):
        for m in re.finditer(pat, raw, re.IGNORECASE):
            u = _html.unescape(m.group(1)).strip()
            if u and u not in media_cands:
                media_cands.append(u)

    drm_msg = ""
    low_raw = raw.lower()
    if not media_cands and (".mpd" in low_raw or "widevine" in low_raw or "clearkey" in low_raw):
        drm_msg = "El reproductor utiliza cifrado DRM (Widevine/ClearKey/DASH)."

    iframes: list[str] = []
    for m_if in re.finditer(r"""<iframe[^>]+src=["']([^"']+)["']""", raw, re.IGNORECASE):
        src = _html.unescape(m_if.group(1)).strip()
        if not src or src.startswith(("javascript:", "about:", "data:")):
            continue
        abs_if = urljoin(page_url, src)
        low_if = abs_if.lower()
        if any(ad in low_if for ad in ("doubleclick", "googlesyndication", "adsterra", "popads", "block.html")):
            continue
        if abs_if not in iframes:
            iframes.append(abs_if)

    return media_cands, iframes, drm_msg


async def _resolve_hls_via_http_hops(
    start_url: str,
    *,
    initial_referer: str,
    max_hops: int = 3,
) -> tuple[str, str, str]:
    """Resuelve rápidamente cadenas de iframes (ej. `tvf90.com/1.php` -> `/5.php` -> `.m3u8`)."""
    cur_u = start_url
    cur_ref = initial_referer
    visited: set[str] = set()
    for _ in range(max_hops):
        if not cur_u or cur_u in visited:
            break
        visited.add(cur_u)
        try:
            body = await _fetch_futbol_text(cur_u, referer=cur_ref)
        except Exception as exc:
            logger.debug("HTTP hop Fútbol Libre falló (%s): %s", cur_u[:60], exc)
            break
        if not body:
            break
        media_cands, iframes, drm_msg = _extract_html_stream_or_iframes(body, cur_u)
        best_hls, mpd_warn = _select_best_hls_url(media_cands)
        if best_hls:
            return best_hls, cur_u, ""
        if drm_msg or mpd_warn:
            return "", cur_u, (drm_msg or mpd_warn)
        next_if = next((u for u in iframes if u not in visited), "")
        if not next_if:
            break
        try:
            cur_ref = cur_u
            cur_u = _validate_external_url(next_if)
        except ValueError:
            break
    return "", start_url, ""


async def resolve_futbol_stream(
    channel: FutbolChannelOption,
    *,
    match_title: str = "",
    base_url: str = DEFAULT_FUTBOL_BASE,
    bin_dir: Path | None = None,
) -> FutbolLiveStream:
    """Extrae el stream HLS real (`.m3u8` + cabeceras Referer/Origin/UA) de un canal de Fútbol Libre."""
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

    # Paso 1: resolución HTTP rápida por iframes anidados (ej. futbollibrehoy -> tvf90 -> /5.php -> mono.m3u8)
    http_hls, http_embed, http_drm = await _resolve_hls_via_http_hops(
        target_u,
        initial_referer=f"{base_url.rstrip('/')}/",
    )
    if http_hls:
        validated_hls = _validate_external_url(http_hls)
        parsed_e = urlparse(http_embed)
        hdrs = {
            "User-Agent": _UA,
            "Referer": http_embed,
        }
        if parsed_e.scheme and parsed_e.netloc:
            hdrs["Origin"] = f"{parsed_e.scheme}://{parsed_e.netloc}"
        return FutbolLiveStream(
            channel_name=channel.name,
            match_title=match_title or channel.name,
            page_url=base_url,
            embed_url=http_embed,
            stream_url=validated_hls,
            headers=hdrs,
            is_drm=False,
        )
    if http_drm:
        return FutbolLiveStream(
            channel_name=channel.name,
            match_title=match_title or channel.name,
            page_url=base_url,
            embed_url=http_embed,
            stream_url="",
            headers={},
            is_drm=True,
            drm_reason=http_drm,
        )

    # Paso 2: respaldo completo con navegador real (sniff_web_media)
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


def _safe_masked_url(url: str) -> str:
    try:
        parsed = urlparse((url or "").strip())
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    except ValueError:
        pass
    return (url or "").split("?", 1)[0][:80]


def _parse_fps_ratio(raw: str) -> float:
    txt = str(raw or "").strip()
    if not txt or txt in {"0/0", "0"}:
        return 0.0
    if "/" in txt:
        parts = txt.split("/", 1)
        try:
            num = float(parts[0])
            den = float(parts[1])
            if den > 0 and num > 0:
                val = num / den
                return val if 1.0 <= val <= 240.0 else 0.0
        except ValueError:
            return 0.0
    try:
        val = float(txt)
        return val if 1.0 <= val <= 240.0 else 0.0
    except ValueError:
        return 0.0


def _format_variant_label(width: int, height: int, fps: float, bandwidth: int) -> str:
    parts: list[str] = []
    if height > 0:
        parts.append(f"{height}p")
    elif width > 0:
        parts.append(f"{width}px")
    else:
        parts.append("Variante")
    if fps > 0:
        parts.append(f"{int(round(fps))}fps")
    if bandwidth > 0:
        mbps = bandwidth / 1_000_000.0
        parts.append(f"{mbps:.1f} Mbps" if mbps >= 1.0 else f"{int(round(bandwidth / 1000.0))} kbps")
    return " · ".join(parts)


def parse_hls_master_playlist(playlist_text: str, base_url: str) -> list[HLSQualityOption]:
    """Parsea variantes reales de una playlist maestra HLS (#EXT-X-STREAM-INF)."""
    raw = playlist_text or ""
    if "#EXT-X-STREAM-INF" not in raw.upper():
        return []

    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    parsed_items: list[HLSQualityOption] = []
    pending_inf = ""
    for line in lines:
        if line.upper().startswith("#EXT-X-STREAM-INF:"):
            pending_inf = line.split(":", 1)[1]
            continue
        if line.startswith("#"):
            continue
        if not pending_inf:
            continue
        inf = pending_inf
        pending_inf = ""

        # Omitir variantes solo audio si no declaran resolución ni códec de vídeo
        res_m = re.search(r"RESOLUTION\s*=\s*(\d+)\s*x\s*(\d+)", inf, re.IGNORECASE)
        width = int(res_m.group(1)) if res_m else 0
        height = int(res_m.group(2)) if res_m else 0
        codecs_m = re.search(r'CODECS\s*=\s*"([^"]+)"', inf, re.IGNORECASE)
        codecs_low = codecs_m.group(1).lower() if codecs_m else ""
        if height == 0 and codecs_low and not any(v in codecs_low for v in ("avc", "hev", "hvc", "vp9", "vp09", "av01")):
            continue

        bw_m = re.search(r"(?:AVERAGE-)?BANDWIDTH\s*=\s*(\d+)", inf, re.IGNORECASE)
        bandwidth = int(bw_m.group(1)) if bw_m else 0
        fps_m = re.search(r"FRAME-RATE\s*=\s*([0-9.]+)", inf, re.IGNORECASE)
        fps = _parse_fps_ratio(fps_m.group(1)) if fps_m else 0.0

        abs_url = urljoin(base_url, line)
        try:
            valid_url = _validate_external_url(abs_url)
        except ValueError as exc:
            logger.warning("Variante HLS bloqueada por validación URL (%s): %s", _safe_masked_url(abs_url), exc)
            continue

        parsed_items.append(
            HLSQualityOption(
                key="",
                label=_format_variant_label(width, height, fps, bandwidth),
                url=valid_url,
                width=width,
                height=height,
                fps=fps,
                bandwidth=bandwidth,
                source="hls_real",
            )
        )

    if not parsed_items:
        return []

    # Deduplicar por URL y luego por (altura, fps redondeado) conservando mayor bitrate
    by_url: dict[str, HLSQualityOption] = {}
    for item in parsed_items:
        prev = by_url.get(item.url)
        if prev is None or item.bandwidth > prev.bandwidth:
            by_url[item.url] = item

    dedup_keyed: dict[tuple[int, int], HLSQualityOption] = {}
    for item in by_url.values():
        if item.height > 0:
            dk = (item.height, int(round(item.fps)))
            prev = dedup_keyed.get(dk)
            if prev is None or item.bandwidth > prev.bandwidth:
                dedup_keyed[dk] = item
        else:
            dedup_keyed[(0, id(item))] = item

    ordered = sorted(
        dedup_keyed.values(),
        key=lambda v: (v.height, v.fps, v.bandwidth),
        reverse=True,
    )
    for idx, opt in enumerate(ordered):
        opt.key = f"v{idx}"
    return ordered


def build_signal_quality_options(probe: SignalProbeInfo | None) -> list[HLSQualityOption]:
    """Construye opciones híbridas: variantes HLS reales o presets para señal fija."""
    opts: list[HLSQualityOption] = [
        HLSQualityOption(key="auto", label="⚡ Mejor disponible", source="auto")
    ]
    if probe is not None and probe.is_master and probe.variants:
        opts.extend(probe.variants)
        return opts

    native_h = probe.native_height if probe is not None else 0
    native_w = probe.native_width if probe is not None else 0
    native_fps = probe.native_fps if probe is not None else 0.0
    if native_h > 0:
        fps_txt = f" · {int(round(native_fps))}fps" if native_fps > 0 else ""
        opts.append(
            HLSQualityOption(
                key="orig",
                label=f"🎯 Original ({native_h}p{fps_txt})",
                width=native_w,
                height=native_h,
                fps=native_fps,
                source="preset",
            )
        )
    else:
        opts.append(
            HLSQualityOption(key="orig", label="🎯 Original (sin escalar)", source="preset")
        )

    for target_h in (1080, 720, 540, 480, 360):
        if native_h > 0 and target_h == native_h:
            continue
        suffix = " (reescalado)" if (native_h > 0 and target_h > native_h) else ""
        opts.append(
            HLSQualityOption(
                key=f"h{target_h}",
                label=f"{target_h}p{suffix}",
                height=target_h,
                source="preset",
            )
        )
    return opts


def _format_probe_headers(headers: dict[str, str] | None) -> str:
    lines: list[str] = []
    for k, v in (headers or {}).items():
        clean_k = re.sub(r"[\r\n:\x00]+", "", str(k or "")).strip()
        clean_v = re.sub(r"[\r\n\x00]+", "", str(v or "")).strip()
        if clean_k and clean_v and clean_k.lower() in {"user-agent", "referer", "origin", "cookie"}:
            lines.append(f"{clean_k}: {clean_v}")
    return "".join(f"{ln}\r\n" for ln in lines)


async def fetch_hls_playlist_text(
    url: str,
    headers: dict[str, str] | None = None,
    *,
    timeout_sec: float = 8.0,
) -> str:
    """Descarga ligera de una playlist HLS (.m3u8) sin abrir navegador."""
    val_url = _validate_external_url(url)
    hdrs: dict[str, str] = {"User-Agent": _UA, "Accept": "*/*"}
    for k, v in (headers or {}).items():
        if k and v and k.lower() in {"user-agent", "referer", "origin", "cookie"}:
            hdrs[k] = str(v)

    active_proxy = net_guard.get_active_proxy(val_url)
    if has_curl_cffi():
        sess_c = await _get_shared_curl_session()
        if sess_c is not None:
            try:
                kw_c: dict[str, Any] = {"headers": hdrs, "allow_redirects": True, "timeout": timeout_sec}
                if active_proxy:
                    kw_c["proxy"] = active_proxy
                resp = await sess_c.get(val_url, **kw_c)
                body = str(getattr(resp, "text", "") or "")
                st = int(getattr(resp, "status_code", 0) or 0)
                if 200 <= st < 400 and body and "#EXTM3U" in body[:512].upper():
                    return body
                logger.warning("Playlist HLS curl_cffi devolvió HTTP %s (%s)", st, _safe_masked_url(val_url))
            except Exception as exc:
                logger.warning("curl_cffi playlist HLS falló (%s): %s", _safe_masked_url(val_url), exc)

    sess_a = await _get_shared_aiohttp_session()
    if sess_a is not None:
        try:
            aiohttp_proxy = (
                active_proxy
                if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}
                else None
            )
            kw_a: dict[str, Any] = {
                "headers": hdrs,
                "allow_redirects": True,
                "timeout": aiohttp.ClientTimeout(total=timeout_sec),
            }
            if aiohttp_proxy:
                kw_a["proxy"] = aiohttp_proxy
            async with sess_a.get(val_url, **kw_a) as resp:
                body = await resp.text(errors="replace")
                if 200 <= resp.status < 400 and body and "#EXTM3U" in body[:512].upper():
                    return body
                logger.warning("Playlist HLS HTTP %s (%s)", resp.status, _safe_masked_url(val_url))
        except Exception as exc:
            logger.warning("aiohttp playlist HLS falló (%s): %s", _safe_masked_url(val_url), exc)
    return ""


async def probe_hls_stream_with_ffprobe(
    hls_url: str,
    headers: dict[str, str] | None = None,
    *,
    bin_dir: Path | None = None,
    timeout_sec: float = 8.0,
) -> tuple[int, int, float]:
    """Obtiene `(width, height, fps)` reales de un flujo HLS mediante `ffprobe`."""
    from core.ffmpeg_bootstrap import ensure_ffmpeg

    val_url = _validate_external_url(hls_url)
    target_bin = bin_dir or (_disk_base_dir() / "bin")
    _ffmpeg_bin, ffprobe_bin = await asyncio.to_thread(ensure_ffmpeg, target_bin)
    if not ffprobe_bin:
        return 0, 0, 0.0

    cmd: list[str] = [
        str(ffprobe_bin),
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate",
        "-of", "json",
    ]
    hdr_blob = _format_probe_headers(headers)
    if hdr_blob:
        cmd.extend(["-headers", hdr_blob])
    rw_us = str(int(max(3.0, timeout_sec - 1.0) * 1_000_000))
    cmd.extend(["-rw_timeout", rw_us, val_url])

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, _stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec + 1.5)
        if proc.returncode != 0 or not stdout_b:
            return 0, 0, 0.0
        payload = json.loads(stdout_b.decode("utf-8", errors="ignore"))
        streams = payload.get("streams") or []
        if not streams:
            return 0, 0, 0.0
        st = streams[0]
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
        fps = _parse_fps_ratio(str(st.get("avg_frame_rate") or "")) or _parse_fps_ratio(str(st.get("r_frame_rate") or ""))
        return w, h, fps
    except asyncio.TimeoutError:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception as kill_exc:
                logger.warning("Error matando ffprobe colgado: %s", kill_exc)
        logger.warning("ffprobe agotó tiempo (%ss) en %s", timeout_sec, _safe_masked_url(val_url))
    except Exception as exc:
        logger.warning("ffprobe falló en %s: %s", _safe_masked_url(val_url), exc)
    return 0, 0, 0.0


async def probe_futbol_stream_signal(
    stream: FutbolLiveStream,
    *,
    bin_dir: Path | None = None,
    timeout_sec: float = 8.0,
    use_cache: bool = True,
) -> SignalProbeInfo:
    """Sondea playlist maestra HLS y/o ffprobe para devolver resolución, FPS y variantes reales."""
    val_url = _validate_external_url(stream.stream_url)
    now = time.monotonic()
    if use_cache:
        cached = _SIGNAL_PROBE_CACHE.get(val_url)
        if cached is not None and (now - cached.probed_at) <= _SIGNAL_PROBE_TTL_SEC:
            return cached

    info = SignalProbeInfo(
        stream_url=val_url,
        headers=dict(stream.headers or {}),
        probed_at=now,
    )
    playlist_text = await fetch_hls_playlist_text(val_url, stream.headers, timeout_sec=timeout_sec)
    if playlist_text:
        variants = parse_hls_master_playlist(playlist_text, val_url)
        if variants:
            info.is_master = True
            info.variants = variants
            top = variants[0]
            info.native_width = top.width
            info.native_height = top.height
            info.native_fps = top.fps
            _SIGNAL_PROBE_CACHE[val_url] = info
            return info

    w, h, fps = await probe_hls_stream_with_ffprobe(
        val_url,
        stream.headers,
        bin_dir=bin_dir,
        timeout_sec=timeout_sec,
    )
    info.native_width = w
    info.native_height = h
    info.native_fps = fps
    if not playlist_text and not h:
        info.error = "No se pudo leer la playlist ni detectar vídeo."
    _SIGNAL_PROBE_CACHE[val_url] = info
    return info

