"""Cliente ligero y seguro de diagnóstico e incidentes (solo biblioteca estándar).

Diseñado para funcionar tanto dentro de ``supervisor.py`` (sin dependencias
externas) como dentro de ``bot.py`` (``SelfHealingSupervisor``, ``QueueManager`` y
la API de solo lectura/diagnósticos).

Garantías de seguridad:
- Redacta automáticamente tokens, API_HASH, sesiones de Telegram, contraseñas,
  proxies con credenciales, teléfonos y correos antes de guardar o transmitir.
- Nunca bloquea el bucle principal ni el supervisor ante fallos de red.
- Deduplica errores repetidos por huella dentro de una ventana configurable.
- Rechaza cualquier intento de enviar código Python, comandos o edición remota
  de archivos en los diagnósticos entrantes.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import platform
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_STDLIB_LOGGER = logging.getLogger("hydrocompress.incident_reporter")

_SENSITIVE_ENV_KEYS = (
    "BOT_TOKEN",
    "API_HASH",
    "USER_SESSION_STRING",
    "GOFILE_TOKEN",
    "AGENT_AUTH_SECRET",
    "WEB_PROXY_POOL",
    "WEB_PROXY",
    "HYDROCOMPRESS_SECRET",
    "WEBAPP_DUCKDNS_TOKEN",
    "DUCKDNS_TOKEN",
    "WEBAPP_CLOUDFLARED_TOKEN",
    "TUNNEL_TOKEN",
    "ELTOQUE_API_TOKEN",
)

_SENSITIVE_DICT_KEYS = frozenset(
    {
        "bot_token",
        "api_hash",
        "api_id",
        "user_session_string",
        "session_string",
        "session",
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "gofile_token",
        "auth_secret",
        "agent_auth_secret",
        "authorization",
        "cookie",
        "cookies",
        "phone",
        "phone_number",
        "telefono",
        "web_proxy",
        "web_proxy_pool",
        "webapp_duckdns_token",
        "duckdns_token",
        "webapp_cloudflared_token",
        "tunnel_token",
        "eltoque_api_token",
    }
)

_TELEGRAM_BOT_TOKEN_RE = re.compile(r"\b\d{6,14}:[A-Za-z0-9_-]{20,}\b")
_PROXY_CREDS_RE = re.compile(
    r"((?:https?|socks5h?|socks4)://)([^\s:@/]{1,128}):([^\s@/]{1,256})@",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(API_HASH|BOT_TOKEN|USER_SESSION_STRING|GOFILE_TOKEN|AGENT_AUTH_SECRET|"
    r"WEBAPP_DUCKDNS_TOKEN|DUCKDNS_TOKEN|WEBAPP_CLOUDFLARED_TOKEN|TUNNEL_TOKEN|ELTOQUE_API_TOKEN|"
    r"AUTHORIZATION|BEARER|PASSWORD|PASSWD|SECRET|SESSION_STRING|COOKIE)\b"
    r"(\s*[:=]\s*(?:Bearer\s+)?)([\"']?)([^\s,;\"'\n]{6,})\3"
)
_AUTH_HEADER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_SESSION_STRING_RE = re.compile(r"(?<![A-Za-z0-9/_-])(?:1|B)[A-Za-z0-9+/_-]{95,}={0,2}(?![A-Za-z0-9/_-])")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+\d{1,3}[\s.-]?\(?\d{2,4}\)?[\s.-]?\d{3,4}[\s.-]?\d{3,5})(?!\d)"
)
_PHONE_LABEL_RE = re.compile(
    r"(?i)\b(phone|phone_number|telefono|teléfono|tel|celular|movil|móvil)\b"
    r"(\s*[:=]\s*[\"']?)([+\d][\d\s().-]{6,20})([\"']?)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,128}\.[A-Za-z]{2,24}\b")

_VOLATILE_HEX_RE = re.compile(r"\b[0-9a-f]{6,32}\b", re.IGNORECASE)
_VOLATILE_NUM_RE = re.compile(r"\b\d{4,}\b")
_URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)\?[^\s#]+")

_FORBIDDEN_DIAGNOSTIC_KEYS = frozenset(
    {
        "code",
        "python",
        "python_code",
        "script",
        "eval",
        "exec",
        "command",
        "commands",
        "shell",
        "cmd",
        "bash",
        "sh",
        "patch",
        "diff",
        "file_content",
        "write_file",
        "edit_file",
        "subprocess",
        "run",
        "execute",
    }
)

_FORBIDDEN_CODE_PATTERNS = (
    re.compile(r"(?is)\b(?:exec|eval|__import__|compile)\s*\("),
    re.compile(r"(?is)\b(?:subprocess\.(?:run|popen|call|check_output)|os\.system|os\.popen)\b"),
    re.compile(r"(?is)```(?:python|py|bash|sh)\b"),
    re.compile(r"(?im)^\s*(?:def|class)\s+[A-Za-z_]\w*\s*\("),
    re.compile(r"(?im)^\s*import\s+(?:os|sys|subprocess|socket|shutil)\b"),
)

_ALLOWED_SEVERITIES = frozenset({"low", "medium", "high", "critical", "info"})

_INCIDENT_IO_LOCK = threading.Lock()
_INCIDENT_FILE_HANDLERS: dict[str, RotatingFileHandler] = {}


def redact_secrets(text: str, extra_secrets: list[str] | tuple[str, ...] | None = None) -> str:
    """Elimina tokens, credenciales, sesiones de Telegram, teléfonos y correos de un texto."""
    if not text:
        return ""
    out = str(text)

    secret_values: list[str] = []
    for key in _SENSITIVE_ENV_KEYS:
        val = (os.environ.get(key) or "").strip()
        if len(val) >= 6:
            secret_values.append(val)
    if extra_secrets:
        for val in extra_secrets:
            clean = str(val or "").strip()
            if len(clean) >= 6:
                secret_values.append(clean)

    # Reemplazar primero los secretos más largos para evitar coincidencias parciales
    for sec in sorted(set(secret_values), key=len, reverse=True):
        if sec in out:
            out = out.replace(sec, "[REDACTED_SECRET]")

    out = _TELEGRAM_BOT_TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", out)
    out = _PROXY_CREDS_RE.sub(r"\1[REDACTED_PROXY]@", out)
    out = _KV_SECRET_RE.sub(r"\1\2\3[REDACTED_SECRET]\3", out)
    out = _AUTH_HEADER_RE.sub(r"\1[REDACTED_SECRET]", out)
    out = _SESSION_STRING_RE.sub("[REDACTED_SESSION]", out)
    out = _PHONE_LABEL_RE.sub(r"\1\2[REDACTED_PHONE]\4", out)
    out = _PHONE_RE.sub("[REDACTED_PHONE]", out)
    out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)
    return out


def redact_structure(value: Any, extra_secrets: list[str] | tuple[str, ...] | None = None) -> Any:
    """Redacta recursivamente diccionarios, listas y cadenas antes de almacenar o transmitir."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_secrets(value, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        clean_dict: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            key_low = key_str.strip().lower()
            if key_low in _SENSITIVE_DICT_KEYS or any(
                s in key_low for s in ("token", "secret", "password", "passwd", "api_hash", "session_str")
            ):
                clean_dict[key_str] = "[REDACTED_SECRET]"
            else:
                clean_dict[key_str] = redact_structure(v, extra_secrets=extra_secrets)
        return clean_dict
    if isinstance(value, (list, tuple, set)):
        return [redact_structure(item, extra_secrets=extra_secrets) for item in value]
    return redact_secrets(str(value), extra_secrets=extra_secrets)


def generate_incident_id(prefix: str = "inc") -> str:
    """Genera un identificador único trazable para cada incidente."""
    stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime())
    return f"{prefix}_{stamp}_{secrets.token_hex(3)}"


def _normalize_for_fingerprint(raw: str) -> str:
    txt = redact_secrets(raw or "").strip().lower()
    txt = _URL_QUERY_RE.sub(r"\1", txt)
    txt = _VOLATILE_HEX_RE.sub("<hex>", txt)
    txt = _VOLATILE_NUM_RE.sub("<num>", txt)
    txt = " ".join(txt.split())
    return txt[:240]


def build_incident_fingerprint(
    module: str,
    exception_type: str,
    summary_or_tb: str,
    exit_code: int | None = None,
) -> str:
    """Calcula una huella estable para deduplicar errores recurrentes."""
    lines = [ln.strip() for ln in (summary_or_tb or "").splitlines() if ln.strip()]
    tail_line = lines[-1] if lines else ""
    parts = [
        (module or "core").strip().lower()[:64],
        (exception_type or "Error").strip().lower()[:64],
        str(exit_code if exit_code is not None else ""),
        _normalize_for_fingerprint(tail_line or summary_or_tb),
    ]
    digest = hashlib.sha256("|".join(parts).encode("utf-8", errors="replace")).hexdigest()
    return digest[:16]


def validate_webhook_url(raw_url: str) -> str:
    """Valida que la URL del agente externo use http/https y tenga host válido."""
    clean = (raw_url or "").strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return clean


def contains_forbidden_code_or_exec(text: str) -> bool:
    """Detecta intentos de inyectar código Python ejecutable o bloques de comandos."""
    if not text:
        return False
    return any(pat.search(text) for pat in _FORBIDDEN_CODE_PATTERNS)


def validate_diagnostic_payload(payload: Any) -> tuple[bool, dict[str, Any], str]:
    """Valida estrictamente un diagnóstico enviado por el agente externo.

    Solo admite campos de diagnóstico de texto plano; rechaza código ejecutable,
    parches automáticos de archivos o comandos del sistema.
    """
    if not isinstance(payload, dict):
        return False, {}, "El cuerpo debe ser un objeto JSON."

    for raw_key in payload.keys():
        if str(raw_key).strip().lower() in _FORBIDDEN_DIAGNOSTIC_KEYS:
            return False, {}, f"Campo prohibido por política de seguridad: {raw_key}"

    incident_id = str(payload.get("incident_id") or "").strip()
    if incident_id and not re.fullmatch(r"[A-Za-z0-9_.:-]{4,64}", incident_id):
        return False, {}, "Formato inválido para incident_id."

    root_cause = redact_secrets(str(payload.get("root_cause") or "").strip())[:1500]
    recommended_fix = redact_secrets(str(payload.get("recommended_fix") or "").strip())[:2000]
    affected_module = redact_secrets(str(payload.get("affected_module") or "").strip())[:128]
    summary = redact_secrets(str(payload.get("summary") or "").strip())[:600]
    verification_steps = redact_secrets(str(payload.get("verification_steps") or "").strip())[:1200]
    agent_name = redact_secrets(str(payload.get("agent_name") or "external-agent").strip())[:64]

    if not root_cause and not recommended_fix and not summary:
        return False, {}, "El diagnóstico debe incluir al menos 'root_cause' o 'recommended_fix'."

    for field_name, field_val in (
        ("root_cause", root_cause),
        ("recommended_fix", recommended_fix),
        ("summary", summary),
        ("verification_steps", verification_steps),
    ):
        if contains_forbidden_code_or_exec(field_val):
            return (
                False,
                {},
                f"El campo '{field_name}' contiene patrones de código o comandos no permitidos.",
            )

    severity = str(payload.get("severity") or "medium").strip().lower()
    if severity not in _ALLOWED_SEVERITIES:
        severity = "medium"

    confidence_raw = payload.get("confidence", 0.0)
    try:
        confidence = max(0.0, min(1.0, float(confidence_raw)))
    except (TypeError, ValueError):
        confidence = 0.0

    normalized = {
        "diagnostic_id": generate_incident_id("diag"),
        "incident_id": incident_id,
        "agent_name": agent_name or "external-agent",
        "severity": severity,
        "affected_module": affected_module,
        "summary": summary or root_cause[:200],
        "root_cause": root_cause,
        "recommended_fix": recommended_fix,
        "verification_steps": verification_steps,
        "confidence": round(confidence, 3),
        "received_at": int(time.time()),
    }
    return True, normalized, ""


def _get_incident_log_logger(log_path: Path, max_mb: float = 2.0) -> logging.Logger:
    resolved = str(log_path.resolve())
    logger_name = f"hydrocompress.incidents.{hashlib.md5(resolved.encode('utf-8')).hexdigest()[:10]}"
    inc_logger = logging.getLogger(logger_name)
    inc_logger.propagate = False
    inc_logger.setLevel(logging.INFO)

    max_bytes = max(256 * 1024, int(max(0.25, float(max_mb)) * 1024 * 1024))
    with _INCIDENT_IO_LOCK:
        existing = _INCIDENT_FILE_HANDLERS.get(resolved)
        if existing is not None:
            if existing.maxBytes == max_bytes:
                return inc_logger
            inc_logger.removeHandler(existing)
            try:
                existing.close()
            except Exception as close_exc:
                logging.getLogger("hydrocompress.incident_reporter").warning(
                    "Error cerrando handler de incidentes previo: %s", close_exc
                )
            _INCIDENT_FILE_HANDLERS.pop(resolved, None)

        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            filename=resolved,
            maxBytes=max_bytes,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        inc_logger.addHandler(handler)
        _INCIDENT_FILE_HANDLERS[resolved] = handler
    return inc_logger


def read_recent_incidents_from_file(log_path: Path, limit: int = 20) -> list[dict[str, Any]]:
    """Lee los últimos registros estructurados de ``data/incidents.log``."""
    if not log_path.is_file():
        return []
    cap = max(1, min(100, int(limit)))
    tail: deque[dict[str, Any]] = deque(maxlen=cap)
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    tail.append(parsed)
    except OSError:
        return []
    return list(reversed(tail))


def read_redacted_log_tail(log_file: Path, lines: int = 60, errors_only: bool = False) -> str:
    """Devuelve las últimas líneas de un archivo de log completamente redactadas."""
    if not log_file.is_file():
        return ""
    cap = max(5, min(200, int(lines)))
    tail: deque[str] = deque(maxlen=cap)
    try:
        with log_file.open("r", encoding="utf-8", errors="replace") as fp:
            for raw in fp:
                line = raw.rstrip("\n")
                if errors_only and not any(
                    tag in line for tag in ("| ERROR", "| WARNING", "| CRITICAL", "Traceback", "Error:")
                ):
                    continue
                tail.append(redact_secrets(line))
    except OSError:
        return ""
    return "\n".join(tail)


def collect_technical_context(base_dir: Path, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Recopila contexto técnico seguro del entorno (sin secretos ni PII)."""
    ctx: dict[str, Any] = {
        "python_version": sys.version.split()[0],
        "platform": platform.platform(terse=True),
        "machine": platform.machine(),
        "pid": os.getpid(),
        "uid": os.getuid() if hasattr(os, "getuid") else None,
        "supervised": os.getenv("HYDROCOMPRESS_SUPERVISED", "").strip() == "1",
        "cwd": str(base_dir),
        "pluggedhost": Path("/home/container").exists(),
        "agent_api_enabled": os.getenv("AGENT_API_ENABLED", "0").strip().lower() in {"1", "true", "yes"},
        "direct_link_enabled": os.getenv("DIRECT_LINK_ENABLED", "1").strip().lower() not in {"0", "false", "no"},
    }
    git_head = base_dir / ".git" / "HEAD"
    if git_head.is_file():
        try:
            ref = git_head.read_text(encoding="utf-8", errors="replace").strip()
            if ref.startswith("ref: "):
                ref_file = base_dir / ".git" / ref[5:].strip()
                if ref_file.is_file():
                    ctx["git_sha"] = ref_file.read_text(encoding="utf-8", errors="replace").strip()[:12]
            else:
                ctx["git_sha"] = ref[:12]
        except OSError:
            pass
    if extra:
        ctx.update(redact_structure(extra))
    return redact_structure(ctx)


class IncidentReporter:
    """Gestor local y cliente webhook no bloqueante de incidentes de HydroCompress."""

    def __init__(
        self,
        data_dir: Path,
        *,
        base_dir: Path | None = None,
        enabled: bool = False,
        webhook_url: str = "",
        auth_secret: str = "",
        timeout_sec: float = 5.0,
        dedup_window_sec: int = 300,
        log_max_mb: float = 2.0,
        on_incident_recorded: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.base_dir = Path(base_dir) if base_dir is not None else self.data_dir.parent
        self.enabled = bool(enabled)
        self.webhook_url = validate_webhook_url(webhook_url)
        self.auth_secret = (auth_secret or "").strip()
        self.timeout_sec = max(1.0, min(20.0, float(timeout_sec)))
        self.dedup_window_sec = max(10, int(dedup_window_sec))
        self.log_max_mb = max(0.25, float(log_max_mb))
        self.incidents_log_path = self.data_dir / "incidents.log"
        self.dedup_state_path = self.data_dir / "agent_dedup.json"
        self._on_incident_recorded = on_incident_recorded
        self._threads: list[threading.Thread] = []

    @classmethod
    def from_env(
        cls,
        *,
        data_dir: Path | None = None,
        base_dir: Path | None = None,
        on_incident_recorded: Callable[[dict[str, Any]], None] | None = None,
    ) -> IncidentReporter:
        root_dir = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parent.parent
        resolved_data = Path(
            data_dir or os.getenv("DATA_DIR", str(root_dir / "data"))
        ).resolve()
        enabled_raw = os.getenv("AGENT_ENABLED", "0").strip().lower()
        enabled = enabled_raw in {"1", "true", "yes", "on"}
        webhook_url = os.getenv("AGENT_WEBHOOK_URL", "").strip()
        auth_secret = os.getenv("AGENT_AUTH_SECRET", "").strip()
        try:
            timeout_sec = float(os.getenv("AGENT_TIMEOUT_SEC", "5.0") or "5.0")
        except ValueError:
            timeout_sec = 5.0
        try:
            dedup_window = int(os.getenv("AGENT_DEDUP_WINDOW_SEC", "300") or "300")
        except ValueError:
            dedup_window = 300
        try:
            log_max_mb = float(os.getenv("AGENT_LOG_MAX_MB", "2.0") or "2.0")
        except ValueError:
            log_max_mb = 2.0
        return cls(
            data_dir=resolved_data,
            base_dir=root_dir,
            enabled=enabled,
            webhook_url=webhook_url,
            auth_secret=auth_secret,
            timeout_sec=timeout_sec,
            dedup_window_sec=dedup_window,
            log_max_mb=log_max_mb,
            on_incident_recorded=on_incident_recorded,
        )

    def _check_and_update_dedup(self, fingerprint: str, incident_id: str) -> tuple[bool, int]:
        now = time.time()
        with _INCIDENT_IO_LOCK:
            state: dict[str, dict[str, Any]] = {}
            if self.dedup_state_path.is_file():
                try:
                    raw = json.loads(self.dedup_state_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        state = raw
                except Exception:
                    state = {}

            prune_before = now - max(self.dedup_window_sec * 4, 86400)
            for fp_key in list(state.keys()):
                entry = state.get(fp_key)
                if not isinstance(entry, dict) or float(entry.get("last_seen_at") or 0.0) < prune_before:
                    state.pop(fp_key, None)

            prev = state.get(fingerprint)
            should_send = True
            repeat_count = 1
            if isinstance(prev, dict):
                last_sent = float(prev.get("last_sent_at") or 0.0)
                repeat_count = int(prev.get("count") or 0) + 1
                if (now - last_sent) < self.dedup_window_sec:
                    should_send = False
                    prev["count"] = repeat_count
                    prev["last_seen_at"] = now
                    prev["last_incident_id"] = incident_id
                else:
                    state[fingerprint] = {
                        "last_sent_at": now,
                        "last_seen_at": now,
                        "count": repeat_count,
                        "last_incident_id": incident_id,
                    }
            else:
                state[fingerprint] = {
                    "last_sent_at": now,
                    "last_seen_at": now,
                    "count": 1,
                    "last_incident_id": incident_id,
                }

            try:
                self.data_dir.mkdir(parents=True, exist_ok=True)
                tmp = self.dedup_state_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(self.dedup_state_path)
            except OSError:
                pass
            return should_send, repeat_count

    def _append_local_log(self, incident: dict[str, Any]) -> None:
        try:
            inc_logger = _get_incident_log_logger(self.incidents_log_path, max_mb=self.log_max_mb)
            inc_logger.info(json.dumps(incident, ensure_ascii=False))
        except Exception as log_exc:
            logging.getLogger("hydrocompress.incident_reporter").warning(
                "No se pudo escribir incidente en log local: %s", log_exc
            )

    def _post_webhook_sync(self, incident: dict[str, Any]) -> bool:
        if not self.webhook_url:
            return False
        body = json.dumps(incident, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "HydroCompress-IncidentReporter/1.0",
            "X-HydroCompress-Incident-Id": str(incident.get("incident_id") or ""),
        }
        if self.auth_secret:
            headers["Authorization"] = f"Bearer {self.auth_secret}"
            sig = hmac.new(
                self.auth_secret.encode("utf-8"),
                body,
                hashlib.sha256,
            ).hexdigest()
            headers["X-HydroCompress-Signature"] = f"sha256={sig}"

        req = urllib.request.Request(
            url=self.webhook_url,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                return 200 <= status < 400
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            _STDLIB_LOGGER.debug(
                "Webhook diagnóstico externo no disponible para %s: %s",
                incident.get("incident_id"),
                redact_secrets(str(exc)),
            )
            return False
        except Exception as exc:
            _STDLIB_LOGGER.debug(
                "Fallo enviando incidente %s al agente externo: %s",
                incident.get("incident_id"),
                redact_secrets(str(exc)),
            )
            return False

    def report_incident(
        self,
        *,
        source: str,
        module: str,
        severity: str = "error",
        exception_type: str = "",
        summary: str = "",
        traceback_text: str = "",
        exit_code: int | None = None,
        extra_context: dict[str, Any] | None = None,
        incident_id: str = "",
    ) -> dict[str, Any]:
        """Registra localmente y envía de forma no bloqueante un incidente redactado."""
        inc_id = (incident_id or "").strip() or generate_incident_id("inc")
        clean_summary = redact_secrets((summary or "").strip())[:800]
        clean_tb = redact_secrets((traceback_text or "").strip())[-4000:]
        clean_module = redact_secrets((module or "hydrocompress").strip())[:120]
        clean_exc = redact_secrets((exception_type or "RuntimeError").strip())[:80]
        clean_sev = (severity or "error").strip().lower()
        if clean_sev not in {"warning", "error", "critical"}:
            clean_sev = "error"

        fingerprint = build_incident_fingerprint(
            clean_module,
            clean_exc,
            clean_tb or clean_summary,
            exit_code=exit_code,
        )
        should_send_dedup, repeat_count = self._check_and_update_dedup(fingerprint, inc_id)
        will_transmit = bool(self.enabled and self.webhook_url and should_send_dedup)

        sent_status = (
            "queued"
            if will_transmit
            else ("dedup_skipped" if (self.enabled and self.webhook_url) else "local_only")
        )

        incident: dict[str, Any] = {
            "incident_id": inc_id,
            "timestamp": int(time.time()),
            "fingerprint": fingerprint,
            "repeat_count": repeat_count,
            "severity": clean_sev,
            "source": (source or "bot").strip()[:40],
            "module": clean_module,
            "exception_type": clean_exc,
            "exit_code": exit_code,
            "summary": clean_summary,
            "traceback": clean_tb,
            "context": collect_technical_context(self.base_dir, extra=extra_context),
            "sent_status": sent_status,
        }

        self._append_local_log(incident)
        if self._on_incident_recorded is not None:
            try:
                self._on_incident_recorded(dict(incident))
            except Exception as cb_exc:
                logging.getLogger("hydrocompress.incident_reporter").warning(
                    "Callback on_incident_recorded falló: %s", cb_exc
                )

        if will_transmit:
            self._threads = [t for t in self._threads if t.is_alive()]
            t = threading.Thread(
                target=self._post_webhook_sync,
                args=(incident,),
                name=f"agent-report-{inc_id[-6:]}",
                daemon=True,
            )
            t.start()
            self._threads.append(t)

        return incident

    def flush(self, timeout_sec: float = 1.5) -> None:
        """Espera brevemente a que terminen los envíos en curso sin bloquear indefinidamente."""
        deadline = time.time() + max(0.1, float(timeout_sec))
        for t in list(self._threads):
            rem = deadline - time.time()
            if rem <= 0:
                break
            if t.is_alive():
                t.join(timeout=rem)
        self._threads = [t for t in self._threads if t.is_alive()]
