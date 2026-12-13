"""Supervisor externo de proceso para Auto-Reparación (sin dependencias externas)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from core.incident_reporter import IncidentReporter, redact_secrets

RESTART_EXIT_CODE = 42
STABLE_UPTIME_RESET_SEC = 120.0
BASE_BACKOFF_SEC = 3.0
MAX_BACKOFF_SEC = 60.0

_BASE_DIR = Path(__file__).resolve().parent
_DATA_DIR = Path(os.getenv("DATA_DIR", str(_BASE_DIR / "data"))).resolve()
_CRASH_MARKER = _DATA_DIR / "last_crash.json"
_BOT_LOG = _DATA_DIR / "bot.log"

_active_child: subprocess.Popen[bytes] | None = None
_stop_requested = False


def _handle_stop_signal(signum: int, _frame: object) -> None:
    global _stop_requested
    _stop_requested = True
    if _active_child is not None and _active_child.poll() is None:
        try:
            _active_child.send_signal(signum)
        except Exception:
            _active_child.terminate()


def _read_crash_context() -> tuple[str, str, str, str]:
    """Extrae resumen, traceback reciente, módulo afectado y tipo de excepción desde bot.log."""
    if not _BOT_LOG.is_file():
        return "", "", "supervisor", "ProcessCrash"
    try:
        lines = _BOT_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "", "", "supervisor", "ProcessCrash"

    window = lines[-80:]
    summary = ""
    module = "hydrocompress"
    for line in reversed(window):
        if "| ERROR" in line or "| CRITICAL" in line or "Traceback" in line or "Error" in line:
            summary = redact_secrets(line.strip())[-320:]
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 3 and parts[2]:
                module = parts[2][:80]
            break
    if not summary and window:
        summary = redact_secrets(window[-1].strip())[-320:]

    tb_start = -1
    for idx in range(len(window) - 1, -1, -1):
        if "Traceback (most recent call last):" in window[idx]:
            tb_start = idx
            break
    if tb_start >= 0:
        tb_lines = window[tb_start:]
    else:
        tb_lines = window[-25:]
    traceback_text = redact_secrets("\n".join(tb_lines))[-3600:]

    exc_type = "ProcessCrash"
    for line in reversed(tb_lines):
        stripped = line.strip()
        if ":" in stripped and not stripped.startswith(("File ", "20")):
            cand = stripped.split(":", 1)[0].strip()
            if cand and " " not in cand and len(cand) <= 64:
                exc_type = cand
                break

    return summary, traceback_text, module, exc_type


def _read_last_error_tail() -> str:
    summary, _tb, _mod, _exc = _read_crash_context()
    return summary


def _write_crash_marker(
    exit_code: int,
    downtime_sec: float,
    process_restarts: int,
    reason: str,
    *,
    incident_id: str = "",
    traceback_text: str = "",
    module: str = "",
    exception_type: str = "",
) -> None:
    try:
        _DATA_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "exit_code": exit_code,
            "downtime_sec": round(downtime_sec, 2),
            "process_restarts": process_restarts,
            "reason": redact_secrets(reason),
            "incident_id": incident_id,
            "module": module,
            "exception_type": exception_type,
            "traceback": redact_secrets(traceback_text)[-3600:],
            "recorded_at": time.time(),
        }
        _CRASH_MARKER.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        print(f"[Supervisor] No se pudo escribir last_crash.json: {exc}", flush=True)


_FATAL_REASON_PATTERNS = (
    "Faltan variables de entorno obligatorias",
    "AccessTokenInvalid",
    "ApiIdInvalid",
    "BOT_TOKEN",
    "Unauthorized",
)


def _is_fatal_boot_error(reason: str) -> bool:
    low = (reason or "").lower()
    return any(pat.lower() in low for pat in _FATAL_REASON_PATTERNS)


def run_supervisor() -> int:
    global _active_child
    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)

    bot_script = _BASE_DIR / "bot.py"
    if not bot_script.is_file():
        print(f"[Supervisor] No se encontró {bot_script}", file=sys.stderr, flush=True)
        return 1

    reporter = IncidentReporter.from_env(data_dir=_DATA_DIR, base_dir=_BASE_DIR)
    env = os.environ.copy()
    env["HYDROCOMPRESS_SUPERVISED"] = "1"

    consecutive_crashes = 0
    total_crash_restarts = 0

    while not _stop_requested:
        started_at = time.time()
        print("[Supervisor] Iniciando bot.py bajo vigilancia de Auto-Reparación...", flush=True)
        _active_child = subprocess.Popen(
            [sys.executable, str(bot_script), *sys.argv[1:]],
            cwd=str(_BASE_DIR),
            env=env,
        )
        exit_code = _active_child.wait()
        _active_child = None
        uptime = time.time() - started_at

        if _stop_requested or exit_code == 0:
            print(f"[Supervisor] Apagado limpio detectado (código {exit_code}).", flush=True)
            return 0

        if exit_code == RESTART_EXIT_CODE:
            print("[Supervisor] Reinicio solicitado por /update; relanzando al instante...", flush=True)
            consecutive_crashes = 0
            continue

        reason, traceback_text, affected_module, exc_type = _read_crash_context()
        if not reason:
            reason = f"El proceso terminó con código {exit_code}"

        is_fatal_boot = uptime < 15.0 and _is_fatal_boot_error(reason)
        if uptime >= STABLE_UPTIME_RESET_SEC:
            consecutive_crashes = 1
        else:
            consecutive_crashes += 1

        total_crash_restarts += 1
        delay = min(MAX_BACKOFF_SEC, BASE_BACKOFF_SEC * (2 ** max(0, consecutive_crashes - 1)))

        incident = reporter.report_incident(
            source="supervisor",
            module=affected_module or "bot",
            severity="critical",
            exception_type=exc_type,
            summary=reason,
            traceback_text=traceback_text,
            exit_code=exit_code,
            extra_context={
                "uptime_sec": round(uptime, 2),
                "consecutive_crashes": consecutive_crashes,
                "total_crash_restarts": total_crash_restarts,
                "restart_delay_sec": delay if not is_fatal_boot else 0,
                "fatal_boot_error": is_fatal_boot,
            },
        )
        inc_id = str(incident.get("incident_id") or "")

        if is_fatal_boot:
            reporter.flush(timeout_sec=1.5)
            print(
                f"[Supervisor] Error fatal de configuración/credenciales detectado ({reason}) [incidente={inc_id}]. "
                "Corrige el archivo .env y vuelve a iniciar el servidor.",
                file=sys.stderr,
                flush=True,
            )
            return exit_code or 1

        _write_crash_marker(
            exit_code=exit_code,
            downtime_sec=delay,
            process_restarts=total_crash_restarts,
            reason=reason,
            incident_id=inc_id,
            traceback_text=traceback_text,
            module=affected_module,
            exception_type=exc_type,
        )
        print(
            f"[Supervisor] Caída detectada (código={exit_code}, uptime={uptime:.1f}s, incidente={inc_id}). "
            f"Auto-reparando en {delay:.0f}s (reinicio #{total_crash_restarts})...",
            flush=True,
        )

        deadline = time.time() + delay
        while not _stop_requested and time.time() < deadline:
            time.sleep(0.25)

    return 0


if __name__ == "__main__":
    raise SystemExit(run_supervisor())

