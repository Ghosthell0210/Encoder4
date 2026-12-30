"""Handlers exclusivos del dueño/administrador (/admin, /live, /usage, /audit, /update, /login, etc.)."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import json
import logging
import os
import re
import secrets
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hydrogram import Client, filters
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import (
    BotConfig,
    _detect_cgroup_cpu_threads,
    _detect_cgroup_ram_gb,
    _detect_disk_gb,
    apply_runtime_settings_to_config,
)
from core import net_guard
from core.database import Database
from core.ffmpeg_bootstrap import ensure_playwright_chromium, ensure_ytdlp
from core.git_updater import pull_from_github_detailed
from core.health_backup import (
    MAX_RESTORE_JSON_BYTES,
    HealthMonitor,
    build_safe_backup_payload,
    format_restore_report,
    is_sensitive_setting_key,
    sanitize_url_for_log,
    validate_and_merge_backup_payload,
    write_backup_json_temp,
)
from core.error_dossier import daily_error_log_path, read_daily_error_summary
from core.incident_reporter import redact_secrets
from core.logger_setup import read_last_log_lines
from core.module_auditor import (
    ModuleAuditor,
    collect_antiflood_snapshot,
    format_audit_report,
    pre_restart_validate,
)
from core.queue_manager import QueueManager
from core.resource_monitor import quick_owner_telemetry, recommended_panel_specs, sample_live_resources
from core.ui_helpers import (
    DIVIDER,
    build_admin_keyboard,
    build_admin_limits_keyboard,
    build_restart_confirm_keyboard,
    human_duration,
    human_size,
    safe_code,
    safe_edit_text,
    safe_reply_text,
    safe_send_message,
)
from core.user_session import UserSessionManager
from core.web_sniffer import clear_failed_dns_cache
from core.youtube_fallback import (
    _redact_url_for_log,
    classify_youtube_error,
    clear_youtube_cookies_file,
    extract_youtube_video_id,
    inspect_youtube_cookies_file,
    resolve_youtube_cookies_path,
    save_youtube_cookies_atomic,
)

if TYPE_CHECKING:
    from core.self_healer import SelfHealingSupervisor

logger = logging.getLogger("hydrocompress.admin_handlers")


def parse_exact_limits_text(raw_text: str, *, active_field: str = "") -> dict[str, Any]:
    """Interpreta entradas exactas del dueño como '10gb ram 6 cpu 50gb disco cola 3' o un número puntual."""
    txt = (raw_text or "").strip()
    if not txt:
        raise ValueError("Envía al menos un valor numérico o 'auto'.")

    low = txt.lower()
    if re.fullmatch(r"(?:auto|reset|restablecer|automatico|automático)", low):
        return {"reset_auto": True}

    out: dict[str, Any] = {}
    bare_num = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*(?:gb|gib|cpu|cpus|hilos?|cores?)?", low)
    if bare_num and active_field in {"ram", "cpu", "disk", "cola", "usuario", "reserva", "extraccion"}:
        val = float(bare_num.group(1).replace(",", "."))
        if active_field == "ram":
            out["max_ram_gb"] = round(max(0.5, min(512.0, val)), 2)
        elif active_field == "cpu":
            out["max_cpu_threads"] = max(1, min(32, int(round(val))))
        elif active_field == "disk":
            out["max_disk_gb"] = round(max(5.0, min(100000.0, val)), 1)
        elif active_field == "cola":
            out["max_concurrent_jobs"] = max(1, min(12, int(round(val))))
        elif active_field == "usuario":
            out["max_user_concurrent_jobs"] = max(1, min(12, int(round(val))))
        elif active_field == "reserva":
            out["disk_reserve_gb"] = round(max(0.25, min(500.0, val)), 2)
        elif active_field == "extraccion":
            out["max_extract_gb"] = round(max(1.0, min(1000.0, val)), 1)
        return out

    _SIZE_KEY_MAP = {
        "ram": "max_ram_gb",
        "mem": "max_ram_gb",
        "memoria": "max_ram_gb",
        "disco": "max_disk_gb",
        "disk": "max_disk_gb",
        "hdd": "max_disk_gb",
        "ssd": "max_disk_gb",
        "espacio": "max_disk_gb",
        "reserva": "disk_reserve_gb",
        "reserve": "disk_reserve_gb",
        "extraccion": "max_extract_gb",
        "extracción": "max_extract_gb",
        "extract": "max_extract_gb",
    }
    _COUNT_KEY_MAP = {
        "cpu": "max_cpu_threads",
        "cpus": "max_cpu_threads",
        "hilo": "max_cpu_threads",
        "hilos": "max_cpu_threads",
        "thread": "max_cpu_threads",
        "threads": "max_cpu_threads",
        "core": "max_cpu_threads",
        "cores": "max_cpu_threads",
        "nucleo": "max_cpu_threads",
        "núcleo": "max_cpu_threads",
        "nucleos": "max_cpu_threads",
        "núcleos": "max_cpu_threads",
        "cola": "max_concurrent_jobs",
        "concurrencia": "max_concurrent_jobs",
        "simultaneo": "max_concurrent_jobs",
        "simultáneo": "max_concurrent_jobs",
        "simultaneos": "max_concurrent_jobs",
        "simultáneos": "max_concurrent_jobs",
        "job": "max_concurrent_jobs",
        "jobs": "max_concurrent_jobs",
        "trabajo": "max_concurrent_jobs",
        "trabajos": "max_concurrent_jobs",
        "usuario": "max_user_concurrent_jobs",
        "usuarios": "max_user_concurrent_jobs",
        "usr": "max_user_concurrent_jobs",
    }

    def _assign(target: str, num_raw: str) -> None:
        num = float(num_raw.replace(",", "."))
        if target == "max_ram_gb":
            out[target] = round(max(0.5, min(512.0, num)), 2)
        elif target == "max_cpu_threads":
            out[target] = max(1, min(32, int(round(num))))
        elif target == "max_disk_gb":
            out[target] = round(max(5.0, min(100000.0, num)), 1)
        elif target == "disk_reserve_gb":
            out[target] = round(max(0.25, min(500.0, num)), 2)
        elif target == "max_extract_gb":
            out[target] = round(max(1.0, min(1000.0, num)), 1)
        elif target == "max_concurrent_jobs":
            out[target] = max(1, min(12, int(round(num))))
        elif target == "max_user_concurrent_jobs":
            out[target] = max(1, min(12, int(round(num))))

    pair_re = re.compile(
        r"(?P<val_first>\d+(?:[.,]\d+)?)\s*"
        r"(?:(?P<unit_first>gb|gib)\s*(?:de\s*)?(?P<key_after_unit>ram|mem(?:oria)?|disco|disk|hdd|ssd|espacio|reserva|reserve|extracci[oó]n|extract)\b"
        r"|(?:de\s*|en\s*|por\s*)?(?P<key_after_num>cpus?|hilos?|threads?|cores?|n[uú]cleos?|en\s*cola|cola|trabajos?\s*simult[aá]neos?|trabajos?|jobs?|por\s*usuario|usuario|usr|ram|disco|disk)\b)"
        r"|(?P<key_first>por[_\s-]*usuario|max[_\s-]*(?:user|usr)|usuario|usr|ram|mem(?:oria)?|cpus?|hilos?|threads?|cores?|n[uú]cleos?|disco|disk|hdd|ssd|espacio|reserva|reserve|extracci[oó]n|extract|cola|concurrencia|simult[aá]neos?|jobs?|trabajos?)"
        r"\s*(?:[:=]|es|de)?\s*(?P<val_after>\d+(?:[.,]\d+)?)\s*(?:gb|gib|cpus?|hilos?|cores?)?",
        flags=re.IGNORECASE,
    )

    for m in pair_re.finditer(low):
        if m.group("val_first") is not None:
            raw_k = (m.group("key_after_unit") or m.group("key_after_num") or "").strip()
            raw_v = m.group("val_first")
        else:
            raw_k = (m.group("key_first") or "").strip()
            raw_v = m.group("val_after") or ""

        k_norm = re.sub(r"[\s_-]+", " ", raw_k)
        if any(tok in k_norm for tok in ("usuario", "max user", "max usr", "usr")):
            _assign("max_user_concurrent_jobs", raw_v)
            continue
        if "en cola" in k_norm:
            _assign("max_concurrent_jobs", raw_v)
            continue
        first_word = k_norm.split()[0] if k_norm else ""
        target = _SIZE_KEY_MAP.get(first_word) or _COUNT_KEY_MAP.get(first_word)
        if target:
            _assign(target, raw_v)

    if not out:
        raise ValueError(
            "No entendí los límites. Ejemplo: `10gb ram 6 cpu 50gb disco cola 3 usuario 1` o `auto`."
        )
    return out


def register_admin_handlers(
    app: Client,
    config: BotConfig,
    db: Database,
    queue_mgr: QueueManager,
    user_session: UserSessionManager,
    module_auditor: ModuleAuditor | None = None,
    self_healer: SelfHealingSupervisor | None = None,
    on_restart_requested: Callable[[], Awaitable[None]] | None = None,
    direct_store: Any | None = None,
    health_monitor: HealthMonitor | None = None,
    webapp_runtime: dict[str, Any] | None = None,
) -> None:
    """Registra todos los comandos y callbacks de administración exclusivos para OWNER_ID."""
    _wa_runtime = webapp_runtime if webapp_runtime is not None else {}

    async def _is_owner(msg_or_cb: Message | CallbackQuery) -> bool:
        user = msg_or_cb.from_user
        return bool(user and user.id == config.owner_id)

    initial_cpu_cap = max(
        int(getattr(config, "detected_cpu_threads", 0) or 0),
        int(getattr(config, "max_cpu_threads", 1) or 1),
        min(32, int(os.cpu_count() or 1)),
        1,
    )

    def _effective_cpu_cap() -> int:
        return max(initial_cpu_cap, int(getattr(config, "max_cpu_threads", 1) or 1), 1)

    async def _render_admin_panel() -> tuple[str, object]:
        settings = await db.get_all_settings()
        apply_runtime_settings_to_config(config, settings)
        access_mode = settings.get("access_mode", "private")
        max_jobs = int(settings.get("max_concurrent_jobs", str(queue_mgr.concurrency_limit)))
        max_user_jobs = int(settings.get("max_user_concurrent_jobs", str(getattr(config, "max_user_concurrent_jobs", 1))))
        threads = int(settings.get("max_threads", str(config.max_cpu_threads)))
        uploader = settings.get("large_file_uploader", config.large_file_uploader)
        alerts = settings.get("error_alerts", "1") == "1"
        active, pending = queue_mgr.get_queue_snapshot() if hasattr(queue_mgr, "get_queue_snapshot") else ([], [])
        t_per_job = queue_mgr.threads_per_job() if hasattr(queue_mgr, "threads_per_job") else threads
        telem = quick_owner_telemetry(config.work_dir, t_per_job)
        heals = self_healer.stats.internal_restarts if self_healer else 0
        restarts = self_healer.stats.process_restarts if self_healer else 0
        px_summary = net_guard.get_net_guard().proxy_status_summary()
        px_label = f"ON ({px_summary['count']}: {px_summary['active_masked']})" if px_summary["enabled"] else "OFF (conexión directa)"
        net_snap = await asyncio.to_thread(collect_antiflood_snapshot, config, queue_mgr)
        tg_badge = "TgCrypto OK" if net_snap["tgcrypto_active"] else "TgCrypto FALTA"
        ram_gb = float(getattr(config, "max_ram_gb", 4.0) or 4.0)
        disk_gb = float(getattr(config, "max_disk_gb", 30.0) or 30.0)
        res_gb = float(getattr(config, "disk_reserve_gb", 2.0) or 2.0)
        cpu_mode = "Manual" if str(getattr(config, "cpu_limit_mode", "auto")) == "manual" else "Auto"
        ram_mode = "Exacto" if str(getattr(config, "ram_limit_mode", "auto")) == "manual" else "Auto"
        disk_mode = "Exacto" if str(getattr(config, "disk_limit_mode", "auto")) == "manual" else "Auto"
        ram_budget_bytes = int(ram_gb * (1024**3))
        ram_pct = (telem.bot_ram_bytes / ram_budget_bytes * 100.0) if ram_budget_bytes > 0 else 0.0
        active_users = len({getattr(j, "user_id", 0) for j in active})
        pending_users = len({getattr(j, "user_id", 0) for j in pending})
        http_line = "Apagado"
        if direct_store is not None and hasattr(direct_store, "status_summary"):
            st = direct_store.status_summary()
            if not st["enabled"]:
                http_line = "Desactivado (DIRECT_LINK_ENABLED=0)"
            elif st["bind_error"]:
                http_line = f"⚠️ Error puerto {st['port']}"
            elif st["listening"]:
                eff_url = st["public_base_url"] or "sin URL pública (/seturl)"
                http_line = f"ON :{st['port']} ({st['port_source']}) → {eff_url}"
            else:
                http_line = f"Inactivo (puerto {st['port']})"

        lines = [
            "🛠️ **HYDROCOMPRESS · CENTRO DE ADMINISTRACIÓN**",
            f"`{DIVIDER}`",
            "📥 **COLA Y ACCESO**",
            f"├ Acceso: `{'Público' if access_mode == 'public' else 'Privado (lista blanca)'}`",
            f"├ Trabajos: `{len(active)}/{max_jobs} activos` · `{len(pending)} en espera`",
            f"└ Usuarios en cola: `{active_users} activos · {pending_users} en espera` · Máx/usr: `{max_user_jobs}`",
            "",
            "🖥️ **RECURSOS DEL BOT**",
            f"├ CPU: `{telem.cpu_pct:.1f}%` · `{threads}/{_effective_cpu_cap()} hilos` ({cpu_mode})",
            f"├ RAM Bot: `{human_size(telem.bot_ram_bytes)} / {ram_gb:g} GiB` · `{ram_pct:.1f}%` ({ram_mode})",
            f"├ RAM Host: `{human_size(telem.ram_used_bytes)} / {human_size(telem.ram_total_bytes)}`",
            f"└ Disco: `{human_size(telem.disk_free_bytes)} libre` · Tope `{disk_gb:g} GiB` · Reserva `{res_gb:g} GiB` ({disk_mode})",
            "",
            "🌐 **RED Y SERVICIOS**",
            f"├ Red: `{net_snap['mtproto_sockets']} sockets / {net_snap['mtproto_workers']} partes` · {tg_badge}",
            f"├ Conexiones: `TCP {net_snap['tcp_connections']} · UDP {net_snap['udp_connections']}` · P2P=OFF",
            f"├ Subida >2GB: `{uploader}`",
            f"├ Servidor HTTP /ls: `{safe_code(http_line, 64)}`",
            f"└ Proxies web: `{safe_code(px_label, 52)}`",
            "",
            "🧰 **ESTADO INTERNO**",
            f"├ Cuenta Premium: `{user_session.status_label()}`",
            f"├ Auto-reparaciones: `{heals}` internas · `{restarts}` reinicios",
            f"└ Alertas de error: `{'ACTIVAS' if alerts else 'SILENCIADAS'}`",
        ]
        kb = build_admin_keyboard(access_mode, max_jobs, threads, uploader, alerts)
        return "\n".join(lines), kb

    async def _render_limits_view(note: str = "") -> tuple[str, InlineKeyboardMarkup]:
        settings = await db.get_all_settings()
        apply_runtime_settings_to_config(config, settings)
        ram_gb = float(getattr(config, "max_ram_gb", 4.0) or 4.0)
        cpu_threads = int(getattr(config, "max_cpu_threads", 1) or 1)
        disk_gb = float(getattr(config, "max_disk_gb", 30.0) or 30.0)
        reserve_gb = float(getattr(config, "disk_reserve_gb", 2.0) or 2.0)
        extract_gb = float(getattr(config, "max_extract_gb", 20.0) or 20.0)
        max_jobs = int(settings.get("max_concurrent_jobs", str(getattr(queue_mgr, "concurrency_limit", 3))))
        max_user_jobs = int(settings.get("max_user_concurrent_jobs", str(getattr(config, "max_user_concurrent_jobs", 1))))

        telem = quick_owner_telemetry(config.work_dir, cpu_threads)
        ram_mode = "EXACTO" if str(getattr(config, "ram_limit_mode", "auto")) == "manual" else "AUTO"
        cpu_mode = "EXACTO" if str(getattr(config, "cpu_limit_mode", "auto")) == "manual" else "AUTO"
        disk_mode = "EXACTO" if str(getattr(config, "disk_limit_mode", "auto")) == "manual" else "AUTO"
        ram_budget_bytes = int(ram_gb * (1024**3))
        ram_pct = (telem.bot_ram_bytes / ram_budget_bytes * 100.0) if ram_budget_bytes > 0 else 0.0

        lines = [
            "🎛️ **HYDROCOMPRESS · LÍMITES Y HARDWARE**",
            f"`{DIVIDER}`",
            "🖥️ **RECURSOS ASIGNADOS**",
            f"├ RAM ({ram_mode}): `{ram_gb:g} GiB` · Actual: `{human_size(telem.bot_ram_bytes)} ({ram_pct:.1f}%)`",
            f"├ CPU ({cpu_mode}): `{cpu_threads} hilos` · Detectados: `{_effective_cpu_cap()}`",
            f"└ Disco ({disk_mode}): `{disk_gb:g} GiB` · Reserva: `{reserve_gb:g} GiB`",
            "",
            "⚙️ **LÍMITES DE TRABAJO**",
            f"├ Extracción máxima: `{extract_gb:g} GiB`",
            f"├ Cola global: `{max_jobs}` trabajos",
            f"└ Por usuario: `{max_user_jobs}` simultáneos",
            "",
            "💡 _Usa los botones o /limites para ajustar estos valores._",
        ]
        if note:
            lines.append(f"\n✅ {note}")
        kb = build_admin_limits_keyboard(
            ram_gb=ram_gb,
            cpu_threads=cpu_threads,
            disk_gb=disk_gb,
            reserve_gb=reserve_gb,
            extract_gb=extract_gb,
            max_jobs=max_jobs,
            max_user_jobs=max_user_jobs,
        )
        return "\n".join(lines), kb

    async def _apply_limits_payload(parsed: dict[str, Any]) -> str:
        nonlocal initial_cpu_cap
        if parsed.get("reset_auto"):
            det_cpu = _detect_cgroup_cpu_threads() or initial_cpu_cap or 6
            det_ram = _detect_cgroup_ram_gb() or float(getattr(config, "detected_ram_gb", 4.0) or 4.0)
            det_disk = _detect_disk_gb(config.work_dir, config.links_dir) or float(getattr(config, "detected_disk_gb", 30.0) or 30.0)
            initial_cpu_cap = max(initial_cpu_cap, det_cpu)
            updates = {
                "cpu_limit_mode": "auto",
                "ram_limit_mode": "auto",
                "disk_limit_mode": "auto",
                "max_threads": str(det_cpu),
                "max_ram_gb": f"{round(max(0.5, det_ram), 2):g}",
                "max_disk_gb": f"{round(max(5.0, det_disk), 1):g}",
                "disk_reserve_gb": "2",
                "max_extract_gb": "20",
                "max_concurrent_jobs": "3",
                "max_user_concurrent_jobs": "1",
            }
            for k, v in updates.items():
                await db.set_setting(k, v)
            apply_runtime_settings_to_config(config, updates)
            if hasattr(queue_mgr, "set_concurrency_limit"):
                await queue_mgr.set_concurrency_limit(3, persist=False)
            else:
                queue_mgr.concurrency_limit = 3
            return f"Modo automático restaurado ({det_cpu} CPU · {det_ram:g} GiB RAM · {det_disk:g} GiB Disco · Cola 3)."

        changed_parts: list[str] = []
        updates_map: dict[str, str] = {}
        if "max_ram_gb" in parsed:
            v = float(parsed["max_ram_gb"])
            updates_map["max_ram_gb"] = f"{v:g}"
            updates_map["ram_limit_mode"] = "manual"
            changed_parts.append(f"RAM={v:g} GB")
        if "max_cpu_threads" in parsed:
            v_int = int(parsed["max_cpu_threads"])
            initial_cpu_cap = max(initial_cpu_cap, v_int)
            updates_map["max_threads"] = str(v_int)
            updates_map["cpu_limit_mode"] = "manual"
            changed_parts.append(f"CPU={v_int}")
        if "max_disk_gb" in parsed:
            v = float(parsed["max_disk_gb"])
            updates_map["max_disk_gb"] = f"{v:g}"
            updates_map["disk_limit_mode"] = "manual"
            changed_parts.append(f"Disco={v:g} GB")
        if "disk_reserve_gb" in parsed:
            v = float(parsed["disk_reserve_gb"])
            updates_map["disk_reserve_gb"] = f"{v:g}"
            changed_parts.append(f"Reserva={v:g} GB")
        if "max_extract_gb" in parsed:
            v = float(parsed["max_extract_gb"])
            updates_map["max_extract_gb"] = f"{v:g}"
            changed_parts.append(f"Extracción={v:g} GB")
        if "max_concurrent_jobs" in parsed:
            c_int = int(parsed["max_concurrent_jobs"])
            updates_map["max_concurrent_jobs"] = str(c_int)
            changed_parts.append(f"Cola={c_int}")
        if "max_user_concurrent_jobs" in parsed:
            u_int = int(parsed["max_user_concurrent_jobs"])
            updates_map["max_user_concurrent_jobs"] = str(u_int)
            changed_parts.append(f"Máx/Usuario={u_int}")

        for k, v in updates_map.items():
            await db.set_setting(k, v)
        apply_runtime_settings_to_config(config, updates_map)
        if "max_concurrent_jobs" in parsed:
            c_val = int(parsed["max_concurrent_jobs"])
            if hasattr(queue_mgr, "set_concurrency_limit"):
                await queue_mgr.set_concurrency_limit(c_val, persist=False)
            else:
                queue_mgr.concurrency_limit = c_val
        if "max_user_concurrent_jobs" in parsed and hasattr(queue_mgr, "notify_scheduler"):
            await queue_mgr.notify_scheduler()
        return "Actualizado: " + " · ".join(changed_parts)

    pending_restart_tokens: dict[str, float] = {}

    def _prune_restart_tokens() -> None:
        now = time.monotonic()
        expired = [tok for tok, exp in pending_restart_tokens.items() if now >= exp]
        for tok in expired:
            pending_restart_tokens.pop(tok, None)

    async def _trigger_restart_flow(target_msg: Message, *, force: bool = False, edit_target: bool = False) -> None:
        if on_restart_requested is None:
            reply_fn = safe_edit_text if edit_target else safe_reply_text
            await reply_fn(target_msg, "⚠️ El reinicio limpio no está configurado en este entorno.")
            return

        active, pending = queue_mgr.get_queue_snapshot()
        if (active or pending) and not force:
            _prune_restart_tokens()
            token = secrets.token_hex(4)
            pending_restart_tokens[token] = time.monotonic() + 120.0
            lines = [
                "⚠️ **Hay trabajos en curso antes de reiniciar**",
                f"`{DIVIDER}`",
                f"├ **Activos:** `{len(active)}`",
                f"└ **En espera:** `{len(pending)}`",
            ]
            if active:
                lines.append("\n⚙️ **En ejecución ahora:**")
                for job in active[:4]:
                    lines.append(f"• `{job.job_id}` — `{safe_code(job.filename, 36)}` (`{safe_code(job.stage, 28)}`)")
            lines.append(
                "\nSi confirmas, se cancelarán los trabajos actuales y el bot se reiniciará de inmediato.\n"
                "*(Atajo directo: `/restart force` o `/reiniciar forzar`)*"
            )
            kb = build_restart_confirm_keyboard(token)
            if edit_target:
                await safe_edit_text(target_msg, "\n".join(lines), reply_markup=kb, disable_web_page_preview=True)
            else:
                await safe_reply_text(target_msg, "\n".join(lines), reply_markup=kb, disable_web_page_preview=True)
            return

        clear_failed_dns_cache()
        notice = (
            "♻️ **Forzando reinicio del bot ahora...**"
            if (active or pending)
            else "♻️ **Reiniciando bot ahora...**"
        )
        if edit_target:
            await safe_edit_text(target_msg, notice)
        else:
            await safe_reply_text(target_msg, notice)
        if hasattr(db, "checkpoint"):
            try:
                await db.checkpoint(backup=True)
            except Exception as exc:
                logger.warning("No se pudo volcar BD/espejo antes de reiniciar: %s", exc)
        await asyncio.sleep(0.6)
        await on_restart_requested()

    def _admin_sub_kb(refresh_cb: str = "") -> InlineKeyboardMarkup:
        row: list[InlineKeyboardButton] = []
        if refresh_cb:
            row.append(InlineKeyboardButton("🔁 Refrescar", callback_data=refresh_cb))
        row.append(InlineKeyboardButton("🛠️ Centro Admin", callback_data="adm:refresh"))
        row.append(InlineKeyboardButton("🏠 Menú", callback_data="menu:home"))
        return InlineKeyboardMarkup([row])

    def _admin_logs_kb(*, errors_view: bool = False) -> InlineKeyboardMarkup:
        refresh_cb = "adm:logs_err" if errors_view else "adm:logs"
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📄 Descargar Errores Hoy", callback_data="adm:logs_errdoc"),
                    InlineKeyboardButton("🧾 Ver Errores Hoy", callback_data="adm:logs_err"),
                ],
                [
                    InlineKeyboardButton("📜 Ver bot.log", callback_data="adm:logs"),
                    InlineKeyboardButton("📥 Descargar bot.log", callback_data="adm:logs_botdoc"),
                ],
                [
                    InlineKeyboardButton("🔁 Refrescar", callback_data=refresh_cb),
                    InlineKeyboardButton("🛠️ Centro Admin", callback_data="adm:refresh"),
                    InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
                ],
            ]
        )

    async def _render_live_text() -> str:
        snap = await sample_live_resources(
            work_dir=config.work_dir,
            links_dir=config.links_dir,
            bot_start_time=queue_mgr.bot_start_time,
            job_pids=queue_mgr.active_job_pids(),
        )
        active, pending = (
            queue_mgr.get_queue_snapshot()
            if hasattr(queue_mgr, "get_queue_snapshot")
            else ([], [])
        )
        ram_gb = float(getattr(config, "max_ram_gb", 4.0) or 4.0)
        ram_budget_bytes = int(ram_gb * (1024**3))
        ram_pct = (snap.bot_tree_ram_bytes / ram_budget_bytes * 100.0) if ram_budget_bytes > 0 else 0.0
        cpu_budget_pct = max(1, int(getattr(config, "max_cpu_threads", 1) or 1)) * 100

        lines = [
            "📡 **HYDROCOMPRESS · MONITOR EN VIVO**",
            f"`{DIVIDER}`",
            "🖥️ **RECURSOS DEL SERVIDOR**",
            f"├ CPU Bot / límite: `{snap.bot_tree_cpu_pct:.1f}% / {cpu_budget_pct}%` · Host: `{snap.host_cpu_pct:.1f}%`",
            f"├ RAM Bot / límite: `{human_size(snap.bot_tree_ram_bytes)} / {ram_gb:g} GiB` · Uso: `{ram_pct:.1f}%`",
            f"├ RAM Host: `{human_size(snap.host_ram_used_bytes)} / {human_size(snap.host_ram_total_bytes)}`",
            f"└ Disco temporal / libre: `{human_size(snap.temp_disk_bytes)} / {human_size(snap.disk_free_bytes)}`",
            "",
            "📊 **ACTIVIDAD**",
            f"├ Uptime: `{human_duration(snap.uptime_sec)}`",
            f"└ Cola: `{len(active)}/{queue_mgr.concurrency_limit} activos` · `{len(pending)} en espera`",
        ]
        if active:
            lines.append("\n⚙️ **Trabajos Activos:**")
            for j in active:
                pu = snap.per_job.get(j.job_id)
                res_txt = f" · `{pu.cpu_pct:.0f}% CPU · {human_size(pu.ram_bytes)}`" if pu else ""
                lines.append(
                    f"• `{j.job_id}` (`{safe_code(j.user_label, 28)}`): `{safe_code(j.stage, 36)}`{res_txt}"
                )
        return "\n".join(lines)

    async def _render_usage_text() -> str:
        rep = await db.get_resource_report(limit=5)
        if rep.total_measured == 0:
            return (
                "📈 **Consumo Real por Trabajo**\n"
                f"`{DIVIDER}`\n"
                "└ 📊 Aún no hay trabajos medidos en la base de datos."
            )
        rec_ram, rec_cpu, rec_disk = recommended_panel_specs(
            rep.max_ram_bytes, rep.max_cpu_pct, rep.max_disk_bytes
        )
        lines = [
            "📈 **HYDROCOMPRESS · CONSUMO POR TRABAJO**",
            f"`{DIVIDER}`",
            "📊 **MÉTRICAS REGISTRADAS**",
            f"├ Trabajos medidos: `{rep.total_measured}`",
            f"├ RAM pico / media: `{human_size(rep.max_ram_bytes)} / {human_size(rep.avg_ram_bytes)}`",
            f"├ CPU pico / media: `{rep.max_cpu_pct:.1f}% / {rep.avg_cpu_pct:.1f}%`",
            f"└ Disco pico / media: `{human_size(rep.max_disk_bytes)} / {human_size(rep.avg_disk_bytes)}`",
            "",
            "🧩 **REFERENCIA PARA PELICAN**",
            f"└ `{rec_ram:.1f} GiB RAM · {rec_cpu}% CPU · {rec_disk:.0f} GiB Disco`",
            "",
            "🕒 **ÚLTIMOS TRABAJOS**",
        ]
        for item in rep.recent:
            lines.append(
                f"• `{safe_code(item.filename, 28)}` (`{safe_code(item.codec, 12)}/{safe_code(item.resolution, 16)}`): "
                f"`{human_size(item.peak_ram_bytes)} RAM · {item.peak_cpu_pct:.0f}% CPU · {human_duration(item.elapsed_sec)}`"
            )
        return "\n".join(lines)

    def _render_logs_text(errors_only: bool = False) -> str:
        log_path = config.data_dir / "bot.log"
        tail = read_last_log_lines(log_path, lines=35, errors_only=errors_only)
        safe_tail = tail[-3300:].replace("```", "'''")
        label = "ÚLTIMOS ERRORES Y AVISOS" if errors_only else "ÚLTIMAS 35 LÍNEAS"
        state = "🔴 Vista filtrada de errores" if errors_only else "🟢 Registro general"
        return (
            "📜 **HYDROCOMPRESS · REGISTROS DEL BOT**\n"
            f"`{DIVIDER}`\n"
            "🗂️ **ARCHIVO Y ESTADO**\n"
            f"├ Archivo: `data/bot.log`\n"
            f"└ Vista: {state}\n\n"
            f"📋 **{label}**\n"
            f"```\n{safe_tail}\n```\n"
            "💡 _Usa los botones para consultar errores del día o descargar el registro completo._"
        )

    def _render_daily_errors_text() -> str:
        err_path, total, summary = read_daily_error_summary(config.data_dir, max_chars=2900, max_entries=6)
        safe_sum = summary.replace("```", "'''")
        return (
            "🧾 **HYDROCOMPRESS · DOSSIER DE ERRORES**\n"
            f"`{DIVIDER}`\n"
            "📊 **RESUMEN DEL DÍA**\n"
            f"├ Archivo: `{safe_code(err_path.name, 80)}`\n"
            f"└ Registros: `{total}`\n\n"
            "🔎 **CAUSAS Y DETALLES**\n"
            f"```\n{safe_sum}\n```\n"
            "💡 _Pulsa Descargar Errores Hoy o usa /logs errdoc para obtener el archivo completo._"
        )

    def _user_cap_summary(uid: int) -> tuple[int, int | None, int | None, int]:
        global_cap = (
            int(queue_mgr.get_global_user_cap())
            if hasattr(queue_mgr, "get_global_user_cap")
            else max(1, min(12, int(getattr(config, "max_user_concurrent_jobs", 1) or 1)))
        )
        custom_max = (
            queue_mgr.get_user_max_cap_override(uid)
            if hasattr(queue_mgr, "get_user_max_cap_override")
            else None
        )
        user_pref = (
            queue_mgr.get_user_selected_cap(uid)
            if hasattr(queue_mgr, "get_user_selected_cap")
            else None
        )
        ceiling = custom_max if custom_max is not None else global_cap
        return global_cap, custom_max, user_pref, ceiling

    async def _render_users_view() -> tuple[str, InlineKeyboardMarkup]:
        users = await db.list_users()
        global_cap = (
            int(queue_mgr.get_global_user_cap())
            if hasattr(queue_mgr, "get_global_user_cap")
            else max(1, min(12, int(getattr(config, "max_user_concurrent_jobs", 1) or 1)))
        )
        lines = [
            "👥 **HYDROCOMPRESS · USUARIOS AUTORIZADOS**",
            f"`{DIVIDER}`",
            "🔐 **ACCESO Y CAPACIDAD**",
            f"├ Usuarios registrados: `{len(users)}`",
            f"└ Límite global por usuario: `{global_cap}`",
            "",
            "📋 **LISTADO DE USUARIOS**",
        ]
        rows: list[list[InlineKeyboardButton]] = []
        btn_pair: list[InlineKeyboardButton] = []
        for u in users[:40]:
            uname = f"@{safe_code(u.username, 32)}" if u.username else "sin alias"
            tag = " *(Dueño)*" if u.user_id == config.owner_id else ""
            _g, custom_max, user_pref, ceiling = _user_cap_summary(u.user_id)
            cap_txt = f"techo={custom_max}" if custom_max is not None else f"global={ceiling}"
            eff_txt = min(user_pref, ceiling) if user_pref is not None else ceiling
            pref_txt = f" · usa={eff_txt}" if user_pref is not None else ""
            lines.append(f"• `{u.user_id}` ({uname}){tag} — `{cap_txt}{pref_txt}`")
            short_lbl = f"@{u.username[:10]}" if u.username else str(u.user_id)
            btn_pair.append(
                InlineKeyboardButton(
                    f"👤 {short_lbl} ({ceiling})",
                    callback_data=f"adm:ulim:{u.user_id}",
                )
            )
            if len(btn_pair) == 2:
                rows.append(btn_pair)
                btn_pair = []
        if btn_pair:
            rows.append(btn_pair)
        lines.append("\n*(Usa `/adduser <ID>`, `/deluser <ID>` o `/users limit <ID> <1..12|global>`)*")
        rows.append([InlineKeyboardButton("🔄 Actualizar", callback_data="adm:users"), InlineKeyboardButton("⬅️ Panel Admin", callback_data="adm:home")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def _render_users_text() -> str:
        text, _kb = await _render_users_view()
        return text

    async def _render_user_limit_editor(target_uid: int) -> tuple[str, InlineKeyboardMarkup]:
        u = await db.get_user(target_uid)
        uname = f"@{safe_code(u.username, 32)}" if (u and u.username) else "sin alias"
        global_cap, custom_max, user_pref, ceiling = _user_cap_summary(target_uid)
        eff_now = min(user_pref, ceiling) if user_pref is not None else ceiling
        lines = [
            f"👤 **HYDROCOMPRESS · LÍMITE DE USUARIO**",
            f"`{DIVIDER}`",
            "🔐 **IDENTIFICACIÓN**",
            f"├ Usuario: `{target_uid}`",
            f"└ Alias: `{uname}`",
            "",
            "⚙️ **CAPACIDAD ASIGNADA**",
            f"├ Techo: `{f'{custom_max} (propio)' if custom_max is not None else f'{global_cap} (global)'}`",
            f"├ Preferencia: `{user_pref if user_pref is not None else 'Sin limitar (usa techo)'}`",
            f"└ Límite efectivo: `{eff_now}` trabajos simultáneos",
            "",
            "💡 _Selecciona el máximo permitido para este usuario._",
        ]
        vals_row = [
            InlineKeyboardButton(
                f"✅ {n}" if custom_max == n else f"{n}",
                callback_data=f"adm:ulimset:{target_uid}:{n}",
            )
            for n in range(1, 7)
        ]
        global_lbl = f"✅ Global ({global_cap})" if custom_max is None else f"🌐 Global ({global_cap})"
        rows: list[list[InlineKeyboardButton]] = [
            vals_row[:3],
            vals_row[3:],
            [InlineKeyboardButton(global_lbl, callback_data=f"adm:ulimset:{target_uid}:0")],
            [
                InlineKeyboardButton("⬅️ Usuarios", callback_data="adm:users"),
                InlineKeyboardButton("🏠 Panel Admin", callback_data="adm:home"),
            ],
        ]
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def _render_incidents_text() -> str:
        incidents = await db.list_agent_incidents(limit=6) if hasattr(db, "list_agent_incidents") else []
        diagnostics = await db.list_agent_diagnostics(limit=4) if hasattr(db, "list_agent_diagnostics") else []
        agent_on = bool(getattr(config, "agent_enabled", False) and getattr(config, "agent_webhook_url", ""))
        api_on = bool(getattr(config, "agent_api_enabled", False) and getattr(config, "agent_auth_secret", ""))
        lines = [
            "🩺 **HYDROCOMPRESS · DIAGNÓSTICOS**",
            f"`{DIVIDER}`",
            "🔌 **SERVICIOS DEL AGENTE**",
            f"├ Webhook: `{'🟢 ACTIVO' if agent_on else '⚪ LOCAL'}`",
            f"└ API: `{'🟢 ON' if api_on else '⚪ OFF'}`",
            "",
            "📋 **INCIDENTES Y DIAGNÓSTICOS**",
        ]
        if incidents:
            lines.append("├ **Últimos incidentes:**")
            for inc in incidents:
                lines.append(
                    f"• `{inc.incident_id}` [`{inc.severity}`] `{safe_code(inc.module, 22)}` — `{safe_code(inc.summary, 90)}`"
                )
        else:
            lines.append("├ **Últimos incidentes:** `Sin incidentes registrados`")
        if diagnostics:
            lines.append("└ **Últimos diagnósticos:**")
            for dg in diagnostics:
                ref = f" ({dg.incident_id})" if dg.incident_id else ""
                lines.append(
                    f"• `{dg.diagnostic_id}`{ref}: `{safe_code(dg.root_cause or dg.summary, 95)}`"
                )
        else:
            lines.append("└ **Últimos diagnósticos:** `Sin diagnósticos recibidos`")
        return "\n".join(lines)

    def _render_proxy_status_text() -> str:
        summary = net_guard.get_net_guard().proxy_status_summary()
        if not summary["enabled"]:
            return (
                "🌐 **HYDROCOMPRESS · PROXIES WEB**\n"
                f"`{DIVIDER}`\n"
                "⚪ **ESTADO:** DESACTIVADO · Conexión directa\n\n"
                "⚙️ **COMANDOS**\n"
                "├ `/proxy add http://user:pass@ip:puerto`\n"
                "├ `/proxy set socks5://ip:1080,http://ip2:8080`\n"
                "└ `/proxy test` · `/proxy off`"
            )
        proxies = summary["proxies"]
        active_count = sum(1 for item in proxies if item["is_active"])
        cooldown_count = sum(1 for item in proxies if item["in_cooldown"])
        ready_count = max(0, len(proxies) - active_count - cooldown_count)
        lines = [
            "🌐 **HYDROCOMPRESS · PROXIES WEB**",
            f"`{DIVIDER}`",
            "🟢 **SERVICIO ACTIVO**",
            f"├ Configurados: `{summary['count']}`",
            f"├ En uso: `{active_count}` · Disponibles: `{ready_count}`",
            f"└ En espera: `{cooldown_count}`",
            "",
            "🔌 **NODOS CONFIGURADOS**",
        ]
        for idx, item in enumerate(proxies, start=1):
            if item["is_active"]:
                mark, state = "🟢", "En uso"
            elif item["in_cooldown"]:
                mark, state = "⏸️", "En espera"
            else:
                mark, state = "⚪", "Disponible"
            lines.append(
                f"{mark} **Nodo {idx}** · `{safe_code(item['masked'], 64)}`\n"
                f"   └ {state} · Fallos: `{item['failures']}`"
            )
        lines.append(
            "\n⚙️ **ACCIONES**\n"
            "├ `/proxy test` · Probar conexión\n"
            "├ `/proxy add <url>` · Añadir nodo\n"
            "└ `/proxy off` · Volver a conexión directa"
        )
        return "\n".join(lines)

    @app.on_message(filters.command("admin"))
    async def cmd_admin(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        text, kb = await _render_admin_panel()
        await message.reply_text(text, reply_markup=kb, disable_web_page_preview=True)

    @app.on_message(filters.command("live"))
    async def cmd_live(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        wait = await message.reply_text("📡 **Tomando telemetría en vivo...**")
        await safe_edit_text(
            wait,
            await _render_live_text(),
            reply_markup=_admin_sub_kb("adm:live"),
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command("usage"))
    async def cmd_usage(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        await safe_reply_text(
            message,
            await _render_usage_text(),
            reply_markup=_admin_sub_kb("adm:usage"),
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command("logs"))
    async def cmd_logs(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        log_path = config.data_dir / "bot.log"
        err_path = daily_error_log_path(config.data_dir)
        args = (message.text or "").split()[1:]
        sub = args[0].lower() if args else ""
        if sub in {"errdoc", "erroresfile", "errfile", "hoyfile"}:
            if not err_path.is_file():
                await message.reply_text("✅ No hay errores registrados hoy en el dossier diario.")
                return
            await message.reply_document(
                str(err_path),
                caption=f"🧾 Dossier diario de errores, causas y procedimiento (`{err_path.name}`)",
            )
            return
        if sub in {"hoy", "dossier", "causas"}:
            await safe_reply_text(
                message,
                _render_daily_errors_text(),
                reply_markup=_admin_logs_kb(errors_view=True),
            )
            return
        if sub in {"file", "txt", "doc", "archivo"}:
            if not log_path.is_file():
                await message.reply_text("📄 El archivo `bot.log` aún no existe.")
                return
            await message.reply_document(str(log_path), caption="📄 Registro completo `data/bot.log`")
            return

        errors_only = bool(sub in {"err", "error", "errors", "errores"})
        await safe_reply_text(
            message,
            _render_logs_text(errors_only=errors_only),
            reply_markup=_admin_logs_kb(errors_view=False),
        )

    @app.on_message(filters.command("audit"))
    async def cmd_audit(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        if module_auditor is None:
            await message.reply_text("⚠️ El auditor de módulos no está inicializado.")
            return
        wait = await message.reply_text("🧪 **Ejecutando auditoría completa de módulos y plugins...**")
        report = await module_auditor.run_full_audit(trigger="manual")
        await safe_edit_text(
            wait,
            format_audit_report(report),
            reply_markup=_admin_sub_kb("adm:audit"),
            disable_web_page_preview=True,
        )

    async def _run_update_flow(reply_target: Message, custom_note: str = "") -> None:
        wait = await safe_reply_text(reply_target, "🔄 **HYDROCOMPRESS · ACTUALIZACIÓN**\n`" + DIVIDER + "`\n📥 Consultando y descargando la versión disponible desde GitHub...")
        repo_root = Path.cwd()
        ok, msg, changed, summary = await pull_from_github_detailed(
            repo_root,
            app_dir=config.base_dir,
            custom_note=custom_note,
        )
        if not ok:
            await safe_edit_text(wait, "🔴 **HYDROCOMPRESS · ACTUALIZACIÓN**\n`" + DIVIDER + "`\n❌ **Descarga fallida**\n" + f"`{safe_code(msg, 300)}`")
            return
        if not changed:
            await safe_edit_text(wait, "🟢 **HYDROCOMPRESS · ACTUALIZACIÓN**\n`" + DIVIDER + "`\n✅ " + safe_code(msg, 300))
            return

        await safe_edit_text(
            wait,
            "🔄 **HYDROCOMPRESS · ACTUALIZACIÓN**\n`" + DIVIDER + "`\n" + f"✅ {safe_code(msg, 240)}\n\n🧪 **VALIDACIÓN PREVIA**\n└ Comprobando sintaxis e imports antes de reiniciar...",
        )
        valid, errs = await pre_restart_validate(config.base_dir)
        if not valid:
            await safe_edit_text(
                wait,
                "🟡 **HYDROCOMPRESS · VALIDACIÓN DE ACTUALIZACIÓN**\n`" + DIVIDER + "`\n⚠️ **Descarga completada; validación fallida:**\n"
                + "\n".join(f"• `{safe_code(e, 140)}`" for e in errs[:6]),
            )
            return

        await db.set_setting("pending_post_update_audit", "1")
        # Persistir el resumen generado a partir de los cambios reales descargados.
        # custom_note ya está incluido por summarize_update_changes; nunca guardar una nota vacía
        # que permita al arranque reutilizar accidentalmente notas de una versión anterior.
        await db.set_setting(
            "pending_update_channel_notice",
            summary.strip() or "• 🔧 **Corregido:** Ajustes de mantenimiento y estabilidad.",
        )
        await safe_edit_text(wait, "🟢 **HYDROCOMPRESS · ACTUALIZACIÓN**\n`" + DIVIDER + "`\n" + f"🚀 {safe_code(msg, 240)}\n\n♻️ **Validación correcta. Reiniciando el bot...**")
        if on_restart_requested is not None:
            if hasattr(db, "checkpoint"):
                try:
                    await db.checkpoint(backup=True)
                except Exception as exc:
                    logger.warning("No se pudo volcar BD/espejo antes de /update: %s", exc)
            await asyncio.sleep(0.8)
            await on_restart_requested()

    @app.on_message(filters.command("update"))
    async def cmd_update(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        raw_parts = (message.text or "").split(None, 1)
        custom_note = raw_parts[1].strip() if len(raw_parts) >= 2 else ""
        await _run_update_flow(message, custom_note=custom_note)

    @app.on_message(filters.command(["limites", "limits"]))
    async def cmd_limites(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        raw_parts = (message.text or "").split(None, 1)
        if len(raw_parts) >= 2 and raw_parts[1].strip():
            try:
                parsed = parse_exact_limits_text(raw_parts[1].strip())
                note = await _apply_limits_payload(parsed)
                text, kb = await _render_limits_view(note=note)
                await safe_reply_text(message, text, reply_markup=kb, disable_web_page_preview=True)
            except ValueError as exc:
                await safe_reply_text(message, f"⚠️ {safe_code(exc, 240)}")
            return
        text, kb = await _render_limits_view()
        await safe_reply_text(message, text, reply_markup=kb, disable_web_page_preview=True)

    @app.on_message(filters.command(["restart", "reiniciar"]))
    async def cmd_restart(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        args = [a.strip().lower() for a in (message.text or "").split()[1:]]
        force = any(a in {"force", "forzar", "-f", "ahora", "now", "yes", "si", "sí"} for a in args)
        await _trigger_restart_flow(message, force=force, edit_target=False)

    @app.on_message(filters.command("proxy"))
    async def cmd_proxy(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        raw_text = (message.text or "").strip()
        parts = raw_text.split(None, 2)
        sub = parts[1].lower() if len(parts) >= 2 else ""
        arg = parts[2].strip() if len(parts) >= 3 else ""

        if not sub or sub in {"status", "estado", "list"}:
            await safe_reply_text(
                message,
                _render_proxy_status_text(),
                reply_markup=_admin_sub_kb("adm:proxy"),
                disable_web_page_preview=True,
            )
            return

        if sub in {"off", "clear", "disable", "desactivar", "borrar"}:
            net_guard.clear_proxies()
            await db.set_setting("web_proxy_pool", "")
            clear_failed_dns_cache()
            await safe_reply_text(message, "🔌 **Proxies web desactivados.** Volviendo a conexión directa.")
            return

        if sub in {"test", "probar", "check"}:
            target = arg or (net_guard.get_active_proxy() or "")
            if not target:
                await safe_reply_text(message, "ℹ️ No hay ningún proxy configurado. Usa `/proxy add <url>`.")
                return
            try:
                valid = net_guard.validate_proxy_url(target)
            except ValueError as exc:
                await safe_reply_text(message, f"⚠️ **Proxy inválido:** `{safe_code(exc, 260)}`")
                return
            wait = await safe_reply_text(
                message,
                f"🧪 **Probando proxy `{safe_code(net_guard.mask_proxy_url(valid), 64)}`...**",
            )
            ok, latency_ms, detail = await net_guard.test_proxy_connectivity(valid)
            icon = "✅" if ok else "❌"
            await safe_edit_text(
                wait,
                f"{icon} **Prueba de proxy:** `{safe_code(net_guard.mask_proxy_url(valid), 64)}`\n"
                f"├ **Estado:** `{'Conectado' if ok else 'Error'}`\n"
                f"├ **Latencia:** `{latency_ms} ms`\n"
                f"└ **Detalle:** `{safe_code(detail, 140)}`",
            )
            return

        if sub in {"set", "add"}:
            if not arg:
                await safe_reply_text(message, f"Uso: `/proxy {sub} http://user:pass@ip:puerto`")
                return
            try:
                if sub == "add":
                    existing = net_guard.get_net_guard().list_proxies()
                    new_items = net_guard.parse_proxy_list(arg)
                    combined = list(dict.fromkeys([*existing, *new_items]))
                    configured = net_guard.configure_proxies(combined)
                else:
                    configured = net_guard.configure_proxies(arg)
            except ValueError as exc:
                await safe_reply_text(message, f"⚠️ **Proxy inválido:** `{safe_code(exc, 260)}`")
                return
            await db.set_setting("web_proxy_pool", ",".join(configured))
            clear_failed_dns_cache()
            masked_list = ", ".join(net_guard.mask_proxy_url(p) for p in configured[:5])
            await safe_reply_text(
                message,
                f"✅ **Proxies actualizados ({len(configured)}):** `{safe_code(masked_list, 180)}`",
                disable_web_page_preview=True,
            )
            return

        await safe_reply_text(
            message,
            "Uso de `/proxy`: `/proxy`, `/proxy add <url>`, `/proxy set <urls>`, `/proxy test`, `/proxy off`.",
        )

    @app.on_message(filters.command("users"))
    async def cmd_users(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        parts = (message.text or "").split()
        if len(parts) >= 2 and parts[1].strip().lower() in {"limit", "limite", "límite", "max", "techo"}:
            if len(parts) < 4 or not parts[2].strip().lstrip("-").isdigit():
                await safe_reply_text(
                    message,
                    "Uso: `/users limit <ID> <1..12|global>`",
                )
                return
            target_uid = int(parts[2].strip())
            raw_val = parts[3].strip().lower()
            if raw_val in {"global", "auto", "default", "reset", "0"}:
                new_val: int | None = None
            elif raw_val.isdigit():
                new_val = max(1, min(12, int(raw_val)))
            else:
                await safe_reply_text(
                    message,
                    "Valor inválido. Usa un número `1..12` o `global`.",
                )
                return
            if hasattr(queue_mgr, "set_user_max_cap"):
                resolved = await queue_mgr.set_user_max_cap(target_uid, new_val)
            else:
                await db.set_setting(f"user_max_jobs:{target_uid}", "" if new_val is None else str(new_val))
                resolved = int(new_val if new_val is not None else getattr(config, "max_user_concurrent_jobs", 1))
            label = f"`{resolved}` (global)" if new_val is None else f"`{resolved}` (asignado)"
            text, kb = await _render_user_limit_editor(target_uid)
            await safe_reply_text(
                message,
                f"✅ Techo actualizado para `{target_uid}`: {label}\n\n{text}",
                reply_markup=kb,
            )
            return
        text, kb = await _render_users_view()
        await safe_reply_text(
            message,
            text,
            reply_markup=kb,
        )

    @app.on_message(filters.command("adduser"))
    async def cmd_adduser(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        parts = (message.text or "").split()
        target_id: int | None = None
        username = ""
        if len(parts) >= 2 and parts[1].lstrip("-").isdigit():
            target_id = int(parts[1])
            if len(parts) >= 3:
                username = parts[2]
        elif message.reply_to_message and message.reply_to_message.from_user:
            target_id = message.reply_to_message.from_user.id
            username = message.reply_to_message.from_user.username or ""

        if not target_id:
            await message.reply_text("Uso: `/adduser <ID>` o responde al mensaje de un usuario.")
            return
        await db.add_user(target_id, added_by=config.owner_id, username=username)
        await message.reply_text(f"✅ Usuario `{target_id}` autorizado correctamente.")

    @app.on_message(filters.command("deluser"))
    async def cmd_deluser(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        parts = (message.text or "").split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            await message.reply_text("Uso: `/deluser <ID>`")
            return
        uid = int(parts[1])
        if uid == config.owner_id:
            await message.reply_text("⚠️ No puedes eliminar al dueño principal.")
            return
        removed = await db.remove_user(uid)
        await message.reply_text(
            f"🗑️ Usuario `{uid}` eliminado." if removed else f"ℹ️ El usuario `{uid}` no estaba en la lista."
        )

    @app.on_message(filters.command("purge"))
    async def cmd_purge(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        removed = queue_mgr.purge_temps()
        await message.reply_text(f"🧹 **Limpieza completada:** `{removed}` archivos/carpetas temporales eliminados.")

    @app.on_message(filters.command("cancelall"))
    async def cmd_cancelall(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        cnt = await queue_mgr.cancel_all()
        await message.reply_text(f"🛑 Se enviaron señales de cancelación a `{cnt}` trabajos.")

    @app.on_message(filters.command("setdump"))
    async def cmd_setdump(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        parts = (message.text or "").split()
        if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
            await message.reply_text("Uso: `/setdump <chat_id>` (ej. `-1001234567890`, o `0` para desactivar).")
            return
        cid = int(parts[1])
        await db.set_setting("dump_chat_id", str(cid))
        config.dump_chat_id = cid
        await message.reply_text(
            f"✅ Canal puente configurado en `{cid}`." if cid != 0 else "🔌 Canal puente desactivado."
        )

    @app.on_message(filters.command("seturl"))
    async def cmd_seturl(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        if direct_store is None or not hasattr(direct_store, "status_summary"):
            await safe_reply_text(message, "⚠️ El servidor de enlaces HTTP directos no está inicializado.")
            return
        parts = (message.text or "").split(None, 1)
        arg = parts[1].strip() if len(parts) >= 2 else ""

        if not arg or arg.lower() in {"status", "estado", "info"}:
            st = direct_store.status_summary()
            eff = st["public_base_url"] or "No configurada"
            state_txt = "🟢 Escuchando" if st["listening"] else ("⚠️ Error puerto" if st["bind_error"] else "🔴 Apagado")
            lines = [
                "🌐 **Servidor HTTP Directo (`/ls`)**",
                f"`{DIVIDER}`",
                f"├ **Estado:** `{state_txt}`",
                f"├ **Puerto local:** `{st['port']}` *(origen: {st['port_source']})*",
                f"├ **URL pública efectiva:** `{safe_code(eff, 96)}`",
                f"├ **Enlaces `/ls` activos:** `{st['workspace_links']}`",
            ]
            if st["bind_error"]:
                lines.append(f"├ **Detalle error:** `{safe_code(st['bind_error'], 120)}`")
            lines.extend([
                "└ **Comandos:**",
                "  • `/seturl https://tu-dominio-o-ip:puerto`",
                "  • `/seturl auto` *(detectar IP pública + puerto)*",
                "  • `/seturl test` *(probar si responde desde fuera)*",
                "  • `/seturl off` *(limpiar URL manual)*",
            ])
            await safe_reply_text(message, "\n".join(lines), disable_web_page_preview=True)
            return

        low = arg.lower()
        if low in {"off", "clear", "reset", "borrar"}:
            direct_store.set_public_base_url("")
            await db.set_setting("public_download_base_url", "")
            await safe_reply_text(message, "🔌 URL manual limpiada. Se usará auto-detección o `.env`.")
            return

        if low in {"test", "probar", "check"}:
            wait = await safe_reply_text(message, "🧪 **Probando accesibilidad externa del servidor HTTP...**")
            eff = direct_store.get_effective_base_url() or await direct_store.auto_detect_public_url()
            ok, ms, detail = await direct_store.test_public_reachability(eff)
            icon = "✅" if ok else "❌"
            extra = (
                ""
                if ok
                else "\n\n💡 *Si el puerto de tu contenedor Pelican está cerrado desde fuera, usa una asignación/puerto abierto en Network o un proxy/túnel HTTPS y guarda la URL con `/seturl https://...`.*"
            )
            await safe_edit_text(
                wait,
                f"{icon} **Prueba HTTP Directo (`/ls`)**\n"
                f"├ **URL:** `{safe_code(eff or 'sin URL', 96)}`\n"
                f"├ **Latencia:** `{ms} ms`\n"
                f"└ **Resultado:** `{safe_code(detail, 140)}`{extra}",
                disable_web_page_preview=True,
            )
            return

        if low == "auto":
            wait = await safe_reply_text(message, "🔎 **Detectando IP pública y probando puerto del servidor...**")
            direct_store.set_public_base_url("")
            await db.set_setting("public_download_base_url", "")
            detected = await direct_store.auto_detect_public_url()
            if not detected:
                await safe_edit_text(
                    wait,
                    "⚠️ No pude detectar la IP pública automáticamente. Configúrala con `/seturl http://TU_IP:PUERTO`.",
                )
                return
            ok, ms, detail = await direct_store.test_public_reachability(detected)
            badge = "✅ Accesible desde fuera" if ok else "⚠️ Detectada pero el puerto no respondió desde fuera"
            await safe_edit_text(
                wait,
                f"🌐 **Auto-detección HTTP Directo:**\n"
                f"├ **URL detectada:** `{safe_code(detected, 96)}`\n"
                f"├ **Estado:** `{badge}` (`{ms} ms`)\n"
                f"└ **Detalle:** `{safe_code(detail, 140)}`",
                disable_web_page_preview=True,
            )
            return

        try:
            norm = direct_store.set_public_base_url(arg)
        except ValueError as exc:
            await safe_reply_text(message, f"⚠️ **URL inválida:** `{safe_code(exc, 180)}`")
            return
        await db.set_setting("public_download_base_url", norm)
        wait = await safe_reply_text(message, f"🧪 **Guardada `{safe_code(norm, 96)}` · probando conexión...**")
        ok, ms, detail = await direct_store.test_public_reachability(norm)
        badge = "✅ Accesible" if ok else "⚠️ Guardada pero no respondió al healthcheck externo"
        await safe_edit_text(
            wait,
            f"💾 **URL Pública Actualizada:** `{safe_code(norm, 96)}`\n"
            f"├ **Estado:** `{badge}` (`{ms} ms`)\n"
            f"└ **Detalle:** `{safe_code(detail, 140)}`",
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command(["setduckdns", "webapptls"]))
    async def cmd_setduckdns(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        from core.webapp_tls import (
            _sanitize_tls_text,
            activate_duckdns_tls_runtime,
            disable_duckdns_tls_runtime,
            run_webapp_tls_diagnostics,
        )

        raw_text = str(getattr(message, "text", None) or "").strip()
        parts = raw_text.split(None, 1)
        arg = parts[1].strip() if len(parts) >= 2 else ""
        tokens = arg.split() if arg else []

        # Si trae token (3+ argumentos: dominio token email [ip]), borrar mensaje al instante
        deleted_secret_msg = False
        if len(tokens) >= 3 and hasattr(message, "delete"):
            try:
                await message.delete()
                deleted_secret_msg = True
            except Exception as del_exc:
                logger.warning("No se pudo borrar el mensaje con token en /setduckdns: %s", del_exc)

        if not arg or arg.lower() in {"status", "estado", "info", "test", "probar", "check"}:
            run_live = arg.lower() in {"test", "probar", "check"}
            wait = await safe_reply_text(
                message,
                "🧪 **Probando configuración DuckDNS + TLS y `.env`...**"
                if run_live
                else "🔎 **Inspeccionando configuración Mini App HTTPS (`.env`)...**",
            )
            diag = await run_webapp_tls_diagnostics(config, webapp_api=_wa_runtime.get("api"))
            pf = diag["preflight"]
            cert_lbl = (
                f"✅ Válido ({pf['cert_days_left']}d)"
                if pf.get("cert_valid") and pf.get("cert_days_left") is not None
                else ("✅ Válido" if pf.get("cert_valid") else f"⚠️ {pf.get('cert_reason')}")
            )
            lines = [
                "🔐 **Mini App HTTPS (DuckDNS + Let's Encrypt)**",
                f"`{DIVIDER}`",
                f"├ **Modo actual:** `{pf['mode']}` *(WEBAPP_ENABLED={'1' if pf['webapp_enabled'] else '0'})*",
                f"├ **Puerto Mini App:** `{pf['webapp_port'] or 'no definido'}` *(/ls protegido en {pf['direct_link_port']})*",
                f"├ **Dominio DuckDNS:** `{safe_code(pf['duckdns_domain'] or 'No configurado', 80)}`",
                f"├ **Token DuckDNS:** `{pf['duckdns_token_masked'] or 'No configurado'}`",
                f"├ **Correo ACME:** `{safe_code(pf['acme_email'] or 'No configurado', 80)}`",
                f"├ **Frontend dist:** `{'✅ Compilado' if pf['dist_ready'] else '❌ Falta dist/index.html'}`",
                f"├ **Certificado TLS:** `{cert_lbl}`",
                f"├ **DNS IPv4:** `{'✅ ' + diag['dns_detail'] if diag['dns_ok'] else '⚠️ ' + diag['dns_detail']}`",
            ]
            if diag["listening_port"] > 0:
                lines.append(f"├ **Servidor aislado:** `🟢 Activo en {diag['listening_port']}`")
            if run_live and pf.get("tls_enabled"):
                ext_badge = f"✅ {diag['external_detail']}" if diag["external_ok"] else f"⚠️ {diag['external_detail']}"
                lines.append(f"├ **Prueba HTTPS externa:** `{safe_code(ext_badge, 120)}`")
            if pf.get("issues"):
                lines.append("├ **Diagnóstico `.env`:**")
                for iss in pf["issues"][:4]:
                    lines.append(f"│  • `{safe_code(iss, 140)}`")
            lines.extend([
                "└ **Uso:**",
                "  • `/setduckdns tu-subdominio.duckdns.org TU_TOKEN tu@correo.com`",
                "  • `/webapptls test` *(verificar DNS, certificado y HTTPS)*",
                "  • `/setduckdns off` *(desactivar TLS DuckDNS sin tocar /ls)*",
            ])
            await safe_edit_text(wait, "\n".join(lines), disable_web_page_preview=True)
            return

        if arg.lower() in {"off", "disable", "desactivar"}:
            env_path = await disable_duckdns_tls_runtime(
                config,
                webapp_tls=_wa_runtime.get("tls"),
                webapp_api=_wa_runtime.get("api"),
            )
            _wa_runtime["tls"] = None
            await safe_reply_text(
                message,
                f"🔌 **DuckDNS TLS desactivado** en `{safe_code(env_path.name, 40)}`.\n"
                f"El servidor `/ls` en el puerto `{config.direct_link_port}` sigue intacto.",
            )
            return

        if len(tokens) < 3:
            await safe_reply_text(
                message,
                "⚠️ **Faltan parámetros.**\n"
                "Formato exacto *(tu mensaje se borrará al instante)*:\n"
                "`/setduckdns tu-subdominio.duckdns.org TU_TOKEN tu@correo.com`\n"
                "Opcional IP fija al final: `/setduckdns subdominio TOKEN correo@dom.com 1.2.3.4`",
            )
            return

        raw_domain, raw_token, raw_email = tokens[0], tokens[1], tokens[2]
        explicit_ip = tokens[3] if len(tokens) >= 4 else ""
        chat_id = int(getattr(getattr(message, "chat", None), "id", 0) or config.owner_id)
        if deleted_secret_msg:
            wait = await safe_send_message(
                _client,
                chat_id,
                "🔐 **Validando DuckDNS, guardando `.env`, emitiendo certificado TLS y levantando puerto `30035`...**",
            )
        else:
            wait = await safe_reply_text(
                message,
                "🔐 **Validando DuckDNS, guardando `.env`, emitiendo certificado TLS y levantando puerto `30035`...**",
            )
        try:
            res = await activate_duckdns_tls_runtime(
                config,
                raw_domain=raw_domain,
                token=raw_token,
                email=raw_email,
                explicit_ip=explicit_ip,
                direct_store=direct_store,
                webapp_api=_wa_runtime.get("api"),
                webapp_tls=_wa_runtime.get("tls"),
                webapp_tunnel=_wa_runtime.get("tunnel"),
                app=app,
                db=db,
                queue_mgr=queue_mgr,
                module_auditor=module_auditor,
                self_healer=self_healer,
                user_session=user_session,
                on_restart_requested=on_restart_requested,
            )
        except Exception as exc:
            safe_err = _sanitize_tls_text(str(exc), raw_token)
            await safe_edit_text(
                wait,
                f"❌ **No se pudo activar DuckDNS + TLS:**\n`{safe_code(safe_err, 220)}`",
            )
            return

        _wa_runtime["api"] = res["webapp_api"]
        _wa_runtime["tls"] = res["webapp_tls"]
        _wa_runtime["tunnel"] = None

        ext_txt = (
            f"✅ Accesible ({res['external_detail']})"
            if res["external_ok"]
            else f"⚠️ Aún no responde desde fuera ({res['external_detail']}) — verifica que el puerto {res['port']} esté abierto en Network"
        )
        srv_txt = (
            f"🟢 HTTPS activo en 0.0.0.0:{res['port']}"
            if res["server_ok"]
            else f"❌ Error en puerto {res['port']}: {res['server_error']}"
        )
        menu_txt = "✅ Actualizado" if res["menu_ok"] else f"⚠️ {res['menu_reason']}"
        await safe_edit_text(
            wait,
            "\n".join([
                "✅ **Mini App HTTPS (DuckDNS + Let's Encrypt) Configurada**",
                f"`{DIVIDER}`",
                f"├ **URL Mini App:** `{safe_code(res['webapp_url'], 96)}`",
                f"├ **DuckDNS IP:** `{res['domain']} -> {res['ipv4']}`",
                f"├ **Token en `.env`:** `{res['token_masked']}` *(túnel cloudflared desactivado)*",
                f"├ **Servidor Mini App:** `{safe_code(srv_txt, 120)}`",
                f"├ **Puerto `/ls` intacto:** `{res['direct_link_port']}`",
                f"├ **Botón de menú TG:** `{safe_code(menu_txt, 90)}`",
                f"└ **Prueba externa:** `{safe_code(ext_txt, 140)}`",
            ]),
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command("login"))
    async def cmd_login(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        await user_session.begin_login()
        await message.reply_text(
            "🔐 **Vincular Cuenta de Telegram (Opcional · Premium 4 GB)**\n"
            f"`{DIVIDER}`\n"
            "Envíame ahora tu **número de teléfono** con prefijo internacional\n"
            "(ejemplo: `+5215512345678`).\n\n"
            "*(Usa `/cancellogin` en cualquier momento para cancelar.)*"
        )

    @app.on_message(filters.command("cancellogin"))
    async def cmd_cancellogin(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        await user_session.cancel_login()
        await message.reply_text("🔌 Inicio de sesión cancelado.")

    @app.on_message(filters.command("logout"))
    async def cmd_logout(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        await user_session.cancel_login()
        await user_session.stop()
        await db.set_setting("user_session_string", "")
        await message.reply_text("🔌 Cuenta de Telegram desvinculada y sesión eliminada.")

    @app.on_message(filters.command(["incidentes", "incidents"]))
    async def cmd_incidents(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        await safe_reply_text(
            message,
            await _render_incidents_text(),
            reply_markup=_admin_sub_kb("adm:incidents"),
            disable_web_page_preview=True,
        )

    def _build_health_kb(alerts_on: bool) -> InlineKeyboardMarkup:
        toggle_lbl = "🔔 Alertas: ON" if alerts_on else "🔕 Alertas: OFF"
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 Comprobar ahora", callback_data="adm:health_now"),
                    InlineKeyboardButton(toggle_lbl, callback_data="adm:health_alerts"),
                ],
                [
                    InlineKeyboardButton("💾 Exportar Backup JSON", callback_data="adm:backup"),
                ],
                [
                    InlineKeyboardButton("🛠️ Centro Admin", callback_data="adm:refresh"),
                    InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
                ],
            ]
        )

    async def _render_health_view(*, run_now: bool = False) -> tuple[str, InlineKeyboardMarkup]:
        alerts_on = (await db.get_setting("error_alerts", "1")) == "1"
        if health_monitor is None:
            return (
                "🩺 **Salud del Bot y Dominios**\n"
                f"`{DIVIDER}`\n"
                "└ ⚠️ El monitor de salud no está inicializado en este entorno.",
                _build_health_kb(alerts_on),
            )
        if run_now or not health_monitor.get_last_results():
            await health_monitor.run_checks(include_system=True, include_network=True, notify=False)
        text = health_monitor.format_health_report(alerts_enabled=alerts_on)
        return text, _build_health_kb(alerts_on)

    async def _send_safe_backup(target_msg: Message) -> None:
        temp_path: Path | None = None
        try:
            payload = await build_safe_backup_payload(db)
            leaked = [k for k in payload.get("settings", {}) if is_sensitive_setting_key(k)]
            if leaked:
                raise RuntimeError(f"Bloqueado respaldo por clave sensible detectada: {leaked}")
            temp_path = write_backup_json_temp(config.work_dir, payload)
            caption = (
                "💾 **Respaldo JSON Seguro** *(solo dueño)*\n"
                f"├ Ajustes seguros: `{len(payload['settings'])}` *(omitidas sensibles: `{payload['omitted_sensitive_keys_count']}`)*\n"
                f"├ Usuarios: `{len(payload['users'])}` · Canales seguidos: `{len(payload['watched_channels'])}`\n"
                f"├ Favoritos /futbol: `{len(payload['futbol_favorites'])}` · Programados: `{len(payload['futbol_schedules'])}`\n"
                "└ _Sin tokens, contraseñas, cookies, claves RTMP, proxies ni sesiones._"
            )
            await target_msg.reply_document(str(temp_path), caption=caption)
        except Exception as exc:
            logger.warning("Error generando o enviando respaldo JSON seguro: %s", exc)
            await safe_reply_text(target_msg, f"❌ **No se pudo generar el respaldo:** `{safe_code(exc, 180)}`")
        finally:
            if temp_path is not None and temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError as exc:
                    logger.warning("No se pudo eliminar el backup temporal %s: %s", temp_path.name, exc)

    @app.on_message(filters.command(["salud", "health"]))
    async def cmd_salud(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            await safe_reply_text(message, "🔒 Solo el dueño del bot puede usar este comando.")
            return
        wait = await safe_reply_text(message, "🩺 **Comprobando disco, RAM, proxies y dominios...**")
        text, kb = await _render_health_view(run_now=True)
        await safe_edit_text(wait, text, reply_markup=kb, disable_web_page_preview=True)

    @app.on_message(filters.command(["backup", "respaldo"]))
    async def cmd_backup(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            await safe_reply_text(message, "🔒 Solo el dueño del bot puede usar este comando.")
            return
        await _send_safe_backup(message)

    history_state: dict[str, Any] = {"filter": "all", "query": "", "page": 0}
    history_search_until = 0.0
    restore_wait_until = 0.0
    ytcookies_wait_until = 0.0
    limits_prompt_state: dict[str, Any] = {"field": "", "until": 0.0}
    _hist_per_page = 6

    def _hist_filter_label(fk: str) -> str:
        return {
            "all": "Todos",
            "compress": "Comprimir",
            "leech": "Leech",
            "video": "Cine/Series",
            "other": "Otros",
        }.get(fk, "Todos")

    async def _render_history_view() -> tuple[str, InlineKeyboardMarkup]:
        fk = str(history_state.get("filter") or "all")
        q = str(history_state.get("query") or "").strip()
        page = max(0, int(history_state.get("page") or 0))
        items, total_cnt, total_bytes = await db.query_processed_history(
            filter_kind=fk, query=q, limit=_hist_per_page, offset=page * _hist_per_page,
        )
        total_pages = max(1, (total_cnt + _hist_per_page - 1) // _hist_per_page)
        if page >= total_pages:
            page = total_pages - 1
            history_state["page"] = page
            items, total_cnt, total_bytes = await db.query_processed_history(
                filter_kind=fk, query=q, limit=_hist_per_page, offset=page * _hist_per_page,
            )
        q_tag = f" · Búsqueda: `{safe_code(q, 24)}`" if q else ""
        lines = [
            "📚 **HYDROCOMPRESS · HISTORIAL DE PROCESADOS**",
            f"`{DIVIDER}`",
            "📊 **RESUMEN**",
            f"├ Filtro: `{_hist_filter_label(fk)}`{q_tag}",
            f"└ Total: `{total_cnt} elementos` · `{human_size(total_bytes)}` · pág. `{page + 1}/{total_pages}`",
            "",
            "🗃️ **REGISTROS**",
        ]
        if not items:
            lines.append("└ _No hay registros que coincidan con el filtro o la búsqueda._")
        else:
            for idx, rec in enumerate(items, start=page * _hist_per_page + 1):
                dt_txt = datetime.fromtimestamp(rec.created_at, tz=timezone.utc).strftime("%d/%m %H:%M") if rec.created_at > 0 else "N/D"
                act = (rec.action_kind or rec.category or "archivo").upper()
                site_part = f" · {rec.source_site}" if rec.source_site else ""
                size_part = human_size(rec.file_size) if rec.file_size > 0 else "0 B"
                src_clean = sanitize_url_for_log(rec.source_url) if rec.source_url else ""
                src_part = f" · `{safe_code(src_clean, 48)}`" if src_clean else ""
                lines.append(
                    f"\n**{idx}. {safe_code(rec.title or rec.item_key, 44)}**\n"
                    f"├ `{act}{site_part}` · `{size_part}`\n"
                    f"└ `{dt_txt} UTC`{src_part}"
                )
        def _fbtn(kind: str, label: str) -> InlineKeyboardButton:
            mark = "✅ " if fk == kind else ""
            return InlineKeyboardButton(f"{mark}{label}", callback_data=f"adm:hist_f:{kind}")
        rows: list[list[InlineKeyboardButton]] = [
            [_fbtn("all", "Todos"), _fbtn("compress", "Comprimir"), _fbtn("leech", "Leech")],
            [_fbtn("video", "Cine/Series"), _fbtn("other", "Otros")],
        ]
        util_row = [InlineKeyboardButton("🔎 Buscar", callback_data="adm:hist_search")]
        if q:
            util_row.append(InlineKeyboardButton("✖️ Limpiar búsqueda", callback_data="adm:hist_clearq"))
        util_row.append(InlineKeyboardButton("🧹 Limpiar +30d", callback_data="adm:hist_prune"))
        rows.append(util_row)
        nav_page: list[InlineKeyboardButton] = []
        if page > 0:
            nav_page.append(InlineKeyboardButton("◀️ Anterior", callback_data=f"adm:hist_p:{page - 1}"))
        nav_page.append(InlineKeyboardButton("🔄", callback_data=f"adm:hist_p:{page}"))
        if page + 1 < total_pages:
            nav_page.append(InlineKeyboardButton("Siguiente ▶️", callback_data=f"adm:hist_p:{page + 1}"))
        rows.append(nav_page)
        rows.append([
            InlineKeyboardButton("🛠️ Centro Admin", callback_data="adm:refresh"),
            InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
        ])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def _process_restore_document(doc_msg: Message, status_target: Message) -> None:
        doc = getattr(doc_msg, "document", None)
        if doc is None:
            await safe_reply_text(status_target, "⚠️ No se encontró ningún archivo adjunto `.json`.")
            return
        fname = str(getattr(doc, "file_name", "") or "backup.json").strip()
        fsize = int(getattr(doc, "file_size", 0) or 0)
        if not fname.lower().endswith(".json"):
            await safe_reply_text(status_target, "⚠️ El respaldo debe ser un archivo con extensión `.json`.")
            return
        if fsize > MAX_RESTORE_JSON_BYTES:
            await safe_reply_text(
                status_target,
                f"⚠️ El archivo excede el máximo permitido (`{human_size(MAX_RESTORE_JSON_BYTES)}`).",
            )
            return

        config.work_dir.mkdir(parents=True, exist_ok=True)
        temp_path = config.work_dir / f"restore_{secrets.token_hex(4)}.json"
        try:
            if hasattr(doc_msg, "download"):
                downloaded = await doc_msg.download(file_name=str(temp_path))
                if downloaded and Path(str(downloaded)).exists():
                    temp_path = Path(str(downloaded))
            else:
                downloaded = await app.download_media(doc_msg, file_name=str(temp_path))
                if downloaded and Path(str(downloaded)).exists():
                    temp_path = Path(str(downloaded))
            if not temp_path.is_file():
                await safe_reply_text(status_target, "❌ No se pudo descargar el archivo `.json` a la carpeta temporal.")
                return
            if temp_path.stat().st_size > MAX_RESTORE_JSON_BYTES:
                await safe_reply_text(
                    status_target,
                    f"⚠️ El archivo descargado supera `{human_size(MAX_RESTORE_JSON_BYTES)}`.",
                )
                return
            raw_obj = json.loads(temp_path.read_text(encoding="utf-8"))
            report = await validate_and_merge_backup_payload(db, raw_obj)
            await safe_reply_text(
                status_target,
                format_restore_report(report),
                reply_markup=_admin_sub_kb("adm:refresh"),
                disable_web_page_preview=True,
            )
        except json.JSONDecodeError as exc:
            logger.warning("JSON corrupto recibido en /restore: %s", exc)
            await safe_reply_text(status_target, f"❌ **JSON inválido:** `{safe_code(exc, 160)}`")
        except ValueError as exc:
            logger.warning("Respaldo rechazado en /restore: %s", exc)
            await safe_reply_text(status_target, f"⚠️ **Respaldo no válido:** `{safe_code(exc, 180)}`")
        except Exception as exc:
            logger.warning("Error inesperado en /restore: %s", exc)
            await safe_reply_text(status_target, f"❌ **Error al restaurar:** `{safe_code(exc, 180)}`")
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError as exc:
                    logger.warning("No se pudo eliminar temporal de /restore %s: %s", temp_path.name, exc)

    @app.on_message(filters.command(["historial", "history"]))
    async def cmd_historial(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            await safe_reply_text(message, "🔒 Solo el dueño del bot puede usar este comando.")
            return
        parts = (message.text or "").split(None, 1)
        if len(parts) >= 2:
            history_state["query"] = parts[1].strip()[:60]
            history_state["page"] = 0
        else:
            history_state["page"] = 0
        text, kb = await _render_history_view()
        await safe_reply_text(message, text, reply_markup=kb, disable_web_page_preview=True)

    @app.on_message(filters.command(["restore", "restaurar"]))
    async def cmd_restore(_client: Client, message: Message) -> None:
        nonlocal restore_wait_until
        if not await _is_owner(message):
            await safe_reply_text(message, "🔒 Solo el dueño del bot puede usar este comando.")
            return
        args = (message.text or "").split()[1:]
        if args and args[0].lower() in {"cancel", "cancelar", "off"}:
            restore_wait_until = 0.0
            await safe_reply_text(message, "❎ Espera de archivo `/restore` cancelada.")
            return
        rep = getattr(message, "reply_to_message", None)
        if rep is not None and getattr(rep, "document", None) is not None:
            restore_wait_until = 0.0
            await _process_restore_document(rep, message)
            return
        restore_wait_until = time.monotonic() + 120.0
        await safe_reply_text(
            message,
            "♻️ **Restaurar Respaldo JSON (Modo Fusión)**\n"
            f"`{DIVIDER}`\n"
            "Envíame ahora el archivo `.json` exportado con `/backup` *(o responde a un `.json` con `/restore`)*.\n"
            "• Solo agrega datos nuevos sin borrar tu configuración ni usuarios actuales.\n"
            "• Expira en 2 minutos (` /restore cancel` para cancelar).",
        )

    def _is_private_chat(msg: Message) -> bool:
        chat = getattr(msg, "chat", None)
        ctype = getattr(chat, "type", None)
        if ctype is None:
            return False
        val = getattr(ctype, "value", None) or getattr(ctype, "name", None) or str(ctype)
        return str(val).strip().lower().endswith("private")

    def _format_ytcookies_status(report: dict[str, Any], *, heading: str = "Cookies de YouTube") -> str:
        if not report.get("path_safe", True):
            return (
                f"🚫 **{heading}**\n"
                f"`{DIVIDER}`\n"
                "Ruta bloqueada por seguridad (no se permiten carpetas públicas).\n"
                "Usa `data/youtube_cookies.txt` o una ruta privada en `YOUTUBE_COOKIES_FILE`."
            )
        if not report.get("exists"):
            return (
                f"🍪 **{heading}**\n"
                f"`{DIVIDER}`\n"
                "• **Estado:** `No configuradas`\n"
                "• Cuando YouTube exija sesión desde esta IP, usa `/setytcookies` en **chat privado**.\n"
                "• Usa siempre una **cuenta secundaria/desechable** (nunca tu cuenta principal)."
            )
        valid = bool(report.get("valid"))
        is_exp = bool(report.get("is_expired"))
        exp_soon = bool(report.get("expiring_soon"))
        if is_exp:
            state_lbl = "❌ Expiradas"
        elif not valid:
            state_lbl = "⚠️ Inválidas"
        elif exp_soon:
            state_lbl = "⚠️ Activas (expiran pronto)"
        else:
            state_lbl = "✅ Activas"
        exp_ts = int(report.get("earliest_expiry_ts") or 0)
        if exp_ts > 0:
            exp_dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            days_left = int((exp_ts - time.time()) // 86400)
            exp_line = f"`{exp_dt}`" + (f" *(~{max(0, days_left)}d)*" if exp_ts > time.time() else " *(vencida)*")
        else:
            exp_line = "`Sesión / sin fecha fija`"
        auth_names = [str(n) for n in (report.get("present_auth_names") or [])][:6]
        auth_txt = ", ".join(f"`{safe_code(n, 28)}`" for n in auth_names) if auth_names else "`ninguna`"
        mode_lbl = str(report.get("mode_octal") or "desconocido")
        lines = [
            f"🍪 **{heading}**",
            f"`{DIVIDER}`",
            f"├ **Estado:** {state_lbl}",
            f"├ **Cookies YT activas:** `{int(report.get('active_youtube_cookies') or 0)}` *(expiradas: {int(report.get('expired_count') or 0)})*",
            f"├ **Llaves de sesión:** {auth_txt}",
            f"├ **Vencimiento más próximo:** {exp_line}",
            f"└ **Permisos / Tamaño:** `{safe_code(mode_lbl, 10)}` · `{human_size(int(report.get('size_bytes') or 0))}`",
        ]
        err_reason = str(report.get("error_reason") or "").strip()
        if err_reason and not valid:
            lines.append(f"\n⚠️ **Detalle:** {safe_code(err_reason, 180)}")
        if exp_soon:
            lines.append("\n⏳ **Aviso:** Vencen en menos de 7 días; renuévalas pronto con `/setytcookies`.")
        lines.append("\n• Comandos: `/ytcookies test` · `/ytcookies clear` · `/setytcookies`")
        return "\n".join(lines)

    async def _delete_message_safely(msg: Message, ctx: str) -> bool:
        try:
            await msg.delete()
            return True
        except Exception as exc:
            logger.warning("No se pudo eliminar mensaje con cookies (%s): %s", ctx, exc)
            return False

    async def _process_ytcookies_document(doc_msg: Message, status_target: Message) -> None:
        max_bytes = 2 * 1024 * 1024
        doc = getattr(doc_msg, "document", None)
        if doc is None:
            await safe_reply_text(status_target, "⚠️ No se encontró ningún archivo `.txt` adjunto.")
            return
        fname = str(getattr(doc, "file_name", "") or "cookies.txt").strip()
        fsize = int(getattr(doc, "file_size", 0) or 0)
        if fsize > max_bytes:
            deleted = await _delete_message_safely(doc_msg, "oversize")
            del_note = " Mensaje borrado." if deleted else " Borra el mensaje manualmente."
            await safe_reply_text(
                status_target,
                f"⚠️ El archivo excede el límite seguro (`{human_size(max_bytes)}`).{del_note}",
            )
            return
        if fname and not fname.lower().endswith(".txt"):
            deleted = await _delete_message_safely(doc_msg, "ext")
            del_note = " Mensaje borrado." if deleted else " Borra el mensaje manualmente."
            await safe_reply_text(
                status_target,
                f"⚠️ Envía las cookies en formato Netscape con extensión `.txt`.{del_note}",
            )
            return

        target_path = Path(resolve_youtube_cookies_path(config.data_dir))
        if not target_path.parent.exists():
            target_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = config.data_dir / f".ytck_in_{secrets.token_hex(6)}.tmp"
        deleted = False
        try:
            if hasattr(doc_msg, "download"):
                downloaded = await doc_msg.download(file_name=str(temp_path))
                if downloaded and Path(str(downloaded)).exists():
                    temp_path = Path(str(downloaded))
            else:
                downloaded = await app.download_media(doc_msg, file_name=str(temp_path))
                if downloaded and Path(str(downloaded)).exists():
                    temp_path = Path(str(downloaded))
            deleted = await _delete_message_safely(doc_msg, "processed")
            if not temp_path.is_file():
                await safe_reply_text(status_target, "❌ No se pudo descargar el archivo `.txt` de Telegram.")
                return
            raw_bytes = temp_path.read_bytes()
            ok, msg_txt, parsed = save_youtube_cookies_atomic(raw_bytes, target_path, max_bytes=max_bytes)
            del_badge = "🧹 Mensaje original eliminado." if deleted else "⚠️ No pude borrar tu mensaje; bórralo manualmente."
            if not ok:
                err_extra = ""
                if parsed.get("is_expired"):
                    err_extra = "\n• **Motivo:** cookies expiradas; las anteriores (si existían) no fueron sobrescritas."
                await safe_reply_text(
                    status_target,
                    f"❌ **Cookies rechazadas:** {safe_code(msg_txt, 200)}{err_extra}\n{del_badge}",
                )
                return
            fresh_report = inspect_youtube_cookies_file(target_path)
            status_body = _format_ytcookies_status(fresh_report, heading="Cookies de YouTube guardadas")
            await safe_reply_text(
                status_target,
                f"{status_body}\n{del_badge}\n"
                "💡 Prueba ahora la sesión con `/ytcookies test`.",
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning("Error procesando /setytcookies (%s): %s", type(exc).__name__, exc)
            if not deleted:
                deleted = await _delete_message_safely(doc_msg, "error")
            await safe_reply_text(
                status_target,
                f"❌ **Error procesando cookies:** `{safe_code(type(exc).__name__, 80)}`.",
            )
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError as exc:
                    logger.warning("No se pudo limpiar temporal de cookies %s: %s", temp_path.name, exc)

    @app.on_message(filters.command("setytcookies"))
    async def cmd_setytcookies(_client: Client, message: Message) -> None:
        nonlocal ytcookies_wait_until
        if not await _is_owner(message):
            await safe_reply_text(message, "🔒 Solo el dueño del bot puede usar este comando.")
            return
        if not _is_private_chat(message):
            await _delete_message_safely(message, "non_private_cmd")
            await safe_reply_text(
                message,
                "🔒 Por seguridad, envía `/setytcookies` y el archivo `.txt` únicamente en **chat privado** con el bot.",
            )
            return
        args = (message.text or "").split()[1:]
        if args and args[0].lower() in {"cancel", "cancelar", "off"}:
            ytcookies_wait_until = 0.0
            await safe_reply_text(message, "❎ Espera de archivo `/setytcookies` cancelada.")
            return
        if getattr(message, "document", None) is not None:
            ytcookies_wait_until = 0.0
            await _process_ytcookies_document(message, message)
            return
        rep = getattr(message, "reply_to_message", None)
        if rep is not None and getattr(rep, "document", None) is not None:
            ytcookies_wait_until = 0.0
            await _process_ytcookies_document(rep, message)
            return
        ytcookies_wait_until = time.monotonic() + 120.0
        await safe_reply_text(
            message,
            "🍪 **Configurar Cookies de YouTube (Chat Privado)**\n"
            f"`{DIVIDER}`\n"
            "Envíame ahora el archivo `cookies.txt` en formato **Netscape** *(o responde a ese `.txt` con `/setytcookies`)*.\n"
            "• Usa **siempre una cuenta secundaria/desechable**, nunca tu cuenta principal de Google.\n"
            "• Se validan formato y fecha de caducidad antes de reemplazar las cookies actuales.\n"
            "• El archivo se guarda con permisos privados (`0600`) fuera de `public/`/`assets/` y **borro el mensaje** tras recibirlo.\n"
            "• Expira en 2 minutos (`/setytcookies cancel` para cancelar).",
        )

    @app.on_message(filters.command("ytcookies"))
    async def cmd_ytcookies(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            await safe_reply_text(message, "🔒 Solo el dueño del bot puede usar este comando.")
            return
        parts = (message.text or "").split(None, 2)
        sub = parts[1].strip().lower() if len(parts) >= 2 else "status"
        target_path = Path(resolve_youtube_cookies_path(config.data_dir))
        if sub in {"status", "estado", "info"}:
            report = inspect_youtube_cookies_file(target_path)
            await safe_reply_text(message, _format_ytcookies_status(report), disable_web_page_preview=True)
            return
        if sub in {"clear", "off", "borrar", "del", "delete", "rm"}:
            ok, note = clear_youtube_cookies_file(target_path)
            icon = "🧹" if ok else "⚠️"
            await safe_reply_text(message, f"{icon} {safe_code(note, 200)}")
            return
        if sub in {"test", "probar", "check"}:
            test_url = parts[2].strip() if len(parts) >= 3 else "https://www.youtube.com/watch?v=jNQXAC9IVRw"
            if not extract_youtube_video_id(test_url):
                await safe_reply_text(
                    message,
                    "⚠️ Envía una URL válida de YouTube, por ejemplo:\n`/ytcookies test https://www.youtube.com/watch?v=jNQXAC9IVRw`",
                )
                return
            report = inspect_youtube_cookies_file(target_path)
            if not report.get("exists"):
                await safe_reply_text(
                    message,
                    "ℹ️ No hay cookies guardadas. Usa `/setytcookies` en chat privado para subir un `.txt` (cuenta secundaria).",
                )
                return
            if report.get("is_expired"):
                await safe_reply_text(
                    message,
                    "❌ Las cookies guardadas ya están **expiradas**. Renuévalas con `/setytcookies` antes de probar.",
                )
                return
            wait_msg = await safe_reply_text(message, "🧪 Probando acceso a YouTube con las cookies guardadas...")
            try:
                ytdlp = await asyncio.to_thread(ensure_ytdlp, config.bin_dir)
                if not ytdlp:
                    await safe_reply_text(wait_msg or message, "❌ No se encontró `yt-dlp` disponible en el servidor.")
                    return
                from core.uploader import _YOUTUBE_FALLBACK_CLIENTS, _run_ytdlp_json_probe

                # La prueba debe reflejar la cadena real del descargador, no solo el cliente predeterminado.
                err_txt = ""
                data = None
                tried_clients: list[str] = []
                for player_client in (None, *_YOUTUBE_FALLBACK_CLIENTS):
                    rc, probe_data, probe_err = await _run_ytdlp_json_probe(
                        ytdlp,
                        test_url,
                        impersonate=False,
                        cookies_file=target_path,
                        youtube_player_client=player_client,
                    )
                    tried_clients.append(player_client or "predeterminado")
                    if rc == 0 and probe_data is not None:
                        data = probe_data
                        break
                    if probe_err:
                        err_txt = probe_err

                if data is not None:
                    title = str(data.get("title") or "Video")[:60]
                    await safe_reply_text(
                        wait_msg or message,
                        f"✅ **Prueba de cookies YouTube OK**\n"
                        f"`{DIVIDER}`\n"
                        f"• **Video leído:** `{safe_code(title, 60)}`\n"
                        f"• **Cliente que respondió:** `{safe_code(tried_clients[-1], 30)}`\n"
                        "• Se verificó la sesión con las cookies guardadas.",
                    )
                    return
                kind = classify_youtube_error(err_txt)
                err_lines = [ln.strip() for ln in (err_txt or "").splitlines() if ln.strip()]
                picked_err = next(
                    (ln for ln in err_lines if ln.upper().startswith("ERROR:")),
                    err_lines[-1] if err_lines else "sin detalle",
                )
                tail = _redact_url_for_log(redact_secrets(picked_err))[:180]
                logger.warning("Prueba /ytcookies test falló (%s): %s", kind, tail)
                hint_map = {
                    "cookies_expired": "Las cookies ya no son válidas en YouTube; expórtalas de nuevo con `/setytcookies`.",
                    "ip_blocked": "YouTube sigue limitando esta IP o pidió verificación adicional.",
                    "po_token_required": "YouTube exigió PO Token para este video.",
                    "age_or_login": "YouTube sigue pidiendo verificación de cuenta o edad.",
                    "outdated_ytdlp": "Falló la extracción del reproductor o sus firmas; puede requerir actualizar `yt-dlp` y sus componentes.",
                    "no_formats": "YouTube no entregó formatos a los clientes probados. Esto no confirma que las cookies estén mal; puede ser un cambio de YouTube o una restricción del video.",
                }
                hint = hint_map.get(kind, "Revisa si la cuenta secundaria sigue activa en el navegador.")
                await safe_reply_text(
                    wait_msg or message,
                    f"⚠️ **Prueba de cookies falló** (`{safe_code(kind, 24)}`)\n"
                    f"`{DIVIDER}`\n"
                    f"• **Detalle:** `{safe_code(tail, 180)}`\n"
                    f"• **Acción sugerida:** {hint}",
                )
            except Exception as exc:
                logger.warning("Error probando cookies de YouTube (%s): %s", type(exc).__name__, exc)
                await safe_reply_text(
                    wait_msg or message,
                    f"❌ Error ejecutando prueba de cookies: `{safe_code(type(exc).__name__, 80)}`.",
                )
            return
        await safe_reply_text(
            message,
            "Uso: `/ytcookies status` · `/ytcookies test [url]` · `/ytcookies clear`",
        )

    @app.on_message(filters.private & filters.document, group=-1)
    async def handle_restore_document(_client: Client, message: Message) -> None:
        nonlocal restore_wait_until, ytcookies_wait_until
        if not await _is_owner(message):
            return
        now_m = time.monotonic()
        if now_m < ytcookies_wait_until:
            ytcookies_wait_until = 0.0
            await _process_ytcookies_document(message, message)
            message.stop_propagation()
            return
        if now_m >= restore_wait_until:
            return
        restore_wait_until = 0.0
        await _process_restore_document(message, message)
        message.stop_propagation()

    @app.on_message(filters.private & filters.text & ~filters.regex(r"^/"), group=-1)
    async def handle_login_steps(_client: Client, message: Message) -> None:
        nonlocal history_search_until
        if not await _is_owner(message):
            return
        if not user_session.login_in_progress:
            if time.monotonic() < float(limits_prompt_state.get("until") or 0.0):
                raw_in = (message.text or "").strip()
                if raw_in.lower() in {"cancelar", "cancel", "salir"}:
                    limits_prompt_state["until"] = 0.0
                    limits_prompt_state["field"] = ""
                    await safe_reply_text(message, "❎ Edición de límites cancelada.")
                    message.stop_propagation()
                    return
                active_f = str(limits_prompt_state.get("field") or "")
                try:
                    parsed = parse_exact_limits_text(raw_in, active_field=active_f)
                    limits_prompt_state["until"] = 0.0
                    limits_prompt_state["field"] = ""
                    note = await _apply_limits_payload(parsed)
                    text, kb = await _render_limits_view(note=note)
                    await safe_reply_text(message, text, reply_markup=kb, disable_web_page_preview=True)
                except ValueError as exc:
                    await safe_reply_text(message, f"⚠️ {safe_code(exc, 240)}\n*(O escribe `cancelar`)*")
                message.stop_propagation()
                return
            if time.monotonic() < history_search_until:
                history_search_until = 0.0
                q_txt = (message.text or "").strip()[:60]
                if q_txt:
                    history_state["query"] = q_txt
                    history_state["page"] = 0
                    txt, kb = await _render_history_view()
                    await safe_reply_text(message, txt, reply_markup=kb, disable_web_page_preview=True)
                    message.stop_propagation()
            return
        text = (message.text or "").strip()
        if not text:
            return

        stage = user_session.current_stage
        try:
            if stage == "phone":
                reply = await user_session.submit_phone(text)
                await safe_reply_text(message, reply)
            elif stage == "code":
                with contextlib.suppress(Exception):
                    await message.delete()
                done, reply, session_str = await user_session.submit_code(text)
                if done and session_str:
                    await db.set_setting("user_session_string", session_str)
                await safe_reply_text(message, reply)
            elif stage == "password":
                with contextlib.suppress(Exception):
                    await message.delete()
                reply, session_str = await user_session.submit_password(text)
                await db.set_setting("user_session_string", session_str)
                await safe_reply_text(message, reply)
        except Exception as exc:
            await safe_reply_text(message, f"⚠️ **Error en `/login`:** `{safe_code(exc, 200)}`")
        message.stop_propagation()

    @app.on_callback_query(filters.regex(r"^adm:"))
    async def cb_admin(_client: Client, query: CallbackQuery) -> None:
        if not await _is_owner(query):
            await query.answer("Solo el administrador puede usar este panel.", show_alert=True)
            return

        action = (query.data or "").split(":", 1)[1]
        try:
            await _cb_admin_dispatch(_client, query, action)
        except Exception as exc:
            logger.warning("Error ejecutando callback admin '%s': %s", action, exc, exc_info=True)
            with contextlib.suppress(Exception):
                await query.answer(f"⚠️ Error en /admin: {str(exc)[:110]}", show_alert=True)

    async def _cb_admin_dispatch(_client: Client, query: CallbackQuery, action: str) -> None:
        nonlocal history_search_until, restore_wait_until
        toast_msg = ""
        if action == "access":
            cur = await db.get_setting("access_mode", "private")
            nxt = "public" if cur == "private" else "private"
            await db.set_setting("access_mode", nxt)
            config.default_access_mode = nxt
            toast_msg = "Acceso: Público" if nxt == "public" else "Acceso: Privado"
        elif action == "jobs":
            cur = int(await db.get_setting("max_concurrent_jobs", str(getattr(queue_mgr, "concurrency_limit", 3))))
            max_cycle = max(6, min(12, _effective_cpu_cap()))
            nxt = 1 if cur >= max_cycle else cur + 1
            if hasattr(queue_mgr, "set_concurrency_limit"):
                await queue_mgr.set_concurrency_limit(nxt)
            else:
                await db.set_setting("max_concurrent_jobs", str(nxt))
                queue_mgr.concurrency_limit = nxt
            config.max_concurrent_jobs = nxt
            toast_msg = f"Concurrencia: {nxt} trabajo(s) simultáneos."
        elif action == "threads":
            cap = _effective_cpu_cap()
            cur = int(await db.get_setting("max_threads", str(config.max_cpu_threads)))
            nxt = 1 if cur >= cap else cur + 1
            await db.set_setting("max_threads", str(nxt))
            await db.set_setting("cpu_limit_mode", "manual")
            config.max_cpu_threads = nxt
            config.cpu_limit_mode = "manual"
            config.cpu_auto_detected = False
            toast_msg = f"Hilos FFmpeg: {nxt}/{cap}"
        elif action == "uploader":
            order = ["split", "direct_http", "gofile", "buzzheavier"]
            cur = await db.get_setting("large_file_uploader", config.large_file_uploader)
            idx = (order.index(cur) + 1) % len(order) if cur in order else 0
            nxt_up = order[idx]
            await db.set_setting("large_file_uploader", nxt_up)
            config.large_file_uploader = nxt_up
            toast_msg = f"Subida >2GB: {nxt_up}"
        elif action == "alerts":
            cur = await db.get_setting("error_alerts", "1")
            nxt_al = "0" if cur == "1" else "1"
            await db.set_setting("error_alerts", nxt_al)
            toast_msg = "Alertas activadas." if nxt_al == "1" else "Alertas silenciadas."
        elif action == "limits":
            await query.answer()
            text, kb = await _render_limits_view()
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action.startswith("lim_ram:"):
            delta = float(action.split(":", 1)[1])
            cur_r = float(await db.get_setting("max_ram_gb", str(getattr(config, "max_ram_gb", 4.0))))
            nxt_r = round(max(0.5, min(512.0, cur_r + delta)), 2)
            note = await _apply_limits_payload({"max_ram_gb": nxt_r})
            await query.answer(f"RAM exacta: {nxt_r:g} GiB")
            text, kb = await _render_limits_view(note=note)
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action.startswith("lim_cpu:"):
            delta = int(action.split(":", 1)[1])
            cur_c = int(await db.get_setting("max_threads", str(getattr(config, "max_cpu_threads", 1))))
            nxt_c = max(1, min(32, cur_c + delta))
            note = await _apply_limits_payload({"max_cpu_threads": nxt_c})
            await query.answer(f"CPUs exactos: {nxt_c}")
            text, kb = await _render_limits_view(note=note)
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action.startswith("lim_disk:"):
            delta = float(action.split(":", 1)[1])
            cur_d = float(await db.get_setting("max_disk_gb", str(getattr(config, "max_disk_gb", 30.0))))
            nxt_d = round(max(5.0, min(100000.0, cur_d + delta)), 1)
            note = await _apply_limits_payload({"max_disk_gb": nxt_d})
            await query.answer(f"Disco exacto: {nxt_d:g} GiB")
            text, kb = await _render_limits_view(note=note)
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action.startswith("lim_jobs:"):
            delta = int(action.split(":", 1)[1])
            cur_j = int(await db.get_setting("max_concurrent_jobs", str(getattr(queue_mgr, "concurrency_limit", 3))))
            nxt_j = max(1, min(12, cur_j + delta))
            note = await _apply_limits_payload({"max_concurrent_jobs": nxt_j})
            await query.answer(f"Cola simultánea: {nxt_j}")
            text, kb = await _render_limits_view(note=note)
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action.startswith("lim_ujobs:"):
            delta = int(action.split(":", 1)[1])
            cur_u = int(await db.get_setting("max_user_concurrent_jobs", str(getattr(config, "max_user_concurrent_jobs", 1))))
            nxt_u = max(1, min(12, cur_u + delta))
            note = await _apply_limits_payload({"max_user_concurrent_jobs": nxt_u})
            await query.answer(f"Máx por usuario: {nxt_u}")
            text, kb = await _render_limits_view(note=note)
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action == "lim_auto":
            note = await _apply_limits_payload({"reset_auto": True})
            await query.answer("Modo automático restaurado.")
            text, kb = await _render_limits_view(note=note)
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action.startswith("lim_prompt:"):
            field = action.split(":", 1)[1].strip().lower()
            limits_prompt_state["field"] = "" if field == "batch" else field
            limits_prompt_state["until"] = time.monotonic() + 120.0
            await query.answer("Escribe el valor exacto en el chat.")
            prompts = {
                "ram": "🧠 Escribe la **RAM exacta en GB** asignada al bot *(ej. `10` o `10.5`, o `auto`)*:",
                "cpu": "⚙️ Escribe la cantidad **exacta de CPUs/hilos** *(ej. `6`, o `auto`)*:",
                "disk": "💾 Escribe el **Disco exacto en GB** asignado al bot *(ej. `50`, o `auto`)*:",
                "cola": "📦 Escribe cuántos **trabajos simultáneos** permitir en cola *(ej. `3`)*:",
                "usuario": "👤 Escribe el máximo de **trabajos simultáneos por usuario** cuando haya varios esperando *(ej. `1` o `2`)*:",
                "reserva": "🛡️ Escribe la **reserva libre mínima en GB** del disco *(ej. `2`)*:",
                "extraccion": "🗜️ Escribe el **límite máximo de extracción en GB** *(ej. `20`)*:",
                "batch": (
                    "✏️ **Escribe tus límites exactos en un mensaje:**\n"
                    "• Ejemplo: `10gb ram 6 cpu 50gb disco cola 3 usuario 1`\n"
                    "• También puedes escribir `auto` para volver a autodetección o `cancelar`."
                ),
            }
            await safe_reply_text(query.message, prompts.get(field, prompts["batch"]))
            return
        elif action == "purge":
            cnt = queue_mgr.purge_temps()
            toast_msg = f"Purgados {cnt} elementos temporales."
        elif action == "audit":
            if module_auditor is None:
                await query.answer("Auditor no disponible.", show_alert=True)
                return
            await query.answer("Auditando módulos...")
            await safe_edit_text(query.message, "🧪 **Ejecutando auditoría completa de módulos y plugins...**")
            rep = await module_auditor.run_full_audit(trigger="manual")
            await safe_edit_text(
                query.message,
                format_audit_report(rep),
                reply_markup=_admin_sub_kb("adm:audit"),
                disable_web_page_preview=True,
            )
            return
        elif action == "pw_install":
            await query.answer("Instalando Playwright fuera de /tmp...", show_alert=False)
            status_msg = await safe_reply_text(
                query.message,
                "🌐 **Instalando Playwright + Chromium Headless fuera de `/tmp`...**\n"
                "Usando disco persistente del contenedor (`PLAYWRIGHT_BROWSERS_PATH` + `TMPDIR`)...",
            )
            ok, msg = await asyncio.to_thread(ensure_playwright_chromium, config.bin_dir)
            await safe_edit_text(
                status_msg,
                f"{'✅' if ok else '❌'} **Playwright / Chromium:**\n`{safe_code(msg, 300)}`",
            )
            return
        elif action == "live":
            await query.answer("Consultando telemetría en vivo...")
            await safe_edit_text(
                query.message,
                await _render_live_text(),
                reply_markup=_admin_sub_kb("adm:live"),
                disable_web_page_preview=True,
            )
            return
        elif action == "usage":
            await query.answer()
            await safe_edit_text(
                query.message,
                await _render_usage_text(),
                reply_markup=_admin_sub_kb("adm:usage"),
                disable_web_page_preview=True,
            )
            return
        elif action == "logs":
            await query.answer()
            await safe_edit_text(
                query.message,
                _render_logs_text(errors_only=False),
                reply_markup=_admin_logs_kb(errors_view=False),
            )
            return
        elif action == "logs_err":
            await query.answer()
            await safe_edit_text(
                query.message,
                _render_daily_errors_text(),
                reply_markup=_admin_logs_kb(errors_view=True),
            )
            return
        elif action == "logs_errdoc":
            err_path = daily_error_log_path(config.data_dir)
            if not err_path.is_file():
                await query.answer("No hay errores registrados hoy todavía.", show_alert=True)
                return
            await query.answer("Enviando archivo de errores del día...")
            await query.message.reply_document(
                str(err_path),
                caption=f"🧾 Dossier diario de errores, causas y procedimiento (`{err_path.name}`)",
            )
            return
        elif action == "logs_botdoc":
            log_path = config.data_dir / "bot.log"
            if not log_path.is_file():
                await query.answer("El archivo bot.log aún no existe.", show_alert=True)
                return
            await query.answer("Enviando bot.log...")
            await query.message.reply_document(str(log_path), caption="📄 Registro completo `data/bot.log`")
            return
        elif action == "incidents":
            await query.answer()
            await safe_edit_text(
                query.message,
                await _render_incidents_text(),
                reply_markup=_admin_sub_kb("adm:incidents"),
                disable_web_page_preview=True,
            )
            return
        elif action == "proxy":
            await query.answer()
            await safe_edit_text(
                query.message,
                _render_proxy_status_text(),
                reply_markup=_admin_sub_kb("adm:proxy"),
                disable_web_page_preview=True,
            )
            return
        elif action == "users":
            await query.answer()
            text, kb = await _render_users_view()
            await safe_edit_text(
                query.message,
                text,
                reply_markup=kb,
            )
            return
        elif action.startswith("ulim:"):
            raw_uid = action.split(":", 1)[1].strip()
            if not raw_uid.lstrip("-").isdigit():
                await query.answer("ID de usuario inválido.", show_alert=True)
                return
            target_uid = int(raw_uid)
            await query.answer()
            text, kb = await _render_user_limit_editor(target_uid)
            await safe_edit_text(query.message, text, reply_markup=kb)
            return
        elif action.startswith("ulimset:"):
            parts = action.split(":")
            if len(parts) != 3 or not parts[1].lstrip("-").isdigit() or not parts[2].isdigit():
                await query.answer("Parámetros inválidos.", show_alert=True)
                return
            target_uid = int(parts[1])
            val_int = int(parts[2])
            new_limit: int | None = None if val_int <= 0 else max(1, min(12, val_int))
            if hasattr(queue_mgr, "set_user_max_cap"):
                resolved = await queue_mgr.set_user_max_cap(target_uid, new_limit)
            else:
                await db.set_setting(f"user_max_jobs:{target_uid}", "" if new_limit is None else str(new_limit))
                resolved = int(new_limit if new_limit is not None else getattr(config, "max_user_concurrent_jobs", 1))
            await query.answer(
                f"Techo de {target_uid}: {'global (' + str(resolved) + ')' if new_limit is None else resolved}"
            )
            text, kb = await _render_user_limit_editor(target_uid)
            await safe_edit_text(query.message, text, reply_markup=kb)
            return
        elif action == "health":
            await query.answer("Consultando salud...")
            text, kb = await _render_health_view(run_now=False)
            await safe_edit_text(
                query.message,
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return
        elif action == "health_now":
            await query.answer("Comprobando salud en tiempo real...")
            text, kb = await _render_health_view(run_now=True)
            await safe_edit_text(
                query.message,
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return
        elif action == "health_alerts":
            cur = await db.get_setting("error_alerts", "1")
            nxt = "0" if cur == "1" else "1"
            await db.set_setting("error_alerts", nxt)
            await query.answer("Alertas activadas." if nxt == "1" else "Alertas silenciadas.")
            text, kb = await _render_health_view(run_now=False)
            await safe_edit_text(
                query.message,
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return
        elif action == "backup":
            await query.answer("Generando backup JSON seguro...")
            await _send_safe_backup(query.message)
            return
        elif action == "hist":
            await query.answer()
            text, kb = await _render_history_view()
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action.startswith("hist_f:"):
            fk = action.split(":", 1)[1].strip().lower()
            history_state["filter"] = fk if fk in {"all", "compress", "leech", "video", "other"} else "all"
            history_state["page"] = 0
            await query.answer()
            text, kb = await _render_history_view()
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action.startswith("hist_p:"):
            raw_p = action.split(":", 1)[1].strip()
            history_state["page"] = max(0, int(raw_p)) if raw_p.isdigit() else 0
            await query.answer()
            text, kb = await _render_history_view()
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action == "hist_clearq":
            history_state["query"] = ""
            history_state["page"] = 0
            await query.answer("Búsqueda limpiada.")
            text, kb = await _render_history_view()
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action == "hist_search":
            history_search_until = time.monotonic() + 120.0
            await query.answer("Envía el texto a buscar en el chat.")
            await safe_reply_text(
                query.message,
                "🔎 Escribe ahora el **título, sitio o enlace** que quieres buscar en `/historial` *(o usa `/historial <texto>`)*.",
            )
            return
        elif action == "hist_prune":
            old_cnt = await db.count_old_processed_history(30)
            if old_cnt <= 0:
                await query.answer("No hay registros con más de 30 días.", show_alert=True)
                return
            await query.answer()
            confirm_kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(f"✅ Confirmar borrado ({old_cnt})", callback_data="adm:hist_prune_ok")],
                    [InlineKeyboardButton("❌ Cancelar", callback_data="adm:hist")],
                ]
            )
            await safe_edit_text(
                query.message,
                f"🧹 **Limpiar Historial Antiguo**\n"
                f"`{DIVIDER}`\n"
                f"Se eliminarán `{old_cnt}` registro(s) con más de **30 días** de antigüedad.\n"
                "Los archivos ya subidos a Telegram o `/ls` no se ven afectados.",
                reply_markup=confirm_kb,
            )
            return
        elif action == "hist_prune_ok":
            deleted = await db.prune_processed_history(30)
            history_state["page"] = 0
            await query.answer(f"Eliminados {deleted} registros antiguos.")
            text, kb = await _render_history_view()
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        elif action == "restore":
            restore_wait_until = time.monotonic() + 120.0
            await query.answer("Envía el archivo .json de respaldo en privado.")
            await safe_reply_text(
                query.message,
                "♻️ Envía ahora el archivo `.json` generado por `/backup` *(modo fusión: no borra datos actuales)*.",
            )
            return
        elif action == "update":
            await query.answer("Ejecutando /update...", show_alert=False)
            await _run_update_flow(query.message, custom_note="")
            return
        elif action == "restart":
            await query.answer()
            await _trigger_restart_flow(query.message, force=False, edit_target=False)
            return
        elif action.startswith("restart_confirm:"):
            token = action.split(":", 1)[1].strip()
            _prune_restart_tokens()
            if token not in pending_restart_tokens:
                await query.answer("Confirmación expirada o ya usada.", show_alert=True)
                return
            pending_restart_tokens.pop(token, None)
            await query.answer("Reiniciando bot...")
            await _trigger_restart_flow(query.message, force=True, edit_target=True)
            return
        elif action.startswith("restart_cancel:"):
            token = action.split(":", 1)[1].strip()
            pending_restart_tokens.pop(token, None)
            await query.answer("Reinicio cancelado.")
            with contextlib.suppress(Exception):
                await safe_edit_text(query.message, "❎ **Reinicio cancelado.** La cola continúa normalmente.")
            return

        text, kb = await _render_admin_panel()
        await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
        await query.answer(toast_msg or "Panel actualizado.")
