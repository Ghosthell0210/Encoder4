"""Gestor HTTPS sin root para la Mini App mediante DuckDNS + Let's Encrypt DNS-01 (lego) + ssl.SSLContext."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import platform
import re
import shutil
import socket
import ssl
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import normalize_duckdns_domain, normalize_webapp_url
from core.incident_reporter import redact_secrets

logger = logging.getLogger(__name__)

_LEGO_LATEST_URL = "https://github.com/go-acme/lego/releases/latest"
_LEGO_LATEST_API_URL = "https://api.github.com/repos/go-acme/lego/releases/latest"
_LEGO_DOWNLOAD_TEMPLATE = "https://github.com/go-acme/lego/releases/download/{tag}/lego_{tag}_{arch}.tar.gz"
_LETSENCRYPT_STAGING_URL = "https://acme-staging-v02.api.letsencrypt.org/directory"
_PUBLIC_IP_PROVIDERS = (
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://checkip.amazonaws.com",
)
_DOWNLOAD_TIMEOUT_SEC = 120.0
_LEGO_RUN_TIMEOUT_SEC = 240.0
_DEFAULT_RENEW_DAYS = 30
_DEFAULT_MAINTENANCE_INTERVAL_SEC = 43200.0
_TOKEN_QUERY_RE = re.compile(r"([?&](?:token|secret|auth|key)=)[^&#\s]+", re.IGNORECASE)
_LEGO_TAG_RE = re.compile(r"/releases/tag/(v\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.]+)?)")
_LEGO_VERSION_RE = re.compile(r"\bv(\d+)\.\d+\.\d+")
_NOT_AFTER_RE = re.compile(r"notAfter\s*=\s*(.+)")


def _sanitize_tls_text(raw: str, secret_token: str = "") -> str:
    """Enmascara tokens DuckDNS, query strings ?token=... y secretos antes de loguear o elevar errores."""
    txt = str(raw or "")
    tok = (secret_token or "").strip()
    if tok:
        txt = txt.replace(tok, "[REDACTED]")
        quoted_tok = urllib.parse.quote(tok, safe="")
        if quoted_tok:
            txt = txt.replace(quoted_tok, "[REDACTED]")
    txt = _TOKEN_QUERY_RE.sub(r"\1[REDACTED]", txt)
    extra = [tok] if tok else None
    return redact_secrets(txt, extra_secrets=extra)[:500]


def _validate_ipv4(raw_ip: str) -> str:
    cleaned = (raw_ip or "").strip()
    if not cleaned:
        raise ValueError("IP pública vacía.")
    addr = ipaddress.IPv4Address(cleaned)
    return str(addr)


def _fetch_public_ipv4_sync() -> str:
    headers = {"User-Agent": "HydroCompress-Bot/1.0"}
    last_err = ""
    for url in _PUBLIC_IP_PROVIDERS:
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                raw = resp.read(128).decode("utf-8", errors="replace").strip()
                ip_val = _validate_ipv4(raw)
                addr = ipaddress.IPv4Address(ip_val)
                if addr.is_private or addr.is_loopback or addr.is_unspecified:
                    raise ValueError(f"IP no pública devuelta por {url}: {ip_val}")
                return ip_val
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_err = f"{url}: {_sanitize_tls_text(str(exc))}"
            logger.debug("Proveedor de IP pública falló (%s): %s", url, last_err)
    raise RuntimeError(f"No se pudo detectar la IPv4 pública del servidor ({last_err or 'sin respuesta'}).")


def resolve_public_ipv4_sync(config: Any, direct_store: Any | None = None) -> str:
    """Obtiene la IPv4 pública usando WEBAPP_PUBLIC_IP, URL pública de /ls o consulta HTTPS."""
    explicit_ip = str(getattr(config, "webapp_public_ip", "") or "").strip()
    if explicit_ip:
        return _validate_ipv4(explicit_ip)

    base_url = str(getattr(config, "public_download_base_url", "") or "").strip()
    if base_url:
        host = str(urllib.parse.urlparse(base_url).hostname or "").strip()
        if host:
            try:
                return _validate_ipv4(host)
            except ValueError:
                pass

    detected_ds = str(getattr(direct_store, "detected_public_ip", "") or "").strip()
    if detected_ds:
        try:
            return _validate_ipv4(detected_ds)
        except ValueError:
            pass

    return _fetch_public_ipv4_sync()


def update_duckdns_record_sync(domain: str, token: str, ipv4: str) -> bool:
    """Actualiza el registro A en DuckDNS de forma segura sin exponer el token en logs ni errores."""
    clean_domain = normalize_duckdns_domain(domain)
    if not clean_domain:
        raise ValueError("WEBAPP_DUCKDNS_DOMAIN está vacío.")
    clean_token = (token or "").strip()
    if not clean_token or any(ch.isspace() for ch in clean_token):
        raise ValueError("WEBAPP_DUCKDNS_TOKEN es obligatorio y no debe contener espacios.")
    clean_ip = _validate_ipv4(ipv4)
    label = clean_domain.removesuffix(".duckdns.org")

    query = urllib.parse.urlencode({"domains": label, "token": clean_token, "ip": clean_ip})
    update_url = f"https://www.duckdns.org/update?{query}"
    req = urllib.request.Request(update_url, headers={"User-Agent": "HydroCompress-Bot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            status = int(getattr(resp, "status", 200))
            body = resp.read(256).decode("utf-8", errors="replace").strip()
    except (urllib.error.URLError, OSError) as exc:
        safe_msg = _sanitize_tls_text(str(exc), clean_token)
        raise RuntimeError(f"Error consultando API DuckDNS para {clean_domain}: {safe_msg}") from exc

    if status != 200:
        raise RuntimeError(f"API DuckDNS devolvió HTTP {status} para {clean_domain}.")
    first_line = body.splitlines()[0].strip().upper() if body else ""
    if first_line != "OK":
        safe_body = _sanitize_tls_text(body or "vacío", clean_token)
        raise RuntimeError(
            f"DuckDNS rechazó la actualización para {clean_domain} (respuesta={safe_body}; revisa subdominio y token)."
        )
    logger.info("DNS DuckDNS actualizado: %s -> %s", clean_domain, clean_ip)
    return True


def _lego_arch_suffix() -> str:
    machine = (platform.machine() or "").strip().lower()
    if machine in {"x86_64", "amd64"}:
        return "linux_amd64"
    if machine in {"aarch64", "arm64"}:
        return "linux_arm64"
    if machine in {"armv7l", "armhf"}:
        return "linux_arm"
    raise RuntimeError(f"Arquitectura no soportada para descarga automática de lego: {machine or 'desconocida'}")


def _resolve_latest_lego_tag_sync() -> str:
    headers = {"User-Agent": "HydroCompress-Bot/1.0"}
    req = urllib.request.Request(_LEGO_LATEST_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            final_url = str(getattr(resp, "geturl", lambda: "")() or "")
            match = _LEGO_TAG_RE.search(final_url)
            if match:
                return match.group(1)
    except (urllib.error.URLError, OSError) as exc:
        logger.debug("No se pudo resolver tag de lego por redirect: %s", _sanitize_tls_text(str(exc)))

    api_req = urllib.request.Request(
        _LEGO_LATEST_API_URL,
        headers={"User-Agent": "HydroCompress-Bot/1.0", "Accept": "application/vnd.github+json"},
    )
    try:
        with urllib.request.urlopen(api_req, timeout=20.0) as resp:
            payload = json.loads(resp.read(128 * 1024).decode("utf-8", errors="replace"))
            tag = str(payload.get("tag_name") or "").strip()
            if tag.startswith("v"):
                return tag
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"No se pudo determinar la última versión de lego en GitHub: {_sanitize_tls_text(str(exc))}") from exc

    raise RuntimeError("No se encontró tag_name válido al consultar releases de go-acme/lego.")


def _extract_lego_binary_from_tar(tar_path: Path, dest: Path) -> Path:
    """Extrae únicamente el binario regular 'lego' evitando traversal y symlinks."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_bin: str | None = None
    try:
        with tarfile.open(tar_path, "r:gz") as tf:
            target_member: tarfile.TarInfo | None = None
            for member in tf.getmembers():
                raw_name = str(member.name or "").replace("\\", "/")
                if raw_name.startswith("/") or ".." in Path(raw_name).parts:
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    continue
                if Path(raw_name).name == "lego":
                    target_member = member
                    break
            if target_member is None:
                raise RuntimeError("El archivo tar.gz de lego no contiene el ejecutable 'lego'.")
            extracted = tf.extractfile(target_member)
            if extracted is None:
                raise RuntimeError("No se pudo leer el binario 'lego' desde el paquete tar.gz.")
            with extracted, tempfile.NamedTemporaryFile(
                dir=str(dest.parent),
                prefix=".lego_bin_",
                suffix=".tmp",
                delete=False,
            ) as out_f:
                tmp_bin = out_f.name
                shutil.copyfileobj(extracted, out_f, length=64 * 1024)

        size = Path(tmp_bin).stat().st_size
        if size < 5 * 1024 * 1024:
            raise RuntimeError(f"El binario lego extraído parece incompleto ({size} bytes).")
        os.chmod(tmp_bin, 0o755)
        os.replace(tmp_bin, dest)
        tmp_bin = None
        return dest
    finally:
        if tmp_bin is not None:
            try:
                Path(tmp_bin).unlink(missing_ok=True)
            except OSError as rm_exc:
                logger.warning("No se pudo eliminar temporal de lego (%s): %s", tmp_bin, rm_exc)


def _download_lego_sync(dest: Path) -> Path:
    if platform.system().lower() != "linux":
        raise RuntimeError("La descarga automática de lego solo está configurada para Linux.")
    arch = _lego_arch_suffix()
    tag = _resolve_latest_lego_tag_sync()
    url = _LEGO_DOWNLOAD_TEMPLATE.format(tag=tag, arch=arch)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_tar: str | None = None
    req = urllib.request.Request(url, headers={"User-Agent": "HydroCompress-Bot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT_SEC) as resp:
            status = int(getattr(resp, "status", 200))
            if status != 200:
                raise RuntimeError(f"Descarga de lego devolvió HTTP {status}")
            with tempfile.NamedTemporaryFile(
                dir=str(dest.parent),
                prefix=".lego_pkg_",
                suffix=".tar.gz.tmp",
                delete=False,
            ) as tmp_f:
                tmp_tar = tmp_f.name
                shutil.copyfileobj(resp, tmp_f, length=64 * 1024)
        tar_size = Path(tmp_tar).stat().st_size
        if tar_size < 1024 * 1024:
            raise RuntimeError(f"Paquete tar.gz de lego incompleto ({tar_size} bytes).")
        return _extract_lego_binary_from_tar(Path(tmp_tar), dest)
    except (urllib.error.URLError, tarfile.TarError, OSError, RuntimeError) as exc:
        logger.warning("Fallo descargando lego (%s): %s", tag, _sanitize_tls_text(str(exc)))
        raise
    finally:
        if tmp_tar is not None:
            try:
                Path(tmp_tar).unlink(missing_ok=True)
            except OSError as rm_exc:
                logger.warning("No se pudo eliminar tar temporal de lego (%s): %s", tmp_tar, rm_exc)


def build_ssl_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    """Construye un ssl.SSLContext TLS >= 1.2 validando la cadena fullchain y clave privada."""
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx


def inspect_certificate_sync(
    cert_path: Path,
    key_path: Path,
    *,
    domain: str = "",
    min_remaining_days: int = _DEFAULT_RENEW_DAYS,
) -> tuple[bool, int | None, str]:
    """Verifica existencia, pareja cert/key válida, dominio y días restantes antes de expirar."""
    if not cert_path.exists() or cert_path.is_symlink() or not cert_path.is_file():
        return False, None, "certificado_no_encontrado"
    if not key_path.exists() or key_path.is_symlink() or not key_path.is_file():
        return False, None, "clave_privada_no_encontrada"

    try:
        build_ssl_context(cert_path, key_path)
    except (ssl.SSLError, OSError) as exc:
        return False, None, f"par_tls_invalido: {exc}"

    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        return True, None, "sin_openssl_cli_solo_ssl_context"

    try:
        proc = subprocess.run(
            [openssl_bin, "x509", "-in", str(cert_path), "-noout", "-enddate", "-ext", "subjectAltName", "-subject"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, None, f"error_inspeccionando_certificado: {exc}"

    if proc.returncode != 0:
        err_out = _sanitize_tls_text(proc.stderr or proc.stdout)
        return False, None, f"certificado_x509_invalido: {err_out or proc.returncode}"

    output = proc.stdout or ""
    match = _NOT_AFTER_RE.search(output)
    if not match:
        return False, None, "sin_fecha_notAfter"

    raw_date = match.group(1).strip()
    try:
        not_after = datetime.strptime(raw_date, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            not_after = datetime.strptime(raw_date, "%b %d %H:%M:%S %Y GMT").replace(tzinfo=timezone.utc)
        except ValueError as exc:
            return False, None, f"fecha_notAfter_no_parseable: {exc}"

    remaining_days = int((not_after - datetime.now(timezone.utc)).total_seconds() // 86400)
    clean_domain = (domain or "").strip().lower()
    if clean_domain and clean_domain not in output.lower():
        return False, remaining_days, f"dominio_no_coincide ({clean_domain})"
    if remaining_days < int(min_remaining_days):
        return False, remaining_days, f"proximo_a_expirar ({remaining_days}d)"
    return True, remaining_days, "ok"


def _detect_lego_major_version_sync(lego_bin: Path) -> int:
    try:
        proc = subprocess.run(
            [str(lego_bin), "--version"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        out = f"{proc.stdout or ''} {proc.stderr or ''}"
        match = _LEGO_VERSION_RE.search(out)
        if match:
            return int(match.group(1))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.debug("No se pudo detectar versión de lego (%s); asumiendo v5.", exc)
    return 5


class WebAppTLSManager:
    """Administra DuckDNS dinámico, emisión/renovación ACME DNS-01 con lego y bucle de mantenimiento."""

    def __init__(
        self,
        config: Any,
        *,
        min_renew_days: int = _DEFAULT_RENEW_DAYS,
        maintenance_interval_sec: float = _DEFAULT_MAINTENANCE_INTERVAL_SEC,
    ) -> None:
        self.config = config
        self.min_renew_days = max(1, int(min_renew_days))
        self.maintenance_interval_sec = max(60.0, float(maintenance_interval_sec))
        self._public_url: str = ""
        self._last_ipv4: str = ""
        self._last_error: str = ""
        self._cert_path: Path | None = None
        self._key_path: Path | None = None
        self._maintenance_task: asyncio.Task[None] | None = None
        self._stopping = False

    @property
    def public_url(self) -> str:
        return self._public_url

    @property
    def last_ipv4(self) -> str:
        return self._last_ipv4

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def cert_path(self) -> Path | None:
        return self._cert_path

    @property
    def key_path(self) -> Path | None:
        return self._key_path

    def _tls_storage_dir(self) -> Path:
        data_dir = Path(getattr(self.config, "data_dir", Path("./data"))).resolve()
        staging = bool(getattr(self.config, "webapp_acme_staging", False))
        folder = "webapp_tls_staging" if staging else "webapp_tls"
        return data_dir / folder

    def _resolve_existing_lego(self) -> Path | None:
        custom = str(getattr(self.config, "webapp_lego_bin", "") or "").strip()
        if custom:
            cand = Path(custom).expanduser()
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand
        bin_dir = Path(getattr(self.config, "bin_dir", Path("./bin")))
        local_bin = bin_dir / "lego"
        if local_bin.is_file():
            if not os.access(local_bin, os.X_OK):
                try:
                    os.chmod(local_bin, 0o755)
                except OSError as exc:
                    logger.warning("No se pudo dar permiso de ejecución a %s: %s", local_bin, exc)
            if os.access(local_bin, os.X_OK):
                return local_bin
        found = shutil.which("lego")
        return Path(found) if found else None

    async def ensure_lego_binary(self) -> Path:
        existing = self._resolve_existing_lego()
        if existing is not None:
            return existing
        bin_dir = Path(getattr(self.config, "bin_dir", Path("./bin")))
        dest = bin_dir / "lego"
        logger.info("Descargando cliente ACME lego en %s (sin root)...", dest)
        return await asyncio.to_thread(_download_lego_sync, dest)

    def _build_lego_args(
        self,
        *,
        major_version: int,
        tls_dir: Path,
        email: str,
        domain: str,
        is_renewal: bool,
        staging: bool,
    ) -> list[str]:
        common_flags = [
            "--path",
            str(tls_dir),
            "--accept-tos",
            "--email",
            email,
            "--dns",
            "duckdns",
            "--domains",
            domain,
        ]
        if staging:
            common_flags.extend(["--server", _LETSENCRYPT_STAGING_URL])
        if major_version <= 4:
            if is_renewal:
                return [*common_flags, "renew", "--days", str(self.min_renew_days)]
            return [*common_flags, "run"]
        cmd = ["run", *common_flags]
        if is_renewal:
            cmd.append("--renew-force")
        return cmd

    async def _run_lego(
        self,
        lego_bin: Path,
        *,
        tls_dir: Path,
        domain: str,
        token: str,
        email: str,
        is_renewal: bool,
        staging: bool,
    ) -> None:
        major_version = await asyncio.to_thread(_detect_lego_major_version_sync, lego_bin)
        args = self._build_lego_args(
            major_version=major_version,
            tls_dir=tls_dir,
            email=email,
            domain=domain,
            is_renewal=is_renewal,
            staging=staging,
        )
        env = dict(os.environ)
        env["DUCKDNS_TOKEN"] = token
        env.setdefault("DUCKDNS_PROPAGATION_TIMEOUT", "120")
        env.setdefault("DUCKDNS_POLLING_INTERVAL", "5")

        logger.info(
            "%s certificado Let's Encrypt (DNS-01 DuckDNS) para %s%s...",
            "Renovando" if is_renewal else "Solicitando",
            domain,
            " [STAGING]" if staging else "",
        )
        proc = await asyncio.create_subprocess_exec(
            str(lego_bin),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        try:
            raw_out, _ = await asyncio.wait_for(proc.communicate(), timeout=_LEGO_RUN_TIMEOUT_SEC)
        except asyncio.TimeoutError as exc:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            except OSError as kill_exc:
                logger.warning("Error terminando lego tras timeout: %s", kill_exc)
            raise RuntimeError(f"lego excedió {_LEGO_RUN_TIMEOUT_SEC:.0f}s esperando validación DNS-01.") from exc

        output_txt = _sanitize_tls_text(raw_out.decode("utf-8", errors="replace"), token)
        if proc.returncode != 0:
            tail = " | ".join(line.strip() for line in output_txt.splitlines() if line.strip())[-380:]
            raise RuntimeError(f"lego falló con código {proc.returncode}: {tail or 'sin detalle'}")

    async def ensure_certificate(self, domain: str, *, force_check: bool = True) -> tuple[Path, Path, bool]:
        """Devuelve (cert_path, key_path, was_updated) emitiendo o renovando solo cuando hace falta."""
        custom_cert = str(getattr(self.config, "webapp_cert_path", "") or "").strip()
        custom_key = str(getattr(self.config, "webapp_key_path", "") or "").strip()
        if custom_cert or custom_key:
            if not (custom_cert and custom_key):
                raise ValueError("Si usas certificado manual debes definir tanto WEBAPP_CERT_PATH como WEBAPP_KEY_PATH.")
            c_path = Path(custom_cert).expanduser().resolve()
            k_path = Path(custom_key).expanduser().resolve()
            valid, days_left, reason = await asyncio.to_thread(
                inspect_certificate_sync,
                c_path,
                k_path,
                domain=domain,
                min_remaining_days=1,
            )
            if not valid:
                raise RuntimeError(f"Certificado manual inválido ({reason}).")
            logger.info("Certificado TLS manual verificado para %s (días restantes=%s).", domain, days_left)
            return c_path, k_path, False

        tls_dir = self._tls_storage_dir()
        tls_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(tls_dir, 0o700)
        except OSError as chmod_exc:
            logger.warning("No se pudieron ajustar permisos 0700 en %s: %s", tls_dir, chmod_exc)

        cert_path = tls_dir / "certificates" / f"{domain}.crt"
        key_path = tls_dir / "certificates" / f"{domain}.key"

        if force_check:
            valid, days_left, reason = await asyncio.to_thread(
                inspect_certificate_sync,
                cert_path,
                key_path,
                domain=domain,
                min_remaining_days=self.min_renew_days,
            )
            if valid:
                logger.info(
                    "Certificado Let's Encrypt existente reutilizado para %s (días restantes=%s).",
                    domain,
                    days_left if days_left is not None else "desconocidos",
                )
                return cert_path, key_path, False
            logger.info("Certificado TLS para %s requiere emisión/renovación (%s).", domain, reason)

        token = str(getattr(self.config, "webapp_duckdns_token", "") or "").strip()
        if not token:
            raise ValueError("WEBAPP_DUCKDNS_TOKEN es obligatorio para emitir certificado Let's Encrypt DNS-01.")
        email = str(getattr(self.config, "webapp_acme_email", "") or "").strip()
        if not email or "@" not in email or any(ch.isspace() for ch in email):
            raise ValueError("WEBAPP_ACME_EMAIL debe ser un correo válido para registrar cuenta ACME en Let's Encrypt.")

        is_renewal = cert_path.is_file() and key_path.is_file()
        lego_bin = await self.ensure_lego_binary()
        await self._run_lego(
            lego_bin,
            tls_dir=tls_dir,
            domain=domain,
            token=token,
            email=email,
            is_renewal=is_renewal,
            staging=bool(getattr(self.config, "webapp_acme_staging", False)),
        )

        if not cert_path.is_file() or not key_path.is_file():
            raise RuntimeError(f"lego terminó pero no generó {cert_path.name} / {key_path.name}.")
        try:
            os.chmod(key_path, 0o600)
        except OSError as chmod_exc:
            logger.warning("No se pudo fijar permiso 0600 en clave TLS (%s): %s", key_path.name, chmod_exc)

        valid_after, days_after, reason_after = await asyncio.to_thread(
            inspect_certificate_sync,
            cert_path,
            key_path,
            domain=domain,
            min_remaining_days=1,
        )
        if not valid_after:
            raise RuntimeError(f"El certificado generado por lego no superó validación: {reason_after}")
        logger.info("Certificado Let's Encrypt listo para %s (validez=%s días).", domain, days_after)
        return cert_path, key_path, True

    async def prepare(self, direct_store: Any | None = None) -> tuple[str, ssl.SSLContext]:
        """Actualiza DuckDNS, asegura certificado válido y construye (webapp_url, ssl.SSLContext)."""
        port = int(getattr(self.config, "webapp_port", 0) or 0)
        if not (1 <= port <= 65535):
            raise ValueError(f"WEBAPP_PORT inválido para HTTPS directo: {port}. Configura ej. WEBAPP_PORT=30035.")

        raw_domain = str(getattr(self.config, "webapp_duckdns_domain", "") or "").strip()
        domain = normalize_duckdns_domain(raw_domain)
        if not domain:
            raise ValueError("WEBAPP_DUCKDNS_DOMAIN es obligatorio cuando WEBAPP_TLS_ENABLED=1.")

        token = str(getattr(self.config, "webapp_duckdns_token", "") or "").strip()
        has_custom_certs = bool(
            str(getattr(self.config, "webapp_cert_path", "") or "").strip()
            and str(getattr(self.config, "webapp_key_path", "") or "").strip()
        )
        if token:
            ipv4 = await asyncio.to_thread(resolve_public_ipv4_sync, self.config, direct_store)
            await asyncio.to_thread(update_duckdns_record_sync, domain, token, ipv4)
            self._last_ipv4 = ipv4
        elif not has_custom_certs:
            raise ValueError("WEBAPP_DUCKDNS_TOKEN es obligatorio cuando WEBAPP_TLS_ENABLED=1.")

        cert_path, key_path, _ = await self.ensure_certificate(domain)
        ssl_ctx = await asyncio.to_thread(build_ssl_context, cert_path, key_path)
        self._cert_path = cert_path
        self._key_path = key_path

        host_port = f"{domain}:{port}" if port != 443 else domain
        target_url = normalize_webapp_url(f"https://{host_port}/webapp")
        self._public_url = target_url
        self._last_error = ""
        return target_url, ssl_ctx

    def start_maintenance_loop(
        self,
        *,
        direct_store: Any | None = None,
        on_ssl_reloaded: Callable[[ssl.SSLContext], Awaitable[None]] | None = None,
    ) -> None:
        """Lanza tarea en segundo plano para mantener DuckDNS al día y renovar certificado antes de caducar."""
        if self._maintenance_task is not None and not self._maintenance_task.done():
            return
        self._stopping = False
        self._maintenance_task = asyncio.create_task(
            self._maintenance_loop(direct_store=direct_store, on_ssl_reloaded=on_ssl_reloaded)
        )

    async def _maintenance_loop(
        self,
        *,
        direct_store: Any | None = None,
        on_ssl_reloaded: Callable[[ssl.SSLContext], Awaitable[None]] | None = None,
    ) -> None:
        while not self._stopping:
            await asyncio.sleep(self.maintenance_interval_sec)
            if self._stopping:
                break
            domain = normalize_duckdns_domain(str(getattr(self.config, "webapp_duckdns_domain", "") or ""))
            token = str(getattr(self.config, "webapp_duckdns_token", "") or "").strip()
            if domain and token:
                try:
                    ipv4 = await asyncio.to_thread(resolve_public_ipv4_sync, self.config, direct_store)
                    if ipv4 != self._last_ipv4:
                        await asyncio.to_thread(update_duckdns_record_sync, domain, token, ipv4)
                        self._last_ipv4 = ipv4
                except Exception as exc:
                    self._last_error = _sanitize_tls_text(str(exc), token)
                    logger.warning("Fallo en verificación periódica de IP DuckDNS: %s", self._last_error)

            if domain:
                try:
                    cert_path, key_path, updated = await self.ensure_certificate(domain)
                    if updated:
                        new_ctx = await asyncio.to_thread(build_ssl_context, cert_path, key_path)
                        self._cert_path = cert_path
                        self._key_path = key_path
                        if on_ssl_reloaded is not None:
                            await on_ssl_reloaded(new_ctx)
                except Exception as exc:
                    self._last_error = _sanitize_tls_text(str(exc), token)
                    logger.warning("Fallo en mantenimiento periódico de certificado TLS: %s", self._last_error)

    async def stop(self) -> None:
        self._stopping = True
        task = self._maintenance_task
        self._maintenance_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Error cerrando bucle de mantenimiento TLS: %s", exc)


_ENV_KEY_RE = re.compile(r"^[A-Z0-9_]+$")
_ENV_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def mask_secret_preview(secret: str) -> str:
    """Enmascara tokens mostrando solo un prefijo/sufijo mínimo sin exponer la credencial."""
    clean = (secret or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "****"
    return f"{clean[:4]}****{clean[-4:]}"


def resolve_env_file_path(config: Any | None = None) -> Path:
    """Localiza el archivo .env activo del bot sin usar rutas fuera del workspace."""
    candidates: list[Path] = []
    if config is not None and getattr(config, "base_dir", None):
        base_dir = Path(getattr(config, "base_dir")).resolve()
        candidates.append(base_dir / ".env")
        candidates.append(base_dir.parent / ".env")
    candidates.append(Path.cwd().resolve() / ".env")
    for cand in candidates:
        try:
            if cand.exists() and not cand.is_symlink() and cand.is_file():
                return cand
        except OSError as exc:
            logger.warning("No se pudo inspeccionar candidato .env (%s): %s", cand, exc)
    return candidates[0] if candidates else Path(".env").resolve()


def _format_env_value(value: str) -> str:
    raw = str(value if value is not None else "")
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError("El valor para .env no puede contener saltos de línea ni bytes nulos.")
    if any(ch.isspace() for ch in raw):
        escaped = raw.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return raw


def upsert_env_vars_sync(env_path: Path, updates: dict[str, str]) -> Path:
    """Actualiza claves en .env de forma atómica preservando comentarios y el resto de variables."""
    clean_updates: dict[str, str] = {}
    for key, val in updates.items():
        clean_k = str(key or "").strip()
        if not _ENV_KEY_RE.fullmatch(clean_k):
            raise ValueError(f"Nombre de variable .env inválido: {clean_k!r}")
        clean_updates[clean_k] = _format_env_value(str(val if val is not None else ""))

    target = Path(env_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_lines: list[str] = []
    if target.exists():
        if target.is_symlink():
            raise PermissionError("El archivo .env no puede ser un enlace simbólico.")
        existing_lines = target.read_text(encoding="utf-8").splitlines()

    seen: set[str] = set()
    new_lines: list[str] = []
    for line in existing_lines:
        m = _ENV_ASSIGN_RE.match(line)
        if m and m.group(1) in clean_updates:
            k = m.group(1)
            if k not in seen:
                new_lines.append(f"{k}={clean_updates[k]}")
                seen.add(k)
            continue
        new_lines.append(line)

    for k, formatted_v in clean_updates.items():
        if k not in seen:
            new_lines.append(f"{k}={formatted_v}")
            seen.add(k)

    payload = "\n".join(new_lines) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=".env_tmp_",
            suffix=".tmp",
            delete=False,
        ) as fp:
            tmp_path = fp.name
            fp.write(payload)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError as exc:
            logger.warning("No se pudo aplicar permiso 0600 temporal a .env: %s", exc)
        os.replace(tmp_path, target)
        tmp_path = None
        return target
    finally:
        if tmp_path is not None:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError as rm_exc:
                logger.warning("No se pudo limpiar temporal .env (%s): %s", tmp_path, rm_exc)


def resolve_isolated_webapp_port(config: Any) -> int:
    """Devuelve WEBAPP_PORT válido garantizando no chocar jamás con el puerto de /ls."""
    protected: set[int] = set()
    dl_port = int(getattr(config, "direct_link_port", 0) or 0)
    if dl_port > 0:
        protected.add(dl_port)
    env_srv_port = os.getenv("SERVER_PORT", "").strip()
    if env_srv_port.isdigit():
        protected.add(int(env_srv_port))

    cur_port = int(getattr(config, "webapp_port", 0) or 0)
    if 1 <= cur_port <= 65535 and cur_port not in protected:
        return cur_port
    for cand in (30035, 30036, 30037, 8443):
        if cand not in protected:
            return cand
    return 30035


def test_duckdns_dns_sync(domain: str) -> tuple[bool, str]:
    """Comprueba resolución DNS IPv4 del subdominio DuckDNS."""
    clean_domain = normalize_duckdns_domain(domain)
    if not clean_domain:
        return False, "dominio vacío"
    try:
        infos = socket.getaddrinfo(clean_domain, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
        ips = sorted({str(item[4][0]) for item in infos if item and item[4]})
        if not ips:
            return False, "sin registros A IPv4"
        return True, ", ".join(ips[:4])
    except (OSError, ValueError) as exc:
        return False, _sanitize_tls_text(str(exc))


def test_https_health_sync(domain: str, port: int, *, timeout_sec: float = 8.0) -> tuple[bool, str]:
    """Comprueba si https://<dominio>:<puerto>/health responde desde Internet con TLS válido."""
    clean_domain = normalize_duckdns_domain(domain)
    if not clean_domain:
        return False, "dominio vacío"
    p = int(port or 0)
    if not (1 <= p <= 65535):
        return False, "puerto inválido"
    host_port = clean_domain if p == 443 else f"{clean_domain}:{p}"
    url = f"https://{host_port}/health"
    req = urllib.request.Request(url, headers={"User-Agent": "HydroCompress-Probe/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            status = int(getattr(resp, "status", 200))
            return status < 400, f"HTTP {status}"
    except (urllib.error.URLError, ssl.SSLError, OSError) as exc:
        return False, _sanitize_tls_text(str(exc))


def inspect_webapp_env_preflight(config: Any) -> dict[str, Any]:
    """Diagnostica configuración de Mini App, DuckDNS TLS y build dist sin exponer secretos."""
    from core.webapp_static import resolve_webapp_dist_dir

    webapp_enabled = bool(getattr(config, "webapp_enabled", False))
    webapp_port = int(getattr(config, "webapp_port", 0) or 0)
    direct_link_port = int(getattr(config, "direct_link_port", 0) or 0)
    port_conflict = webapp_port > 0 and direct_link_port > 0 and webapp_port == direct_link_port
    tls_enabled = bool(getattr(config, "webapp_tls_enabled", False))
    cloudflared_enabled = bool(getattr(config, "webapp_cloudflared_enabled", False))

    raw_domain = str(getattr(config, "webapp_duckdns_domain", "") or "").strip()
    domain_err = ""
    try:
        duckdns_domain = normalize_duckdns_domain(raw_domain)
    except ValueError as exc:
        duckdns_domain = ""
        domain_err = str(exc)

    token = str(getattr(config, "webapp_duckdns_token", "") or "").strip()
    email = str(getattr(config, "webapp_acme_email", "") or "").strip()
    cert_path_raw = str(getattr(config, "webapp_cert_path", "") or "").strip()
    key_path_raw = str(getattr(config, "webapp_key_path", "") or "").strip()
    has_custom_certs = bool(cert_path_raw and key_path_raw)
    webapp_url = str(getattr(config, "webapp_url", "") or "").strip()
    dist_dir = resolve_webapp_dist_dir(config)
    dist_ready = dist_dir is not None

    cert_valid = False
    cert_days_left: int | None = None
    cert_reason = "no_verificado"
    if tls_enabled and duckdns_domain:
        if has_custom_certs:
            c_path = Path(cert_path_raw).expanduser()
            k_path = Path(key_path_raw).expanduser()
        else:
            data_dir = Path(getattr(config, "data_dir", Path("./data"))).resolve()
            folder = "webapp_tls_staging" if bool(getattr(config, "webapp_acme_staging", False)) else "webapp_tls"
            c_path = data_dir / folder / "certificates" / f"{duckdns_domain}.crt"
            k_path = data_dir / folder / "certificates" / f"{duckdns_domain}.key"
        cert_valid, cert_days_left, cert_reason = inspect_certificate_sync(
            c_path,
            k_path,
            domain=duckdns_domain,
            min_remaining_days=1,
        )

    issues: list[str] = []
    if not webapp_enabled:
        mode = "disabled"
    elif tls_enabled:
        mode = "tls_direct"
    elif cloudflared_enabled:
        mode = "tunnel"
    elif webapp_url:
        mode = "custom_https"
    else:
        mode = "incomplete"

    if webapp_enabled:
        if port_conflict:
            issues.append(f"WEBAPP_PORT ({webapp_port}) choca con el puerto de /ls ({direct_link_port}); usa 30035.")
        if tls_enabled:
            if webapp_port <= 0:
                issues.append("Falta WEBAPP_PORT (usa 30035 separado de /ls).")
            if not duckdns_domain:
                issues.append(domain_err or "Falta WEBAPP_DUCKDNS_DOMAIN (<subdominio>.duckdns.org).")
            if not token and not has_custom_certs:
                issues.append("Falta WEBAPP_DUCKDNS_TOKEN en .env.")
            if not has_custom_certs and (not email or "@" not in email or any(ch.isspace() for ch in email)):
                issues.append("Falta WEBAPP_ACME_EMAIL válido para Let's Encrypt.")
            if cloudflared_enabled:
                issues.append("WEBAPP_CLOUDFLARED_ENABLED=1 sigue en .env aunque TLS directo tiene prioridad; ponlo en 0.")
        elif cloudflared_enabled:
            issues.append(
                "WEBAPP_CLOUDFLARED_ENABLED=1 usa Quick Tunnel (trycloudflare.com puede dar NXDOMAIN); "
                "cambia a DuckDNS TLS con /setduckdns <dominio> <token> <email>."
            )
        elif not webapp_url:
            issues.append("WEBAPP_URL vacío y ni TLS DuckDNS ni túnel están activos; usa /setduckdns.")

        if not dist_ready:
            issues.append("No se encontró dist/index.html compilado para servir el frontend /webapp.")

    return {
        "webapp_enabled": webapp_enabled,
        "mode": mode,
        "webapp_port": webapp_port,
        "direct_link_port": direct_link_port,
        "port_conflict": port_conflict,
        "tls_enabled": tls_enabled,
        "cloudflared_enabled": cloudflared_enabled,
        "duckdns_domain": duckdns_domain,
        "has_duckdns_token": bool(token),
        "duckdns_token_masked": mask_secret_preview(token),
        "acme_email": email,
        "has_custom_certs": has_custom_certs,
        "webapp_url": webapp_url,
        "dist_ready": dist_ready,
        "dist_dir": str(dist_dir) if dist_dir else "",
        "cert_valid": cert_valid,
        "cert_days_left": cert_days_left,
        "cert_reason": cert_reason,
        "issues": issues,
    }


async def activate_duckdns_tls_runtime(
    config: Any,
    *,
    raw_domain: str,
    token: str,
    email: str,
    explicit_ip: str = "",
    direct_store: Any | None = None,
    webapp_api: Any | None = None,
    webapp_tls: Any | None = None,
    webapp_tunnel: Any | None = None,
    app: Any | None = None,
    db: Any | None = None,
    queue_mgr: Any | None = None,
    module_auditor: Any | None = None,
    self_healer: Any | None = None,
    user_session: Any | None = None,
    on_restart_requested: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Valida DuckDNS, actualiza .env de forma atómica, activa TLS en 30035 y refresca el menú sin tocar /ls."""
    domain = normalize_duckdns_domain(raw_domain)
    if not domain:
        raise ValueError("Debes indicar un subdominio DuckDNS válido (ej. mi-bot.duckdns.org).")
    clean_token = (token or "").strip()
    if not clean_token or len(clean_token) < 8 or any(ch.isspace() for ch in clean_token):
        raise ValueError("El token de DuckDNS es inválido (no debe tener espacios ni menos de 8 caracteres).")
    clean_email = (email or "").strip()
    if not clean_email or "@" not in clean_email or any(ch.isspace() for ch in clean_email):
        raise ValueError("Debes indicar un correo válido para Let's Encrypt (ej. tu@correo.com).")

    if explicit_ip.strip():
        ipv4 = _validate_ipv4(explicit_ip.strip())
    else:
        ipv4 = await asyncio.to_thread(resolve_public_ipv4_sync, config, direct_store)

    await asyncio.to_thread(update_duckdns_record_sync, domain, clean_token, ipv4)

    target_port = resolve_isolated_webapp_port(config)
    host_port = domain if target_port == 443 else f"{domain}:{target_port}"
    target_url = normalize_webapp_url(f"https://{host_port}/webapp")

    config.webapp_enabled = True
    config.webapp_tls_enabled = True
    config.webapp_cloudflared_enabled = False
    config.webapp_host = "0.0.0.0"
    config.webapp_port = target_port
    config.webapp_duckdns_domain = domain
    config.webapp_duckdns_token = clean_token
    config.webapp_acme_email = clean_email
    config.webapp_url = target_url
    if explicit_ip.strip():
        config.webapp_public_ip = ipv4

    env_updates = {
        "WEBAPP_ENABLED": "1",
        "WEBAPP_TLS_ENABLED": "1",
        "WEBAPP_CLOUDFLARED_ENABLED": "0",
        "WEBAPP_HOST": "0.0.0.0",
        "WEBAPP_PORT": str(target_port),
        "WEBAPP_DUCKDNS_DOMAIN": domain,
        "WEBAPP_DUCKDNS_TOKEN": clean_token,
        "WEBAPP_ACME_EMAIL": clean_email,
        "WEBAPP_URL": target_url,
    }
    if explicit_ip.strip():
        env_updates["WEBAPP_PUBLIC_IP"] = ipv4

    env_path = resolve_env_file_path(config)
    await asyncio.to_thread(upsert_env_vars_sync, env_path, env_updates)
    for k, v in env_updates.items():
        os.environ[k] = v

    if webapp_tunnel is not None:
        try:
            await webapp_tunnel.stop()
        except Exception as stop_exc:
            logger.warning("No se pudo detener cloudflared previo al cambiar a DuckDNS TLS: %s", stop_exc)

    if webapp_tls is not None:
        try:
            await webapp_tls.stop()
        except Exception as stop_exc:
            logger.warning("No se pudo detener gestor TLS previo: %s", stop_exc)

    if webapp_api is None:
        from core.webapp_api import WebAppAPI

        webapp_api = WebAppAPI(
            config,
            db=db,
            queue_mgr=queue_mgr,
            direct_store=direct_store,
            module_auditor=module_auditor,
            self_healer=self_healer,
            user_session=user_session,
            on_restart_requested=on_restart_requested,
        )

    new_tls = WebAppTLSManager(config)
    resolved_url, ssl_ctx = await new_tls.prepare(direct_store=direct_store)
    webapp_api.set_allowed_origin(resolved_url)
    server_ok = await webapp_api.reload_standalone_ssl("0.0.0.0", target_port, ssl_ctx)
    server_err = "" if server_ok else (webapp_api.standalone_error or f"No se pudo abrir 0.0.0.0:{target_port}")

    if server_ok:
        async def _on_reloaded(fresh_ctx: ssl.SSLContext) -> None:
            await webapp_api.reload_standalone_ssl("0.0.0.0", target_port, fresh_ctx)

        new_tls.start_maintenance_loop(direct_store=direct_store, on_ssl_reloaded=_on_reloaded)

    menu_ok = False
    menu_reason = "sin_cliente"
    if app is not None:
        try:
            from core.webapp_telegram import sync_telegram_menu_button

            menu_ok, menu_reason = await sync_telegram_menu_button(app, config)
        except Exception as menu_exc:
            menu_ok = False
            menu_reason = _sanitize_tls_text(str(menu_exc), clean_token)

    ext_ok = False
    ext_detail = "servidor_local_no_iniciado"
    if server_ok:
        ext_ok, ext_detail = await asyncio.to_thread(test_https_health_sync, domain, target_port, timeout_sec=6.0)

    return {
        "ok": bool(server_ok),
        "webapp_url": resolved_url,
        "domain": domain,
        "ipv4": ipv4,
        "port": target_port,
        "direct_link_port": int(getattr(config, "direct_link_port", 0) or 0),
        "token_masked": mask_secret_preview(clean_token),
        "env_path": str(env_path),
        "server_ok": bool(server_ok),
        "server_error": server_err,
        "menu_ok": bool(menu_ok),
        "menu_reason": menu_reason,
        "external_ok": bool(ext_ok),
        "external_detail": ext_detail,
        "webapp_api": webapp_api,
        "webapp_tls": new_tls,
    }


async def disable_duckdns_tls_runtime(
    config: Any,
    *,
    webapp_tls: Any | None = None,
    webapp_api: Any | None = None,
) -> Path:
    """Desactiva TLS DuckDNS en .env y detiene solo el mantenimiento TLS sin tocar /ls."""
    config.webapp_tls_enabled = False
    env_path = resolve_env_file_path(config)
    await asyncio.to_thread(upsert_env_vars_sync, env_path, {"WEBAPP_TLS_ENABLED": "0"})
    os.environ["WEBAPP_TLS_ENABLED"] = "0"
    if webapp_tls is not None:
        try:
            await webapp_tls.stop()
        except Exception as exc:
            logger.warning("No se pudo detener WebAppTLSManager al desactivar: %s", exc)
    if webapp_api is not None:
        try:
            await webapp_api.stop_standalone_server()
        except Exception as exc:
            logger.warning("No se pudo detener servidor aislado Mini App al desactivar TLS: %s", exc)
    return env_path


async def run_webapp_tls_diagnostics(config: Any, *, webapp_api: Any | None = None) -> dict[str, Any]:
    """Ejecuta comprobación integral de .env, DNS DuckDNS, certificado y endpoint HTTPS."""
    preflight = await asyncio.to_thread(inspect_webapp_env_preflight, config)
    domain = str(preflight.get("duckdns_domain") or "")
    port = int(preflight.get("webapp_port") or 0)

    dns_ok = False
    dns_detail = "sin_dominio"
    if domain:
        dns_ok, dns_detail = await asyncio.to_thread(test_duckdns_dns_sync, domain)

    ext_ok = False
    ext_detail = "no_probado"
    if domain and port > 0 and bool(preflight.get("tls_enabled")):
        ext_ok, ext_detail = await asyncio.to_thread(test_https_health_sync, domain, port, timeout_sec=6.0)

    listening_port = int(getattr(webapp_api, "standalone_port", 0) or 0) if webapp_api is not None else 0
    return {
        "preflight": preflight,
        "dns_ok": dns_ok,
        "dns_detail": dns_detail,
        "external_ok": ext_ok,
        "external_detail": ext_detail,
        "listening_port": listening_port,
        "env_path": str(resolve_env_file_path(config)),
    }
