"""Registro diario consolidado de errores, causas probables y procedimiento previo.

Mantiene un archivo único por día (``data/error_logs/errors_YYYY-MM-DD.log``) pensado
para descargarse al final del día y diagnosticar fallos de forma inmediata sin ruido INFO.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

from core.incident_reporter import redact_secrets

logger = logging.getLogger("hydrocompress.error_dossier")

_DOSSIER_LOCK = threading.Lock()
_RECENT_FINGERPRINTS: dict[str, float] = {}
_URL_QUERY_STRIP_RE = re.compile(r"(https?://[^\s?#]+)\?[^\s#<>\]\"']+")
_HTTP_MISSING_CODE_RE = re.compile(r"(?:\bhttp\s*(?:error\s*)?(?:404|410)\b|\bstatus\s*(?:code)?\s*(?:404|410)\b|\b(?:404|410)\b)")
_ENTRY_HEADER_PREFIX = "[ERROR #"
_DEFAULT_RETENTION_DAYS = 14

_ACTIONABLE_EXCLUDED_EXC_TYPES = frozenset(
    {
        "filenotfounderror",
        "modulenotfounderror",
        "importerror",
        "nameerror",
        "typeerror",
        "attributeerror",
        "keyerror",
        "syntaxerror",
        "oserror",
        "permissionerror",
        "memoryerror",
    }
)
_ACTIONABLE_EXCLUDED_TOKENS = (
    "cookies are no longer valid",
    "cookies expiraron",
    "cookies inválidas",
    "cookies invalidas",
    "invalid token",
    "expired token",
    "no space left",
    "enospc",
    "out of memory",
    "no such file or directory",
    "ffmpeg",
    "ffprobe",
    "traceback (most recent call last)",
)
_REMOTE_MISSING_PHRASES = (
    "archivo eliminado",
    "fue eliminado",
    "ha sido eliminado",
    "file was deleted",
    "file deleted",
    "file has been removed",
    "file removed",
    "ya no existe",
    "no longer exists",
    "no longer available",
    "ya no está disponible",
    "ya no esta disponible",
    "expirado o inexistente",
    "transfer has expired",
    "link has expired",
    "enlace expiró",
    "enlace expiro",
    "enlace expirado",
    "archivo expirado",
    "enlace caído",
    "enlace caido",
    "file not found",
    "no encontrado en el servidor",
    "recurso no encontrado",
    "410 gone",
    "does not exist",
)


def is_non_actionable_missing_error(
    error_text: str,
    *,
    exc_type: str = "",
    category: str = "",
) -> bool:
    """Devuelve True solo para archivos o enlaces remotos eliminados, 404/410 o expirados."""
    cat_low = str(category or "").strip().lower()
    type_low = str(exc_type or "").strip().lower()
    low = f"{type_low} {cat_low} {error_text or ''}".lower()

    if cat_low != "not_found" and type_low in _ACTIONABLE_EXCLUDED_EXC_TYPES:
        return False
    if any(tok in low for tok in _ACTIONABLE_EXCLUDED_TOKENS):
        return False
    if cat_low == "not_found":
        return True
    if any(phrase in low for phrase in _REMOTE_MISSING_PHRASES):
        return True
    # Solo tratar 404/410 como archivo/enlace eliminado si no es un error de otra categoría explícita
    if cat_low in {"", "unknown", "http"} and _HTTP_MISSING_CODE_RE.search(low):
        return True
    return False


def error_logs_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "error_logs"


def daily_error_log_path(data_dir: Path, day: date | None = None) -> Path:
    target_day = day or datetime.now().date()
    return error_logs_dir(data_dir) / f"errors_{target_day.strftime('%Y-%m-%d')}.log"


def sanitize_error_text(raw: Any, *, max_len: int = 1600) -> str:
    """Enmascara credenciales/tokens/cookies y elimina query strings sensibles de URLs."""
    text = str(raw or "").strip()
    if not text:
        return ""
    cleaned = redact_secrets(text)
    cleaned = _URL_QUERY_STRIP_RE.sub(r"\1?[REDACTED_QUERY]", cleaned)
    if len(cleaned) > max_len:
        cleaned = f"{cleaned[: max_len - 20]} ... [recortado]"
    return cleaned


def classify_error_cause(
    error_text: str,
    *,
    exc_type: str = "",
    category: str = "",
) -> str:
    """Deduce una causa probable clara en español a partir del error y su contexto."""
    low = f"{exc_type} {category} {error_text}".lower()

    if any(k in low for k in ("chat_admin_required", "right_forbidden", "groupcall_forbidden", "groupcall", "videochat")):
        if "login" in low or "sesión" in low or "session" in low:
            return "Falta cuenta de usuario vinculada (/login) para gestionar o grabar la transmisión."
        return "La cuenta /login no tiene permisos de administrador de videollamadas en el canal/grupo."
    if "no hay cuenta" in low or ("/login" in low and ("falta" in low or "requiere" in low or "activa" in low)):
        return "Falta vincular o activar la cuenta de usuario (/login)."
    if any(k in low for k in ("po token", "botguard", "missing a po token")):
        return "YouTube exigió un reto PO Token (se intentó mitigación sin cookies y respaldo externo)."
    if "cookies are no longer valid" in low or ("cookies" in low and "expiraron" in low):
        return "Las cookies opcionales de YouTube expiraron; el bot reintentará sin cuenta o con respaldo externo."
    if any(k in low for k in ("nsig extraction failed", "signature extraction failed", "unable to extract")):
        return "YouTube cambió su reproductor y requiere una versión más reciente de yt-dlp."
    if any(k in low for k in ("sign in to confirm you", "not a bot", "bot detection", "youtube bloqueó")):
        return "YouTube aplicó verificación antibot / bloqueo de IP en el servidor (reintento sin cookies agotado)."
    if any(k in low for k in ("403", "forbidden", "cloudflare", "just a moment", "anti-bot", "antibot", "captcha")):
        return "Bloqueo anti-bot / Cloudflare o acceso denegado (HTTP 403/401) en el servidor de origen."
    if any(k in low for k in ("401", "unauthorized", "invalid token", "expired token")):
        return "Credencial, token o sesión expirada o no autorizada (HTTP 401)."
    if any(k in low for k in ("404", "not found", "no encontrado", "eliminado", "gone", "410")):
        return "El enlace o archivo ya no existe en el servidor remoto (HTTP 404/410)."
    if any(k in low for k in ("429", "too many requests", "floodwait", "flood_wait", "rate limit")):
        return "Límite de peticiones o FloodWait alcanzado; el servidor exige pausa temporal."
    if any(k in low for k in ("htmlinsteadof", "página html", "pagina html", "devolvió html", "devolvio html", "not a zip", "<!doctype html")):
        return "El servidor devolvió una página HTML o reto de verificación en lugar del archivo binario."
    if any(k in low for k in ("wrong password", "needs_password", "contraseña", "contrasena", "encrypted", "bad password")):
        return "Archivo comprimido cifrado: contraseña incorrecta o no reconocida automáticamente."
    if any(k in low for k in ("missing_volume", "missing volume", "falta una parte", "falta parte", "next volume", ".part2", ".r00")):
        return "Archivo multiparte incompleto: falta una o más partes compañeras para extraer."
    if any(k in low for k in ("corrupt", "dañado", "danado", "badzipfile", "truncated", "unexpected end", "moov atom")):
        return "Archivo descargado corrupto, truncado o con cabecera inválida."
    if any(k in low for k in ("no space left", "espacio insuficiente", "enospc")):
        return "Espacio insuficiente en disco durante la descarga, extracción o compresión."
    if any(k in low for k in ("out of memory", "memoryerror", "killed", "sigkill", "oom")):
        return "Límite de memoria RAM excedido; el proceso fue terminado por el sistema."
    if any(k in low for k in ("timed out", "timeout", "tiempo límite", "tiempo limite", "gaierror", "dns", "name resolution", "connection reset", "connecterror", "ssl", "clientconnectorerror")):
        return "Fallo de red, resolución DNS, TLS o tiempo de espera agotado conectando con el servidor."
    if any(k in low for k in ("ffmpeg", "ffprobe", "rtmp", "broken pipe", "invalid data found")):
        return "Fallo en FFmpeg/FFprobe al procesar o transmitir el flujo multimedia."
    if category:
        return f"Fallo operativo clasificado como '{category}' (revisar procedimiento previo y detalle)."
    return "Excepción interna o fallo inesperado durante la ejecución."


def describe_user_error_sentence(
    error_text: str,
    *,
    exc_type: str = "",
    category: str = "",
) -> str:
    """Devuelve una sola oración clara en español para explicar el fallo a usuarios normales."""
    low = f"{exc_type} {category} {error_text}".lower()
    cat_low = str(category or "").strip().lower()

    if any(k in low for k in ("chat_admin_required", "right_forbidden", "groupcall_forbidden", "groupcall", "videochat")):
        if "login" in low or "sesión" in low or "session" in low:
            return "Falta vincular la cuenta /login para gestionar o grabar la transmisión."
        return "La cuenta vinculada no tiene permisos suficientes en el canal o grupo."
    if "no hay cuenta" in low or ("/login" in low and ("falta" in low or "requiere" in low or "activa" in low)):
        return "Se requiere vincular la cuenta de usuario (/login) para completar esta acción."
    if any(k in low for k in ("po token", "botguard", "missing a po token", "sign in to confirm you", "not a bot", "bot detection", "youtube bloqueó")):
        return "YouTube bloqueó temporalmente la descarga desde el servidor."
    if any(k in low for k in ("cookies are no longer valid", "cookies expiraron", "cookies inválidas")):
        return "La sesión de YouTube expiró y no se pudo completar la descarga."
    if any(k in low for k in ("nsig extraction failed", "signature extraction failed", "unable to extract")):
        return "YouTube cambió su reproductor temporalmente y la descarga no está disponible ahora."
    if cat_low == "not_found" or any(k in low for k in ("404", "410", "not found", "no encontrado", "fue eliminado", "archivo eliminado", "eliminado", "gone", "expirado o inexistente", "transfer has expired", "enlace expiró", "enlace expiro")):
        return "El archivo o enlace fue eliminado o ya no está disponible en el servidor."
    if any(k in low for k in ("429", "too many requests", "floodwait", "flood_wait", "rate limit", "está saturado", "esta saturado", "demasiadas conexiones")):
        return "El servidor limitó temporalmente las peticiones; intenta de nuevo en unos minutos."
    if cat_low == "antibot" or any(k in low for k in ("403", "forbidden", "cloudflare", "turnstile", "just a moment", "anti-bot", "antibot", "captcha", "access denied", "verify you are human")):
        return "El servidor bloqueó el acceso temporalmente por protección anti-bot."
    if any(k in low for k in ("401", "unauthorized", "invalid token", "expired token")):
        return "El enlace o permiso de acceso venció o no está autorizado."
    if any(k in low for k in ("htmlinsteadof", "página html", "pagina html", "devolvió html", "devolvio html", "not a zip", "<!doctype html", "en lugar del archivo")):
        return "El servidor devolvió una página web en lugar del archivo descargable."
    if any(k in low for k in ("wrong password", "needs_password", "contraseña", "contrasena", "encrypted", "bad password")):
        return "El archivo está protegido con contraseña o la clave no funcionó."
    if any(k in low for k in ("missing_volume", "missing volume", "falta una parte", "falta parte", "next volume", ".part2", ".r00")):
        return "El archivo multiparte está incompleto; falta alguna parte para extraerlo."
    if any(k in low for k in ("corrupt", "dañado", "danado", "badzipfile", "truncated", "unexpected end", "moov atom", "descarga incompleta", "firma zip/apk")):
        return "El archivo descargado parece dañado o incompleto."
    if any(k in low for k in ("no space left", "espacio insuficiente", "enospc", "sin espacio")):
        return "No hay suficiente espacio disponible en el bot para completar la operación."
    if any(k in low for k in ("out of memory", "memoryerror", "killed", "sigkill", "oom")):
        return "La tarea superó la memoria disponible y tuvo que detenerse."
    if cat_low in {"dns", "timeout"} or any(k in low for k in ("timed out", "timeout", "tiempo límite", "tiempo limite", "gaierror", "dns", "name resolution", "connection reset", "connecterror", "ssl", "clientconnectorerror", "could not resolve host", "err_name_not_resolved")):
        return "No se pudo conectar con el servidor o la descarga tardó demasiado en responder."
    if cat_low == "no_players" or any(k in low for k in ("unsupported url", "sin fuentes disponibles", "sin streams", "sin servidores", "sin reproductor", "no se encontró el enlace directo", "no se encontro el enlace directo")):
        return "No se encontró un enlace de descarga o reproductor válido en esta página."
    if any(k in low for k in ("ffmpeg", "ffprobe", "rtmp", "broken pipe", "invalid data found")):
        return "Hubo un problema al procesar o transmitir el video."
    if any(k in low for k in ("torrent", "magnet")) and any(k in low for k in ("desactiv", "bloque", "disabled")):
        return "Las descargas por torrent o magnet están desactivadas en el servidor."
    return "Ocurrió un fallo inesperado al procesar tu solicitud; el dueño ya recibió el aviso técnico."


def _prune_old_error_logs(logs_dir: Path, keep_days: int = _DEFAULT_RETENTION_DAYS) -> None:
    try:
        files = sorted(logs_dir.glob("errors_*.log"), key=lambda p: p.name, reverse=True)
        for stale in files[max(1, int(keep_days)) :]:
            try:
                stale.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("No se pudo rotar archivo antiguo de errores %s: %s", stale.name, exc)
    except OSError as exc:
        logger.warning("No se pudo listar carpeta de logs de errores %s: %s", logs_dir, exc)


def _format_traceback_tail(traceback_text: str, max_lines: int = 8) -> list[str]:
    lines = [ln.rstrip() for ln in (traceback_text or "").splitlines() if ln.strip()]
    if not lines:
        return []
    tail = lines[-max_lines:]
    return [sanitize_error_text(ln, max_len=280) for ln in tail]


def _next_entry_number(log_path: Path) -> int:
    if not log_path.is_file():
        return 1
    try:
        content = log_path.read_text(encoding="utf-8", errors="replace")
        return content.count(_ENTRY_HEADER_PREFIX) + 1
    except OSError as exc:
        logger.warning("No se pudo contar entradas previas en %s: %s", log_path.name, exc)
        return 1


def record_error_entry(
    data_dir: Path,
    *,
    source: str,
    error_text: str,
    module: str = "",
    exc_type: str = "",
    category: str = "",
    cause: str = "",
    procedure: list[str] | tuple[str, ...] | None = None,
    context: dict[str, Any] | None = None,
    traceback_tail: str = "",
    dedup_window_sec: float = 45.0,
    day: date | None = None,
) -> Path | None:
    """Registra un error con su causa probable y el procedimiento previo en el log diario."""
    clean_err = sanitize_error_text(error_text, max_len=900)
    if not clean_err:
        return None
    if is_non_actionable_missing_error(clean_err, exc_type=exc_type, category=category):
        return None

    clean_src = sanitize_error_text(source or "app", max_len=48)
    clean_mod = sanitize_error_text(module or "core", max_len=80)
    clean_type = sanitize_error_text(exc_type or "Error", max_len=64)
    probable_cause = sanitize_error_text(
        cause or classify_error_cause(clean_err, exc_type=clean_type, category=category),
        max_len=360,
    )

    clean_steps: list[str] = []
    for st in procedure or ():
        st_clean = sanitize_error_text(" ".join(str(st).split()), max_len=240)
        if st_clean and (not clean_steps or clean_steps[-1] != st_clean):
            clean_steps.append(st_clean)
    if not clean_steps:
        clean_steps = ["No había pasos previos capturados para este evento."]

    ctx_parts: list[str] = []
    for k, v in (context or {}).items():
        if v is None or v == "":
            continue
        k_low = str(k).strip().lower()
        if any(s in k_low for s in ("token", "secret", "password", "passwd", "cookie", "session", "auth")):
            val_s = "[REDACTED_SECRET]"
        else:
            val_s = sanitize_error_text(v, max_len=160)
        if val_s:
            ctx_parts.append(f"{k}={val_s}")

    log_path = daily_error_log_path(data_dir, day=day)
    fp_raw = f"{log_path}|{clean_src}|{clean_mod}|{clean_type}|{clean_err[:180]}"
    fp = hashlib.sha256(fp_raw.encode("utf-8", errors="replace")).hexdigest()[:16]
    now_mono = time.monotonic()

    with _DOSSIER_LOCK:
        # Limpiar huellas expiradas
        for k_fp in [k for k, ts in _RECENT_FINGERPRINTS.items() if (now_mono - ts) > max(5.0, dedup_window_sec)]:
            _RECENT_FINGERPRINTS.pop(k_fp, None)
        if dedup_window_sec > 0 and fp in _RECENT_FINGERPRINTS:
            return log_path
        _RECENT_FINGERPRINTS[fp] = now_mono

        logs_dir = log_path.parent
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            is_new = not log_path.exists()
            entry_num = _next_entry_number(log_path)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            block_lines: list[str] = []
            if is_new:
                day_label = (day or datetime.now().date()).strftime("%Y-%m-%d")
                block_lines.extend(
                    [
                        f"=== HydroCompress · Dossier Diario de Errores ({day_label}) ===",
                        "Incluye solo errores reales, su causa probable y el procedimiento previo.",
                        "",
                    ]
                )

            block_lines.append("=" * 72)
            block_lines.append(
                f"{_ENTRY_HEADER_PREFIX}{entry_num}] {now_str} | Fuente: {clean_src} | Tipo: {clean_type} | Módulo: {clean_mod}"
            )
            if ctx_parts:
                block_lines.append("Contexto: " + " | ".join(ctx_parts))
            block_lines.append(f"Error: {clean_err}")
            block_lines.append(f"Causa probable: {probable_cause}")
            block_lines.append("Procedimiento hasta el error:")
            for idx, step in enumerate(clean_steps[-20:], start=1):
                block_lines.append(f"  {idx}. {step}")
            tb_lines = _format_traceback_tail(traceback_tail)
            if tb_lines:
                block_lines.append("Traza técnica (resumen):")
                for tl in tb_lines:
                    block_lines.append(f"  {tl}")
            block_lines.append("")

            with log_path.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(block_lines) + "\n")
            if is_new:
                _prune_old_error_logs(logs_dir)
            return log_path
        except OSError as exc:
            logger.warning("No se pudo escribir en dossier diario de errores %s: %s", log_path, exc)
            return None


def read_daily_error_summary(
    data_dir: Path,
    *,
    max_chars: int = 3000,
    max_entries: int = 6,
    day: date | None = None,
) -> tuple[Path, int, str]:
    """Lee un resumen de los últimos errores del día desde el dossier diario."""
    log_path = daily_error_log_path(data_dir, day=day)
    if not log_path.is_file():
        return log_path, 0, "Sin errores registrados hoy."
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning("No se pudo leer dossier diario %s: %s", log_path, exc)
        return log_path, 0, f"No se pudo leer el archivo de errores: {exc}"

    blocks = [b.strip() for b in raw.split("=" * 72) if _ENTRY_HEADER_PREFIX in b]
    total = len(blocks)
    if total == 0:
        return log_path, 0, "Sin errores registrados hoy."

    selected = blocks[-max(1, int(max_entries)) :]
    joined = ("\n" + "-" * 40 + "\n").join(selected)
    joined = sanitize_error_text(joined, max_len=max_chars + 400)
    if len(joined) > max_chars:
        joined = "...\n" + joined[-max_chars:]
    return log_path, total, joined
