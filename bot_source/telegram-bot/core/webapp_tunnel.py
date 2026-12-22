"""Gestor ligero y sin root de túnel HTTPS cloudflared para la Telegram Mini App."""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shutil
import socket
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from config import normalize_webapp_url
from core.incident_reporter import redact_secrets

logger = logging.getLogger(__name__)

_TRYCLOUDFLARE_RE = re.compile(r"https://([a-z0-9][a-z0-9-]{2,80}\.trycloudflare\.com)(?![a-z0-9.-])", re.IGNORECASE)
_CLOUDFLARED_BASE_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download"
_DOWNLOAD_TIMEOUT_SEC = 120.0
_STOP_TIMEOUT_SEC = 5.0
_ALLOWED_PROTOCOLS = frozenset({"http2", "quic", "auto"})


def extract_trycloudflare_url(line: str) -> str | None:
    """Extrae y valida una URL HTTPS trycloudflare.com estricta desde una línea de salida."""
    if not line:
        return None
    match = _TRYCLOUDFLARE_RE.search(line)
    if not match:
        return None
    candidate = f"https://{match.group(1).lower()}"
    try:
        return normalize_webapp_url(candidate)
    except ValueError as exc:
        logger.warning("URL trycloudflare descartada por validación (%s): %s", candidate, exc)
        return None


def _cloudflared_download_url() -> str:
    machine = (platform.machine() or "").strip().lower()
    if machine in {"x86_64", "amd64"}:
        asset = "cloudflared-linux-amd64"
    elif machine in {"aarch64", "arm64"}:
        asset = "cloudflared-linux-arm64"
    elif machine in {"armv7l", "armhf"}:
        asset = "cloudflared-linux-arm"
    else:
        raise RuntimeError(f"Arquitectura no soportada para descarga automática de cloudflared: {machine or 'desconocida'}")
    return f"{_CLOUDFLARED_BASE_URL}/{asset}"


def _download_binary_sync(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    req = urllib.request.Request(url, headers={"User-Agent": "HydroCompress-Bot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT_SEC) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuntimeError(f"Descarga de cloudflared devolvió HTTP {status}")
            with tempfile.NamedTemporaryFile(
                dir=str(dest.parent),
                prefix=".cloudflared_",
                suffix=".tmp",
                delete=False,
            ) as tmp_f:
                tmp_name = tmp_f.name
                shutil.copyfileobj(resp, tmp_f, length=64 * 1024)
        size = Path(tmp_name).stat().st_size
        if size < 1024 * 1024:
            raise RuntimeError(f"El binario descargado parece incompleto ({size} bytes).")
        os.chmod(tmp_name, 0o755)
        os.replace(tmp_name, dest)
        tmp_name = None
        return dest
    except (urllib.error.URLError, OSError, RuntimeError) as exc:
        logger.warning("Fallo descargando cloudflared desde %s: %s", url, redact_secrets(str(exc)))
        raise
    finally:
        if tmp_name is not None:
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except OSError as rm_exc:
                logger.warning("No se pudo eliminar descarga temporal de cloudflared (%s): %s", tmp_name, rm_exc)


def _validate_local_target_url(raw_url: str) -> str:
    parsed = urlparse((raw_url or "").strip())
    if parsed.scheme.lower() != "http":
        raise ValueError("El destino local del túnel debe usar http://.")
    host = (parsed.hostname or "").strip().lower()
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError("El destino local del túnel debe apuntar a 127.0.0.1 o localhost.")
    port = parsed.port
    if port is None or not (1 <= port <= 65535):
        raise ValueError("Puerto local inválido para cloudflared.")
    return f"http://{host}:{port}"


def _resolve_hostname_sync(hostname: str) -> bool:
    try:
        infos = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        return bool(infos)
    except OSError:
        return False


class WebAppTunnelManager:
    """Administra y supervisa un proceso cloudflared (Quick Tunnel o túnel con token) sin root."""

    def __init__(
        self,
        config: Any,
        *,
        dns_wait_timeout_sec: float = 12.0,
        restart_backoff_base_sec: float = 5.0,
        restart_backoff_max_sec: float = 45.0,
    ) -> None:
        self.config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._supervisor_task: asyncio.Task[None] | None = None
        self._url_ready = asyncio.Event()
        self._edge_connected = asyncio.Event()
        self._stopping = False
        self._public_url: str = ""
        self._last_error: str = ""
        self._last_exit_code: int | None = None
        self._restart_count: int = 0
        self._dns_wait_timeout_sec = max(0.0, float(dns_wait_timeout_sec))
        self._restart_backoff_base_sec = max(0.05, float(restart_backoff_base_sec))
        self._restart_backoff_max_sec = max(self._restart_backoff_base_sec, float(restart_backoff_max_sec))

    @property
    def public_url(self) -> str:
        return self._public_url

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def last_exit_code(self) -> int | None:
        return self._last_exit_code

    @property
    def restart_count(self) -> int:
        return self._restart_count

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def _selected_protocol(self) -> str:
        raw = str(getattr(self.config, "webapp_cloudflared_protocol", "http2") or "http2").strip().lower()
        return raw if raw in _ALLOWED_PROTOCOLS else "http2"

    def _resolve_existing_binary(self) -> Path | None:
        custom = str(getattr(self.config, "webapp_cloudflared_bin", "") or "").strip()
        if custom:
            cand = Path(custom).expanduser()
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand
        bin_dir = Path(getattr(self.config, "bin_dir", Path("./bin")))
        local_bin = bin_dir / "cloudflared"
        if local_bin.is_file():
            if not os.access(local_bin, os.X_OK):
                try:
                    os.chmod(local_bin, 0o755)
                except OSError as exc:
                    logger.warning("No se pudo dar permiso de ejecución a %s: %s", local_bin, exc)
            if os.access(local_bin, os.X_OK):
                return local_bin
        found = shutil.which("cloudflared")
        return Path(found) if found else None

    async def ensure_binary(self) -> Path:
        existing = self._resolve_existing_binary()
        if existing is not None:
            return existing
        if platform.system().lower() != "linux":
            raise RuntimeError("La descarga automática de cloudflared solo está configurada para Linux.")
        bin_dir = Path(getattr(self.config, "bin_dir", Path("./bin")))
        dest = bin_dir / "cloudflared"
        url = _cloudflared_download_url()
        logger.info("Descargando binario cloudflared en %s (sin root)...", dest)
        return await asyncio.to_thread(_download_binary_sync, url, dest)

    async def _check_dns_ready(self, hostname: str) -> bool:
        return await asyncio.to_thread(_resolve_hostname_sync, hostname)

    async def _wait_until_url_reachable(self, proc: asyncio.subprocess.Process, public_url: str) -> bool:
        """Espera brevemente conexión edge o propagación DNS antes de anunciar el túnel Quick."""
        if self._dns_wait_timeout_sec <= 0:
            return proc.returncode is None
        parsed = urlparse(public_url)
        hostname = str(parsed.hostname or "").strip()
        deadline = time.monotonic() + self._dns_wait_timeout_sec
        dns_ok = False
        while time.monotonic() < deadline:
            if self._stopping or proc.returncode is not None:
                return False
            if hostname and await self._check_dns_ready(hostname):
                dns_ok = True
                break
            if self._edge_connected.is_set() and (deadline - time.monotonic()) <= max(0.0, self._dns_wait_timeout_sec - 2.0):
                # Si la conexión edge está registrada pero el resolver local tarda, dejamos margen de 2s.
                await asyncio.sleep(0.5)
                if hostname and await self._check_dns_ready(hostname):
                    dns_ok = True
                break
            await asyncio.sleep(0.5)
        if proc.returncode is not None or self._stopping:
            return False
        if not dns_ok and hostname:
            logger.warning(
                "El subdominio %s aún no resuelve en DNS local tras %.0fs; "
                "si persiste NXDOMAIN revisa la conexión edge de cloudflared.",
                hostname,
                self._dns_wait_timeout_sec,
            )
        return True

    async def _spawn_once(
        self,
        bin_path: Path,
        target_url: str,
        *,
        on_url_ready: Callable[[str], Awaitable[None]] | None = None,
    ) -> bool:
        token = str(getattr(self.config, "webapp_cloudflared_token", "") or "").strip()
        protocol = self._selected_protocol()
        self._url_ready = asyncio.Event()
        self._edge_connected = asyncio.Event()
        self._public_url = ""

        env = dict(os.environ)
        proto_args = ["--protocol", protocol] if protocol in {"http2", "quic"} else []
        if token:
            # El token se entrega por variable de entorno (nunca por argv ni logs).
            env["TUNNEL_TOKEN"] = token
            cmd = [str(bin_path), "tunnel", "--no-autoupdate", *proto_args, "run"]
            mode_label = f"túnel con token (protocolo={protocol})"
        else:
            cmd = [str(bin_path), "tunnel", "--no-autoupdate", *proto_args, "--url", target_url]
            mode_label = f"Quick Tunnel gratuito (trycloudflare.com, protocolo={protocol})"

        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
        except OSError as exc:
            self._last_error = redact_secrets(str(exc))
            logger.warning("No se pudo lanzar cloudflared: %s", self._last_error)
            return False

        logger.info("cloudflared iniciado (pid=%s, %s -> %s).", getattr(self._proc, "pid", "?"), mode_label, target_url)
        if token:
            configured_url = str(getattr(self.config, "webapp_url", "") or "").strip()
            if configured_url:
                self._public_url = configured_url
                self._url_ready.set()
                if on_url_ready is not None:
                    try:
                        await on_url_ready(configured_url)
                    except Exception as cb_exc:
                        logger.warning("Error en callback on_url_ready (túnel con token): %s", redact_secrets(str(cb_exc)))

        self._reader_task = asyncio.create_task(self._read_output(self._proc, on_url_ready=on_url_ready, named=bool(token)))
        return True

    async def start(
        self,
        local_url: str,
        *,
        on_url_ready: Callable[[str], Awaitable[None]] | None = None,
    ) -> bool:
        if self.is_running:
            return True
        target_url = _validate_local_target_url(local_url)
        self._stopping = False
        self._last_error = ""
        self._last_exit_code = None

        try:
            bin_path = await self.ensure_binary()
        except Exception as exc:
            self._last_error = redact_secrets(str(exc))
            logger.warning("No se pudo preparar cloudflared; el bot y /ls seguirán activos: %s", self._last_error)
            return False

        if not await self._spawn_once(bin_path, target_url, on_url_ready=on_url_ready):
            return False

        self._supervisor_task = asyncio.create_task(
            self._supervise(bin_path, target_url, on_url_ready=on_url_ready)
        )
        return True

    async def _supervise(
        self,
        bin_path: Path,
        target_url: str,
        *,
        on_url_ready: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        backoff = self._restart_backoff_base_sec
        try:
            while not self._stopping:
                proc = self._proc
                if proc is None:
                    break
                rc = await proc.wait()
                self._last_exit_code = rc
                if self._stopping:
                    break
                reader = self._reader_task
                self._reader_task = None
                if reader is not None and not reader.done():
                    try:
                        await asyncio.wait_for(reader, timeout=2.0)
                    except (TimeoutError, asyncio.CancelledError):
                        pass
                    except Exception as exc:
                        logger.warning("Error finalizando lector de cloudflared: %s", redact_secrets(str(exc)))
                self._proc = None
                self._public_url = ""
                self._url_ready.clear()
                self._edge_connected.clear()
                self._last_error = f"cloudflared finalizó inesperadamente (código={rc})"
                logger.warning(
                    "Proceso cloudflared cayó o se desconectó (código=%s); reiniciando túnel en %.1fs...",
                    rc,
                    backoff,
                )
                await asyncio.sleep(backoff)
                if self._stopping:
                    break
                self._restart_count += 1
                if await self._spawn_once(bin_path, target_url, on_url_ready=on_url_ready):
                    backoff = self._restart_backoff_base_sec
                else:
                    backoff = min(self._restart_backoff_max_sec, backoff * 2.0)
                    await asyncio.sleep(backoff)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._last_error = redact_secrets(str(exc))
            logger.warning("Supervisor de cloudflared detenido por error: %s", self._last_error)

    async def _read_output(
        self,
        proc: asyncio.subprocess.Process,
        *,
        on_url_ready: Callable[[str], Awaitable[None]] | None = None,
        named: bool = False,
    ) -> None:
        stream = proc.stdout
        if stream is None:
            return
        pending_announce: asyncio.Task[None] | None = None
        try:
            while True:
                raw_line = await stream.readline()
                if not raw_line:
                    if not self._stopping:
                        logger.warning("Flujo de salida de cloudflared cerrado (EOF); verificando estado del proceso.")
                    break
                line = redact_secrets(raw_line.decode("utf-8", errors="replace").strip())
                if not line:
                    continue
                upper = line.upper()
                if "REGISTERED TUNNEL CONNECTION" in upper:
                    self._edge_connected.set()
                    logger.info("cloudflared conectado al borde de Cloudflare.")
                if not named and not self._public_url:
                    detected = extract_trycloudflare_url(line)
                    if detected:
                        self._public_url = detected

                        async def _announce_when_ready(url_found: str) -> None:
                            ok = await self._wait_until_url_reachable(proc, url_found)
                            if not ok or self._stopping or self._proc is not proc:
                                return
                            self._url_ready.set()
                            logger.info("Túnel HTTPS Mini App listo: %s/webapp", url_found)
                            if on_url_ready is not None:
                                try:
                                    await on_url_ready(url_found)
                                except Exception as cb_exc:
                                    logger.warning("Error en callback on_url_ready: %s", redact_secrets(str(cb_exc)))

                        pending_announce = asyncio.create_task(_announce_when_ready(detected))
                        continue
                if any(tag in upper for tag in ("FTL ", "ERR ", "ERROR", "WRN ", "FAILED", "UNREGISTERED")):
                    logger.warning("cloudflared: %s", line[:240])
        except asyncio.CancelledError:
            if pending_announce is not None and not pending_announce.done():
                pending_announce.cancel()
            raise
        except Exception as exc:
            self._last_error = redact_secrets(str(exc))
            logger.warning("Error leyendo salida de cloudflared: %s", self._last_error)

    async def wait_for_url(self, timeout_sec: float = 30.0) -> str:
        if self._url_ready.is_set() and self._public_url:
            return self._public_url
        try:
            await asyncio.wait_for(self._url_ready.wait(), timeout=max(1.0, float(timeout_sec)))
        except TimeoutError:
            logger.warning("cloudflared no devolvió URL HTTPS lista en %.0fs.", timeout_sec)
            return ""
        return self._public_url

    async def stop(self) -> None:
        self._stopping = True
        sup = self._supervisor_task
        self._supervisor_task = None
        if sup is not None and not sup.done():
            sup.cancel()
            try:
                await sup
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Error deteniendo supervisor de cloudflared: %s", exc)

        reader = self._reader_task
        self._reader_task = None
        if reader is not None and not reader.done():
            reader.cancel()
            try:
                await reader
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Error cerrando lector de cloudflared: %s", exc)

        proc = self._proc
        self._proc = None
        self._public_url = ""
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        except OSError as exc:
            logger.warning("Error enviando SIGTERM a cloudflared: %s", exc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=_STOP_TIMEOUT_SEC)
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                return
            except OSError as exc:
                logger.warning("Error enviando SIGKILL a cloudflared: %s", exc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                logger.warning("cloudflared no terminó tras SIGKILL.")
