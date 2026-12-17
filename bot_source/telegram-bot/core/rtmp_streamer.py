"""Gestor de retransmisión en vivo HLS -> Telegram RTMP mediante FFmpeg con enmascarado seguro."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ipaddress
import logging
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlparse

from core.ffmpeg_bootstrap import ensure_ffmpeg
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.rtmp")


def mask_stream_key(stream_key: str) -> str:
    """Enmascara la clave RTMP para logs e interfaz sin exponer secretos."""
    clean = (stream_key or "").strip()
    if not clean:
        return "(sin clave)"
    if len(clean) <= 8:
        return f"{clean[:2]}***" if len(clean) > 3 else "***"
    return f"{clean[:4]}…{clean[-4:]}"


def mask_url_credentials(url: str, secret_key: str = "") -> str:
    """Enmascara URLs con tokens (?token=...), claves RTMP o credenciales embebidas."""
    clean = (url or "").strip()
    if not clean:
        return ""
    if secret_key and secret_key in clean:
        clean = clean.replace(secret_key, mask_stream_key(secret_key))
    parsed = urlparse(clean)
    if parsed.query:
        clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}?[redacted]"
    return clean


def _validate_rtmp_server_url(rtmp_url: str) -> str:
    """Valida que la URL RTMP sea externa (`rtmp://` o `rtmps://`) y segura contra SSRF."""
    clean = (rtmp_url or "").strip()
    if any(ch in clean for ch in ("\r", "\n", "\x00", " ")):
        raise ValueError("La URL RTMP contiene caracteres no permitidos.")
    parsed = urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"rtmp", "rtmps"}:
        raise ValueError("La URL del servidor RTMP debe empezar por rtmp:// o rtmps://")
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise ValueError("La URL RTMP no contiene un servidor válido.")
    if host == "localhost" or host.endswith((".local", ".internal")):
        raise ValueError("Servidor RTMP local bloqueado por seguridad.")
    try:
        ip_obj = ipaddress.ip_address(host)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError("IP interna bloqueada en URL RTMP.")
    except ValueError as exc:
        if "bloqueada" in str(exc):
            raise
    return clean.rstrip("/")


def sanitize_rtmp_credentials(rtmp_url: str, stream_key: str) -> tuple[str, str]:
    """Valida y limpia `(rtmp_url, stream_key)` antes de persistir o invocar FFmpeg."""
    valid_url = _validate_rtmp_server_url(rtmp_url)
    clean_key = (stream_key or "").strip().lstrip("/")
    if not clean_key or len(clean_key) < 4:
        raise ValueError("Stream key RTMP inválida o demasiado corta.")
    if any(ch in clean_key for ch in ("\r", "\n", "\x00", " ", "\t")):
        raise ValueError("Stream key RTMP contiene espacios o caracteres de control no válidos.")
    return valid_url, clean_key


def _format_ffmpeg_headers(headers: dict[str, str] | None) -> str:
    lines: list[str] = []
    for k, v in (headers or {}).items():
        clean_k = re.sub(r"[\r\n:\x00]+", "", str(k or "")).strip()
        clean_v = re.sub(r"[\r\n\x00]+", "", str(v or "")).strip()
        if clean_k and clean_v and clean_k.lower() in {"user-agent", "referer", "origin", "cookie"}:
            lines.append(f"{clean_k}: {clean_v}")
    return "".join(f"{ln}\r\n" for ln in lines)


def build_rtmp_ffmpeg_args(
    ffmpeg_bin: str,
    hls_url: str,
    rtmp_url: str,
    stream_key: str,
    *,
    headers: dict[str, str] | None = None,
    transcode: bool = False,
) -> list[str]:
    """Construye la lista segura de argumentos `FFmpeg` (sin shell) para retransmitir HLS -> RTMP."""
    valid_hls = _validate_external_url(hls_url)
    valid_rtmp, valid_key = sanitize_rtmp_credentials(rtmp_url, stream_key)
    rtmp_dest = f"{valid_rtmp}/{valid_key}"

    args: list[str] = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-re",
    ]
    hdr_blob = _format_ffmpeg_headers(headers)
    if hdr_blob:
        args.extend(["-headers", hdr_blob])

    args.extend([
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-rw_timeout", "15000000",
        "-i", valid_hls,
    ])

    if transcode:
        args.extend([
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-tune", "zerolatency",
            "-b:v", "2500k",
            "-maxrate", "2500k",
            "-bufsize", "5000k",
            "-pix_fmt", "yuv420p",
            "-g", "60",
            "-c:a", "aac",
            "-b:a", "128k",
            "-ar", "44100",
            "-ac", "2",
        ])
    else:
        args.extend(["-c:v", "copy", "-c:a", "copy"])

    args.extend(["-f", "flv", rtmp_dest])
    return args


@dataclass(slots=True)
class RtmpStreamState:
    stream_id: str
    match_title: str
    channel_name: str
    hls_url_masked: str
    rtmp_url_masked: str
    stream_key_masked: str
    pid: int = 0
    started_at: float = 0.0
    mode: str = "copy"
    reconnects: int = 0
    active: bool = False
    last_error: str = ""


class RtmpLiveManager:
    """Administra una retransmisión RTMP activa a la vez con apagado limpio y reconexión."""

    def __init__(self, bin_dir: Path) -> None:
        self.bin_dir = bin_dir
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._state: RtmpStreamState | None = None
        self._stop_requested = False

    def get_status(self) -> RtmpStreamState | None:
        if self._state is not None and self._proc is not None and self._proc.returncode is not None and self._stop_requested:
            self._state.active = False
        return self._state

    def is_active(self) -> bool:
        return bool(self._state and self._state.active and self._proc is not None and self._proc.returncode is None)

    async def _terminate_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=4.0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception as kill_exc:
                    logger.warning("Error forzando cierre FFmpeg RTMP: %s", kill_exc)
            except ProcessLookupError as exc:
                logger.debug("Proceso FFmpeg RTMP ya finalizado: %s", exc)
            except Exception as exc:
                logger.warning("Error deteniendo proceso FFmpeg RTMP: %s", exc)

    async def stop(self) -> bool:
        """Detiene la transmisión RTMP activa de forma segura."""
        async with self._lock:
            had_stream = bool(self._state and (self._state.active or (self._proc and self._proc.returncode is None)))
            self._stop_requested = True
            mon = self._monitor_task
            self._monitor_task = None
            if mon is not None and not mon.done():
                mon.cancel()
            await self._terminate_proc()
            if self._state is not None:
                self._state.active = False
                self._state.pid = 0
            return had_stream

    async def start_stream(
        self,
        *,
        match_title: str,
        channel_name: str,
        hls_url: str,
        rtmp_url: str,
        stream_key: str,
        headers: dict[str, str] | None = None,
    ) -> RtmpStreamState:
        """Inicia una retransmisión HLS -> Telegram RTMP (deteniendo primero cualquier directo previo)."""
        await self.stop()
        async with self._lock:
            ffmpeg_bin, _ = await asyncio.to_thread(ensure_ffmpeg, self.bin_dir)
            if not ffmpeg_bin:
                raise RuntimeError("FFmpeg no está disponible para iniciar el directo RTMP.")

            valid_rtmp, valid_key = sanitize_rtmp_credentials(rtmp_url, stream_key)
            valid_hls = _validate_external_url(hls_url)
            self._stop_requested = False

            state = RtmpStreamState(
                stream_id=secrets.token_hex(4),
                match_title=match_title[:90] or channel_name,
                channel_name=channel_name[:48],
                hls_url_masked=mask_url_credentials(valid_hls),
                rtmp_url_masked=mask_url_credentials(valid_rtmp, valid_key),
                stream_key_masked=mask_stream_key(valid_key),
                started_at=time.monotonic(),
                mode="copy",
                active=True,
            )
            self._state = state

            async def _spawn(transcode: bool) -> asyncio.subprocess.Process:
                argv = build_rtmp_ffmpeg_args(
                    ffmpeg_bin,
                    valid_hls,
                    valid_rtmp,
                    valid_key,
                    headers=headers,
                    transcode=transcode,
                )
                return await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )

            self._proc = await _spawn(transcode=False)
            state.pid = int(self._proc.pid or 0)
            logger.info(
                "Transmisión RTMP iniciada | id=%s | canal=%s | pid=%s | key=%s",
                state.stream_id,
                state.channel_name,
                state.pid,
                state.stream_key_masked,
            )

            async def _watch_ffmpeg() -> None:
                try:
                    used_transcode = False
                    retries = 0
                    while not self._stop_requested and self._proc is not None:
                        proc = self._proc
                        stderr_data = b""
                        if proc.stderr is not None:
                            stderr_data = await proc.stderr.read()
                        rc = await proc.wait()
                        if self._stop_requested or rc == 0:
                            break
                        err_txt = stderr_data.decode("utf-8", errors="ignore").strip()
                        masked_err = mask_url_credentials(err_txt, valid_key)
                        tail_err = masked_err.splitlines()[-1][:180] if masked_err else f"FFmpeg salió con código {rc}"
                        state.last_error = tail_err
                        uptime = time.monotonic() - state.started_at
                        if not used_transcode and uptime < 18.0:
                            used_transcode = True
                            state.mode = "transcode"
                            state.reconnects += 1
                            logger.warning(
                                "RTMP copy falló (%s), reintentando con transcodificación H.264/AAC...",
                                tail_err,
                            )
                            self._proc = await _spawn(transcode=True)
                            state.pid = int(self._proc.pid or 0)
                            continue
                        if retries < 2:
                            retries += 1
                            state.reconnects += 1
                            logger.warning(
                                "RTMP reconectando intento %d/2 (%s)...",
                                retries,
                                tail_err,
                            )
                            await asyncio.sleep(2.5)
                            if self._stop_requested:
                                break
                            self._proc = await _spawn(transcode=used_transcode)
                            state.pid = int(self._proc.pid or 0)
                            continue
                        logger.warning("Transmisión RTMP finalizada con error: %s", tail_err)
                        break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    state.last_error = mask_url_credentials(str(exc), valid_key)[:160]
                    logger.warning("Monitor RTMP falló: %s", state.last_error)
                finally:
                    state.active = False
                    state.pid = 0

            self._monitor_task = asyncio.create_task(_watch_ffmpeg())
            return state
