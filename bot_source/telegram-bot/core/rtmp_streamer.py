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
from typing import Any, Awaitable, Callable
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


def resolve_rtmp_video_profile(target_height: int | None) -> tuple[str, str, str, str, str]:
    """Devuelve `(vf, video_bitrate, maxrate, bufsize, audio_bitrate)` según altura objetivo."""
    if target_height is None or int(target_height) <= 0:
        return "scale=trunc(iw/2)*2:trunc(ih/2)*2", "2500k", "2500k", "5000k", "128k"
    h = max(240, min(2160, int(target_height)))
    # Múltiplo de 2 para compatibilidad H.264/yuv420p
    if h % 2 != 0:
        h -= 1
    if h >= 1080:
        return f"scale=-2:{h}", "4500k", "4500k", "9000k", "128k"
    if h >= 720:
        return f"scale=-2:{h}", "2500k", "2500k", "5000k", "128k"
    if h >= 540:
        return f"scale=-2:{h}", "1600k", "1600k", "3200k", "128k"
    if h >= 480:
        return f"scale=-2:{h}", "1100k", "1100k", "2200k", "96k"
    return f"scale=-2:{h}", "750k", "750k", "1500k", "96k"


def build_rtmp_ffmpeg_args(
    ffmpeg_bin: str,
    hls_url: str,
    rtmp_url: str,
    stream_key: str,
    *,
    headers: dict[str, str] | None = None,
    transcode: bool = True,
    target_height: int | None = None,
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
        "-fflags",
        "+genpts",
    ]
    hdr_blob = _format_ffmpeg_headers(headers)
    if hdr_blob:
        args.extend(["-headers", hdr_blob])

    args.extend([
        "-re",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-rw_timeout", "15000000",
        "-i", valid_hls,
    ])

    if transcode:
        vf_expr, v_br, v_max, v_buf, a_br = resolve_rtmp_video_profile(target_height)
        args.extend([
            "-vf", vf_expr,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-tune", "zerolatency",
            "-profile:v", "main",
            "-level", "4.0",
            "-b:v", v_br,
            "-maxrate", v_max,
            "-bufsize", v_buf,
            "-pix_fmt", "yuv420p",
            "-g", "60",
            "-keyint_min", "60",
            "-sc_threshold", "0",
            "-c:a", "aac",
            "-b:a", a_br,
            "-ar", "44100",
            "-ac", "2",
        ])
    else:
        args.extend(["-c:v", "copy", "-c:a", "copy"])

    args.extend(["-flvflags", "no_duration_filesize", "-f", "flv", rtmp_dest])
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
    mode: str = "transcode"
    reconnects: int = 0
    active: bool = False
    last_error: str = ""
    target_height: int | None = None
    quality_label: str = "Mejor disponible"
    video_bitrate: str = "2500k"
    switches: int = 0
    last_switch_note: str = ""
    dvr_job_id: str = ""


FailoverCallback = Callable[[str, str], Awaitable[dict[str, Any] | None]]
_UNSET: Any = object()


class RtmpLiveManager:
    """Administra una retransmisión RTMP activa con cambio en caliente, reconexión y auto-failover."""

    def __init__(self, bin_dir: Path) -> None:
        self.bin_dir = bin_dir
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._state: RtmpStreamState | None = None
        self._stop_requested = False
        self._active_ffmpeg_bin: str = ""
        self._active_rtmp_url: str = ""
        self._active_rtmp_key: str = ""
        self._active_hls_url: str = ""
        self._active_headers: dict[str, str] = {}
        self._active_target_height: int | None = None
        self._failover_cb: FailoverCallback | None = None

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

    def set_dvr_job_id(self, job_id: str) -> None:
        if self._state is not None:
            self._state.dvr_job_id = str(job_id or "")

    async def _spawn_and_verify(
        self,
        ffmpeg_bin: str,
        hls_url: str,
        rtmp_url: str,
        stream_key: str,
        headers: dict[str, str] | None,
        target_height: int | None,
        startup_verify_sec: float,
    ) -> asyncio.subprocess.Process:
        argv = build_rtmp_ffmpeg_args(
            ffmpeg_bin,
            hls_url,
            rtmp_url,
            stream_key,
            headers=headers,
            transcode=True,
            target_height=target_height,
        )
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        verify_sec = max(0.0, float(startup_verify_sec))
        if verify_sec > 0:
            deadline = time.monotonic() + verify_sec
            while time.monotonic() < deadline:
                if self._stop_requested:
                    self._proc = proc
                    await self._terminate_proc()
                    raise RuntimeError("Transmisión RTMP cancelada antes de confirmar.")
                if proc.returncode is not None:
                    break
                await asyncio.sleep(min(0.25, max(0.01, deadline - time.monotonic())))
        if proc.returncode is not None:
            stderr_data = b""
            if proc.stderr is not None:
                try:
                    stderr_data = await asyncio.wait_for(proc.stderr.read(), timeout=2.0)
                except Exception as read_exc:
                    logger.warning("No se pudo leer stderr de FFmpeg RTMP: %s", read_exc)
            err_txt = stderr_data.decode("utf-8", errors="ignore").strip()
            masked_err = mask_url_credentials(err_txt, stream_key)
            tail_err = (
                masked_err.splitlines()[-1][:180]
                if masked_err
                else f"FFmpeg salió con código {proc.returncode}"
            )
            raise RuntimeError(f"FFmpeg no logró conectar al directo RTMP: {tail_err}")
        return proc

    def _start_monitor_locked(self) -> None:
        state = self._state
        if state is None:
            return
        valid_key = self._active_rtmp_key

        async def _watch_ffmpeg() -> None:
            try:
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
                        self._proc = await self._spawn_and_verify(
                            self._active_ffmpeg_bin,
                            self._active_hls_url,
                            self._active_rtmp_url,
                            self._active_rtmp_key,
                            self._active_headers,
                            self._active_target_height,
                            startup_verify_sec=0.0,
                        )
                        state.pid = int(self._proc.pid or 0)
                        continue

                    if self._failover_cb is not None and not self._stop_requested:
                        old_ch = state.channel_name
                        try:
                            alt = await self._failover_cb(old_ch, tail_err)
                        except Exception as fb_exc:
                            logger.warning("Auto-failover RTMP falló (%s): %s", old_ch, fb_exc)
                            alt = None
                        if alt and not self._stop_requested:
                            new_hls = _validate_external_url(str(alt.get("hls_url") or ""))
                            new_hdrs = dict(alt.get("headers") or {})
                            new_ch = str(alt.get("channel_name") or old_ch)[:48]
                            new_h = alt.get("target_height", self._active_target_height)
                            new_ql = str(alt.get("quality_label") or state.quality_label)
                            try:
                                new_proc = await self._spawn_and_verify(
                                    self._active_ffmpeg_bin,
                                    new_hls,
                                    self._active_rtmp_url,
                                    self._active_rtmp_key,
                                    new_hdrs,
                                    new_h,
                                    startup_verify_sec=3.0,
                                )
                            except Exception as sw_exc:
                                logger.warning("Failover hacia %s no arrancó: %s", new_ch, sw_exc)
                                state.last_error = mask_url_credentials(str(sw_exc), valid_key)[:180]
                                break
                            _vf, v_br, _vm, _vb, _ab = resolve_rtmp_video_profile(new_h)
                            self._active_hls_url = new_hls
                            self._active_headers = new_hdrs
                            self._active_target_height = new_h
                            self._proc = new_proc
                            state.pid = int(new_proc.pid or 0)
                            state.channel_name = new_ch
                            state.hls_url_masked = mask_url_credentials(new_hls)
                            state.target_height = new_h
                            state.quality_label = new_ql
                            state.video_bitrate = v_br
                            state.switches += 1
                            state.last_switch_note = f"{old_ch} → {new_ch}"
                            state.last_error = ""
                            retries = 0
                            logger.info("Auto-failover RTMP completado: %s", state.last_switch_note)
                            continue

                    logger.warning("Transmisión RTMP finalizada con error: %s", tail_err)
                    break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state.last_error = mask_url_credentials(str(exc), valid_key)[:160]
                logger.warning("Monitor RTMP falló: %s", state.last_error)
            finally:
                if self._monitor_task is asyncio.current_task():
                    self._monitor_task = None
                    if not self._stop_requested:
                        state.active = False
                        state.pid = 0

        self._monitor_task = asyncio.create_task(_watch_ffmpeg())

    async def start_stream(
        self,
        *,
        match_title: str,
        channel_name: str,
        hls_url: str,
        rtmp_url: str,
        stream_key: str,
        headers: dict[str, str] | None = None,
        startup_verify_sec: float = 3.5,
        target_height: int | None = None,
        quality_label: str = "Mejor disponible",
        failover_cb: FailoverCallback | None = None,
    ) -> RtmpStreamState:
        """Inicia una retransmisión HLS -> Telegram RTMP y verifica que FFmpeg siga activo."""
        await self.stop()
        async with self._lock:
            ffmpeg_bin, _ = await asyncio.to_thread(ensure_ffmpeg, self.bin_dir)
            if not ffmpeg_bin:
                raise RuntimeError("FFmpeg no está disponible para iniciar el directo RTMP.")

            valid_rtmp, valid_key = sanitize_rtmp_credentials(rtmp_url, stream_key)
            valid_hls = _validate_external_url(hls_url)
            self._stop_requested = False
            _vf, v_br, _vm, _vb, _ab = resolve_rtmp_video_profile(target_height)

            state = RtmpStreamState(
                stream_id=secrets.token_hex(4),
                match_title=match_title[:90] or channel_name,
                channel_name=channel_name[:48],
                hls_url_masked=mask_url_credentials(valid_hls),
                rtmp_url_masked=mask_url_credentials(valid_rtmp, valid_key),
                stream_key_masked=mask_stream_key(valid_key),
                started_at=time.monotonic(),
                mode="transcode",
                active=False,
                target_height=target_height,
                quality_label=quality_label[:48] or "Mejor disponible",
                video_bitrate=v_br,
            )
            self._state = state
            self._active_ffmpeg_bin = ffmpeg_bin
            self._active_rtmp_url = valid_rtmp
            self._active_rtmp_key = valid_key
            self._active_hls_url = valid_hls
            self._active_headers = dict(headers or {})
            self._active_target_height = target_height
            self._failover_cb = failover_cb

            try:
                proc = await self._spawn_and_verify(
                    ffmpeg_bin,
                    valid_hls,
                    valid_rtmp,
                    valid_key,
                    headers,
                    target_height,
                    startup_verify_sec,
                )
            except Exception as exc:
                state.active = False
                state.pid = 0
                state.last_error = mask_url_credentials(str(exc), valid_key)[:180]
                self._proc = None
                logger.warning("Arranque RTMP falló durante verificación (%ss): %s", startup_verify_sec, state.last_error)
                raise

            self._proc = proc
            state.pid = int(proc.pid or 0)
            state.active = True
            logger.info(
                "Transmisión RTMP (H.264/AAC) verificada e iniciada | id=%s | canal=%s | calidad=%s | pid=%s | key=%s",
                state.stream_id,
                state.channel_name,
                state.quality_label,
                state.pid,
                state.stream_key_masked,
            )
            self._start_monitor_locked()
            return state

    async def switch_stream(
        self,
        *,
        hls_url: str,
        headers: dict[str, str] | None = None,
        channel_name: str | None = None,
        target_height: Any = _UNSET,
        quality_label: str | None = None,
        startup_verify_sec: float = 3.0,
    ) -> RtmpStreamState:
        """Cambia servidor o calidad en caliente manteniendo abierta la llamada RTMP en Telegram."""
        async with self._lock:
            state = self._state
            if state is None or not self._active_rtmp_url or not self._active_rtmp_key:
                raise RuntimeError("No hay transmisión RTMP activa para cambiar en caliente.")
            valid_hls = _validate_external_url(hls_url)
            new_hdrs = dict(headers) if headers is not None else dict(self._active_headers)
            new_ch = (channel_name or state.channel_name)[:48]
            new_h = self._active_target_height if target_height is _UNSET else target_height
            new_ql = (quality_label or state.quality_label)[:48]
            old_ch = state.channel_name
            prev_hls = self._active_hls_url
            prev_hdrs = dict(self._active_headers)
            prev_h = self._active_target_height

            mon = self._monitor_task
            self._monitor_task = None
            if mon is not None and not mon.done():
                mon.cancel()
            await self._terminate_proc()

            self._stop_requested = False
            try:
                proc = await self._spawn_and_verify(
                    self._active_ffmpeg_bin,
                    valid_hls,
                    self._active_rtmp_url,
                    self._active_rtmp_key,
                    new_hdrs,
                    new_h,
                    startup_verify_sec,
                )
            except Exception as exc:
                logger.warning("Cambio en caliente a %s falló (%s); restaurando señal anterior...", new_ch, exc)
                try:
                    restore_proc = await self._spawn_and_verify(
                        self._active_ffmpeg_bin,
                        prev_hls,
                        self._active_rtmp_url,
                        self._active_rtmp_key,
                        prev_hdrs,
                        prev_h,
                        startup_verify_sec=2.0,
                    )
                    self._proc = restore_proc
                    state.pid = int(restore_proc.pid or 0)
                    state.active = True
                    self._start_monitor_locked()
                except Exception as rest_exc:
                    state.active = False
                    state.pid = 0
                    state.last_error = mask_url_credentials(str(rest_exc), self._active_rtmp_key)[:180]
                    logger.warning("No se pudo restaurar la señal anterior: %s", state.last_error)
                raise

            _vf, v_br, _vm, _vb, _ab = resolve_rtmp_video_profile(new_h)
            self._active_hls_url = valid_hls
            self._active_headers = new_hdrs
            self._active_target_height = new_h
            self._proc = proc
            state.pid = int(proc.pid or 0)
            state.active = True
            state.channel_name = new_ch
            state.hls_url_masked = mask_url_credentials(valid_hls)
            state.target_height = new_h
            state.quality_label = new_ql
            state.video_bitrate = v_br
            state.switches += 1
            state.last_error = ""
            if new_ch != old_ch:
                state.last_switch_note = f"{old_ch} → {new_ch}"
            else:
                state.last_switch_note = f"Calidad → {new_ql}"
            logger.info("Cambio en caliente RTMP completado: %s", state.last_switch_note)
            self._start_monitor_locked()
            return state
