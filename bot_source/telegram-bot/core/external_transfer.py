"""Grabación DVR en directo y subidas/resolución de hosts externos (GoFile, Buzzheavier)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import shlex
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

from core.ffmpeg_bootstrap import ensure_ytdlp
from core.ffmpeg_engine import JobCancelledError
from core.host_extractors import _extract_buzzheavier

logger = logging.getLogger("hydrocompress.external_transfer")

DownloadProgressCb = Callable[[int, int, float], Awaitable[None]]


async def record_livestream(
    url: str,
    dest_dir: Path,
    bin_dir: Path,
    cancel_event: asyncio.Event,
    max_height: int | None = None,
    stop_event: asyncio.Event | None = None,
    on_progress: DownloadProgressCb | None = None,
    *,
    headers: dict[str, str] | None = None,
    ensure_ytdlp_fn: Callable[[Path], Any] | None = None,
    split_cmd_fn: Callable[[str], list[str]] | None = None,
) -> Path:
    """Graba una transmisión en directo (DVR) con yt-dlp/ffmpeg hasta finalizar o detenerse."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    _ensure_ytdlp = ensure_ytdlp_fn or ensure_ytdlp
    _split_cmd = split_cmd_fn or shlex.split
    ytdlp = await asyncio.to_thread(_ensure_ytdlp, bin_dir)
    if not ytdlp:
        raise RuntimeError("yt-dlp no disponible para grabación DVR.")

    out_path = dest_dir / f"live_{secrets.token_hex(3)}.mp4"
    fmt_arg = (
        f"bv*[height<={max_height}]+ba/b[height<={max_height}]/best"
        if max_height
        else "best"
    )
    cmd = [
        *_split_cmd(str(ytdlp)),
        "-f", fmt_arg,
        "--hls-use-mpegts",
        "--no-part",
    ]
    for hk, hv in (headers or {}).items():
        clean_k = str(hk or "").replace("\r", "").replace("\n", "").replace("\x00", "").replace(":", "").strip()
        clean_v = str(hv or "").replace("\r", "").replace("\n", "").replace("\x00", "").strip()
        if clean_k and clean_v and clean_k.lower() in {"user-agent", "referer", "origin", "cookie"}:
            cmd.extend(["--add-header", f"{clean_k}:{clean_v}"])
    cmd.extend(["-o", str(out_path), url])
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    t0 = time.monotonic()
    while proc.returncode is None:
        if cancel_event.is_set():
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            await proc.wait()
            raise JobCancelledError("Grabación DVR cancelada.")
        if stop_event is not None and stop_event.is_set():
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=15)
            break
        if on_progress and out_path.is_file():
            sz = out_path.stat().st_size
            elapsed = max(1.0, time.monotonic() - t0)
            await on_progress(sz, 0, sz / elapsed)
        await asyncio.sleep(2.0)

    if not out_path.is_file() or out_path.stat().st_size <= 0:
        raise RuntimeError("La grabación DVR terminó sin datos válidos.")
    return out_path


async def upload_to_gofile(
    file_path: Path,
    token: str = "",
    on_progress: DownloadProgressCb | None = None,
    cancel_event: asyncio.Event | None = None,
) -> str:
    total_size = file_path.stat().st_size if file_path.is_file() else 0
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async with sess.get("https://api.gofile.io/servers") as s_resp:
            s_data = await s_resp.json(content_type=None)
            servers = (s_data.get("data") or {}).get("servers") or []
            server_name = servers[0]["name"] if servers else "store1"

        upload_url = f"https://{server_name}.gofile.io/contents/uploadfile"
        headers = {"Authorization": f"Bearer {token}"} if token else {}

        async def _file_chunks():
            done = 0
            t0 = time.monotonic()
            last_cb = 0.0
            chunk_sz = 1024 * 1024
            with file_path.open("rb") as fp:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise JobCancelledError("Subida cancelada por el usuario.")
                    chunk = fp.read(chunk_sz)
                    if not chunk:
                        break
                    done += len(chunk)
                    now = time.monotonic()
                    if on_progress and (now - last_cb >= 1.0 or (total_size > 0 and done >= total_size)):
                        last_cb = now
                        await on_progress(done, total_size, done / max(0.2, now - t0))
                    yield chunk

        form = aiohttp.FormData()
        if total_size > 0 and hasattr(aiohttp, "MultipartWriter"):
            form.add_field("file", _file_chunks(), filename=file_path.name, content_type="application/octet-stream")
            data_payload: Any = form
        else:
            fp_fallback = file_path.open("rb")
            form.add_field("file", fp_fallback, filename=file_path.name)
            data_payload = form
        try:
            async with sess.post(upload_url, data=data_payload, headers=headers) as u_resp:
                u_data = await u_resp.json(content_type=None)
                link = ((u_data.get("data") or {}).get("downloadPage") or "")
                if not link:
                    raise RuntimeError(f"GoFile no devolvió enlace: {u_data}")
                if on_progress and total_size > 0:
                    await on_progress(total_size, total_size, 0.0)
                return str(link)
        finally:
            if "fp_fallback" in locals():
                with contextlib.suppress(OSError):
                    fp_fallback.close()


async def upload_to_buzzheavier(
    file_path: Path,
    on_progress: DownloadProgressCb | None = None,
    cancel_event: asyncio.Event | None = None,
) -> str:
    total_size = file_path.stat().st_size if file_path.is_file() else 0
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
    encoded_name = quote(file_path.name, safe="")
    url = f"https://w.buzzheavier.com/{encoded_name}"

    async def _chunk_gen():
        done = 0
        t0 = time.monotonic()
        last_cb = 0.0
        chunk_sz = 1024 * 1024
        with file_path.open("rb") as fp:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise JobCancelledError("Subida cancelada por el usuario.")
                chunk = fp.read(chunk_sz)
                if not chunk:
                    break
                done += len(chunk)
                now = time.monotonic()
                if on_progress and (now - last_cb >= 1.0 or (total_size > 0 and done >= total_size)):
                    last_cb = now
                    await on_progress(done, total_size, done / max(0.2, now - t0))
                yield chunk

    headers: dict[str, str] = {}
    if total_size > 0:
        headers["Content-Length"] = str(total_size)

    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async with sess.put(url, data=_chunk_gen(), headers=headers) as resp:
            if resp.status >= 400:
                err_txt = (await resp.text(errors="replace"))[:240]
                raise RuntimeError(f"Buzzheavier HTTP {resp.status}: {err_txt}")
            data = await resp.json(content_type=None)
            file_id = (data.get("data") or {}).get("id") or data.get("id")
            if not file_id:
                raise RuntimeError(f"Buzzheavier falló: {data}")
            if on_progress and total_size > 0:
                await on_progress(total_size, total_size, 0.0)
            return f"https://buzzheavier.com/{file_id}"


async def resolve_buzzheavier_download_url(
    page_url: str,
    *,
    part_path: Path | None = None,
    filename: str = "",
    extract_buzzheavier_fn: Callable[[str], Awaitable[Any]] | None = None,
) -> str:
    """Resuelve o construye el enlace de descarga directa de Buzzheavier (https://dl.buzzheavier.com/dl/...)."""
    clean = (page_url or "").strip().rstrip("/")
    if not clean:
        return ""
    file_id = clean.rsplit("/", 1)[-1]
    fname = ""
    if part_path is not None and part_path.is_file():
        fname = part_path.name
    elif filename:
        fname = filename

    _extract = extract_buzzheavier_fn or _extract_buzzheavier
    try:
        extracted = await asyncio.wait_for(_extract(clean), timeout=4.0)
        direct = (getattr(extracted, "direct_url", "") or "").strip()
        if direct:
            return direct
    except Exception as exc:
        logger.warning("Extracción HTTP de Buzzheavier omitida/bloqueada para %s (%s)", clean, exc)

    if file_id and fname:
        return f"https://dl.buzzheavier.com/dl/{file_id}/{quote(fname)}"

    return f"{clean}/download" if not clean.endswith("/download") else clean
