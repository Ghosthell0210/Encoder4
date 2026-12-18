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
    DEFAULT_FUTBOL_TIMEZONE,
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
    target_tz: str = DEFAULT_FUTBOL_TIMEZONE,
) -> str:
    total = len(matches)
    total_pages = max(1, (total + _MATCHES_PER_PAGE - 1) // _MATCHES_PER_PAGE)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * _MATCHES_PER_PAGE
    slice_items = matches[start : start + _MATCHES_PER_PAGE]

    tz_label = "Hora Venezuela (UTC-4)" if target_tz == "America/Caracas" else target_tz
    lines = [
        "⚽ <b>Fútbol Libre · Agenda del Día</b>",
        f"🌐 Fuente: <code>{html.escape(base_url)}</code> · Partidos: <b>{total}</b>",
        f"🕒 Horario: <code>{html.escape(tz_label)}</code>",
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
    tail_row.append(InlineKeyboardButton("🏠 Menú", callback_data="menu:home"))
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
    user_session: Any = None,
) -> None:
    """Registra `/futbol`, `/partidos` y callbacks interactivos `fut:`."""
    auto_live_meta: dict[str, Any] = {"chat_id": 0, "auto_created": False, "username": ""}

    def _safe_default_channel_id() -> int:
        raw_def = getattr(config, "default_output_channel_id", 0)
        if isinstance(raw_def, bool):
            return 0
        if isinstance(raw_def, int):
            return raw_def
        if isinstance(raw_def, str):
            s = raw_def.strip()
            if s.lstrip("-").isdigit():
                return int(s)
        return 0

    def _build_channel_live_link(chat_id: int, username: str = "") -> str:
        clean_user = (username or "").strip().lstrip("@")
        if clean_user:
            return f"https://t.me/{clean_user}?videochat"
        cid_s = str(int(chat_id))
        if cid_s.startswith("-100") and len(cid_s) > 4:
            return f"https://t.me/c/{cid_s[4:]}?videochat"
        return ""

    async def _announce_live_in_channel(
        chat_id: int,
        match_title: str,
        channel_name: str,
        username: str = "",
    ) -> bool:
        if not chat_id:
            return False
        live_link = _build_channel_live_link(chat_id, username)
        lines = [
            "🔴 <b>TRANSMISIÓN EN VIVO</b>",
            "━━━━━━━━━━━━━━━━━━━━",
            f"⚽ <b>Partido:</b> {html.escape(match_title)}",
            f"📡 <b>Señal:</b> <code>{html.escape(channel_name)}</code>",
        ]
        if live_link:
            lines.append(f"\n👉 <a href=\"{html.escape(live_link)}\">Entrar al directo en el canal</a>")
        text = "\n".join(lines)
        kb = (
            InlineKeyboardMarkup([[InlineKeyboardButton("🔴 Ver Transmisión en Vivo", url=live_link)]])
            if live_link
            else None
        )
        try:
            await app.send_message(
                chat_id,
                text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=kb,
            )
            return True
        except Exception as bot_exc:
            logger.warning("Aviso en canal %s vía bot falló (%s); intentando con /login.", chat_id, bot_exc)
        u_client = getattr(user_session, "client", None)
        if u_client is not None and getattr(user_session, "is_connected", False):
            try:
                await u_client.send_message(
                    chat_id,
                    text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                return True
            except Exception as usr_exc:
                logger.warning("Aviso en canal %s vía /login también falló: %s", chat_id, usr_exc)
        return False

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

    async def _get_futbol_tz() -> str:
        raw = (await db.get_setting("futbol_tz", DEFAULT_FUTBOL_TIMEZONE)).strip()
        return raw or DEFAULT_FUTBOL_TIMEZONE

    async def _resolve_auto_rtmp_channel(uid: int) -> tuple[int, str]:
        if (
            user_session is None
            or not getattr(user_session, "is_connected", False)
            or getattr(user_session, "client", None) is None
        ):
            return 0, ""
        default_cid = _safe_default_channel_id()
        cid = 0
        title = ""
        if hasattr(db, "get_effective_output_channel"):
            try:
                eff_cid, eff_title = await db.get_effective_output_channel(uid, default_cid)
                cid = int(eff_cid or 0)
                title = str(eff_title or "")
            except Exception as exc:
                logger.warning("Error consultando /canal para auto-live: %s", exc)
                cid = 0
        if not cid:
            cid = default_cid
            raw_title = getattr(config, "default_output_channel_title", "")
            title = raw_title if isinstance(raw_title, str) else ""
        if cid == 0 or cid == uid:
            return 0, ""
        return int(cid), (title or str(cid))

    async def _is_rtmp_ready(uid: int) -> bool:
        auto_cid, _ = await _resolve_auto_rtmp_channel(uid)
        if auto_cid != 0:
            return True
        rtmp_u, rtmp_k = await _get_rtmp_config()
        return bool(rtmp_u and rtmp_k)

    def _explain_groupcall_error(exc: Exception) -> str:
        err_up = str(exc).upper()
        if any(tok in err_up for tok in ("CHAT_ADMIN_REQUIRED", "RIGHT_FORBIDDEN", "FORBIDDEN")):
            return (
                "La cuenta conectada en /login no tiene permiso de administrador "
                "«Gestionar videochats / transmisiones» en el canal destino."
            )
        if "BOT_METHOD_INVALID" in err_up:
            return (
                "Telegram no permite a los tokens de bot crear transmisiones RTMP. "
                "Conecta una cuenta de usuario administradora con /login."
            )
        if any(tok in err_up for tok in ("CHANNEL_PRIVATE", "PEER_ID_INVALID", "CHANNEL_INVALID")):
            return (
                "La cuenta de /login no tiene acceso al canal destino o aún no lo ha visitado. "
                "Abre el canal con esa cuenta y vuelve a intentar."
            )
        return f"No se pudo crear el directo RTMP en Telegram: {str(exc)[:180]}"

    async def _ensure_auto_rtmp_credentials(uid: int, match_title: str) -> tuple[str, str, str, int, str]:
        """Devuelve `(rtmp_url, rtmp_key, destino_label, chat_id, username)` priorizando /canal + /login."""
        auto_cid, ch_title = await _resolve_auto_rtmp_channel(uid)
        if auto_cid:
            u_client = getattr(user_session, "client", None)
            if u_client is not None:
                from hydrogram import raw  # type: ignore

                chat_username = ""
                if hasattr(u_client, "get_chat"):
                    try:
                        chat_info = await u_client.get_chat(auto_cid)
                        raw_uname = getattr(chat_info, "username", "")
                        if isinstance(raw_uname, str):
                            chat_username = raw_uname.strip()
                        raw_ctitle = getattr(chat_info, "title", "")
                        if isinstance(raw_ctitle, str) and raw_ctitle.strip():
                            ch_title = raw_ctitle.strip()
                    except Exception as chat_exc:
                        logger.warning("No se pudo refrescar chat %s con /login: %s", auto_cid, chat_exc)

                try:
                    peer = await u_client.resolve_peer(auto_cid)
                except Exception as peer_exc:
                    raise RuntimeError(_explain_groupcall_error(peer_exc)) from peer_exc

                try:
                    full_before = await u_client.invoke(raw.functions.channels.GetFullChannel(channel=peer))
                    existing_call = getattr(getattr(full_before, "full_chat", None), "call", None)
                    if existing_call is not None:
                        logger.info("Cerrando transmisión/videochat previo en %s antes de crear uno RTMP.", auto_cid)
                        await u_client.invoke(raw.functions.phone.DiscardGroupCall(call=existing_call))
                        await asyncio.sleep(0.4)
                except Exception as prev_exc:
                    logger.warning("Aviso revisando/cerrando llamada previa en %s: %s", auto_cid, prev_exc)

                try:
                    await u_client.invoke(
                        raw.functions.phone.CreateGroupCall(
                            peer=peer,
                            random_id=secrets.randbits(31) or 1,
                            rtmp_stream=True,
                            title=(match_title or "Fútbol en Vivo")[:128],
                        )
                    )
                except Exception as create_exc:
                    if "GROUPCALL_ALREADY_EXISTS" not in str(create_exc).upper():
                        logger.warning("Fallo creando GroupCall RTMP en %s: %s", auto_cid, create_exc)
                        raise RuntimeError(_explain_groupcall_error(create_exc)) from create_exc
                    logger.warning("GROUPCALL_ALREADY_EXISTS en %s; intentando obtener URL RTMP.", auto_cid)

                try:
                    rtmp_res = await u_client.invoke(
                        raw.functions.phone.GetGroupCallStreamRtmpUrl(peer=peer, revoke=False)
                    )
                except Exception as rtmp_exc:
                    logger.warning("Fallo obteniendo URL RTMP en %s: %s", auto_cid, rtmp_exc)
                    raise RuntimeError(_explain_groupcall_error(rtmp_exc)) from rtmp_exc

                raw_url = str(getattr(rtmp_res, "url", "") or "").strip()
                raw_key = str(getattr(rtmp_res, "key", "") or "").strip()
                clean_u, clean_k = sanitize_rtmp_credentials(raw_url, raw_key)

                full_after = await u_client.invoke(raw.functions.channels.GetFullChannel(channel=peer))
                call_after = getattr(getattr(full_after, "full_chat", None), "call", None)
                if call_after is None:
                    raise RuntimeError(
                        "Telegram no dejó activo el directo RTMP en el canal. "
                        "Verifica permisos de «Gestionar videochats» en /login."
                    )

                auto_live_meta["chat_id"] = auto_cid
                auto_live_meta["auto_created"] = True
                auto_live_meta["username"] = chat_username
                return clean_u, clean_k, ch_title, auto_cid, chat_username

        rtmp_u, rtmp_k = await _get_rtmp_config()
        if rtmp_u and rtmp_k:
            auto_live_meta["chat_id"] = 0
            auto_live_meta["auto_created"] = False
            auto_live_meta["username"] = ""
            return rtmp_u, rtmp_k, "manual", 0, ""

        return "", "", "", 0, ""

    async def _stop_live_and_cleanup() -> bool:
        stopped = await rtmp_manager.stop()
        if auto_live_meta.get("auto_created") and auto_live_meta.get("chat_id"):
            cid = int(auto_live_meta["chat_id"])
            auto_live_meta["auto_created"] = False
            auto_live_meta["chat_id"] = 0
            auto_live_meta["username"] = ""
            u_client = getattr(user_session, "client", None)
            if u_client is not None:
                try:
                    from hydrogram import raw  # type: ignore

                    peer = await u_client.resolve_peer(cid)
                    full = await u_client.invoke(raw.functions.channels.GetFullChannel(channel=peer))
                    call_obj = getattr(getattr(full, "full_chat", None), "call", None)
                    if call_obj is not None:
                        await u_client.invoke(raw.functions.phone.DiscardGroupCall(call=call_obj))
                except Exception as exc:
                    logger.warning("No se pudo cerrar el directo RTMP del canal %s: %s", cid, exc)
        return stopped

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

    async def _open_agenda_panel(
        message: Message,
        *,
        show_channels_first: bool = False,
        user_id_override: int | None = None,
        edit_existing: bool = False,
    ) -> None:
        uid = int(user_id_override or (message.from_user.id if message.from_user else 0))
        if edit_existing:
            wait = message
            await _safe_edit_html(wait, "⚽ <b>Cargando agenda de Fútbol Libre...</b>")
        else:
            wait = await message.reply_text(
                "⚽ <b>Cargando agenda de Fútbol Libre...</b>",
                parse_mode=ParseMode.HTML,
            )
        pref_domain = await _get_futbol_domain()
        target_tz = await _get_futbol_tz()
        try:
            active_base, matches, channels_247 = await fetch_futbol_agenda(
                pref_domain,
                target_tz=target_tz,
            )
        except Exception as exc:
            await _safe_edit_html(
                wait,
                f"❌ <b>No se pudo cargar Fútbol Libre</b>\n"
                f"<code>{html.escape(str(exc)[:220])}</code>\n\n"
                "Si el espejo cambió de dominio, actualiza con:\n"
                "<code>/futbol dominio https://nuevo-dominio</code>",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menú", callback_data="menu:home")]]),
            )
            return

        _cleanup_agendas()
        agenda_id = secrets.token_hex(4)
        pending_futbol_agendas[agenda_id] = {
            "user_id": uid,
            "chat_id": message.chat.id,
            "base_url": active_base,
            "matches": matches,
            "channels_247": channels_247,
            "target_tz": target_tz,
            "ts": time.time(),
        }

        rtmp_ready = await _is_rtmp_ready(uid)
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
                rtmp_configured=rtmp_ready,
            )
        else:
            st = rtmp_manager.get_status()
            txt = _format_agenda_summary(
                matches,
                base_url=active_base,
                page=0,
                live_state=st,
                target_tz=target_tz,
            )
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
            stopped = await _stop_live_and_cleanup()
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
                await message.reply_text(
                    f"⚠️ Dominio inválido: <code>{html.escape(str(exc))}</code>",
                    parse_mode=ParseMode.HTML,
                )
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

        if sub in {"tz", "hora", "horario"}:
            if message.from_user.id != config.owner_id:
                await message.reply_text("🔒 Solo el dueño del bot puede cambiar la zona horaria.")
                return
            if len(parts) < 3:
                cur_tz = await _get_futbol_tz()
                await message.reply_text(
                    f"🕒 Zona horaria actual: <code>{html.escape(cur_tz)}</code>\n"
                    "Uso: <code>/futbol tz America/Caracas</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            new_tz = parts[2].strip()
            await db.set_setting("futbol_tz", new_tz)
            await message.reply_text(
                f"✅ Zona horaria de Fútbol Libre actualizada a: <code>{html.escape(new_tz)}</code>",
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
        is_owner = query.from_user.id == config.owner_id
        rtmp_ready = await _is_rtmp_ready(query.from_user.id)

        if mode == "live" and (not rtmp_ready or not is_owner):
            if not is_owner:
                await _safe_answer_cb(
                    query,
                    "Solo el dueño inicia el live RTMP del canal; usa Grabar DVR para verlo aquí.",
                    show_alert=True,
                )
                return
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
                "⚙️ <b>RTMP o Canal Auto-Live no configurado todavía</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Opciones para emitir en vivo en Telegram:\n"
                "• Configura tu canal destino con <code>/canal</code> y vincula tu cuenta admin con <code>/login</code> (auto-live automático).\n"
                "• O configura clave manual: <code>/futbol rtmp &lt;url_rtmps&gt; &lt;stream_key&gt;</code>.\n\n"
                "También puedes pulsar <b>🎥 Grabar DVR</b> para recibir el video.",
                reply_markup=InlineKeyboardMarkup(kb_rows) if kb_rows else None,
            )
            await _safe_answer_cb(query, "Configura /canal + /login o /futbol rtmp primero.")
            return

        await _safe_answer_cb(query, f"Resolviendo señal de {ch_opt.name}...")

        # Construir lista de candidatos (auto-retry OP2, OP3... si la opción elegida falla)
        candidates: list[FutbolChannelOption] = [ch_opt]
        if not ch_opt.is_drm and back_match_idx is not None and 0 <= back_match_idx < len(ctx.get("matches") or []):
            for alt in ctx["matches"][back_match_idx].channels:
                if alt is not ch_opt and not alt.is_drm:
                    candidates.append(alt)

        live_stream = None
        selected_ch = ch_opt
        last_err_msg = ""
        last_drm_reason = ""
        base_u = str(ctx.get("base_url") or DEFAULT_FUTBOL_BASE)

        for attempt_idx, cand in enumerate(candidates):
            selected_ch = cand
            step_lbl = f" ({attempt_idx + 1}/{len(candidates)})" if len(candidates) > 1 and attempt_idx > 0 else ""
            await _safe_edit_html(
                query.message,
                f"🔎 <b>Conectando con <code>{html.escape(cand.name)}</code>{step_lbl}...</b>\n"
                "<i>Extrayendo flujo HLS (.m3u8) y cabeceras del reproductor...</i>",
            )
            try:
                res = await resolve_futbol_stream(
                    cand,
                    match_title=match_title,
                    base_url=base_u,
                    bin_dir=config.bin_dir,
                )
            except Exception as exc:
                last_err_msg = str(exc)
                logger.warning("Opción %s falló (%s); probando siguiente si existe...", cand.name, last_err_msg[:120])
                continue

            if res.is_drm:
                last_drm_reason = res.drm_reason
                if cand.is_drm:
                    break
                logger.warning("Opción %s reportó DRM (%s); probando siguiente...", cand.name, last_drm_reason[:120])
                continue

            live_stream = res
            break

        if live_stream is None:
            back_kb = (
                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Elegir otro canal", callback_data=f"fut:match:{agenda_id}:{back_match_idx}")]])
                if back_match_idx is not None
                else InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver a Agenda", callback_data=f"fut:pg:{agenda_id}:0")]])
            )
            if last_drm_reason and not last_err_msg:
                await _safe_edit_html(
                    query.message,
                    f"🔒 <b>Canal con protección DRM</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"├ <b>Canal:</b> <code>{html.escape(selected_ch.name)}</code>\n"
                    f"└ <b>Motivo:</b> <code>{html.escape(last_drm_reason)}</code>\n\n"
                    "Este espejo usa cifrado DRM y no puede retransmitirse por FFmpeg. Selecciona otro canal del partido.",
                    reply_markup=back_kb,
                )
            else:
                await _safe_edit_html(
                    query.message,
                    f"⚠️ <b>No se pudo abrir transmisión activa</b>\n"
                    f"<code>{html.escape((last_err_msg or last_drm_reason or 'Opciones caídas')[:220])}</code>\n\n"
                    "Todas las opciones probadas del partido fallaron o aún no inician emisión.",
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
            safe_title = "".join(c if c.isalnum() or c in " -_." else "_" for c in f"{match_title} - {selected_ch.name}").strip(" .")[:80] or "futbol_live"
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
                f"└ <b>Canal:</b> <code>{html.escape(selected_ch.name)}</code>",
            )
            return

        rtmp_k = ""
        target_chat_id = 0
        target_username = ""
        try:
            await _safe_edit_html(
                query.message,
                f"📡 <b>Creando transmisión RTMP en Telegram...</b>\n"
                f"├ <b>Evento:</b> <code>{html.escape(match_title)}</code>\n"
                f"└ <b>Señal:</b> <code>{html.escape(selected_ch.name)}</code>\n\n"
                "<i>Verificando arranque de FFmpeg y estado del canal (3–5 s)...</i>",
            )
            rtmp_u, rtmp_k, dest_label, target_chat_id, target_username = await _ensure_auto_rtmp_credentials(
                query.from_user.id, match_title
            )
            if not rtmp_u or not rtmp_k:
                raise RuntimeError("No hay destino RTMP configurado ni canal conectado en /canal + /login.")
            state = await rtmp_manager.start_stream(
                match_title=match_title,
                channel_name=selected_ch.name,
                hls_url=live_stream.stream_url,
                rtmp_url=rtmp_u,
                stream_key=rtmp_k,
                headers=live_stream.headers,
            )
        except Exception as exc:
            await _stop_live_and_cleanup()
            await _safe_edit_html(
                query.message,
                f"❌ <b>Error iniciando directo RTMP</b>\n"
                f"<code>{html.escape(mask_url_credentials(str(exc), rtmp_k)[:260])}</code>",
            )
            return

        announced = False
        if target_chat_id:
            announced = await _announce_live_in_channel(
                target_chat_id,
                match_title,
                selected_ch.name,
                target_username,
            )

        status_txt = _format_live_status_text(state)
        if dest_label and dest_label != "manual":
            status_txt += f"\n📡 <b>Canal Telegram:</b> <code>{html.escape(dest_label)}</code> (Auto-Live)"
            if announced:
                status_txt += "\n📢 <i>Aviso con enlace al directo publicado en el canal.</i>"
        await _safe_edit_html(
            query.message,
            status_txt,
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

        if action == "open":
            await _safe_answer_cb(query, "Cargando Fútbol Libre...")
            await _open_agenda_panel(
                query.message,
                show_channels_first=False,
                user_id_override=query.from_user.id if query.from_user else 0,
                edit_existing=True,
            )
            return

        if action == "stop":
            assert query.from_user is not None
            if query.from_user.id != config.owner_id:
                await _safe_answer_cb(query, "Solo el dueño puede detener el live RTMP.", show_alert=True)
                return
            stopped = await _stop_live_and_cleanup()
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

        rtmp_ready = await _is_rtmp_ready(query.from_user.id)
        target_tz = str(ctx.get("target_tz") or await _get_futbol_tz())

        if action == "refresh":
            await _safe_answer_cb(query, "Actualizando partidos...")
            try:
                active_base, matches, channels_247 = await fetch_futbol_agenda(
                    await _get_futbol_domain(),
                    target_tz=target_tz,
                )
                ctx["base_url"] = active_base
                ctx["matches"] = matches
                ctx["channels_247"] = channels_247
                ctx["target_tz"] = target_tz
                ctx["ts"] = time.time()
            except Exception as exc:
                await _safe_answer_cb(query, f"Error actualizando: {str(exc)[:100]}", show_alert=True)
                return
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=0,
                live_state=rtmp_manager.get_status(),
                target_tz=target_tz,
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
                target_tz=target_tz,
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
