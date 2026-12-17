"""Manejadores de Telegram para Fútbol Libre (/futbol) y retransmisión en vivo por RTMP o DVR."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import secrets
import time
from typing import Any

from hydrogram import Client, filters
from hydrogram.enums import ParseMode
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.database import make_canonical_item_key
from core.ffmpeg_engine import CompressionOptions
from core.futbollibre import (
    DEFAULT_FUTBOL_BASE,
    FutbolChannelOption,
    FutbolMatch,
    fetch_futbol_agenda,
    normalize_futbol_domain,
    resolve_futbol_stream,
)
from core.queue_manager import CompressionJob
from core.rtmp_streamer import (
    RtmpLiveManager,
    RtmpStreamState,
    mask_stream_key,
    mask_url_credentials,
    sanitize_rtmp_credentials,
)

logger = logging.getLogger("hydrocompress.futbol_handlers")

pending_futbol_agendas: dict[str, dict[str, Any]] = {}
_AGENDA_TTL_SEC = 900.0
_MAX_PENDING_AGENDAS = 40
_MATCHES_PER_PAGE = 7
_CHANNELS_PER_PAGE = 8

_ACTIVE_LIVE_WATCHER: asyncio.Task[None] | None = None


def _cleanup_agendas() -> None:
    now = time.time()
    for k, d in list(pending_futbol_agendas.items()):
        if now - d.get("ts", 0) > _AGENDA_TTL_SEC:
            pending_futbol_agendas.pop(k, None)
    if len(pending_futbol_agendas) > _MAX_PENDING_AGENDAS:
        oldest = sorted(pending_futbol_agendas.items(), key=lambda kv: kv[1].get("ts", 0))
        for k, _ in oldest[: len(pending_futbol_agendas) - _MAX_PENDING_AGENDAS]:
            pending_futbol_agendas.pop(k, None)


def _format_elapsed(started_at: float) -> str:
    secs = max(0, int(time.monotonic() - started_at))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}h {m:02d}m {s:02d}s"
    return f"{m:02d}m {s:02d}s"


def _format_live_status_text(state: RtmpStreamState) -> str:
    status_badge = "🔴 <b>EN VIVO EN TELEGRAM (RTMP)</b>" if state.active else "⏹️ <b>Transmisión RTMP Finalizada</b>"
    lines = [
        status_badge,
        "━━━━━━━━━━━━━━━━━━━━",
        f"├ <b>Evento:</b> <code>{html.escape(state.match_title)}</code>",
        f"├ <b>Canal:</b> <code>{html.escape(state.channel_name)}</code>",
        f"├ <b>Tiempo:</b> <code>{_format_elapsed(state.started_at)}</code> · <b>Modo:</b> <code>{html.escape(state.mode)}</code>",
        f"├ <b>Destino RTMP:</b> <code>{html.escape(state.rtmp_url_masked)}</code> (clave <code>{html.escape(state.stream_key_masked)}</code>)",
    ]
    if state.reconnects > 0:
        lines.append(f"├ <b>Reconexiones:</b> <code>{state.reconnects}</code>")
    if state.last_error and not state.active:
        lines.append(f"├ <b>Detalle:</b> <code>{html.escape(state.last_error[:140])}</code>")
    lines.append(
        "└ Pulsa <b>⏹️ Detener Live</b> cuando termine el partido."
        if state.active
        else "└ Usa <code>/futbol</code> para elegir otro partido o canal."
    )
    return "\n".join(lines)


def build_futbol_live_keyboard(agenda_id: str, active: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if active:
        rows.append([InlineKeyboardButton("⏹️ Detener Transmisión Live", callback_data=f"fut:stop:{agenda_id}")])
    rows.append([InlineKeyboardButton("⚽ Volver a Agenda", callback_data=f"fut:pg:{agenda_id}:0")])
    return InlineKeyboardMarkup(rows)


def _format_agenda_summary(
    matches: list[FutbolMatch],
    *,
    base_url: str,
    page: int = 0,
    live_state: RtmpStreamState | None = None,
) -> str:
    total = len(matches)
    total_pages = max(1, (total + _MATCHES_PER_PAGE - 1) // _MATCHES_PER_PAGE)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * _MATCHES_PER_PAGE
    slice_items = matches[start : start + _MATCHES_PER_PAGE]

    lines = [
        "⚽ <b>Fútbol Libre · Agenda del Día</b>",
        f"🌐 Fuente: <code>{html.escape(base_url)}</code> · Partidos: <b>{total}</b>",
    ]
    if live_state and live_state.active:
        lines.append(
            f"🔴 <b>Live activo:</b> <code>{html.escape(live_state.match_title[:40])}</code> ({_format_elapsed(live_state.started_at)})"
        )
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    if not slice_items:
        lines.append("<i>No hay partidos listados en este momento en la agenda. Prueba 📺 Canales 24/7.</i>")
    else:
        for idx, m in enumerate(slice_items, start=start + 1):
            t_tag = f"<code>{html.escape(m.time_str)}</code> · " if m.time_str else ""
            live_tag = "🔴 " if m.is_live else ""
            ch_cnt = len(m.channels)
            lines.append(
                f"<b>{idx}.</b> {live_tag}{t_tag}<b>{html.escape(m.title[:72])}</b> "
                f"<i>({ch_cnt} canal{'es' if ch_cnt != 1 else ''})</i>"
            )
    lines.append(f"\n📄 Página {safe_page + 1}/{total_pages} · Elige un partido:")
    return "\n".join(lines)


def build_futbol_agenda_keyboard(
    agenda_id: str,
    matches: list[FutbolMatch],
    *,
    page: int = 0,
    live_active: bool = False,
) -> InlineKeyboardMarkup:
    total = len(matches)
    total_pages = max(1, (total + _MATCHES_PER_PAGE - 1) // _MATCHES_PER_PAGE)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * _MATCHES_PER_PAGE
    slice_items = matches[start : start + _MATCHES_PER_PAGE]

    rows: list[list[InlineKeyboardButton]] = []
    for idx, m in enumerate(slice_items, start=start):
        prefix = f"{m.time_str} · " if m.time_str else ""
        icon = "🔴" if m.is_live else "⚽"
        btn_txt = f"{icon} {prefix}{m.title}"[:52]
        rows.append([InlineKeyboardButton(btn_txt, callback_data=f"fut:match:{agenda_id}:{idx}")])

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"fut:pg:{agenda_id}:{safe_page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {safe_page + 1}/{total_pages}", callback_data=f"fut:noop:{agenda_id}"))
        if safe_page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"fut:pg:{agenda_id}:{safe_page + 1}"))
        rows.append(nav)

    ctrl_row: list[InlineKeyboardButton] = [
        InlineKeyboardButton("📺 Canales 24/7", callback_data=f"fut:ch24:{agenda_id}:0"),
        InlineKeyboardButton("🔄 Actualizar", callback_data=f"fut:refresh:{agenda_id}"),
    ]
    rows.append(ctrl_row)

    tail_row: list[InlineKeyboardButton] = []
    if live_active:
        tail_row.append(InlineKeyboardButton("⏹️ Detener Live", callback_data=f"fut:stop:{agenda_id}"))
    else:
        tail_row.append(InlineKeyboardButton("⚙️ Config RTMP", callback_data=f"fut:rtmphelp:{agenda_id}"))
    tail_row.append(InlineKeyboardButton("❌ Cerrar", callback_data=f"fut:close:{agenda_id}"))
    rows.append(tail_row)
    return InlineKeyboardMarkup(rows)


def _format_match_channels_caption(match: FutbolMatch, rtmp_configured: bool) -> str:
    t_line = f"├ <b>Horario:</b> <code>{html.escape(match.time_str)}</code>\n" if match.time_str else ""
    rtmp_line = (
        "├ <b>RTMP Telegram:</b> ✅ Listo para transmitir en vivo\n"
        if rtmp_configured
        else "├ <b>RTMP Telegram:</b> ⚠️ Sin configurar (usa <code>/futbol rtmp &lt;url&gt; &lt;clave&gt;</code> o graba DVR)\n"
    )
    return (
        f"⚽ <b>{html.escape(match.title)}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{t_line}"
        f"├ <b>Opciones disponibles:</b> <code>{len(match.channels)}</code>\n"
        f"{rtmp_line}"
        "└ Elige un canal para <b>🔴 Iniciar Live RTMP</b> o usa <b>🎥 Grabar DVR</b>:"
    )


def build_match_channels_keyboard(
    agenda_id: str,
    match_idx: int,
    channels: list[FutbolChannelOption],
    *,
    rtmp_configured: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for c_idx, ch in enumerate(channels[:14]):
        drm_tag = "🔒 DRM · " if ch.is_drm else "📡 "
        q_tag = f" ({ch.quality})" if ch.quality else ""
        if rtmp_configured and not ch.is_drm:
            rows.append([
                InlineKeyboardButton(
                    f"🔴 Live · {ch.name}{q_tag}"[:42],
                    callback_data=f"fut:play:{agenda_id}:{match_idx}:{c_idx}",
                ),
                InlineKeyboardButton(
                    "🎥 DVR",
                    callback_data=f"fut:dvr:{agenda_id}:{match_idx}:{c_idx}",
                ),
            ])
        else:
            rows.append([
                InlineKeyboardButton(
                    f"{drm_tag}{ch.name}{q_tag}"[:48],
                    callback_data=f"fut:play:{agenda_id}:{match_idx}:{c_idx}",
                )
            ])
    rows.append([
        InlineKeyboardButton("⬅️ Agenda", callback_data=f"fut:pg:{agenda_id}:0"),
        InlineKeyboardButton("❌ Cerrar", callback_data=f"fut:close:{agenda_id}"),
    ])
    return InlineKeyboardMarkup(rows)


def build_channels_247_keyboard(
    agenda_id: str,
    channels: list[FutbolChannelOption],
    *,
    page: int = 0,
    rtmp_configured: bool = False,
) -> InlineKeyboardMarkup:
    total = len(channels)
    total_pages = max(1, (total + _CHANNELS_PER_PAGE - 1) // _CHANNELS_PER_PAGE)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * _CHANNELS_PER_PAGE
    slice_ch = channels[start : start + _CHANNELS_PER_PAGE]

    rows: list[list[InlineKeyboardButton]] = []
    for c_idx, ch in enumerate(slice_ch, start=start):
        drm_tag = "🔒 DRM · " if ch.is_drm else ("🔴 Live · " if rtmp_configured else "📺 ")
        rows.append([
            InlineKeyboardButton(
                f"{drm_tag}{ch.name}"[:48],
                callback_data=f"fut:play24:{agenda_id}:{c_idx}",
            )
        ])

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"fut:ch24:{agenda_id}:{safe_page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {safe_page + 1}/{total_pages}", callback_data=f"fut:noop:{agenda_id}"))
        if safe_page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"fut:ch24:{agenda_id}:{safe_page + 1}"))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton("⚽ Agenda de Partidos", callback_data=f"fut:pg:{agenda_id}:0"),
        InlineKeyboardButton("❌ Cerrar", callback_data=f"fut:close:{agenda_id}"),
    ])
    return InlineKeyboardMarkup(rows)


async def _safe_edit_html(msg: Any, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> Any:
    try:
        return await msg.edit_text(
            text[:4090],
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return msg
        logger.debug("Edición panel /futbol falló: %s", exc)
        return msg


async def _safe_answer_cb(query: CallbackQuery, text: str = "", show_alert: bool = False) -> None:
    try:
        await query.answer(text[:195] if text else None, show_alert=show_alert)
    except Exception as exc:
        logger.debug("Callback answer opcional /futbol: %s", exc)


def register_futbol_handlers(
    app: Client,
    config: Any,
    db: Any,
    queue_mgr: Any,
    rtmp_manager: RtmpLiveManager,
) -> None:
    """Registra `/futbol`, `/partidos` y callbacks interactivos `fut:`."""

    async def _authorized(msg_or_cb: Message | CallbackQuery) -> bool:
        user = getattr(msg_or_cb, "from_user", None)
        if not user:
            return False
        return await db.is_authorized(user.id, config.owner_id)

    async def _get_rtmp_config() -> tuple[str, str]:
        url = (await db.get_setting("futbol_rtmp_url", "")).strip()
        key = (await db.get_setting("futbol_rtmp_key", "")).strip()
        return url, key

    async def _get_futbol_domain() -> str:
        raw = (await db.get_setting("futbol_domain", "")).strip()
        if not raw:
            return DEFAULT_FUTBOL_BASE
        try:
            return normalize_futbol_domain(raw)
        except ValueError:
            return DEFAULT_FUTBOL_BASE

    def _spawn_live_watcher(panel_msg: Message, agenda_id: str) -> None:
        global _ACTIVE_LIVE_WATCHER
        if _ACTIVE_LIVE_WATCHER is not None and not _ACTIVE_LIVE_WATCHER.done():
            _ACTIVE_LIVE_WATCHER.cancel()

        async def _loop() -> None:
            try:
                while rtmp_manager.is_active():
                    await asyncio.sleep(15.0)
                    st = rtmp_manager.get_status()
                    if st is None:
                        break
                    await _safe_edit_html(
                        panel_msg,
                        _format_live_status_text(st),
                        reply_markup=build_futbol_live_keyboard(agenda_id, active=st.active),
                    )
                    if not st.active:
                        break
                st_end = rtmp_manager.get_status()
                if st_end is not None and not st_end.active:
                    await _safe_edit_html(
                        panel_msg,
                        _format_live_status_text(st_end),
                        reply_markup=build_futbol_live_keyboard(agenda_id, active=False),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Actualizador panel live /futbol detenido: %s", exc)

        _ACTIVE_LIVE_WATCHER = asyncio.create_task(_loop())

    async def _open_agenda_panel(message: Message, *, show_channels_first: bool = False) -> None:
        assert message.from_user is not None
        wait = await message.reply_text(
            "⚽ <b>Cargando agenda de Fútbol Libre...</b>",
            parse_mode=ParseMode.HTML,
        )
        pref_domain = await _get_futbol_domain()
        try:
            active_base, matches, channels_247 = await fetch_futbol_agenda(pref_domain)
        except Exception as exc:
            await _safe_edit_html(
                wait,
                f"❌ <b>No se pudo cargar Fútbol Libre</b>\n"
                f"<code>{html.escape(str(exc)[:220])}</code>\n\n"
                "Si el espejo cambió de dominio, actualiza con:\n"
                "<code>/futbol dominio https://nuevo-dominio</code>",
            )
            return

        _cleanup_agendas()
        agenda_id = secrets.token_hex(4)
        pending_futbol_agendas[agenda_id] = {
            "user_id": message.from_user.id,
            "chat_id": message.chat.id,
            "base_url": active_base,
            "matches": matches,
            "channels_247": channels_247,
            "ts": time.time(),
        }

        rtmp_u, rtmp_k = await _get_rtmp_config()
        if show_channels_first:
            txt = (
                f"📺 <b>Canales 24/7 · Fútbol Libre</b>\n"
                f"🌐 Fuente: <code>{html.escape(active_base)}</code> · Canales: <b>{len(channels_247)}</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Elige un canal disponible:"
            )
            kb = build_channels_247_keyboard(
                agenda_id,
                channels_247,
                page=0,
                rtmp_configured=bool(rtmp_u and rtmp_k),
            )
        else:
            st = rtmp_manager.get_status()
            txt = _format_agenda_summary(matches, base_url=active_base, page=0, live_state=st)
            kb = build_futbol_agenda_keyboard(agenda_id, matches, page=0, live_active=rtmp_manager.is_active())

        await _safe_edit_html(wait, txt, reply_markup=kb)

    @app.on_message(filters.command(["futbol", "partidos"]))
    async def cmd_futbol(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        raw_text = (message.text or "").strip()
        parts = raw_text.split()
        sub = parts[1].lower() if len(parts) > 1 else ""

        if sub == "stop":
            if message.from_user.id != config.owner_id:
                await message.reply_text("🔒 Solo el dueño del bot puede detener la emisión RTMP del canal.")
                return
            stopped = await rtmp_manager.stop()
            await message.reply_text(
                "⏹️ <b>Transmisión RTMP detenida limpiamente.</b>" if stopped else "ℹ️ No había ninguna transmisión RTMP activa.",
                parse_mode=ParseMode.HTML,
            )
            return

        if sub in {"canales", "tv"}:
            await _open_agenda_panel(message, show_channels_first=True)
            return

        if sub == "dominio":
            if message.from_user.id != config.owner_id:
                await message.reply_text("🔒 Solo el dueño del bot puede cambiar el dominio de Fútbol Libre.")
                return
            if len(parts) < 3:
                cur = await _get_futbol_domain()
                await message.reply_text(
                    f"🌐 Dominio actual de Fútbol Libre: <code>{html.escape(cur)}</code>\n"
                    "Uso: <code>/futbol dominio https://nuevo-dominio</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            try:
                norm_dom = normalize_futbol_domain(parts[2])
            except ValueError as exc:
                await message.reply_text(f"⚠️ Dominio inválido: `{exc}`")
                return
            await db.set_setting("futbol_domain", norm_dom)
            await message.reply_text(
                f"✅ Dominio de Fútbol Libre actualizado a: <code>{html.escape(norm_dom)}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        if sub == "rtmp":
            if message.from_user.id != config.owner_id:
                await message.reply_text("🔒 Solo el dueño del bot puede configurar la clave RTMP del directo.")
                return
            with contextlib.suppress(Exception):
                await message.delete()
            if len(parts) >= 3 and parts[2].lower() in {"off", "clear", "borrar"}:
                await db.set_setting("futbol_rtmp_url", "")
                await db.set_setting("futbol_rtmp_key", "")
                await message.reply_text("🗑️ Configuración RTMP borrada.", parse_mode=ParseMode.HTML)
                return
            if len(parts) < 4:
                cur_u, cur_k = await _get_rtmp_config()
                if cur_u and cur_k:
                    await message.reply_text(
                        f"📡 <b>RTMP configurado</b>\n"
                        f"├ URL: <code>{html.escape(mask_url_credentials(cur_u))}</code>\n"
                        f"└ Clave: <code>{html.escape(mask_stream_key(cur_k))}</code>\n\n"
                        "Para cambiarla usa:\n"
                        "<code>/futbol rtmp rtmps://... tu_stream_key</code>\n"
                        "Para borrarla: <code>/futbol rtmp off</code>",
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await message.reply_text(
                        "📡 <b>Configurar directo RTMP de Telegram</b>\n"
                        "1. En tu canal o grupo de Telegram abre un <b>Video Chat / Directo</b> → <b>Transmitir con (OBS / FFmpeg)</b>.\n"
                        "2. Copia la URL del servidor (<code>rtmps://...</code>) y la Stream Key.\n"
                        "3. Envía:\n"
                        "<code>/futbol rtmp rtmps://url_servidor stream_key</code>",
                        parse_mode=ParseMode.HTML,
                    )
                return
            try:
                clean_u, clean_k = sanitize_rtmp_credentials(parts[2], parts[3])
            except ValueError as exc:
                await message.reply_text(f"⚠️ Configuración RTMP inválida: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
                return
            await db.set_setting("futbol_rtmp_url", clean_u)
            await db.set_setting("futbol_rtmp_key", clean_k)
            await message.reply_text(
                f"✅ <b>Destino RTMP guardado de forma segura</b>\n"
                f"├ Servidor: <code>{html.escape(mask_url_credentials(clean_u))}</code>\n"
                f"└ Clave: <code>{html.escape(mask_stream_key(clean_k))}</code>\n\n"
                "Ahora entra a <code>/futbol</code> y elige cualquier partido para iniciar la transmisión en vivo.",
                parse_mode=ParseMode.HTML,
            )
            return

        await _open_agenda_panel(message, show_channels_first=False)

    async def _launch_channel_action(
        query: CallbackQuery,
        agenda_id: str,
        ctx: dict[str, Any],
        ch_opt: FutbolChannelOption,
        match_title: str,
        *,
        mode: str,  # "live" | "dvr"
        back_match_idx: int | None = None,
    ) -> None:
        assert query.from_user is not None
        rtmp_u, rtmp_k = await _get_rtmp_config()
        is_owner = query.from_user.id == config.owner_id

        if mode == "live" and (not rtmp_u or not rtmp_k or not is_owner):
            if not is_owner:
                await _safe_answer_cb(
                    query,
                    "Solo el dueño inicia el live RTMP del canal; usa Grabar DVR para verlo aquí.",
                    show_alert=True,
                )
                return
            # Redirigir amablemente a DVR o instrucciones RTMP
            kb_rows: list[list[InlineKeyboardButton]] = []
            if back_match_idx is not None:
                ch_list = ctx["matches"][back_match_idx].channels
                if ch_opt in ch_list:
                    c_i = ch_list.index(ch_opt)
                    kb_rows.append([
                        InlineKeyboardButton("🎥 Grabar DVR y enviar a Telegram", callback_data=f"fut:dvr:{agenda_id}:{back_match_idx}:{c_i}")
                    ])
                kb_rows.append([InlineKeyboardButton("⬅️ Volver al partido", callback_data=f"fut:match:{agenda_id}:{back_match_idx}")])
            await _safe_edit_html(
                query.message,
                "⚙️ <b>RTMP de Telegram no configurado todavía</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Para emitir en vivo dentro de tu canal o grupo de Telegram:\n"
                "1. Inicia un directo con <b>OBS / FFmpeg</b> en tu canal.\n"
                "2. Envía <code>/futbol rtmp &lt;url_rtmps&gt; &lt;stream_key&gt;</code>.\n\n"
                "O si prefieres grabar este canal y recibir el archivo directo en el chat, pulsa <b>🎥 Grabar DVR</b>.",
                reply_markup=InlineKeyboardMarkup(kb_rows) if kb_rows else None,
            )
            await _safe_answer_cb(query, "Configura /futbol rtmp primero o usa Grabar DVR.")
            return

        await _safe_answer_cb(query, f"Resolviendo señal de {ch_opt.name}...")
        await _safe_edit_html(
            query.message,
            f"🔎 <b>Conectando con <code>{html.escape(ch_opt.name)}</code>...</b>\n"
            "<i>Extrayendo flujo HLS (.m3u8) y cabeceras del reproductor...</i>",
        )
        try:
            live_stream = await resolve_futbol_stream(
                ch_opt,
                match_title=match_title,
                base_url=str(ctx.get("base_url") or DEFAULT_FUTBOL_BASE),
                bin_dir=config.bin_dir,
            )
        except Exception as exc:
            back_kb = (
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Probar otro canal", callback_data=f"fut:match:{agenda_id}:{back_match_idx}")]])
                if back_match_idx is not None
                else InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver a Agenda", callback_data=f"fut:pg:{agenda_id}:0")]])
            )
            await _safe_edit_html(
                query.message,
                f"⚠️ <b>No se pudo abrir <code>{html.escape(ch_opt.name)}</code></b>\n"
                f"<code>{html.escape(str(exc)[:220])}</code>\n\n"
                "Prueba otro canal u opción del mismo partido.",
                reply_markup=back_kb,
            )
            return

        if live_stream.is_drm:
            back_kb = (
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Elegir otro canal", callback_data=f"fut:match:{agenda_id}:{back_match_idx}")]])
                if back_match_idx is not None
                else InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver a Agenda", callback_data=f"fut:pg:{agenda_id}:0")]])
            )
            await _safe_edit_html(
                query.message,
                f"🔒 <b>Canal con protección DRM</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"├ <b>Canal:</b> <code>{html.escape(ch_opt.name)}</code>\n"
                f"└ <b>Motivo:</b> <code>{html.escape(live_stream.drm_reason)}</code>\n\n"
                "Este espejo usa cifrado DRM y no puede retransmitirse por FFmpeg. Selecciona otro canal del partido.",
                reply_markup=back_kb,
            )
            return

        if mode == "dvr":
            u = await db.get_user(query.from_user.id)
            saved = await db.get_default_options(query.from_user.id)
            opts = CompressionOptions.from_saved_dict(
                saved,
                watermark_text=u.watermark_text if u else "",
                watermark_pos=u.watermark_pos if u else "br",
                send_as_document=u.send_as_document if u else False,
            )
            safe_title = "".join(c if c.isalnum() or c in " -_." else "_" for c in f"{match_title} - {ch_opt.name}").strip(" .")[:80] or "futbol_live"
            job = CompressionJob(
                job_id=secrets.token_hex(4),
                user_id=query.from_user.id,
                user_label=f"@{query.from_user.username}" if query.from_user.username else str(query.from_user.id),
                chat_id=query.message.chat.id,
                status_message=query.message,
                filename=f"{safe_title}.mp4",
                options=opts,
                source_url=live_stream.stream_url,
                download_headers=live_stream.headers,
                action_kind="record_live_raw",
                try_dvr=True,
                dedup_key=make_canonical_item_key(live_stream.stream_url),
            )
            pos = await queue_mgr.enqueue(job)
            await _safe_edit_html(
                query.message,
                f"🎥 <b>Grabación DVR encolada (#{pos})</b>\n"
                f"├ <b>Evento:</b> <code>{html.escape(match_title)}</code>\n"
                f"└ <b>Canal:</b> <code>{html.escape(ch_opt.name)}</code>",
            )
            return

        try:
            state = await rtmp_manager.start_stream(
                match_title=match_title,
                channel_name=ch_opt.name,
                hls_url=live_stream.stream_url,
                rtmp_url=rtmp_u,
                stream_key=rtmp_k,
                headers=live_stream.headers,
            )
        except Exception as exc:
            await _safe_edit_html(
                query.message,
                f"❌ <b>Error iniciando FFmpeg RTMP</b>\n"
                f"<code>{html.escape(mask_url_credentials(str(exc), rtmp_k)[:220])}</code>",
            )
            return

        await _safe_edit_html(
            query.message,
            _format_live_status_text(state),
            reply_markup=build_futbol_live_keyboard(agenda_id, active=True),
        )
        _spawn_live_watcher(query.message, agenda_id)

    @app.on_callback_query(filters.regex(r"^fut:"))
    async def cb_futbol(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await _safe_answer_cb(query, "No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 2:
            return
        action = parts[1]
        agenda_id = parts[2] if len(parts) > 2 else ""

        if action == "noop":
            await _safe_answer_cb(query)
            return

        if action == "stop":
            assert query.from_user is not None
            if query.from_user.id != config.owner_id:
                await _safe_answer_cb(query, "Solo el dueño puede detener el live RTMP.", show_alert=True)
                return
            stopped = await rtmp_manager.stop()
            st = rtmp_manager.get_status()
            if st is not None:
                await _safe_edit_html(
                    query.message,
                    _format_live_status_text(st),
                    reply_markup=build_futbol_live_keyboard(agenda_id, active=False) if agenda_id in pending_futbol_agendas else None,
                )
            else:
                await _safe_edit_html(query.message, "⏹️ <b>Transmisión RTMP detenida.</b>")
            await _safe_answer_cb(query, "Live detenido." if stopped else "Sin transmisión activa.")
            return

        if action == "close":
            pending_futbol_agendas.pop(agenda_id, None)
            await _safe_edit_html(query.message, "✅ Panel de Fútbol Libre cerrado.")
            await _safe_answer_cb(query)
            return

        ctx = pending_futbol_agendas.get(agenda_id)
        if not ctx:
            await _safe_answer_cb(query, "Agenda expirada. Ejecuta /futbol de nuevo.", show_alert=True)
            return

        rtmp_u, rtmp_k = await _get_rtmp_config()
        rtmp_ready = bool(rtmp_u and rtmp_k)

        if action == "refresh":
            await _safe_answer_cb(query, "Actualizando partidos...")
            try:
                active_base, matches, channels_247 = await fetch_futbol_agenda(await _get_futbol_domain())
                ctx["base_url"] = active_base
                ctx["matches"] = matches
                ctx["channels_247"] = channels_247
                ctx["ts"] = time.time()
            except Exception as exc:
                await _safe_answer_cb(query, f"Error actualizando: {str(exc)[:100]}", show_alert=True)
                return
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=0,
                live_state=rtmp_manager.get_status(),
            )
            kb = build_futbol_agenda_keyboard(agenda_id, ctx["matches"], page=0, live_active=rtmp_manager.is_active())
            await _safe_edit_html(query.message, txt, reply_markup=kb)
            return

        if action == "pg":
            pg = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=pg,
                live_state=rtmp_manager.get_status(),
            )
            kb = build_futbol_agenda_keyboard(agenda_id, ctx["matches"], page=pg, live_active=rtmp_manager.is_active())
            await _safe_edit_html(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "ch24":
            pg = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            ch24 = ctx.get("channels_247") or []
            txt = (
                f"📺 <b>Canales 24/7 · Fútbol Libre</b>\n"
                f"🌐 Fuente: <code>{html.escape(ctx['base_url'])}</code> · Canales: <b>{len(ch24)}</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Elige un canal para retransmitir en vivo:"
            )
            kb = build_channels_247_keyboard(agenda_id, ch24, page=pg, rtmp_configured=rtmp_ready)
            await _safe_edit_html(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "rtmphelp":
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver a Agenda", callback_data=f"fut:pg:{agenda_id}:0")]])
            await _safe_edit_html(
                query.message,
                "⚙️ <b>Cómo transmitir partidos en tu canal de Telegram</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "1. Entra a tu canal/grupo de Telegram → <b>Iniciar Directo / Video Chat</b> → <b>Transmitir con (OBS / FFmpeg)</b>.\n"
                "2. Copia la <b>URL del servidor</b> (<code>rtmps://...</code>) y tu <b>Stream Key</b>.\n"
                "3. Envía aquí:\n"
                "<code>/futbol rtmp rtmps://url_servidor stream_key</code>\n\n"
                "El mensaje con tu clave se borrará del chat y se guardará cifrada/enmascarada en el bot.",
                reply_markup=kb,
            )
            await _safe_answer_cb(query)
            return

        if action == "match" and len(parts) > 3 and parts[3].isdigit():
            m_idx = int(parts[3])
            matches: list[FutbolMatch] = ctx["matches"]
            if m_idx < 0 or m_idx >= len(matches):
                await _safe_answer_cb(query, "Partido no disponible.", show_alert=True)
                return
            match_obj = matches[m_idx]
            await _safe_edit_html(
                query.message,
                _format_match_channels_caption(match_obj, rtmp_configured=rtmp_ready),
                reply_markup=build_match_channels_keyboard(
                    agenda_id, m_idx, match_obj.channels, rtmp_configured=rtmp_ready
                ),
            )
            await _safe_answer_cb(query)
            return

        if action in {"play", "dvr"} and len(parts) > 4 and parts[3].isdigit() and parts[4].isdigit():
            m_idx = int(parts[3])
            c_idx = int(parts[4])
            matches = ctx["matches"]
            if m_idx < 0 or m_idx >= len(matches) or c_idx < 0 or c_idx >= len(matches[m_idx].channels):
                await _safe_answer_cb(query, "Canal no disponible.", show_alert=True)
                return
            match_obj = matches[m_idx]
            ch_opt = match_obj.channels[c_idx]
            await _launch_channel_action(
                query,
                agenda_id,
                ctx,
                ch_opt,
                match_obj.title,
                mode=("dvr" if action == "dvr" else "live"),
                back_match_idx=m_idx,
            )
            return

        if action == "play24" and len(parts) > 3 and parts[3].isdigit():
            c_idx = int(parts[3])
            ch24 = ctx.get("channels_247") or []
            if c_idx < 0 or c_idx >= len(ch24):
                await _safe_answer_cb(query, "Canal 24/7 no disponible.", show_alert=True)
                return
            ch_opt = ch24[c_idx]
            await _launch_channel_action(
                query,
                agenda_id,
                ctx,
                ch_opt,
                ch_opt.name,
                mode="live",
                back_match_idx=None,
            )
