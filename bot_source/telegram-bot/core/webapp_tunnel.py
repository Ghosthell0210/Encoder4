"""Gestor ligero y sin root de túnel HTTPS cloudflared para la Telegram Mini App."""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shutil
import tempfile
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


class WebAppTunnelManager:
    """Administra un proceso cloudflared (Quick Tunnel o túnel con token) sin requerir root."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._url_ready = asyncio.Event()
        self._public_url: str = ""
        self._last_error: str = ""

    @property
    def public_url(self) -> str:
        return self._public_url

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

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

    async def start(
        self,
        local_url: str,
        *,
        on_url_ready: Callable[[str], Awaitable[None]] | None = None,
    ) -> bool:
        if self.is_running:
            return True
        target_url = _validate_local_target_url(local_url)
        token = str(getattr(self.config, "webapp_cloudflared_token", "") or "").strip()
        self._url_ready = asyncio.Event()
        self._public_url = ""
        self._last_error = ""

        try:
            bin_path = await self.ensure_binary()
        except Exception as exc:
            self._last_error = redact_secrets(str(exc))
            logger.warning("No se pudo preparar cloudflared; el bot y /ls seguirán activos: %s", self._last_error)
            return False

        env = dict(os.environ)
        if token:
            # El token se entrega por variable de entorno (nunca por argv ni logs).
            env["TUNNEL_TOKEN"] = token
            cmd = [str(bin_path), "tunnel", "--no-autoupdate", "run"]
            mode_label = "túnel con token"
        else:
            cmd = [str(bin_path), "tunnel", "--no-autoupdate", "--url", target_url]
            mode_label = "Quick Tunnel gratuito (trycloudflare.com)"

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

        logger.info("cloudflared iniciado (%s -> %s).", mode_label, target_url)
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
        try:
            while True:
                raw_line = await stream.readline()
                if not raw_line:
                    break
                line = redact_secrets(raw_line.decode("utf-8", errors="replace").strip())
                if not line:
                    continue
                if not named and not self._public_url:
                    detected = extract_trycloudflare_url(line)
                    if detected:
                        self._public_url = detected
                        self._url_ready.set()
                        logger.info("Túnel HTTPS Mini App listo: %s/webapp", detected)
                        if on_url_ready is not None:
                            try:
                                await on_url_ready(detected)
                            except Exception as cb_exc:
                                logger.warning("Error en callback on_url_ready: %s", redact_secrets(str(cb_exc)))
                elif any(tag in line.upper() for tag in ("ERR ", "ERROR", "WRN ")):
                    logger.warning("cloudflared: %s", line[:240])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._last_error = redact_secrets(str(exc))
            logger.warning("Error leyendo salida de cloudflared: %s", self._last_error)

    async def wait_for_url(self, timeout_sec: float = 30.0) -> str:
        if self._public_url:
            return self._public_url
        try:
            await asyncio.wait_for(self._url_ready.wait(), timeout=max(1.0, float(timeout_sec)))
        except TimeoutError:
            logger.warning("cloudflared no devolvió URL HTTPS en %.0fs.", timeout_sec)
            return ""
        return self._public_url

    async def stop(self) -> None:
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
