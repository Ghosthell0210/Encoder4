"""Handlers exclusivos del dueño/administrador (/admin, /live, /usage, /audit, /update, /login, etc.)."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import json
import logging
import secrets
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from hydrogram import Client, filters
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import BotConfig
from core import net_guard
from core.database import Database
from core.ffmpeg_bootstrap import ensure_playwright_chromium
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
    build_restart_confirm_keyboard,
    human_duration,
    human_size,
    safe_code,
    safe_edit_text,
    safe_reply_text,
)
from core.user_session import UserSessionManager
from core.web_sniffer import clear_failed_dns_cache

if TYPE_CHECKING:
    from core.self_healer import SelfHealingSupervisor

logger = logging.getLogger("hydrocompress.admin_handlers")


from typing import Any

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
) -> None:
    """Registra todos los comandos y callbacks de administración exclusivos para OWNER_ID."""

    async def _is_owner(msg_or_cb: Message | CallbackQuery) -> bool:
        user = msg_or_cb.from_user
        return bool(user and user.id == config.owner_id)

    async def _render_admin_panel() -> tuple[str, object]:
        settings = await db.get_all_settings()
        access_mode = settings.get("access_mode", "private")
        max_jobs = int(settings.get("max_concurrent_jobs", str(queue_mgr.concurrency_limit)))
        threads = int(settings.get("max_threads", str(config.max_cpu_threads)))
        uploader = settings.get("large_file_uploader", config.large_file_uploader)
        alerts = settings.get("error_alerts", "1") == "1"

        active, pending = queue_mgr.get_queue_snapshot()
        telem = quick_owner_telemetry(config.work_dir, queue_mgr.threads_per_job())
        heals = self_healer.stats.internal_restarts if self_healer else 0
        restarts = self_healer.stats.process_restarts if self_healer else 0
        px_summary = net_guard.get_net_guard().proxy_status_summary()
        px_label = (
            f"ON ({px_summary['count']}: {px_summary['active_masked']})"
            if px_summary["enabled"]
            else "OFF (conexión directa)"
        )

        net_snap = await asyncio.to_thread(collect_antiflood_snapshot, config, queue_mgr)
        tg_badge = "TgCrypto OK" if net_snap["tgcrypto_active"] else "TgCrypto FALTA"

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

        text = (
            "🛠️ **Panel de Administración · HydroCompress**\n"
            f"`{DIVIDER}`\n"
            f"├ **Acceso:** `{'Público' if access_mode == 'public' else 'Privado (lista blanca)'}`\n"
            f"├ **Cola:** `{len(active)}/{max_jobs} activos` · `{len(pending)} en espera`\n"
            f"├ **CPU:** `{telem.cpu_pct:.1f}%` (`{threads} hilos`) · **Bot RAM:** `{human_size(telem.bot_ram_bytes)}`\n"
            f"├ **RAM Host:** `{human_size(telem.ram_used_bytes)} / {human_size(telem.ram_total_bytes)}`\n"
            f"├ **Disco Libre:** `{human_size(telem.disk_free_bytes)}`\n"
            f"├ **Red / Vel:** `{net_snap['mtproto_sockets']} sockets/{net_snap['mtproto_workers']} partes · {tg_badge} · P2P=OFF (TCP={net_snap['tcp_connections']}, UDP={net_snap['udp_connections']})`\n"
            f"├ **Subida >2GB:** `{uploader}`\n"
            f"├ **Servidor HTTP /ls:** `{safe_code(http_line, 64)}`\n"
            f"├ **Proxies Web:** `{safe_code(px_label, 52)}`\n"
            f"├ **Cuenta Premium:** `{user_session.status_label()}`\n"
            f"└ **Auto-Reparación:** `{heals} internas · {restarts} proceso`"
        )
        kb = build_admin_keyboard(access_mode, max_jobs, threads, uploader, alerts)
        return text, kb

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
            with contextlib.suppress(Exception):
                await db.checkpoint(backup=True)
        await asyncio.sleep(0.6)
        await on_restart_requested()

    def _admin_sub_kb(refresh_cb: str = "") -> InlineKeyboardMarkup:
        row: list[InlineKeyboardButton] = []
        if refresh_cb:
            row.append(InlineKeyboardButton("🔁 Refrescar", callback_data=refresh_cb))
        row.append(InlineKeyboardButton("🛠️ Centro Admin", callback_data="adm:refresh"))
        row.append(InlineKeyboardButton("🏠 Menú", callback_data="menu:home"))
        return InlineKeyboardMarkup([row])

    async def _render_live_text() -> str:
        snap = await sample_live_resources(
            work_dir=config.work_dir,
            links_dir=config.links_dir,
            bot_start_time=queue_mgr.bot_start_time,
            job_pids=queue_mgr.active_job_pids(),
        )
        active, pending = queue_mgr.get_queue_snapshot()

        lines = [
            "📡 **Monitor en Tiempo Real**",
            f"`{DIVIDER}`",
            f"├ **Uptime:** `{human_duration(snap.uptime_sec)}`",
            f"├ **CPU Bot / Host:** `{snap.bot_tree_cpu_pct:.1f}%` / `{snap.host_cpu_pct:.1f}%`",
            f"├ **RAM Bot / Host:** `{human_size(snap.bot_tree_ram_bytes)}` / `{human_size(snap.host_ram_used_bytes)} de {human_size(snap.host_ram_total_bytes)}`",
            f"├ **Disco Temp / Libre:** `{human_size(snap.temp_disk_bytes)}` / `{human_size(snap.disk_free_bytes)}`",
            f"└ **Cola:** `{len(active)} activos` · `{len(pending)} en espera`",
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
            "📈 **Consumo Real por Trabajo**",
            f"`{DIVIDER}`",
            f"├ **Trabajos medidos:** `{rep.total_measured}`",
            f"├ **RAM Pico / Media:** `{human_size(rep.max_ram_bytes)}` / `{human_size(rep.avg_ram_bytes)}`",
            f"├ **CPU Pico / Media:** `{rep.max_cpu_pct:.1f}%` / `{rep.avg_cpu_pct:.1f}%`",
            f"├ **Disco Pico / Media:** `{human_size(rep.max_disk_bytes)}` / `{human_size(rep.avg_disk_bytes)}`",
            f"└ **Sugerencia Pelican:** `{rec_ram:.1f} GiB RAM · {rec_cpu}% CPU · {rec_disk:.0f} GiB Disco`\n",
            "🕒 **Últimos Trabajos:**",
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
        label = "Últimos Errores/Avisos" if errors_only else "Últimas 35 Líneas"
        return (
            f"📜 **{label} (`data/bot.log`)**\n"
            f"`{DIVIDER}`\n"
            f"```\n{safe_tail}\n```\n"
            "*(Comandos: `/logs file` para descargar · `/logs err` para errores)*"
        )

    async def _render_users_text() -> str:
        users = await db.list_users()
        lines = [f"👥 **Usuarios Autorizados ({len(users)})**", f"`{DIVIDER}`"]
        for u in users[:40]:
            uname = f"@{safe_code(u.username, 32)}" if u.username else "sin alias"
            tag = " *(Dueño)*" if u.user_id == config.owner_id else ""
            lines.append(f"• `{u.user_id}` ({uname}){tag}")
        lines.append("\n*(Usa `/adduser <ID>` o `/deluser <ID>` para gestionar)*")
        return "\n".join(lines)

    async def _render_incidents_text() -> str:
        incidents = await db.list_agent_incidents(limit=6) if hasattr(db, "list_agent_incidents") else []
        diagnostics = await db.list_agent_diagnostics(limit=4) if hasattr(db, "list_agent_diagnostics") else []
        agent_on = bool(getattr(config, "agent_enabled", False) and getattr(config, "agent_webhook_url", ""))
        api_on = bool(getattr(config, "agent_api_enabled", False) and getattr(config, "agent_auth_secret", ""))
        lines = [
            "🩺 **Diagnósticos e Incidentes**",
            f"`{DIVIDER}`",
            f"├ **Webhook:** `{'Activo' if agent_on else 'Local'}` · **API:** `{'ON' if api_on else 'OFF'}`",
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
                "🌐 **Pool de Proxies Web: OFF** *(conexión directa)*\n"
                f"`{DIVIDER}`\n"
                "├ `/proxy add http://user:pass@ip:puerto`\n"
                "├ `/proxy set socks5://ip:1080,http://ip2:8080`\n"
                "└ `/proxy test` · `/proxy off`"
            )
        lines = [
            f"🌐 **Pool de Proxies Web ({summary['count']} configurado/s)**",
            f"`{DIVIDER}`",
        ]
        for idx, item in enumerate(summary["proxies"], start=1):
            mark = "🟢" if item["is_active"] else ("⏸️" if item["in_cooldown"] else "⚪")
            lines.append(
                f"{mark} `#{idx}` `{safe_code(item['masked'], 64)}` *(fallos: {item['failures']})*"
            )
        lines.append("\n*(Usa `/proxy test`, `/proxy add <url>`, `/proxy off`)*")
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
        args = (message.text or "").split()[1:]
        if args and args[0].lower() in {"file", "txt", "doc", "archivo"}:
            if not log_path.is_file():
                await message.reply_text("📄 El archivo `bot.log` aún no existe.")
                return
            await message.reply_document(str(log_path), caption="📄 Registro completo `data/bot.log`")
            return

        errors_only = bool(args and args[0].lower() in {"err", "error", "errors", "errores"})
        await safe_reply_text(
            message,
            _render_logs_text(errors_only=errors_only),
            reply_markup=_admin_sub_kb("adm:logs"),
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

    @app.on_message(filters.command("update"))
    async def cmd_update(_client: Client, message: Message) -> None:
        if not await _is_owner(message):
            return
        raw_parts = (message.text or "").split(None, 1)
        custom_note = raw_parts[1].strip() if len(raw_parts) >= 2 else ""
        wait = await message.reply_text("🔄 **Descargando última versión desde GitHub...**")
        repo_root = Path.cwd()
        ok, msg, changed, summary = await pull_from_github_detailed(
            repo_root,
            app_dir=config.base_dir,
            custom_note=custom_note,
        )
        if not ok:
            await safe_edit_text(wait, f"❌ **Error actualizando:**\n`{safe_code(msg, 300)}`")
            return
        if not changed:
            await safe_edit_text(wait, f"✅ {safe_code(msg, 300)}")
            return

        await safe_edit_text(
            wait,
            f"✅ {safe_code(msg, 240)}\n\n🧪 **Validando sintaxis e imports antes de reiniciar...**",
        )
        valid, errs = await pre_restart_validate(config.base_dir)
        if not valid:
            await safe_edit_text(
                wait,
                "⚠️ **Actualización descargada pero falló validación pre-reinicio:**\n"
                + "\n".join(f"• `{safe_code(e, 140)}`" for e in errs[:6]),
            )
            return

        await db.set_setting("pending_post_update_audit", "1")
        if custom_note:
            await db.set_setting("pending_update_channel_notice", custom_note)
        else:
            await db.set_setting("pending_update_channel_notice", "")
        await safe_edit_text(wait, f"🚀 {safe_code(msg, 240)}\n\n♻️ **Validación OK. Reiniciando bot ahora...**")
        if on_restart_requested is not None:
            if hasattr(db, "checkpoint"):
                with contextlib.suppress(Exception):
                    await db.checkpoint(backup=True)
            await asyncio.sleep(0.8)
            await on_restart_requested()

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
        await safe_reply_text(
            message,
            await _render_users_text(),
            reply_markup=_admin_sub_kb("adm:users"),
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
            filter_kind=fk,
            query=q,
            limit=_hist_per_page,
            offset=page * _hist_per_page,
        )
        total_pages = max(1, (total_cnt + _hist_per_page - 1) // _hist_per_page)
        if page >= total_pages:
            page = total_pages - 1
            history_state["page"] = page
            items, total_cnt, total_bytes = await db.query_processed_history(
                filter_kind=fk,
                query=q,
                limit=_hist_per_page,
                offset=page * _hist_per_page,
            )

        q_tag = f" · Búsqueda: `{safe_code(q, 24)}`" if q else ""
        lines = [
            f"📜 **Historial de Procesados** *(solo dueño)*",
            f"`{DIVIDER}`",
            f"├ **Filtro:** `{_hist_filter_label(fk)}`{q_tag}",
            f"└ **Total:** `{total_cnt}` elemento(s) · `{human_size(total_bytes)}` *(pág. {page + 1}/{total_pages})*",
        ]
        if not items:
            lines.append("\n_No hay registros que coincidan con este filtro o búsqueda._")
        else:
            lines.append("")
            for idx, rec in enumerate(items, start=page * _hist_per_page + 1):
                dt_txt = (
                    datetime.fromtimestamp(rec.created_at, tz=timezone.utc).strftime("%d/%m %H:%M")
                    if rec.created_at > 0
                    else "N/D"
                )
                act = (rec.action_kind or rec.category or "archivo").upper()
                site_part = f" · {rec.source_site}" if rec.source_site else ""
                size_part = human_size(rec.file_size) if rec.file_size > 0 else "0 B"
                src_clean = sanitize_url_for_log(rec.source_url) if rec.source_url else ""
                src_part = f" · `{safe_code(src_clean, 48)}`" if src_clean else ""
                lines.append(
                    f"`{idx}.` **{safe_code(rec.title or rec.item_key, 44)}**\n"
                    f"   └ `{act}{site_part}` · `{size_part}` · `{dt_txt} UTC`{src_part}"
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

    @app.on_message(filters.private & filters.document, group=-1)
    async def handle_restore_document(_client: Client, message: Message) -> None:
        nonlocal restore_wait_until
        if not await _is_owner(message):
            return
        if time.monotonic() >= restore_wait_until:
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
        if action == "access":
            cur = await db.get_setting("access_mode", "private")
            nxt = "public" if cur == "private" else "private"
            await db.set_setting("access_mode", nxt)
        elif action == "jobs":
            await db.set_setting("max_concurrent_jobs", "1")
            queue_mgr.concurrency_limit = 1
            await query.answer("Modo estricto activo: 1 trabajo a la vez (sin paralelo).", show_alert=False)
        elif action == "threads":
            cur = int(await db.get_setting("max_threads", str(config.max_cpu_threads)))
            nxt = 1 if cur >= config.max_cpu_threads else cur + 1
            await db.set_setting("max_threads", str(nxt))
            config.max_cpu_threads = nxt
        elif action == "uploader":
            order = ["gofile", "buzzheavier", "direct_http", "split"]
            cur = await db.get_setting("large_file_uploader", config.large_file_uploader)
            idx = (order.index(cur) + 1) % len(order) if cur in order else 0
            await db.set_setting("large_file_uploader", order[idx])
        elif action == "alerts":
            cur = await db.get_setting("error_alerts", "1")
            await db.set_setting("error_alerts", "0" if cur == "1" else "1")
        elif action == "purge":
            cnt = queue_mgr.purge_temps()
            await query.answer(f"Purgados {cnt} elementos temporales.", show_alert=False)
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
                reply_markup=_admin_sub_kb("adm:logs"),
            )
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
            await safe_edit_text(
                query.message,
                await _render_users_text(),
                reply_markup=_admin_sub_kb("adm:users"),
            )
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
            await cmd_update(_client, query.message)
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
        with contextlib.suppress(Exception):
            await safe_edit_text(query.message, text, reply_markup=kb, disable_web_page_preview=True)
        await query.answer()
