"""Gestor ligero y sin root de túnel HTTPS cloudflared para la Telegram Mini App."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import shutil
import socket
import ssl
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


class _NoCrossOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Evita seguir redirecciones hacia otro origen o degradar HTTPS -> HTTP."""

    def __init__(self, expected_scheme: str, expected_netloc: str) -> None:
        self._expected_scheme = expected_scheme.lower()
        self._expected_netloc = expected_netloc.lower()

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        parsed = urlparse(newurl)
        if parsed.scheme.lower() != self._expected_scheme or parsed.netloc.lower() != self._expected_netloc:
            raise urllib.error.HTTPError(newurl, code, "redirect_blocked", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _probe_public_health_sync(public_url: str, *, timeout_sec: float = 4.0) -> tuple[bool, str]:
    """Verifica disponibilidad HTTPS pública de /health (o /webapp ante 404) sin credenciales ni initData."""
    raw = str(public_url or "").strip().rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return False, "url_no_https"
    if parsed.query or parsed.fragment:
        return False, "url_con_query_o_fragmento"
    base = f"https://{parsed.netloc}"
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        _NoCrossOriginRedirectHandler("https", parsed.netloc),
    )

    health_url = f"{base}/health"
    req_health = urllib.request.Request(
        health_url,
        method="GET",
        headers={"User-Agent": "HydroCompress-TunnelProbe/1.0", "Accept": "application/json"},
    )
    try:
        with opener.open(req_health, timeout=max(0.5, float(timeout_sec))) as resp:
            status = int(getattr(resp, "status", 0) or 0)
            body = resp.read(4096)
        if status == 200:
            try:
                data = json.loads(body.decode("utf-8", errors="replace"))
            except ValueError:
                return False, "health_no_json"
            if isinstance(data, dict) and data.get("status") == "ok" and data.get("service") == "webapp":
                return True, "ok_health"
            return False, "health_payload_inesperado"
        return False, f"health_http_{status}"
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            return False, f"health_http_{exc.code}"
    except (urllib.error.URLError, OSError, ssl.SSLError, TimeoutError) as exc:
        return False, redact_secrets(f"{type(exc).__name__}: {exc}")[:160]

    webapp_url = f"{base}/webapp"
    req_app = urllib.request.Request(
        webapp_url,
        method="GET",
        headers={"User-Agent": "HydroCompress-TunnelProbe/1.0", "Accept": "text/html"},
    )
    try:
        with opener.open(req_app, timeout=max(0.5, float(timeout_sec))) as resp:
            status = int(getattr(resp, "status", 0) or 0)
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            sample = resp.read(512)
        if status == 200 and "html" in ctype and sample:
            return True, "ok_webapp"
        return False, f"webapp_http_{status}"
    except urllib.error.HTTPError as exc:
        return False, f"webapp_http_{exc.code}"
    except (urllib.error.URLError, OSError, ssl.SSLError, TimeoutError) as exc:
        return False, redact_secrets(f"{type(exc).__name__}: {exc}")[:160]


class WebAppTunnelManager:
    """Administra y supervisa un proceso cloudflared (Quick Tunnel o túnel con token) sin root."""

    def __init__(
        self,
        config: Any,
        *,
        dns_wait_timeout_sec: float = 12.0,
        health_wait_timeout_sec: float = 15.0,
        health_probe_timeout_sec: float = 4.0,
        probe_interval_sec: float = 0.5,
        readiness_retry_interval_sec: float = 10.0,
        readiness_max_retries: int = 3,
        unverified_recheck_interval_sec: float = 60.0,
        restart_backoff_base_sec: float = 5.0,
        restart_backoff_max_sec: float = 45.0,
        skip_readiness_for_tests: bool = False,
    ) -> None:
        self.config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._supervisor_task: asyncio.Task[None] | None = None
        self._announce_task: asyncio.Task[None] | None = None
        self._url_ready = asyncio.Event()
        self._edge_connected = asyncio.Event()
        self._stopping = False
        self._public_url: str = ""
        self._state: str = "stopped"
        self._last_error: str = ""
        self._last_exit_code: int | None = None
        self._restart_count: int = 0
        self._skip_readiness_for_tests = bool(skip_readiness_for_tests)
        raw_dns = float(dns_wait_timeout_sec)
        raw_health = float(health_wait_timeout_sec)
        raw_recheck = float(unverified_recheck_interval_sec)
        if not self._skip_readiness_for_tests:
            if raw_dns <= 0:
                logger.warning("dns_wait_timeout_sec<=0 ignorado sin skip_readiness_for_tests=True; usando 0.5s mínimo.")
                raw_dns = 0.5
            if raw_health <= 0:
                logger.warning("health_wait_timeout_sec<=0 ignorado sin skip_readiness_for_tests=True; usando 0.5s mínimo.")
                raw_health = 0.5
            if raw_recheck <= 0:
                raw_recheck = 60.0
        self._dns_wait_timeout_sec = max(0.0, raw_dns)
        self._health_wait_timeout_sec = max(0.0, raw_health)
        self._health_probe_timeout_sec = max(0.5, float(health_probe_timeout_sec))
        self._probe_interval_sec = max(0.02, float(probe_interval_sec))
        self._readiness_retry_interval_sec = max(0.05, float(readiness_retry_interval_sec))
        self._readiness_max_retries = max(0, int(readiness_max_retries))
        self._unverified_recheck_interval_sec = max(0.05, raw_recheck)
        self._restart_backoff_base_sec = max(0.05, float(restart_backoff_base_sec))
        self._restart_backoff_max_sec = max(self._restart_backoff_base_sec, float(restart_backoff_max_sec))

    @property
    def public_url(self) -> str:
        return self._public_url

    @property
    def state(self) -> str:
        return self._state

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

    async def _check_public_health(self, public_url: str) -> tuple[bool, str]:
        return await asyncio.to_thread(
            _probe_public_health_sync,
            public_url,
            timeout_sec=self._health_probe_timeout_sec,
        )

    async def _wait_until_url_reachable(self, proc: asyncio.subprocess.Process, public_url: str) -> bool:
        """Exige DNS resoluble y comprobación HTTPS pública (/health o /webapp) antes de anunciar listo."""
        if self._skip_readiness_for_tests:
            return proc.returncode is None
        parsed = urlparse(public_url)
        hostname = str(parsed.hostname or "").strip()
        if not hostname:
            return False

        dns_deadline = time.monotonic() + self._dns_wait_timeout_sec
        dns_ok = False
        while time.monotonic() < dns_deadline:
            if self._stopping or proc.returncode is not None:
                return False
            if await self._check_dns_ready(hostname):
                dns_ok = True
                break
            await asyncio.sleep(self._probe_interval_sec)

        if proc.returncode is not None or self._stopping:
            return False
        if not dns_ok:
            logger.warning(
                "Túnel %s sigue en estado 'preparando': el subdominio aún no resuelve en DNS local tras %.1fs%s.",
                hostname,
                self._dns_wait_timeout_sec,
                " (edge conectado, posible propagación tardía)" if self._edge_connected.is_set() else "",
            )
            return False

        health_deadline = time.monotonic() + self._health_wait_timeout_sec
        last_reason = "timeout"
        while time.monotonic() < health_deadline:
            if self._stopping or proc.returncode is not None:
                return False
            ok, reason = await self._check_public_health(public_url)
            if ok:
                logger.info("Healthcheck HTTPS público confirmado para %s (%s).", hostname, reason)
                return True
            last_reason = reason or "error"
            await asyncio.sleep(self._probe_interval_sec)

        if proc.returncode is not None or self._stopping:
            return False
        logger.warning(
            "Túnel %s sigue en estado 'preparando': DNS resuelve pero el healthcheck HTTPS público falló tras %.1fs (%s).",
            hostname,
            self._health_wait_timeout_sec,
            redact_secrets(last_reason)[:160],
        )
        return False

    async def _announce_when_ready(
        self,
        proc: asyncio.subprocess.Process,
        url_found: str,
        *,
        on_url_ready: Callable[[str], Awaitable[None]] | None = None,
        named: bool = False,
    ) -> None:
        max_attempts = 1 if self._skip_readiness_for_tests else (1 + self._readiness_max_retries)
        display_url = url_found.rstrip("/")
        if not display_url.endswith("/webapp"):
            display_url = f"{display_url}/webapp"
        mode_tag = "túnel con token" if named else "Quick Tunnel"
        for attempt in range(1, max_attempts + 1):
            if self._stopping or self._proc is not proc or proc.returncode is not None:
                return
            ok = await self._wait_until_url_reachable(proc, url_found)
            if self._stopping or self._proc is not proc or proc.returncode is not None:
                return
            if ok:
                self._state = "ready"
                self._url_ready.set()
                logger.info("Túnel HTTPS Mini App listo (%s): %s", mode_tag, display_url)
                if on_url_ready is not None:
                    try:
                        await on_url_ready(url_found)
                    except Exception as cb_exc:
                        logger.warning("Error en callback on_url_ready (%s): %s", mode_tag, redact_secrets(str(cb_exc)))
                return
            self._state = "preparing"
            self._last_error = f"disponibilidad pública no confirmada (intento {attempt}/{max_attempts})"
            if attempt < max_attempts:
                delay = min(self._readiness_retry_interval_sec * attempt, 30.0)
                logger.warning(
                    "Túnel %s (%s) permanece en 'preparando' (intento %d/%d); reintentando verificación en %.1fs.",
                    url_found,
                    mode_tag,
                    attempt,
                    max_attempts,
                    delay,
                )
                await asyncio.sleep(delay)
        self._state = "unverified"
        self._last_error = (
            f"proceso vivo, endpoint no verificado tras {max_attempts} intentos (reintentos agotados)"
        )
        logger.warning(
            "Túnel %s (%s) pasó a estado='unverified': proceso vivo, endpoint no verificado tras %d intentos "
            "(reintentos agotados); reevaluando cada %.1fs sin reiniciar el proceso.",
            url_found,
            mode_tag,
            max_attempts,
            self._unverified_recheck_interval_sec,
        )
        while not self._stopping and self._proc is proc and proc.returncode is None:
            await asyncio.sleep(self._unverified_recheck_interval_sec)
            if self._stopping or self._proc is not proc or proc.returncode is not None:
                return
            ok = await self._wait_until_url_reachable(proc, url_found)
            if self._stopping or self._proc is not proc or proc.returncode is not None:
                return
            if ok:
                self._state = "ready"
                self._last_error = ""
                self._url_ready.set()
                logger.info("Túnel HTTPS Mini App listo (%s, recuperado desde unverified): %s", mode_tag, display_url)
                if on_url_ready is not None:
                    try:
                        await on_url_ready(url_found)
                    except Exception as cb_exc:
                        logger.warning("Error en callback on_url_ready (%s): %s", mode_tag, redact_secrets(str(cb_exc)))
                return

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
        self._state = "preparing"
        old_announce = self._announce_task
        self._announce_task = None
        if old_announce is not None and not old_announce.done():
            old_announce.cancel()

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
            configured_url_raw = str(getattr(self.config, "webapp_url", "") or "").strip()
            if configured_url_raw:
                try:
                    configured_url = normalize_webapp_url(configured_url_raw)
                except ValueError as url_exc:
                    self._last_error = redact_secrets(f"WEBAPP_URL inválida para túnel con token: {url_exc}")
                    logger.warning("%s", self._last_error)
                else:
                    self._public_url = configured_url
                    if self._skip_readiness_for_tests:
                        self._state = "ready"
                        self._url_ready.set()
                        if on_url_ready is not None:
                            try:
                                await on_url_ready(configured_url)
                            except Exception as cb_exc:
                                logger.warning("Error en callback on_url_ready (túnel con token): %s", redact_secrets(str(cb_exc)))
                    else:
                        self._announce_task = asyncio.create_task(
                            self._announce_when_ready(self._proc, configured_url, on_url_ready=on_url_ready, named=True)
                        )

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
                announce = self._announce_task
                self._announce_task = None
                if announce is not None and not announce.done():
                    announce.cancel()
                    try:
                        await announce
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        logger.warning("Error finalizando verificación de disponibilidad: %s", redact_secrets(str(exc)))
                self._proc = None
                self._public_url = ""
                self._state = "failed"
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
                        pending_announce = asyncio.create_task(
                            self._announce_when_ready(proc, detected, on_url_ready=on_url_ready, named=False)
                        )
                        self._announce_task = pending_announce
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
        finally:
            if (
                pending_announce is not None
                and not pending_announce.done()
                and (self._stopping or self._proc is not proc or proc.returncode is not None)
            ):
                pending_announce.cancel()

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

        announce = self._announce_task
        self._announce_task = None
        if announce is not None and not announce.done():
            announce.cancel()
            try:
                await announce
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Error cerrando verificación de disponibilidad de cloudflared: %s", exc)

        proc = self._proc
        self._proc = None
        self._public_url = ""
        self._state = "stopped"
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
