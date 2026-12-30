"""Supervisor interno de Auto-Reparación para HydroCompress Bot."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from config import BotConfig
from core.database import Database
from core.error_dossier import is_non_actionable_missing_error, record_error_entry
from core.incident_reporter import (
    IncidentReporter,
    redact_secrets,
    validate_diagnostic_payload,
)
from core.job_log_capture import get_current_job_collector
from core.ui_helpers import DIVIDER, human_duration, safe_code, safe_send_message

if TYPE_CHECKING:
    from hydrogram import Client
    from core.live_monitor import LiveChannelMonitor
    from core.module_auditor import ModuleAuditor
    from core.queue_manager import QueueManager
    from core.uploader import DirectLinkStore
    from core.user_session import UserSessionManager

logger = logging.getLogger("hydrocompress.self_healer")

RESTART_EXIT_CODE = 42


def crash_marker_path(data_dir: Path) -> Path:
    return data_dir / "last_crash.json"


def read_and_clear_crash_marker(data_dir: Path) -> dict[str, Any] | None:
    path = crash_marker_path(data_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = None
    except Exception:
        data = None
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
    return data


@dataclass(slots=True)
class SelfHealingStats:
    started_at: float = field(default_factory=time.time)
    internal_restarts: int = 0
    process_restarts: int = 0
    subsystem_restarts: dict[str, int] = field(default_factory=dict)
    last_event_summary: str = ""
    last_event_at: float = 0.0


class SelfHealingSupervisor:
    """Supervisa subsistemas internos y notifica al dueño ante cada recuperación."""

    def __init__(
        self,
        client: Client,
        config: BotConfig,
        db: Database,
        queue_mgr: QueueManager,
        direct_store: DirectLinkStore,
        user_session: UserSessionManager,
        live_monitor: LiveChannelMonitor | None = None,
        check_interval_sec: float = 10.0,
    ) -> None:
        self.client = client
        self.config = config
        self.db = db
        self.queue_mgr = queue_mgr
        self.direct_store = direct_store
        self.user_session = user_session
        self.live_monitor = live_monitor
        self.check_interval_sec = max(5.0, float(check_interval_sec))

        self._running = False
        self._task: asyncio.Task[None] | None = None
        self.stats = SelfHealingStats()
        self._last_heal_attempt: dict[str, float] = {}
        self._consecutive_failures: dict[str, int] = {}
        self._last_loop_alert_at: float = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._error_log_handler: logging.Handler | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        self.incident_reporter = IncidentReporter(
            data_dir=config.data_dir,
            base_dir=config.base_dir,
            enabled=bool(getattr(config, "agent_enabled", False)),
            webhook_url=str(getattr(config, "agent_webhook_url", "") or ""),
            auth_secret=str(getattr(config, "agent_auth_secret", "") or ""),
            timeout_sec=float(getattr(config, "agent_timeout_sec", 5.0) or 5.0),
            dedup_window_sec=int(getattr(config, "agent_dedup_window_sec", 300) or 300),
            log_max_mb=float(getattr(config, "agent_log_max_mb", 2.0) or 2.0),
        )

    def _schedule_incident_persist(self, incident: dict[str, Any]) -> None:
        if not hasattr(self.db, "record_agent_incident") or getattr(self.db, "_conn", None) is None:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop = asyncio.get_running_loop()
        if loop is not None and not loop.is_closed():
            def _enqueue() -> None:
                t = asyncio.create_task(self.db.record_agent_incident(incident))
                self._bg_tasks.add(t)

                def _done_inc(done_t: asyncio.Task[Any]) -> None:
                    self._bg_tasks.discard(done_t)
                    if not done_t.cancelled():
                        exc = done_t.exception()
                        if exc is not None:
                            logger.warning("Error persistiendo incidente en DB: %s", exc)

                t.add_done_callback(_done_inc)

            try:
                loop.call_soon_threadsafe(_enqueue)
            except Exception as exc:
                logger.warning("No se pudo encolar persistencia de incidente: %s", exc)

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
    ) -> dict[str, Any]:
        inc = self.incident_reporter.report_incident(
            source=source,
            module=module,
            severity=severity,
            exception_type=exception_type,
            summary=summary,
            traceback_text=traceback_text,
            exit_code=exit_code,
            extra_context=extra_context,
        )
        self._schedule_incident_persist(inc)
        return inc

    def install_logging_error_capture(self) -> None:
        if self._error_log_handler is not None:
            return
        supervisor = self

        class _IncidentLogHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                if record.levelno < logging.ERROR:
                    return
                if record.name.startswith(("hydrocompress.incident_reporter", "hydrocompress.self_healer")):
                    return
                try:
                    msg = record.getMessage()
                    tb_text = ""
                    exc_type = record.levelname
                    if record.exc_info and record.exc_info[1] is not None:
                        exc_type = type(record.exc_info[1]).__name__
                        tb_text = "".join(traceback.format_exception(*record.exc_info))
                    if is_non_actionable_missing_error(msg, exc_type=exc_type):
                        return
                    supervisor.report_incident(
                        source="logger",
                        module=record.name or "hydrocompress",
                        severity="critical" if record.levelno >= logging.CRITICAL else "error",
                        exception_type=exc_type,
                        summary=msg,
                        traceback_text=tb_text,
                        extra_context={"logger_level": record.levelname, "lineno": record.lineno},
                    )
                    if not getattr(record, "skip_error_dossier", False):
                        collector = get_current_job_collector()
                        proc_steps = list(collector.steps) if collector is not None else []
                        proc_steps.append(f"Logger {record.levelname} en {record.name or 'hydrocompress'}:{record.lineno}")
                        record_error_entry(
                            supervisor.config.data_dir,
                            source="logger",
                            module=record.name or "hydrocompress",
                            exc_type=exc_type,
                            error_text=msg,
                            procedure=proc_steps,
                            context={
                                "nivel": record.levelname,
                                "linea": record.lineno,
                                "trabajo": collector.job_id if collector is not None else "",
                            },
                            traceback_tail=tb_text,
                        )
                except Exception as emit_exc:
                    logger.warning("Captura de incidente en logger falló: %s", emit_exc)

        handler = _IncidentLogHandler(level=logging.ERROR)
        logging.getLogger().addHandler(handler)
        self._error_log_handler = handler

    def install_loop_exception_handler(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.install_logging_error_capture()
        previous_handler = loop.get_exception_handler()

        def _handler(target_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
            exc = context.get("exception")
            msg = str(context.get("message") or "Excepción asíncrona no controlada")
            tb_text = ""
            if exc is not None:
                tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                logger.error("Excepción global en event loop (%s): %s", msg, exc, exc_info=exc)
            else:
                logger.error("Error global en event loop: %s", msg)

            err_summary = f"{msg}: {exc}" if exc is not None else msg
            err_cls_name = type(exc).__name__ if exc is not None else "AsyncioError"
            record_error_entry(
                self.config.data_dir,
                source="asyncio_loop",
                module="asyncio",
                exc_type=err_cls_name,
                error_text=err_summary,
                procedure=[
                    "Ejecución de tarea asíncrona en el event loop principal",
                    f"Excepción no capturada: {err_cls_name}",
                ],
                traceback_tail=tb_text,
            )

            inc = self.report_incident(
                source="asyncio_loop",
                module="asyncio",
                severity="critical",
                exception_type=err_cls_name,
                summary=err_summary,
                traceback_text=tb_text,
            )

            now = time.time()
            if self._running and (now - self._last_loop_alert_at >= 60.0):
                self._last_loop_alert_at = now
                detail = safe_code(redact_secrets(f"{type(exc).__name__}: {exc}" if exc else msg), 320)
                inc_tag = f" [`{inc['incident_id']}`]" if inc.get("incident_id") else ""
                with contextlib.suppress(Exception):
                    target_loop.create_task(
                        self._notify_owner(
                            f"🛡️ **Auto-Reparación · Alerta Asíncrona**{inc_tag}\n"
                            f"`{DIVIDER}`\n"
                            f"├ **Estado:** `Error interceptado sin detener el bot`\n"
                            f"└ **Detalle:** `{detail}`"
                        )
                    )

            if previous_handler is not None:
                with contextlib.suppress(Exception):
                    previous_handler(target_loop, context)

        loop.set_exception_handler(_handler)

    async def handle_agent_diagnostic(self, raw_payload: Any) -> tuple[bool, dict[str, Any], str]:
        """Valida, guarda y notifica al dueño un diagnóstico enviado por el agente externo."""
        ok, diag, err_msg = validate_diagnostic_payload(raw_payload)
        if not ok:
            return False, {}, err_msg

        if hasattr(self.db, "record_agent_diagnostic"):
            await self.db.record_agent_diagnostic(diag)

        self.incident_reporter._append_local_log(
            {
                "kind": "agent_diagnostic",
                "diagnostic_id": diag["diagnostic_id"],
                "incident_id": diag["incident_id"],
                "timestamp": diag["received_at"],
                "severity": diag["severity"],
                "agent_name": diag["agent_name"],
                "affected_module": diag["affected_module"],
                "summary": diag["summary"],
            }
        )

        inc_line = f"├ **Incidente:** `{safe_code(diag['incident_id'], 48)}`\n" if diag["incident_id"] else ""
        mod_line = (
            f"├ **Módulo afectado:** `{safe_code(diag['affected_module'], 64)}`\n"
            if diag["affected_module"]
            else ""
        )
        cause_txt = safe_code(diag["root_cause"] or diag["summary"], 380)
        fix_txt = safe_code(diag["recommended_fix"] or "Sin sugerencia adicional", 420)
        conf_pct = int(round(float(diag.get("confidence", 0.0)) * 100))
        note = (
            f"🧠 **Diagnóstico Externo Recibido (`{diag['diagnostic_id']}`)**\n"
            f"`{DIVIDER}`\n"
            f"{inc_line}"
            f"├ **Agente:** `{safe_code(diag['agent_name'], 32)}` · **Severidad:** `{diag['severity']}` ({conf_pct}%)\n"
            f"{mod_line}"
            f"├ **Causa raíz:** `{cause_txt}`\n"
            f"└ **Reparación sugerida:** `{fix_txt}`"
        )
        await self._notify_owner(note)
        return True, diag, ""

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        if self._loop is None:
            with contextlib.suppress(RuntimeError):
                self._loop = asyncio.get_running_loop()
        self.install_logging_error_capture()
        self.stats.started_at = time.time()
        self._task = asyncio.create_task(self._watch_loop())
        logger.debug("Supervisor de Auto-Reparación iniciado (intervalo=%.0fs).", self.check_interval_sec)

    async def stop(self) -> None:
        self._running = False
        if self._error_log_handler is not None:
            with contextlib.suppress(Exception):
                logging.getLogger().removeHandler(self._error_log_handler)
            self._error_log_handler = None
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self.incident_reporter.flush(timeout_sec=1.0)

    async def _notify_owner(self, text: str) -> None:
        if not self.config.owner_id:
            return
        try:
            await safe_send_message(self.client, self.config.owner_id, text, disable_web_page_preview=True)
        except Exception as exc:
            logger.debug("No se pudo enviar aviso de auto-reparación al dueño: %s", exc)

    def _can_attempt_heal(self, key: str) -> bool:
        now = time.time()
        fails = self._consecutive_failures.get(key, 0)
        cooldown = min(60.0, 4.0 * (2 ** min(4, fails))) if fails > 0 else 0.0
        last_ts = self._last_heal_attempt.get(key, 0.0)
        if now - last_ts < cooldown:
            return False
        self._last_heal_attempt[key] = now
        return True

    def _record_heal_success(self, key: str, summary: str) -> None:
        self._consecutive_failures[key] = 0
        self.stats.internal_restarts += 1
        self.stats.subsystem_restarts[key] = self.stats.subsystem_restarts.get(key, 0) + 1
        self.stats.last_event_summary = summary
        self.stats.last_event_at = time.time()

    def _record_heal_failure(self, key: str) -> int:
        cnt = self._consecutive_failures.get(key, 0) + 1
        self._consecutive_failures[key] = cnt
        return cnt

    async def _watch_loop(self) -> None:
        try:
            await asyncio.sleep(8.0)
            while self._running:
                try:
                    await self.run_health_pass()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("Error en ciclo de Auto-Reparación", exc_info=True)
                await asyncio.sleep(self.check_interval_sec)
        except asyncio.CancelledError:
            return

    async def run_health_pass(self) -> list[str]:
        """Inspecciona todos los subsistemas internos y reinicia los que hayan caído."""
        recovered: list[str] = []

        if self.queue_mgr._running and self._can_attempt_heal("queue"):
            try:
                q_events = await self.queue_mgr.check_and_heal_workers()
                if q_events:
                    summary = " | ".join(q_events)
                    self._record_heal_success("queue", summary)
                    recovered.append(summary)
                    await self._notify_owner(
                        "🛡️ **Auto-Reparación · Cola de Trabajos**\n"
                        f"`{DIVIDER}`\n"
                        f"└ **Recuperado:** `{summary[:500]}`"
                    )
            except Exception as exc:
                fails = self._record_heal_failure("queue")
                logger.error("Fallo auto-reparando cola (#%s): %s", fails, exc, exc_info=True)

        if self.live_monitor is not None and self.live_monitor._running and self._can_attempt_heal("live_monitor"):
            try:
                live_event = await self.live_monitor.heal_task()
                if live_event:
                    self._record_heal_success("live_monitor", live_event)
                    recovered.append(live_event)
                    await self._notify_owner(
                        "🛡️ **Auto-Reparación · Monitor /canales**\n"
                        f"`{DIVIDER}`\n"
                        f"└ **Recuperado:** `{live_event[:500]}`"
                    )
            except Exception as exc:
                fails = self._record_heal_failure("live_monitor")
                logger.error("Fallo auto-reparando monitor en vivo (#%s): %s", fails, exc, exc_info=True)

        if self.direct_store.enabled and not self.direct_store.is_healthy() and self._can_attempt_heal("direct_http"):
            try:
                http_event = await self.direct_store.heal()
                if http_event:
                    self._record_heal_success("direct_http", http_event)
                    recovered.append(http_event)
                    await self._notify_owner(
                        "🛡️ **Auto-Reparación · Servidor HTTP /ls**\n"
                        f"`{DIVIDER}`\n"
                        f"└ **Recuperado:** `{http_event[:500]}`"
                    )
            except Exception as exc:
                fails = self._record_heal_failure("direct_http")
                logger.error("Fallo auto-reparando DirectLinkStore (#%s): %s", fails, exc, exc_info=True)

        saved_session = self.config.user_session_string or await self.db.get_setting("user_session_string", "")
        if (
            saved_session
            and not self.user_session.is_connected
            and not self.user_session.login_in_progress
            and self._can_attempt_heal("user_session")
        ):
            try:
                await self.user_session.start_with_session(saved_session)
                msg = f"Cuenta Telegram reconectada ({self.user_session.status_label()})"
                self._record_heal_success("user_session", msg)
                recovered.append(msg)
                await self._notify_owner(
                    "🛡️ **Auto-Reparación · Cuenta Telegram**\n"
                    f"`{DIVIDER}`\n"
                    f"└ **Estado:** `{msg}`"
                )
            except Exception as exc:
                fails = self._record_heal_failure("user_session")
                logger.warning("No se pudo reconectar sesión de usuario (#%s): %s", fails, exc)

        return recovered

    async def _post_update_to_results_channel(self, summary_text: str) -> None:
        if not hasattr(self.db, "get_effective_output_channel"):
            return
        try:
            out_cid, out_title = await self.db.get_effective_output_channel(
                self.config.owner_id,
                getattr(self.config, "default_output_channel_id", 0),
            )
        except Exception as exc:
            logger.debug("No se pudo resolver canal de resultados para aviso de actualización: %s", exc)
            return

        if not out_cid:
            return

        from core.git_updater import format_update_channel_announcement

        msg = format_update_channel_announcement(summary_text)
        try:
            await safe_send_message(self.client, int(out_cid), msg, disable_web_page_preview=True)
            logger.info("Aviso de actualización publicado en canal de resultados (%s).", out_title or out_cid)
        except Exception as exc:
            logger.warning("No se pudo publicar aviso de actualización en canal %s: %s", out_cid, exc)

    async def handle_startup_notices(self, auditor: ModuleAuditor) -> None:
        """Envía avisos tras caída previa del proceso o tras /update, y audita al inicio."""
        await asyncio.sleep(2.0)

        db_rec = str(getattr(self.db, "last_recovery_note", "") or "").strip()
        if db_rec:
            self.db.last_recovery_note = ""
            await self._notify_owner(
                "🛠️ **Auto-Reparación · Base de Datos Recuperada**\n"
                f"`{DIVIDER}`\n"
                f"├ **Acción:** `{safe_code(db_rec, 260)}`\n"
                "└ **Estado:** `Bot operativo automáticamente`"
            )

        crash_info = read_and_clear_crash_marker(self.config.data_dir)
        if crash_info:
            restarts = int(crash_info.get("process_restarts", 1) or 1)
            self.stats.process_restarts = restarts
            exit_code = crash_info.get("exit_code", "?")
            downtime = float(crash_info.get("downtime_sec", 0.0) or 0.0)
            reason = safe_code(crash_info.get("reason") or "Cierre inesperado del proceso", 340)
            inc_id = str(crash_info.get("incident_id") or "").strip()
            if inc_id and hasattr(self.db, "record_agent_incident"):
                with contextlib.suppress(Exception):
                    await self.db.record_agent_incident(
                        {
                            "incident_id": inc_id,
                            "fingerprint": "",
                            "severity": "critical",
                            "source": "supervisor",
                            "module": str(crash_info.get("module") or "bot"),
                            "exception_type": str(crash_info.get("exception_type") or "ProcessCrash"),
                            "exit_code": int(exit_code) if isinstance(exit_code, int) else None,
                            "summary": str(crash_info.get("reason") or ""),
                            "traceback": str(crash_info.get("traceback") or ""),
                            "context": {"process_restarts": restarts, "downtime_sec": downtime},
                            "sent_status": "supervisor_recorded",
                            "timestamp": int(float(crash_info.get("recorded_at") or time.time())),
                        }
                    )
            self.stats.last_event_summary = f"Proceso recuperado (exit={exit_code})"
            self.stats.last_event_at = time.time()
            inc_row = f"├ **Incidente:** `{safe_code(inc_id, 48)}`\n" if inc_id else ""
            await self._notify_owner(
                "🛡️ **Auto-Reparación · Proceso Recuperado**\n"
                f"`{DIVIDER}`\n"
                f"{inc_row}"
                f"├ **Código de salida:** `{exit_code}`\n"
                f"├ **Tiempo de caída:** `{human_duration(downtime)}`\n"
                f"├ **Reinicios en esta sesión:** `{restarts}`\n"
                f"└ **Detalle:** `{reason}`"
            )

        from core.git_updater import (
            build_git_range_summary,
            choose_update_channel_summary,
            get_current_git_sha,
            load_bundled_release_notes,
        )

        pending_update = await self.db.get_setting("pending_post_update_audit", "")
        pending_chan_note = await self.db.get_setting("pending_update_channel_notice", "")
        prev_sha = await self.db.get_setting("last_announced_git_sha", "")
        last_rel_id = await self.db.get_setting("last_announced_release_id", "")
        cur_sha = await get_current_git_sha(self.config.base_dir)
        bundled_note = load_bundled_release_notes(self.config.base_dir)
        cur_rel_id = str((bundled_note or {}).get("release_id") or "").strip()
        has_new_bundled_release = bool(cur_rel_id and cur_rel_id != last_rel_id)
        external_git_update = bool(pending_update != "1" and not pending_chan_note and prev_sha and cur_sha and prev_sha != cur_sha)
        needs_git_summary = bool(not pending_chan_note and cur_sha and (
            external_git_update or (pending_update == "1" and (not prev_sha or prev_sha != cur_sha))
        ))

        external_summary = ""
        if needs_git_summary:
            try:
                # Si el SHA previo no existe o coincide, tomar el último commit como referencia.
                external_summary = await build_git_range_summary(
                    self.config.base_dir,
                    before_sha=prev_sha if prev_sha and prev_sha != cur_sha else "",
                    after_sha=cur_sha,
                )
            except Exception as exc:
                logger.warning("No se pudo generar el resumen de la actualización: %s", exc)

        if pending_update == "1" or pending_chan_note or external_git_update or has_new_bundled_release:
            await self.db.set_setting("pending_post_update_audit", "")
            await self.db.set_setting("pending_update_channel_notice", "")

            chan_summary = choose_update_channel_summary(
                pending_summary=pending_chan_note,
                external_summary=external_summary,
                bundled_note=bundled_note,
                use_bundled_note=has_new_bundled_release,
            )

            if has_new_bundled_release and cur_rel_id and callable(getattr(self.db, "set_setting", None)):
                await self.db.set_setting("last_announced_release_id", cur_rel_id)

            if chan_summary:
                await self._post_update_to_results_channel(chan_summary)
                if cur_sha and callable(getattr(self.db, "set_setting", None)):
                    await self.db.set_setting("last_announced_git_sha", cur_sha)
            else:
                logger.warning(
                    "Se omitió el anuncio de actualización: no hay un resumen verificable de los cambios."
                )
                await self._notify_owner(
                    "⚠️ La actualización se aplicó, pero no se publicó un anuncio genérico: "
                    "no se pudo recuperar un resumen verificable de los cambios."
                )

            report = await auditor.run_full_audit(trigger="post_update")
            from core.module_auditor import format_audit_report

            await self._notify_owner(format_audit_report(report))
            return

        trigger = "post_crash" if crash_info else "startup"
        report = await auditor.run_full_audit(trigger=trigger)
        if not report.overall_ok:
            from core.module_auditor import format_audit_report

            await self._notify_owner(format_audit_report(report))
        elif crash_info:
            await self._notify_owner(
                f"🧪 **Auditoría post-recuperación:** `{report.ok_count}/{len(report.results)}` módulos OK"
                + (f" · `{report.warn_count}` avisos." if report.warn_count else ".")
            )
