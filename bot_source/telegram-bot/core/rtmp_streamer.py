"""Gestor de retransmisión en vivo HLS -> Telegram RTMP mediante FFmpeg con enmascarado seguro."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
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

# Capacidad calculada para servidor con 16 GB RAM / ~5 vCPU:
# 3 streams x 2 threads libx264 veryfast (~1.5-2 vCPU y ~350 MB RAM c/u) dejan margen seguro para bot/DVR/subidas.
MAX_CONCURRENT_RTMP_STREAMS = 3
RTMP_FFMPEG_THREADS = 2
SUSTAINED_UPTIME_RESET_SEC = 120.0
_MAX_SHORT_RETRIES = 2
_MAX_FAILOVER_ATTEMPTS_PER_DROP = 6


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


def rtmp_destination_fingerprint(rtmp_url: str, stream_key: str) -> str:
    """Genera una huella SHA-256 corta del destino RTMP sin exponer la clave."""
    clean_u = (rtmp_url or "").strip().rstrip("/")
    clean_k = (stream_key or "").strip().lstrip("/")
    raw = f"{clean_u}/{clean_k}".encode("utf-8", errors="ignore")
    return hashlib.sha256(raw).hexdigest()[:16]


def _is_fatal_rtmp_dest_error(err_text: str) -> bool:
    """Detecta errores definitivos del destino RTMP (clave/permiso inválido), sin incluir Input/output error transitorio."""
    low = (err_text or "").lower()
    fatal_tokens = (
        "netstream.publish.badname",
        "netstream.publish.unauthorized",
        "authorization failed",
        "authentication failed",
        "invalid stream key",
        "server error: already publishing",
        "handshake failed",
    )
    return any(tok in low for tok in fatal_tokens)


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
    threads: int = RTMP_FFMPEG_THREADS,
) -> list[str]:
    """Construye la lista segura de argumentos `FFmpeg` (sin shell) para retransmitir HLS -> RTMP."""
    valid_hls = _validate_external_url(hls_url)
    valid_rtmp, valid_key = sanitize_rtmp_credentials(rtmp_url, stream_key)
    rtmp_dest = f"{valid_rtmp}/{valid_key}"
    safe_threads = max(1, min(4, int(threads or RTMP_FFMPEG_THREADS)))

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
        "-reconnect_at_eof", "1",
        "-reconnect_on_network_error", "1",
        "-reconnect_on_http_error", "4xx,5xx",
        "-reconnect_delay_max", "5",
        "-rw_timeout", "15000000",
        "-i", valid_hls,
    ])

    if transcode:
        vf_expr, v_br, v_max, v_buf, a_br = resolve_rtmp_video_profile(target_height)
        args.extend([
            "-threads", str(safe_threads),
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
            "-max_muxing_queue_size", "1024",
        ])
    else:
        args.extend(["-c:v", "copy", "-c:a", "copy", "-max_muxing_queue_size", "1024"])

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
    user_id: int = 0
    owner_label: str = ""
    dest_label: str = ""
    dest_fingerprint: str = ""
    tg_recording: bool = False
    tg_record_note: str = ""


FailoverCallback = Callable[[str, str], Awaitable[dict[str, Any] | None]]
_UNSET: Any = object()


@dataclass
class _RtmpSession:
    state: RtmpStreamState
    ffmpeg_bin: str
    rtmp_url: str
    rtmp_key: str
    hls_url: str
    headers: dict[str, str]
    target_height: int | None
    failover_cb: FailoverCallback | None = None
    proc: asyncio.subprocess.Process | None = None
    monitor_task: asyncio.Task[None] | None = None
    stop_requested: bool = False


class RtmpLiveManager:
    """Administra hasta 3 retransmisiones RTMP simultáneas con reconexión y auto-failover circular."""

    def __init__(self, bin_dir: Path, max_concurrent: int = MAX_CONCURRENT_RTMP_STREAMS) -> None:
        self.bin_dir = bin_dir
        self.max_concurrent = max(1, min(6, int(max_concurrent or MAX_CONCURRENT_RTMP_STREAMS)))
        self._lock = asyncio.Lock()
        self._sessions: dict[str, _RtmpSession] = {}
        self._last_session_id: str | None = None

    def _pick_session(
        self,
        stream_id: str | None = None,
        *,
        user_id: int | None = None,
        prefer_active: bool = True,
    ) -> _RtmpSession | None:
        if stream_id:
            return self._sessions.get(stream_id)
        if user_id is not None:
            for sess in reversed(list(self._sessions.values())):
                if sess.state.user_id == int(user_id) and (sess.state.active or not prefer_active):
                    return sess
            for sess in reversed(list(self._sessions.values())):
                if sess.state.user_id == int(user_id):
                    return sess
            return None
        for sess in reversed(list(self._sessions.values())):
            if sess.state.active and sess.proc is not None and sess.proc.returncode is None:
                return sess
        if self._last_session_id and self._last_session_id in self._sessions:
            return self._sessions[self._last_session_id]
        if self._sessions:
            return next(reversed(self._sessions.values()))
        return None

    def active_count(self) -> int:
        return sum(
            1
            for sess in self._sessions.values()
            if sess.state.active and sess.proc is not None and sess.proc.returncode is None
        )

    def list_active_states(self) -> list[RtmpStreamState]:
        return [
            sess.state
            for sess in self._sessions.values()
            if sess.state.active and sess.proc is not None and sess.proc.returncode is None
        ]

    def get_session_for_user(self, user_id: int) -> RtmpStreamState | None:
        sess = self._pick_session(user_id=user_id, prefer_active=True)
        if sess and sess.state.active and sess.proc is not None and sess.proc.returncode is None:
            return sess.state
        return None

    def is_destination_in_use(
        self,
        rtmp_url: str,
        stream_key: str,
        *,
        exclude_user_id: int | None = None,
    ) -> RtmpStreamState | None:
        fp = rtmp_destination_fingerprint(rtmp_url, stream_key)
        for sess in self._sessions.values():
            if not (sess.state.active and sess.proc is not None and sess.proc.returncode is None):
                continue
            if exclude_user_id is not None and sess.state.user_id == int(exclude_user_id):
                continue
            if sess.state.dest_fingerprint == fp:
                return sess.state
        return None

    def get_status(self, stream_id: str | None = None, *, user_id: int | None = None) -> RtmpStreamState | None:
        sess = self._pick_session(stream_id, user_id=user_id, prefer_active=True)
        if sess is None:
            return None
        if sess.proc is not None and sess.proc.returncode is not None and sess.stop_requested:
            sess.state.active = False
        return sess.state

    def is_active(self, stream_id: str | None = None, *, user_id: int | None = None) -> bool:
        if stream_id is None and user_id is None:
            return self.active_count() > 0
        sess = self._pick_session(stream_id, user_id=user_id, prefer_active=True)
        return bool(sess and sess.state.active and sess.proc is not None and sess.proc.returncode is None)

    async def _terminate_proc_obj(self, proc: asyncio.subprocess.Process | None) -> None:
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

    async def _stop_session_locked(self, sess: _RtmpSession) -> bool:
        had_stream = bool(sess.state.active or (sess.proc is not None and sess.proc.returncode is None))
        sess.stop_requested = True
        mon = sess.monitor_task
        sess.monitor_task = None
        if mon is not None and not mon.done():
            mon.cancel()
        proc = sess.proc
        sess.proc = None
        await self._terminate_proc_obj(proc)
        sess.state.active = False
        sess.state.pid = 0
        return had_stream

    async def stop(self, stream_id: str | None = None, *, user_id: int | None = None) -> bool:
        """Detiene una transmisión RTMP específica (o todas si no se indica `stream_id` ni `user_id`)."""
        async with self._lock:
            if stream_id:
                sess = self._sessions.get(stream_id)
                if sess is None:
                    return False
                return await self._stop_session_locked(sess)
            if user_id is not None:
                stopped_any = False
                for sess in list(self._sessions.values()):
                    if sess.state.user_id == int(user_id):
                        if await self._stop_session_locked(sess):
                            stopped_any = True
                return stopped_any
            stopped_any = False
            for sess in list(self._sessions.values()):
                if await self._stop_session_locked(sess):
                    stopped_any = True
            return stopped_any

    def set_dvr_job_id(self, job_id: str, stream_id: str | None = None) -> None:
        sess = self._pick_session(stream_id, prefer_active=False)
        if sess is not None:
            sess.state.dvr_job_id = str(job_id or "")

    def set_tg_recording(self, active: bool, note: str = "", stream_id: str | None = None) -> None:
        sess = self._pick_session(stream_id, prefer_active=False)
        if sess is not None:
            sess.state.tg_recording = bool(active)
            sess.state.tg_record_note = str(note or "")

    async def _spawn_and_verify(
        self,
        sess_stop_check: Callable[[], bool],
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
            threads=RTMP_FFMPEG_THREADS,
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
                if sess_stop_check():
                    await self._terminate_proc_obj(proc)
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

    def _start_monitor_locked(self, sess: _RtmpSession) -> None:
        state = sess.state
        valid_key = sess.rtmp_key

        async def _watch_ffmpeg() -> None:
            try:
                retries = 0
                attempt_started = time.monotonic()
                while not sess.stop_requested and sess.proc is not None:
                    proc = sess.proc
                    stderr_data = b""
                    if proc.stderr is not None:
                        stderr_data = await proc.stderr.read()
                    rc = await proc.wait()
                    if sess.stop_requested or rc == 0:
                        break
                    ran_sec = time.monotonic() - attempt_started
                    if ran_sec >= SUSTAINED_UPTIME_RESET_SEC:
                        # Tras una emisión sana prolongada (ej. 20-35 min), restablecer presupuesto de reconexión
                        retries = 0

                    err_txt = stderr_data.decode("utf-8", errors="ignore").strip()
                    masked_err = mask_url_credentials(err_txt, valid_key)
                    tail_err = masked_err.splitlines()[-1][:180] if masked_err else f"FFmpeg salió con código {rc}"
                    state.last_error = tail_err

                    if _is_fatal_rtmp_dest_error(err_txt):
                        logger.warning("Error definitivo de destino RTMP en %s: %s", state.stream_id, tail_err)
                        break

                    if retries < _MAX_SHORT_RETRIES:
                        retries += 1
                        state.reconnects += 1
                        logger.warning(
                            "RTMP [%s] reconectando intento %d/%d (%s)...",
                            state.stream_id,
                            retries,
                            _MAX_SHORT_RETRIES,
                            tail_err,
                        )
                        await asyncio.sleep(2.5)
                        if sess.stop_requested:
                            break
                        attempt_started = time.monotonic()
                        sess.proc = await self._spawn_and_verify(
                            lambda: sess.stop_requested,
                            sess.ffmpeg_bin,
                            sess.hls_url,
                            sess.rtmp_url,
                            sess.rtmp_key,
                            sess.headers,
                            sess.target_height,
                            startup_verify_sec=0.0,
                        )
                        state.pid = int(sess.proc.pid or 0)
                        continue

                    if sess.failover_cb is not None and not sess.stop_requested:
                        switched = False
                        failed_label = state.channel_name
                        last_fb_err = tail_err
                        for _fb_try in range(_MAX_FAILOVER_ATTEMPTS_PER_DROP):
                            if sess.stop_requested:
                                break
                            try:
                                alt = await sess.failover_cb(failed_label, last_fb_err)
                            except Exception as fb_exc:
                                logger.warning("Auto-failover RTMP [%s] falló (%s): %s", state.stream_id, failed_label, fb_exc)
                                alt = None
                            if not alt or sess.stop_requested:
                                break
                            new_hls = _validate_external_url(str(alt.get("hls_url") or ""))
                            new_hdrs = dict(alt.get("headers") or {})
                            new_ch = str(alt.get("channel_name") or failed_label)[:48]
                            new_h = alt.get("target_height", sess.target_height)
                            new_ql = str(alt.get("quality_label") or state.quality_label)
                            try:
                                attempt_started = time.monotonic()
                                new_proc = await self._spawn_and_verify(
                                    lambda: sess.stop_requested,
                                    sess.ffmpeg_bin,
                                    new_hls,
                                    sess.rtmp_url,
                                    sess.rtmp_key,
                                    new_hdrs,
                                    new_h,
                                    startup_verify_sec=3.0,
                                )
                            except Exception as sw_exc:
                                sw_err = mask_url_credentials(str(sw_exc), valid_key)[:180]
                                logger.warning("Failover [%s] hacia %s no arrancó: %s", state.stream_id, new_ch, sw_err)
                                state.last_error = sw_err
                                if _is_fatal_rtmp_dest_error(sw_err):
                                    break
                                failed_label = new_ch
                                last_fb_err = sw_err
                                continue

                            _vf, v_br, _vm, _vb, _ab = resolve_rtmp_video_profile(new_h)
                            old_ch = state.channel_name
                            sess.hls_url = new_hls
                            sess.headers = new_hdrs
                            sess.target_height = new_h
                            sess.proc = new_proc
                            state.pid = int(new_proc.pid or 0)
                            state.channel_name = new_ch
                            state.hls_url_masked = mask_url_credentials(new_hls)
                            state.target_height = new_h
                            state.quality_label = new_ql
                            state.video_bitrate = v_br
                            state.switches += 1
                            state.last_switch_note = (
                                f"{old_ch} → {new_ch}" if new_ch != old_ch else f"Renovación {new_ch}"
                            )
                            state.last_error = ""
                            retries = 0
                            switched = True
                            logger.info("Auto-failover RTMP [%s] completado: %s", state.stream_id, state.last_switch_note)
                            break

                        if switched:
                            continue

                    logger.warning("Transmisión RTMP [%s] finalizada con error: %s", state.stream_id, state.last_error or tail_err)
                    break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state.last_error = mask_url_credentials(str(exc), valid_key)[:160]
                logger.warning("Monitor RTMP [%s] falló: %s", state.stream_id, state.last_error)
            finally:
                if sess.monitor_task is asyncio.current_task():
                    sess.monitor_task = None
                    if not sess.stop_requested:
                        state.active = False
                        state.pid = 0

        sess.monitor_task = asyncio.create_task(_watch_ffmpeg())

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
        user_id: int = 0,
        owner_label: str = "",
        dest_label: str = "",
        stream_id: str | None = None,
        replace_existing_for_user: bool = True,
    ) -> RtmpStreamState:
        """Inicia una retransmisión HLS -> Telegram RTMP respetando el tope simultáneo del servidor."""
        async with self._lock:
            ffmpeg_bin, _ = await asyncio.to_thread(ensure_ffmpeg, self.bin_dir)
            if not ffmpeg_bin:
                raise RuntimeError("FFmpeg no está disponible para iniciar el directo RTMP.")

            valid_rtmp, valid_key = sanitize_rtmp_credentials(rtmp_url, stream_key)
            valid_hls = _validate_external_url(hls_url)
            dest_fp = rtmp_destination_fingerprint(valid_rtmp, valid_key)

            # Detener sesión previa del mismo usuario si aplica
            if replace_existing_for_user:
                for prev in list(self._sessions.values()):
                    if prev.state.user_id == int(user_id) and (prev.state.active or (prev.proc and prev.proc.returncode is None)):
                        await self._stop_session_locked(prev)

            # Verificar que otro usuario no esté ya usando exactamente el mismo destino/grupo RTMP
            for other in self._sessions.values():
                if not (other.state.active and other.proc is not None and other.proc.returncode is None):
                    continue
                if other.state.dest_fingerprint == dest_fp:
                    raise RuntimeError(
                        "Ese grupo o clave RTMP ya está emitiendo otro directo en este momento. "
                        "Configura tu propio grupo con /futbol rtmp."
                    )

            # Aplicar límite global calculado para 16 GB RAM / ~5 vCPU
            if self.active_count() >= self.max_concurrent:
                raise RuntimeError(
                    f"Límite alcanzado: hay {self.active_count()}/{self.max_concurrent} directos RTMP "
                    "simultáneos activos en el servidor."
                )

            # Limpiar entradas inactivas antiguas (mantener historial ligero de últimas sesiones)
            for old_id, old_sess in list(self._sessions.items()):
                if not old_sess.state.active and old_id != self._last_session_id and len(self._sessions) > 6:
                    self._sessions.pop(old_id, None)

            _vf, v_br, _vm, _vb, _ab = resolve_rtmp_video_profile(target_height)
            sid = (stream_id or "").strip() or f"v{secrets.token_hex(3)}"
            state = RtmpStreamState(
                stream_id=sid,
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
                user_id=int(user_id),
                owner_label=owner_label[:48],
                dest_label=dest_label[:48],
                dest_fingerprint=dest_fp,
            )
            sess = _RtmpSession(
                state=state,
                ffmpeg_bin=ffmpeg_bin,
                rtmp_url=valid_rtmp,
                rtmp_key=valid_key,
                hls_url=valid_hls,
                headers=dict(headers or {}),
                target_height=target_height,
                failover_cb=failover_cb,
                stop_requested=False,
            )
            self._sessions[sid] = sess
            self._last_session_id = sid

            try:
                proc = await self._spawn_and_verify(
                    lambda: sess.stop_requested,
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
                sess.proc = None
                logger.warning("Arranque RTMP [%s] falló durante verificación (%ss): %s", sid, startup_verify_sec, state.last_error)
                raise

            sess.proc = proc
            state.pid = int(proc.pid or 0)
            state.active = True
            logger.info(
                "Transmisión RTMP (H.264/AAC) iniciada | id=%s | uid=%s | canal=%s | calidad=%s | pid=%s | key=%s | activos=%d/%d",
                state.stream_id,
                state.user_id,
                state.channel_name,
                state.quality_label,
                state.pid,
                state.stream_key_masked,
                self.active_count(),
                self.max_concurrent,
            )
            self._start_monitor_locked(sess)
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
        stream_id: str | None = None,
    ) -> RtmpStreamState:
        """Cambia servidor o calidad en caliente manteniendo abierta la llamada RTMP en Telegram."""
        async with self._lock:
            sess = self._pick_session(stream_id, prefer_active=True)
            if sess is None or not sess.rtmp_url or not sess.rtmp_key:
                raise RuntimeError("No hay transmisión RTMP activa para cambiar en caliente.")
            state = sess.state
            valid_hls = _validate_external_url(hls_url)
            new_hdrs = dict(headers) if headers is not None else dict(sess.headers)
            new_ch = (channel_name or state.channel_name)[:48]
            new_h = sess.target_height if target_height is _UNSET else target_height
            new_ql = (quality_label or state.quality_label)[:48]
            old_ch = state.channel_name
            prev_hls = sess.hls_url
            prev_hdrs = dict(sess.headers)
            prev_h = sess.target_height

            mon = sess.monitor_task
            sess.monitor_task = None
            if mon is not None and not mon.done():
                mon.cancel()
            proc_old = sess.proc
            sess.proc = None
            await self._terminate_proc_obj(proc_old)

            sess.stop_requested = False
            try:
                proc = await self._spawn_and_verify(
                    lambda: sess.stop_requested,
                    sess.ffmpeg_bin,
                    valid_hls,
                    sess.rtmp_url,
                    sess.rtmp_key,
                    new_hdrs,
                    new_h,
                    startup_verify_sec,
                )
            except Exception as exc:
                logger.warning("Cambio en caliente [%s] a %s falló (%s); restaurando señal anterior...", state.stream_id, new_ch, exc)
                try:
                    restore_proc = await self._spawn_and_verify(
                        lambda: sess.stop_requested,
                        sess.ffmpeg_bin,
                        prev_hls,
                        sess.rtmp_url,
                        sess.rtmp_key,
                        prev_hdrs,
                        prev_h,
                        startup_verify_sec=2.0,
                    )
                    sess.proc = restore_proc
                    state.pid = int(restore_proc.pid or 0)
                    state.active = True
                    self._start_monitor_locked(sess)
                except Exception as rest_exc:
                    state.active = False
                    state.pid = 0
                    state.last_error = mask_url_credentials(str(rest_exc), sess.rtmp_key)[:180]
                    logger.warning("No se pudo restaurar la señal anterior [%s]: %s", state.stream_id, state.last_error)
                raise

            _vf, v_br, _vm, _vb, _ab = resolve_rtmp_video_profile(new_h)
            sess.hls_url = valid_hls
            sess.headers = new_hdrs
            sess.target_height = new_h
            sess.proc = proc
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
            logger.info("Cambio en caliente RTMP [%s] completado: %s", state.stream_id, state.last_switch_note)
            self._start_monitor_locked(sess)
            return state
