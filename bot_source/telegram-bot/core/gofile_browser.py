"""Respaldo de GoFile con Chromium: abre gofile.io/d/<id> y captura la respuesta real de /contents.

GoFile calcula el ``X-Website-Token`` en JavaScript con una sal que rota. Si ninguna sal conocida
funciona, se deja que sea la propia página quien firme la petición y se lee su respuesta, de modo
que este camino no depende de ninguna sal ni fórmula.

Limitación: solo devuelve el nivel superior de la carpeta (las subcarpetas requieren interacción).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from core import net_guard
from core.error_classify import HostLinkError
from core.ffmpeg_bootstrap import (
    _disk_base_dir,
    _register_local_site_packages,
    build_disk_safe_env,
    ensure_playwright_chromium,
    find_missing_shared_libs,
    find_playwright_chromium_executable,
)
from core.web_sniffer import is_playwright_available

logger = logging.getLogger("hydrocompress.gofile_browser")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_BLOCKED_RESOURCES = frozenset({"image", "media", "font"})

ContextSetup = Callable[[Any], Awaitable[None]]


class GofileBrowserError(HostLinkError):
    """No se pudo obtener el listado de GoFile mediante el navegador."""


async def fetch_gofile_contents_via_browser(
    content_id: str,
    bin_dir: Path | None = None,
    timeout_sec: float = 35.0,
    *,
    _setup_context: ContextSetup | None = None,
) -> tuple[dict[str, Any], str]:
    """Devuelve (``data`` de /contents, accountToken de la sesión del navegador)."""
    safe_env = build_disk_safe_env(bin_dir)
    _register_local_site_packages(_disk_base_dir(bin_dir))

    exe = find_playwright_chromium_executable(bin_dir)
    if not is_playwright_available() or exe is None or bool(find_missing_shared_libs(exe, safe_env)):
        ok, msg = await asyncio.to_thread(ensure_playwright_chromium, bin_dir)
        if not ok:
            raise GofileBrowserError(f"Playwright/Chromium no disponible para resolver GoFile: {msg}")
        safe_env = build_disk_safe_env(bin_dir)
        exe = find_playwright_chromium_executable(bin_dir)
    if safe_env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = safe_env["LD_LIBRARY_PATH"]

    from playwright.async_api import async_playwright

    page_url = f"https://gofile.io/d/{content_id}"
    captured: dict[str, Any] = {}
    done = asyncio.Event()
    tasks: set[asyncio.Task[Any]] = set()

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
    pw_proxy = net_guard.playwright_proxy_config(net_guard.get_active_proxy(page_url))
    if pw_proxy is not None:
        launch_kwargs["proxy"] = pw_proxy

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(**launch_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise GofileBrowserError(f"No se pudo lanzar Chromium para GoFile: {str(exc)[-240:]}") from exc
        try:
            ctx = await browser.new_context(
                user_agent=_UA,
                locale="en-US",
                viewport={"width": 1280, "height": 720},
                ignore_https_errors=True,
            )

            async def _block_heavy(route: Any) -> None:
                if route.request.resource_type in _BLOCKED_RESOURCES:
                    await route.abort()
                else:
                    await route.continue_()

            await ctx.route("**/*", _block_heavy)
            if _setup_context is not None:
                await _setup_context(ctx)
            page = await ctx.new_page()

            async def _on_response(resp: Any) -> None:
                try:
                    if resp.request.method != "GET" or f"/contents/{content_id}" not in str(resp.url):
                        return
                    body = await resp.json()
                except Exception:  # noqa: BLE001 - respuestas no JSON o cerradas
                    return
                if isinstance(body, dict) and body.get("status") == "ok" and isinstance(body.get("data"), dict):
                    captured["data"] = body["data"]
                    done.set()

            def _spawn(resp: Any) -> None:
                t = asyncio.create_task(_on_response(resp))
                tasks.add(t)
                t.add_done_callback(tasks.discard)

            page.on("response", _spawn)
            try:
                await page.goto(page_url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
            except Exception as exc:  # noqa: BLE001
                logger.debug("GoFile navegador: goto falló (%s); se espera igualmente la respuesta.", exc)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(done.wait(), timeout=timeout_sec)

            token = ""
            for ck in await ctx.cookies():
                if ck.get("name") == "accountToken" and "gofile" in str(ck.get("domain", "")):
                    token = str(ck.get("value") or "")
                    break
            if not token:
                with contextlib.suppress(Exception):
                    token = str(await page.evaluate("() => localStorage.getItem('accountToken') || ''") or "")
        finally:
            with contextlib.suppress(Exception):
                await browser.close()

    if "data" not in captured:
        raise GofileBrowserError("GoFile no devolvió el contenido ni siquiera desde el navegador (enlace caído o bloqueado).")
    if not token:
        raise GofileBrowserError("No se pudo leer la sesión de invitado de GoFile desde el navegador.")
    return captured["data"], token


async def _stream_with_browser_cookies(
    url: str,
    dest_path: Path,
    hdrs: dict[str, str],
    cancel_event: asyncio.Event | None,
    on_progress: Callable[[int, int, float], Awaitable[None]] | None,
) -> Path | None:
    """Intenta descargar el enlace CDN usando curl_cffi con las cookies exactas de Chromium."""
    import time as _t
    from core.ffmpeg_bootstrap import has_curl_cffi

    if not has_curl_cffi():
        return None
    from curl_cffi.requests import AsyncSession

    active_proxy = net_guard.get_active_proxy(url)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    sess_kw: dict[str, Any] = {"impersonate": "chrome", "timeout": 0}
    try:
        from curl_cffi.curl import CurlOpt

        sess_kw["curl_options"] = {
            CurlOpt.CONNECTTIMEOUT: 20,
            CurlOpt.LOW_SPEED_LIMIT: 1024,
            CurlOpt.LOW_SPEED_TIME: 90,
        }
    except Exception as opt_exc:
        logger.warning("No se pudo configurar CurlOpt en GoFile: %s", opt_exc)

    try:
        async with AsyncSession(**sess_kw) as sess:
            stream_kw: dict[str, Any] = {"headers": hdrs, "allow_redirects": True}
            if active_proxy:
                stream_kw["proxy"] = active_proxy
            async with sess.stream("GET", url, **stream_kw) as resp:
                if resp.status_code in (401, 403, 429) or resp.status_code >= 400:
                    logger.debug("GoFile cookie-stream devolvió HTTP %s para %s", resp.status_code, url[:80])
                    return None
                ctype = (resp.headers.get("Content-Type") or resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if ctype in {"text/html", "application/xhtml+xml", "application/json"}:
                    return None
                clen_raw = resp.headers.get("Content-Length") or resp.headers.get("content-length") or 0
                total = int(clen_raw) if str(clen_raw).isdigit() else 0
                done = 0
                t0 = _t.monotonic()
                last_cb = 0.0
                first_chunk = True
                with dest_path.open("wb") as fp:
                    async for chunk in resp.aiter_content(chunk_size=256 * 1024):
                        if cancel_event and cancel_event.is_set():
                            raise GofileBrowserError("Descarga cancelada por el usuario.")
                        if not chunk:
                            continue
                        if first_chunk:
                            first_chunk = False
                            head = chunk.lstrip()[:96].lower()
                            if head.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<?xml", b'{"status":"error')):
                                fp.close()
                                dest_path.unlink(missing_ok=True)
                                return None
                        fp.write(chunk)
                        done += len(chunk)
                        now = _t.monotonic()
                        if on_progress and (now - last_cb >= 1.5 or (total > 0 and done >= total)):
                            last_cb = now
                            await on_progress(done, total, done / max(0.2, now - t0))
                if dest_path.is_file() and dest_path.stat().st_size > 0 and (total == 0 or done >= total):
                    return dest_path
                dest_path.unlink(missing_ok=True)
                return None
    except GofileBrowserError:
        raise
    except Exception as exc:
        logger.debug("GoFile cookie-stream falló (%s): %s", type(exc).__name__, exc)
        dest_path.unlink(missing_ok=True)
        return None


async def download_gofile_via_browser(
    page_url: str,
    dest_path: Path,
    item_id: str = "",
    bin_dir: Path | None = None,
    cancel_event: asyncio.Event | None = None,
    timeout_sec: float = 180.0,
    on_progress: Callable[[int, int, float], Awaitable[None]] | None = None,
) -> Path:
    """Descarga un archivo de GoFile usando Chromium (/d/... o CDN directo) con cookies activas."""
    from urllib.parse import unquote, urlparse

    parsed = urlparse(page_url)
    path_str = parsed.path or ""
    m = re.search(r"/d/([A-Za-z0-9_-]+)", path_str)
    is_direct_cdn = bool(re.search(r"/download/(?:web/|direct/)?[A-Za-z0-9_-]+/.+", path_str))
    if not m and not is_direct_cdn:
        raise GofileBrowserError("URL de GoFile no válida para descarga por navegador.")
    content_id = m.group(1) if m else ""
    wanted_id = (item_id or unquote(parsed.fragment or "")).strip()

    safe_env = build_disk_safe_env(bin_dir)
    _register_local_site_packages(_disk_base_dir(bin_dir))
    exe = find_playwright_chromium_executable(bin_dir)
    if not is_playwright_available() or exe is None or bool(find_missing_shared_libs(exe, safe_env)):
        ok, msg = await asyncio.to_thread(ensure_playwright_chromium, bin_dir)
        if not ok:
            raise GofileBrowserError(f"Playwright/Chromium no disponible para descargar GoFile: {msg}")
        safe_env = build_disk_safe_env(bin_dir)
        exe = find_playwright_chromium_executable(bin_dir)
    if safe_env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = safe_env["LD_LIBRARY_PATH"]

    from playwright.async_api import async_playwright

    clean_page_url = f"https://gofile.io/d/{content_id}" if content_id else "https://gofile.io/"
    captured: dict[str, Any] = {}
    contents_ready = asyncio.Event()
    tasks: set[asyncio.Task[Any]] = set()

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
    pw_proxy = net_guard.playwright_proxy_config(net_guard.get_active_proxy(page_url))
    if pw_proxy is not None:
        launch_kwargs["proxy"] = pw_proxy

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(**launch_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise GofileBrowserError(f"No se pudo lanzar Chromium para descargar GoFile: {str(exc)[-240:]}") from exc
        try:
            ctx = await browser.new_context(
                user_agent=_UA,
                locale="en-US",
                viewport={"width": 1280, "height": 720},
                ignore_https_errors=True,
                accept_downloads=True,
            )

            async def _block_assets_only(route: Any) -> None:
                if route.request.resource_type in {"image", "font"}:
                    await route.abort()
                else:
                    await route.continue_()

            await ctx.route("**/*", _block_assets_only)
            page = await ctx.new_page()

            if content_id:
                async def _on_response(resp: Any) -> None:
                    try:
                        if resp.request.method != "GET" or f"/contents/{content_id}" not in str(resp.url):
                            return
                        body = await resp.json()
                    except Exception:  # noqa: BLE001
                        return
                    if isinstance(body, dict) and body.get("status") == "ok" and isinstance(body.get("data"), dict):
                        captured["data"] = body["data"]
                        contents_ready.set()

                def _spawn(resp: Any) -> None:
                    t = asyncio.create_task(_on_response(resp))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)

                page.on("response", _spawn)
                with contextlib.suppress(Exception):
                    await page.goto(clean_page_url, wait_until="domcontentloaded", timeout=35_000)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(contents_ready.wait(), timeout=25.0)

                data = captured.get("data") or {}
                target_link = ""
                if isinstance(data, dict) and data.get("type") == "file" and data.get("link"):
                    target_link = str(data.get("link") or "")
                else:
                    children = data.get("children") if isinstance(data, dict) else {}
                    child_iter = children.values() if isinstance(children, dict) else (children if isinstance(children, list) else [])
                    for child in child_iter:
                        if not isinstance(child, dict) or child.get("type") == "folder":
                            continue
                        link = str(child.get("link") or "")
                        if not link:
                            continue
                        if wanted_id and str(child.get("id") or "") == wanted_id:
                            target_link = link
                            break
                        if not target_link:
                            target_link = link
            else:
                # Para CDN directo (/download/web/...), inicializar cookies en gofile.io primero
                with contextlib.suppress(Exception):
                    await page.goto(clean_page_url, wait_until="domcontentloaded", timeout=20_000)
                await asyncio.sleep(1.5)
                target_link = page_url

            if not target_link:
                raise GofileBrowserError("GoFile no devolvió un enlace descargable en el navegador.")
            if cancel_event and cancel_event.is_set():
                raise GofileBrowserError("Descarga cancelada por el usuario.")

            # Extraer cookies reales de la sesión Chromium (incluyendo accountToken)
            cookies_list = await ctx.cookies()
            cookie_pairs = [
                f"{ck.get('name')}={ck.get('value')}"
                for ck in cookies_list
                if ck.get("name") and ck.get("value") is not None and "gofile" in str(ck.get("domain", ""))
            ]
            if not any(c.startswith("accountToken=") for c in cookie_pairs):
                with contextlib.suppress(Exception):
                    ls_tok = str(await page.evaluate("() => localStorage.getItem('accountToken') || ''") or "").strip()
                    if ls_tok:
                        cookie_pairs.append(f"accountToken={ls_tok}")

            cookie_hdr = "; ".join(cookie_pairs)
            stream_hdrs = {
                "User-Agent": _UA,
                "Referer": "https://gofile.io/",
                "Origin": "https://gofile.io",
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
            }
            if cookie_hdr:
                stream_hdrs["Cookie"] = cookie_hdr

            # Paso 1: descarga directa en flujo único con cookies frescas de Chromium + progreso en vivo
            streamed = await _stream_with_browser_cookies(
                target_link, dest_path, stream_hdrs, cancel_event, on_progress
            )
            if streamed is not None:
                return streamed

            # Paso 2: intento en el navegador con espera corta de inicio (sin bloqueo ciego de 180s)
            cdn_status_err: list[str] = []

            def _watch_cdn_resp(resp: Any) -> None:
                rurl = str(resp.url or "")
                if ".gofile.io/download/" not in rurl and rurl != target_link:
                    return
                if resp.status in (401, 403, 429):
                    cdn_status_err.append(f"HTTP {resp.status}")
                else:
                    hdrs_l = {k.lower(): v for k, v in (resp.headers or {}).items()}
                    ct = hdrs_l.get("content-type", "").split(";", 1)[0].strip().lower()
                    if ct in {"text/html", "application/xhtml+xml", "application/json"} and "attachment" not in hdrs_l.get("content-disposition", "").lower():
                        cdn_status_err.append(f"HTML/JSON ({ct or resp.status})")

            page.on("response", _watch_cdn_resp)
            start_wait_ms = int(min(30.0, max(15.0, float(timeout_sec))) * 1000)

            download = None
            try:
                async with page.expect_download(timeout=start_wait_ms) as dl_info:
                    clicked_ui = False
                    if content_id:
                        for sel in (
                            "button:has-text('Download')",
                            "a:has-text('Download')",
                            "button[title*='Download']",
                            "a[download]",
                        ):
                            loc = page.locator(sel).first
                            try:
                                if await loc.count() > 0 and await loc.is_visible():
                                    await loc.click(timeout=2000)
                                    clicked_ui = True
                                    break
                            except Exception as click_exc:
                                logger.warning("Click en selector GoFile (%s) falló: %s", sel, click_exc)
                    if not clicked_ui:
                        await page.evaluate(
                            """(href) => {
                                const a = document.createElement('a');
                                a.href = href;
                                a.download = '';
                                a.rel = 'noopener';
                                document.body.appendChild(a);
                                a.click();
                                a.remove();
                            }""",
                            target_link,
                        )
                download = await dl_info.value
            except Exception as exc:
                if cdn_status_err:
                    reason = cdn_status_err[-1]
                    if is_direct_cdn:
                        raise GofileBrowserError(
                            f"El enlace directo /download/web/ devolvió {reason} (caducó o requiere la sesión original; usa gofile.io/d/...)."
                        ) from exc
                    raise GofileBrowserError(
                        f"GoFile rechazó la descarga incluso en Chromium ({reason}). Si tienes proxy en /proxy, actívalo o reintenta en 1 minuto."
                    ) from exc
                raise GofileBrowserError(
                    f"GoFile no inició la descarga en el navegador dentro de {start_wait_ms // 1000}s."
                ) from exc

            dest_path.parent.mkdir(parents=True, exist_ok=True)
            await download.save_as(str(dest_path))
        finally:
            with contextlib.suppress(Exception):
                await browser.close()

    if not dest_path.is_file() or dest_path.stat().st_size == 0:
        dest_path.unlink(missing_ok=True)
        raise GofileBrowserError("Chromium no pudo guardar el archivo de GoFile.")
    with dest_path.open("rb") as _fp:
        head = _fp.read(96).lstrip().lower()
    if head.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<?xml", b'{"status":"error')):
        dest_path.unlink(missing_ok=True)
        if is_direct_cdn:
            raise GofileBrowserError(
                "GoFile devolvió una página HTML en lugar del archivo real "
                "(el enlace directo /download/web/ caducó o requiere la sesión original; usa el enlace gofile.io/d/...)."
            )
        raise GofileBrowserError("GoFile devolvió HTML incluso desde el navegador Chromium.")
    return dest_path


async def download_via_browser_click(
    page_url: str,
    dest_dir: Path,
    bin_dir: Path | None = None,
    cancel_event: asyncio.Event | None = None,
    timeout_sec: float = 180.0,
    on_progress: Callable[[int, int, float], Awaitable[None]] | None = None,
) -> Path:
    """Abre una página de descarga protegida por JS/temporizador (MediaFire, MegaUp, 1Fichier, Transfer.it) y captura la descarga real."""
    from urllib.parse import unquote, urlparse

    safe_env = build_disk_safe_env(bin_dir)
    _register_local_site_packages(_disk_base_dir(bin_dir))
    exe = find_playwright_chromium_executable(bin_dir)
    if not is_playwright_available() or exe is None or bool(find_missing_shared_libs(exe, safe_env)):
        ok, msg = await asyncio.to_thread(ensure_playwright_chromium, bin_dir)
        if not ok:
            raise GofileBrowserError(f"Playwright/Chromium no disponible para descarga web: {msg}")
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
    pw_proxy = net_guard.playwright_proxy_config(net_guard.get_active_proxy(page_url))
    if pw_proxy is not None:
        launch_kwargs["proxy"] = pw_proxy

    dest_dir.mkdir(parents=True, exist_ok=True)
    saved_path: Path | None = None
    captured_download: Any = None
    dl_started = asyncio.Event()
    http_fail_reasons: list[str] = []
    popup_tasks: set[asyncio.Task[Any]] = set()

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(**launch_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise GofileBrowserError(f"No se pudo lanzar Chromium para descarga web: {str(exc)[-240:]}") from exc
        try:
            ctx = await browser.new_context(
                user_agent=_UA,
                locale="en-US",
                viewport={"width": 1280, "height": 720},
                ignore_https_errors=True,
                accept_downloads=True,
            )

            async def _block_heavy(route: Any) -> None:
                if route.request.resource_type in _BLOCKED_RESOURCES:
                    await route.abort()
                else:
                    await route.continue_()

            await ctx.route("**/*", _block_heavy)
            page = await ctx.new_page()

            def _on_popup(new_page: Any) -> None:
                if new_page != page:
                    t = asyncio.create_task(new_page.close())
                    popup_tasks.add(t)
                    t.add_done_callback(popup_tasks.discard)

            ctx.on("page", _on_popup)

            def _on_dl(dl_obj: Any) -> None:
                nonlocal captured_download
                if captured_download is None:
                    captured_download = dl_obj
                dl_started.set()

            page.on("download", _on_dl)

            def _watch_resp(resp: Any) -> None:
                rurl = str(resp.url or "").lower()
                st = int(getattr(resp, "status", 0) or 0)
                if any(s in rurl for s in ("favicon", ".css", ".png", ".jpg", ".svg", ".woff", "cdn-cgi/")):
                    return
                if st in (401, 403, 404, 410) and any(
                    k in rurl for k in (
                        "download", "/dl/", "mediafire", "megaup", "1fichier", "buzzheavier",
                        "krakenfiles", "transfer.it", "workupload", "modsfire", "send.cm", "qiwi.gg",
                        "ranoz", "akirabox", "1cloudfile", "rootz", "terabox",
                    )
                ):
                    http_fail_reasons.append(f"HTTP {st}")

            page.on("response", _watch_resp)

            if on_progress:
                with contextlib.suppress(Exception):
                    await on_progress(0, 0, 0.0)

            with contextlib.suppress(Exception):
                await page.goto(page_url, wait_until="domcontentloaded", timeout=35_000)

            if "transfer.it" in page_url.lower():
                with contextlib.suppress(Exception):
                    await page.wait_for_selector(
                        ".js-download-all, .js-download, .js-download-btn, .js-download-t-file",
                        timeout=6000,
                    )

            # Esperar resolución Cloudflare "Just a moment" si aparece
            for _cf_wait in range(8):
                if cancel_event and cancel_event.is_set():
                    raise GofileBrowserError("Descarga cancelada por el usuario.")
                if dl_started.is_set():
                    break
                try:
                    body_low = (await page.evaluate("() => (document.title + ' ' + (document.body?.innerText || '').slice(0, 600)).toLowerCase()") or "")
                except Exception:
                    body_low = ""
                if (
                    "file removed" in body_low
                    or "something appears to be missing" in body_low
                    or "invalid or deleted file" in body_low
                    or "file not found" in body_low
                    or "archivo no encontrado" in body_low
                    or "transfer expired" in body_low
                    or "this transfer has expired" in body_low
                    or "no longer available" in body_low
                ):
                    raise GofileBrowserError("El archivo fue eliminado o ya no está disponible en el servidor (404).")
                if "just a moment" not in body_low and "checking your browser" not in body_low:
                    break
                await asyncio.sleep(1.5)

            # Intento rápido con enlace directo extraído de DOM + cookies frescas de Chromium (con progreso real)
            if not dl_started.is_set():
                direct_href = ""
                with contextlib.suppress(Exception):
                    direct_href = str(
                        await page.evaluate(
                            """() => {
                                const mf = document.querySelector('a#downloadButton, a.download_link');
                                if (mf) {
                                    const scr = mf.getAttribute('data-scrambled-url') || '';
                                    if (scr) { try { const dec = atob(scr); if (dec.startsWith('http')) return dec; } catch {} }
                                    const h = mf.getAttribute('href') || '';
                                    if (h.startsWith('http') && !h.includes('mediafire.com/file')) return h;
                                }
                                const mu = document.querySelector(
                                    'a.btn--primary[href*="megaup"], a.btn-free[href], a[href*="download.megaup.net"], a[href*="spyderrock.com"], a[href*="ranoz.gg"], a[href*="1cloudfile.com"][href*="download"], a[href*="modsfire.com/d/"]'
                                );
                                if (mu) {
                                    const h = mu.getAttribute('href') || '';
                                    if (h.startsWith('http')) return h;
                                }
                                return '';
                            }"""
                        )
                        or ""
                    ).strip()
                if direct_href and direct_href.startswith(("http://", "https://")):
                    raw_fn = unquote(urlparse(direct_href).path.rsplit("/", 1)[-1]) or "descarga_web.bin"
                    clean_fn = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in raw_fn).strip(" .") or "descarga_web.bin"
                    cookie_hdr = ""
                    with contextlib.suppress(Exception):
                        cks = await ctx.cookies()
                        cookie_hdr = "; ".join(f"{c['name']}={c['value']}" for c in cks if c.get("name"))
                    stream_hdrs = {"User-Agent": _UA, "Referer": page.url or page_url, "Accept": "*/*"}
                    if cookie_hdr:
                        stream_hdrs["Cookie"] = cookie_hdr
                    streamed = await _stream_with_browser_cookies(
                        direct_href,
                        dest_dir / clean_fn,
                        stream_hdrs,
                        cancel_event,
                        on_progress,
                    )
                    if streamed is not None:
                        saved_path = streamed

            if saved_path is None:
                selectors = [
                    ".js-download-all",
                    ".js-download",
                    ".js-download-btn",
                    ".js-download-t-file",
                    "a.btn--primary",
                    "a.btn-free",
                    "a#downloadButton",
                    "a[href*='download.megaup.net']",
                    "a[href*='/dl/']",
                    "a[href*='download']",
                    "button:has-text('Download')",
                    "button:has-text('Descargar')",
                    "a:has-text('Download')",
                    "a:has-text('Descargar')",
                    "button[type='submit']",
                ]
                for attempt in range(18):
                    if cancel_event and cancel_event.is_set():
                        raise GofileBrowserError("Descarga cancelada por el usuario.")
                    if dl_started.is_set():
                        break
                    if http_fail_reasons and attempt >= 2 and ("HTTP 404" in http_fail_reasons or "HTTP 410" in http_fail_reasons):
                        raise GofileBrowserError(f"El servidor devolvió {http_fail_reasons[-1]} en Chromium (archivo no disponible).")
                    with contextlib.suppress(Exception):
                        mf_direct = await page.evaluate(
                            """() => {
                                const btn = document.querySelector('a#downloadButton, a.download_link');
                                if (!btn) return '';
                                const scr = btn.getAttribute('data-scrambled-url') || '';
                                if (scr) { try { const dec = atob(scr); if (dec.startsWith('http')) return dec; } catch {} }
                                const h = btn.getAttribute('href') || '';
                                if (h.startsWith('http') && !h.includes('mediafire.com/file')) return h;
                                return '';
                            }"""
                        )
                        if mf_direct:
                            with contextlib.suppress(Exception):
                                await page.goto(str(mf_direct), wait_until="commit", timeout=20_000)
                    if dl_started.is_set():
                        break
                    for sel in selectors:
                        if dl_started.is_set():
                            break
                        loc = page.locator(sel).first
                        try:
                            if await loc.count() > 0 and await loc.is_visible():
                                await loc.click(timeout=2000)
                        except Exception as click_exc:
                            logger.warning("Click en selector MediaFire/GoFile (%s) falló: %s", sel, click_exc)
                    if dl_started.is_set():
                        break
                    if on_progress and attempt % 3 == 0:
                        with contextlib.suppress(Exception):
                            await on_progress(0, 0, 0.0)
                    await asyncio.sleep(1.2 if attempt < 8 else 1.8)

                if not dl_started.is_set():
                    try:
                        await asyncio.wait_for(dl_started.wait(), timeout=max(10.0, min(35.0, float(timeout_sec) / 3.0)))
                    except asyncio.TimeoutError:
                        pass

                if captured_download is not None:
                    raw_fn = (captured_download.suggested_filename or "").strip() or "descarga_web.bin"
                    clean_fn = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in raw_fn).strip(" .") or "descarga_web.bin"
                    saved_path = dest_dir / clean_fn
                    await captured_download.save_as(str(saved_path))
                elif http_fail_reasons:
                    raise GofileBrowserError(f"El servidor rechazó la descarga en Chromium ({http_fail_reasons[-1]}).")
        finally:
            for t in list(popup_tasks):
                t.cancel()
            with contextlib.suppress(Exception):
                await browser.close()

    if saved_path is None or not saved_path.is_file() or saved_path.stat().st_size == 0:
        if saved_path is not None:
            saved_path.unlink(missing_ok=True)
        if http_fail_reasons:
            raise GofileBrowserError(f"Chromium no pudo descargar el archivo ({http_fail_reasons[-1]}).")
        raise GofileBrowserError("Chromium no capturó ningún archivo descargado desde el servidor.")
    with saved_path.open("rb") as _fp:
        head = _fp.read(96).lstrip().lower()
    if head.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<?xml")):
        saved_path.unlink(missing_ok=True)
        raise GofileBrowserError("El servidor devolvió una página HTML en lugar del archivo.")
    return saved_path

