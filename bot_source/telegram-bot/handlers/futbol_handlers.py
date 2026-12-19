"""Manejadores de Telegram para Fútbol Libre (/futbol) y retransmisión en vivo por RTMP o DVR."""

from __future__ import annotations

import asyncio
import contextlib
import html
import inspect
import logging
import secrets
import time
from typing import Any

from hydrogram import Client, filters
from hydrogram.enums import ParseMode
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.database import FutbolFavoriteRecord, FutbolScheduleRecord, make_canonical_item_key
from core.ffmpeg_engine import CompressionOptions
from core.futbollibre import (
    DEFAULT_FUTBOL_BASE,
    DEFAULT_FUTBOL_TIMEZONE,
    FutbolChannelOption,
    FutbolLiveStream,
    FutbolMatch,
    HLSQualityOption,
    SignalProbeInfo,
    build_signal_quality_options,
    fetch_futbol_agenda,
    normalize_futbol_domain,
    probe_futbol_stream_signal,
    resolve_futbol_stream,
)
from core.futbol_scheduler import (
    ACTION_LABELS,
    build_event_key,
    cycle_action,
    cycle_lead_minutes,
    filter_futbol_matches,
    format_local_time_hm,
    normalize_futbol_keyword,
    parse_match_start_ts,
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
    q_line = f"{html.escape(state.quality_label)} · <code>{html.escape(state.video_bitrate)}</code>"
    lines = [
        status_badge,
        "━━━━━━━━━━━━━━━━━━━━",
        f"├ <b>Evento:</b> <code>{html.escape(state.match_title)}</code>",
        f"├ <b>Canal:</b> <code>{html.escape(state.channel_name)}</code>",
        f"├ <b>Calidad:</b> {q_line}",
        f"├ <b>Tiempo:</b> <code>{_format_elapsed(state.started_at)}</code> · <b>Modo:</b> <code>{html.escape(state.mode)}</code>",
        f"├ <b>Destino RTMP:</b> <code>{html.escape(state.rtmp_url_masked)}</code> (clave <code>{html.escape(state.stream_key_masked)}</code>)",
    ]
    if state.reconnects > 0:
        lines.append(f"├ <b>Reconexiones:</b> <code>{state.reconnects}</code>")
    if state.switches > 0 and state.last_switch_note:
        lines.append(f"├ <b>Último cambio:</b> <code>{html.escape(state.last_switch_note)}</code> (#{state.switches})")
    if state.dvr_job_id:
        lines.append(f"├ <b>DVR paralelo:</b> 🔴 Grabando (<code>{html.escape(state.dvr_job_id)}</code>)")
    if state.last_error and not state.active:
        lines.append(f"├ <b>Detalle:</b> <code>{html.escape(state.last_error[:140])}</code>")
    lines.append(
        "└ Usa <b>🎚 Calidad</b> o <b>🔀 Servidor</b> para cambiar sin cortar el directo."
        if state.active
        else "└ Usa <code>/futbol</code> para elegir otro partido o canal."
    )
    return "\n".join(lines)


def build_futbol_live_keyboard(
    agenda_id: str,
    active: bool = True,
    *,
    has_live_controls: bool = False,
    dvr_active: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if active and has_live_controls:
        rows.append([
            InlineKeyboardButton("🎚 Calidad", callback_data=f"fut:lqsel:{agenda_id}"),
            InlineKeyboardButton("🔀 Servidor", callback_data=f"fut:lsrv:{agenda_id}"),
        ])
        if dvr_active:
            rows.append([InlineKeyboardButton("⏹ Detener DVR paralelo", callback_data=f"fut:ldvrstop:{agenda_id}")])
        else:
            rows.append([InlineKeyboardButton("🎥 Grabar DVR en paralelo", callback_data=f"fut:ldvr:{agenda_id}")])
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
    filter_query: str = "",
) -> str:
    if filter_query:
        matched_ids = {id(m) for m in filter_futbol_matches(matches, filter_query)}
        indexed = [(i, m) for i, m in enumerate(matches) if id(m) in matched_ids]
    else:
        indexed = list(enumerate(matches))
    total = len(indexed)
    total_pages = max(1, (total + _MATCHES_PER_PAGE - 1) // _MATCHES_PER_PAGE)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * _MATCHES_PER_PAGE
    slice_items = indexed[start : start + _MATCHES_PER_PAGE]

    tz_label = "Hora Venezuela (UTC-4)" if target_tz == "America/Caracas" else target_tz
    lines = [
        "⚽ <b>Fútbol Libre · Agenda del Día</b>",
        f"🌐 Fuente: <code>{html.escape(base_url)}</code> · Partidos: <b>{total}</b>",
        f"🕒 Horario: <code>{html.escape(tz_label)}</code>",
    ]
    if filter_query:
        lines.append(f"🔎 Filtro activo: <code>{html.escape(filter_query[:40])}</code>")
    if live_state and live_state.active:
        lines.append(
            f"🔴 <b>Live activo:</b> <code>{html.escape(live_state.match_title[:40])}</code> ({_format_elapsed(live_state.started_at)})"
        )
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    if not slice_items:
        lines.append(
            f"<i>No hay partidos que coincidan con «{html.escape(filter_query)}».</i>"
            if filter_query
            else "<i>No hay partidos listados en este momento en la agenda. Prueba 📺 Canales 24/7.</i>"
        )
    else:
        for pos_num, (_orig_i, m) in enumerate(slice_items, start=start + 1):
            t_tag = f"<code>{html.escape(m.time_str)}</code> · " if m.time_str else ""
            live_tag = "🔴 " if m.is_live else ""
            ch_cnt = len(m.channels)
            lines.append(
                f"<b>{pos_num}.</b> {live_tag}{t_tag}<b>{html.escape(m.title[:72])}</b> "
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
    filter_query: str = "",
) -> InlineKeyboardMarkup:
    if filter_query:
        matched_set = {id(m) for m in filter_futbol_matches(matches, filter_query)}
        indexed = [(i, m) for i, m in enumerate(matches) if id(m) in matched_set]
    else:
        indexed = list(enumerate(matches))
    total = len(indexed)
    total_pages = max(1, (total + _MATCHES_PER_PAGE - 1) // _MATCHES_PER_PAGE)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * _MATCHES_PER_PAGE
    slice_items = indexed[start : start + _MATCHES_PER_PAGE]

    rows: list[list[InlineKeyboardButton]] = []
    for orig_idx, m in slice_items:
        prefix = f"{m.time_str} · " if m.time_str else ""
        icon = "🔴" if m.is_live else "⚽"
        btn_txt = f"{icon} {prefix}{m.title}"[:52]
        rows.append([InlineKeyboardButton(btn_txt, callback_data=f"fut:match:{agenda_id}:{orig_idx}")])

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"fut:pg:{agenda_id}:{safe_page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {safe_page + 1}/{total_pages}", callback_data=f"fut:noop:{agenda_id}"))
        if safe_page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"fut:pg:{agenda_id}:{safe_page + 1}"))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton(
            "❌ Limpiar filtro" if filter_query else "🔎 Buscar",
            callback_data=f"fut:clearf:{agenda_id}" if filter_query else f"fut:search:{agenda_id}",
        ),
        InlineKeyboardButton("⭐ Favoritos", callback_data=f"fut:favs:{agenda_id}"),
        InlineKeyboardButton("🗓 Programados", callback_data=f"fut:scheds:{agenda_id}"),
    ])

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


def _format_match_channels_caption(
    match: FutbolMatch,
    rtmp_configured: bool,
    *,
    selected_quality_label: str = "⚡ Mejor disponible",
) -> str:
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
        f"├ <b>Calidad activa:</b> <code>{html.escape(selected_quality_label)}</code>\n"
        f"{rtmp_line}"
        "└ Usa <b>🔎 Medir señales</b> para ver resolución/FPS reales, o elige <b>Live</b>, <b>DVR</b> o <b>Live+DVR</b>:"
    )


def build_match_channels_keyboard(
    agenda_id: str,
    match_idx: int,
    channels: list[FutbolChannelOption],
    *,
    rtmp_configured: bool,
    probe_badges: dict[int, str] | None = None,
    quality_badges: dict[int, str] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    badges = probe_badges or {}
    q_badges = quality_badges or {}
    for c_idx, ch in enumerate(channels[:12]):
        drm_tag = "🔒 DRM · " if ch.is_drm else "📡 "
        raw_badge = badges.get(c_idx) or ch.quality or ""
        q_tag = f" ({raw_badge})" if raw_badge else ""
        if rtmp_configured and not ch.is_drm:
            rows.append([
                InlineKeyboardButton(
                    f"🔴 Live · {ch.name}{q_tag}"[:40],
                    callback_data=f"fut:play:{agenda_id}:{match_idx}:{c_idx}",
                ),
                InlineKeyboardButton(
                    "🎥 DVR",
                    callback_data=f"fut:dvr:{agenda_id}:{match_idx}:{c_idx}",
                ),
            ])
            q_btn_txt = f"🎚 {q_badges.get(c_idx, 'Calidad')}"[:26]
            rows.append([
                InlineKeyboardButton(
                    "🔴+🎥 Live+DVR",
                    callback_data=f"fut:livedvr:{agenda_id}:{match_idx}:{c_idx}",
                ),
                InlineKeyboardButton(
                    q_btn_txt,
                    callback_data=f"fut:qsel:{agenda_id}:{match_idx}:{c_idx}",
                ),
            ])
        else:
            row: list[InlineKeyboardButton] = [
                InlineKeyboardButton(
                    f"{drm_tag}{ch.name}{q_tag}"[:42],
                    callback_data=f"fut:play:{agenda_id}:{match_idx}:{c_idx}",
                )
            ]
            if not ch.is_drm:
                row.append(
                    InlineKeyboardButton("🎚", callback_data=f"fut:qsel:{agenda_id}:{match_idx}:{c_idx}")
                )
            rows.append(row)
    rows.append([
        InlineKeyboardButton("🔎 Medir señales", callback_data=f"fut:probe:{agenda_id}:{match_idx}"),
        InlineKeyboardButton("⏰ Programar", callback_data=f"fut:schedm:{agenda_id}:{match_idx}"),
    ])
    rows.append([
        InlineKeyboardButton("⬅️ Agenda", callback_data=f"fut:pg:{agenda_id}:0"),
        InlineKeyboardButton("❌ Cerrar", callback_data=f"fut:close:{agenda_id}"),
    ])
    return InlineKeyboardMarkup(rows)


def build_quality_selector_keyboard(
    options: list[HLSQualityOption],
    *,
    selected_key: str,
    select_prefix: str,
    back_callback: str,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for opt in options[:10]:
        mark = "✅ " if opt.key == selected_key else ""
        rows.append([
            InlineKeyboardButton(
                f"{mark}{opt.label}"[:48],
                callback_data=f"{select_prefix}:{opt.key}",
            )
        ])
    rows.append([InlineKeyboardButton("⬅️ Volver", callback_data=back_callback)])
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
    futbol_scheduler: Any = None,
) -> None:
    """Registra `/futbol`, `/partidos` y callbacks interactivos `fut:`."""
    auto_live_meta: dict[str, Any] = {"chat_id": 0, "auto_created": False, "username": ""}
    pending_futbol_prompts: dict[int, dict[str, Any]] = {}
    live_session: dict[str, Any] = {
        "agenda_id": "",
        "match_idx": None,
        "match_title": "",
        "channel_idx": None,
        "channel_name": "",
        "base_url": DEFAULT_FUTBOL_BASE,
        "stream_url": "",
        "headers": {},
        "probe": None,
        "quality_opt": None,
        "dvr_job_id": "",
        "user_id": 0,
        "username": "",
        "chat_id": 0,
        "status_msg": None,
    }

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

    def _live_kb_for_state(agenda_id: str, active: bool) -> InlineKeyboardMarkup:
        return build_futbol_live_keyboard(
            agenda_id,
            active=active,
            has_live_controls=bool(active and live_session.get("stream_url")),
            dvr_active=bool(live_session.get("dvr_job_id")),
        )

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
                        reply_markup=_live_kb_for_state(agenda_id, active=st.active),
                    )
                    if not st.active:
                        break
                st_end = rtmp_manager.get_status()
                if st_end is not None and not st_end.active:
                    await _safe_edit_html(
                        panel_msg,
                        _format_live_status_text(st_end),
                        reply_markup=_live_kb_for_state(agenda_id, active=False),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Actualizador panel live /futbol detenido: %s", exc)

        _ACTIVE_LIVE_WATCHER = asyncio.create_task(_loop())

    async def _render_favorites_view(
        agenda_id: str,
        user_id: int,
        is_owner: bool,
    ) -> tuple[str, InlineKeyboardMarkup]:
        favs: list[FutbolFavoriteRecord] = await db.list_futbol_favorites(user_id=user_id)
        rows: list[list[InlineKeyboardButton]] = []
        lines = [
            "⭐ <b>Favoritos de /futbol</b>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        if not favs:
            lines.append(
                "<i>Aún no tienes equipos ni ligas favoritos.</i>\n"
                "Pulsa <b>➕ Añadir favorito</b> o usa <code>/futbol fav Real Madrid</code>."
            )
        else:
            for f in favs[:10]:
                state_ic = "🟢" if f.enabled else "⏸"
                act_lbl = ACTION_LABELS.get(f.action, f.action)
                lines.append(
                    f"{state_ic} <b>{html.escape(f.keyword)}</b> · "
                    f"<code>{f.lead_minutes}m</code> · <code>{html.escape(act_lbl)}</code>"
                )
                rows.append([
                    InlineKeyboardButton(
                        f"{state_ic} {f.keyword[:18]}",
                        callback_data=f"fut:favtog:{agenda_id}:{f.id}",
                    ),
                    InlineKeyboardButton(
                        f"⏱ {f.lead_minutes}m",
                        callback_data=f"fut:favlead:{agenda_id}:{f.id}",
                    ),
                ])
                rows.append([
                    InlineKeyboardButton(
                        act_lbl[:20],
                        callback_data=f"fut:favact:{agenda_id}:{f.id}",
                    ),
                    InlineKeyboardButton(
                        "🗑 Borrar",
                        callback_data=f"fut:favdel:{agenda_id}:{f.id}",
                    ),
                ])
            if not is_owner:
                lines.append("\n<i>Nota: los amigos pueden programar Aviso o DVR; Auto-Live RTMP es exclusivo del dueño.</i>")
        rows.append([InlineKeyboardButton("➕ Añadir favorito", callback_data=f"fut:favadd:{agenda_id}")])
        if agenda_id and agenda_id in pending_futbol_agendas:
            rows.append([InlineKeyboardButton("⬅️ Agenda", callback_data=f"fut:pg:{agenda_id}:0")])
        else:
            rows.append([InlineKeyboardButton("⚽ Abrir agenda", callback_data="fut:open")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def _render_schedules_view(
        agenda_id: str,
        user_id: int,
        target_tz: str,
    ) -> tuple[str, InlineKeyboardMarkup]:
        scheds: list[FutbolScheduleRecord] = await db.list_futbol_schedules(
            user_id=user_id,
            statuses=("pending", "reminded", "running", "skipped_conflict", "failed"),
            limit=15,
        )
        rows: list[list[InlineKeyboardButton]] = []
        lines = [
            "🗓 <b>Partidos Programados y Alertas</b>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        if not scheds:
            lines.append("<i>No tienes partidos programados. Abre cualquier partido en /futbol y pulsa ⏰ Programar.</i>")
        else:
            st_icons = {
                "pending": "⏳",
                "reminded": "🔔",
                "running": "▶️",
                "skipped_conflict": "⚠️",
                "failed": "❌",
            }
            for sc in scheds[:10]:
                ic = st_icons.get(sc.status, "•")
                when_txt = format_local_time_hm(sc.start_ts, target_tz)
                act_lbl = ACTION_LABELS.get(sc.action, sc.action)
                q_lbl = f" · {sc.target_height}p" if sc.target_height else ""
                lines.append(
                    f"{ic} <code>{html.escape(when_txt)}</code> · <b>{html.escape(sc.match_title[:46])}</b>\n"
                    f"   └ <code>{html.escape(act_lbl)}{html.escape(q_lbl)}</code> ({sc.lead_minutes}m antes)"
                )
                if sc.last_error:
                    lines.append(f"   └ <i>{html.escape(sc.last_error[:90])}</i>")
                rows.append([
                    InlineKeyboardButton(
                        f"🗑 Cancelar · {sc.match_title[:24]}",
                        callback_data=f"fut:scheddel:{agenda_id}:{sc.schedule_id}",
                    )
                ])
        if agenda_id and agenda_id in pending_futbol_agendas:
            rows.append([InlineKeyboardButton("⬅️ Agenda", callback_data=f"fut:pg:{agenda_id}:0")])
        else:
            rows.append([InlineKeyboardButton("⚽ Abrir agenda", callback_data="fut:open")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    def _render_schedule_menu(
        agenda_id: str,
        m_idx: int,
        match_obj: FutbolMatch,
        target_tz: str,
        is_owner: bool,
        selected_q_label: str,
    ) -> tuple[str, InlineKeyboardMarkup]:
        rows: list[list[InlineKeyboardButton]] = []
        if match_obj.is_live:
            txt = (
                f"🔴 <b>{html.escape(match_obj.title)}</b> ya está en vivo\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Elige abrirlo ahora en sus canales o agendar un aviso en 10 min:"
            )
            rows.append([InlineKeyboardButton("📡 Ver canales en vivo", callback_data=f"fut:match:{agenda_id}:{m_idx}")])
        else:
            when_ts = parse_match_start_ts(match_obj.time_str, tz_name=target_tz)
            when_txt = format_local_time_hm(when_ts, target_tz) if when_ts else (match_obj.time_str or "Por confirmar")
            txt = (
                f"⏰ <b>Programar partido</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"├ <b>Evento:</b> <b>{html.escape(match_obj.title)}</b>\n"
                f"├ <b>Hora:</b> <code>{html.escape(when_txt)}</code>\n"
                f"├ <b>Calidad:</b> <code>{html.escape(selected_q_label)}</code>\n"
                "└ Elige la acción automática:"
            )
        rows.append([
            InlineKeyboardButton("🔔 Avisarme (10m)", callback_data=f"fut:schedset:{agenda_id}:{m_idx}:alert:10"),
            InlineKeyboardButton("🔔 Avisarme (30m)", callback_data=f"fut:schedset:{agenda_id}:{m_idx}:alert:30"),
        ])
        rows.append([
            InlineKeyboardButton("🎥 Auto-DVR al iniciar", callback_data=f"fut:schedset:{agenda_id}:{m_idx}:dvr:10"),
        ])
        if is_owner:
            rows.append([
                InlineKeyboardButton("🔴 Auto-Live RTMP", callback_data=f"fut:schedset:{agenda_id}:{m_idx}:live:10"),
                InlineKeyboardButton("🔴+🎥 Auto-Live+DVR", callback_data=f"fut:schedset:{agenda_id}:{m_idx}:livedvr:10"),
            ])
        rows.append([
            InlineKeyboardButton("⬅️ Volver al partido", callback_data=f"fut:match:{agenda_id}:{m_idx}"),
        ])
        return txt, InlineKeyboardMarkup(rows)

    async def _execute_scheduled_event(
        sched: FutbolScheduleRecord,
        matched_ev: FutbolMatch | None,
        force_replace: bool = False,
    ) -> tuple[bool, str]:
        is_owner = int(sched.user_id) == config.owner_id
        action = sched.action
        if action in {"live", "livedvr"} and not is_owner:
            return False, "Solo el dueño puede iniciar transmisiones Live RTMP."
        if action in {"live", "livedvr"} and not force_replace and rtmp_manager.is_active():
            return False, "Ya había otro directo RTMP activo."

        base_u = await _get_futbol_domain()
        target_tz = await _get_futbol_tz()
        match_obj = matched_ev
        if match_obj is None:
            try:
                base_u, all_matches, _c24 = await fetch_futbol_agenda(base_u, target_tz=target_tz)
                if futbol_scheduler is not None and hasattr(futbol_scheduler, "find_matching_event"):
                    match_obj = futbol_scheduler.find_matching_event(sched, all_matches, target_tz)
                if match_obj is None:
                    norm_t = normalize_futbol_keyword(sched.match_title)
                    match_obj = next(
                        (m for m in all_matches if normalize_futbol_keyword(m.title) == norm_t),
                        None,
                    )
            except Exception as fetch_exc:
                return False, f"No se pudo consultar la agenda: {str(fetch_exc)[:120]}"
        if match_obj is None or not match_obj.channels:
            return False, "No se encontraron canales activos para este partido."

        candidates = [c for c in match_obj.channels if not c.is_drm]
        if sched.channel_hint:
            hinted = [c for c in candidates if c.name == sched.channel_hint]
            others = [c for c in candidates if c.name != sched.channel_hint]
            candidates = hinted + others
        if not candidates:
            return False, "Todas las opciones del partido tienen DRM."

        live_stream: FutbolLiveStream | None = None
        selected_ch: FutbolChannelOption | None = None
        last_err = ""
        for cand in candidates:
            try:
                res = await resolve_futbol_stream(
                    cand,
                    match_title=match_obj.title,
                    base_url=base_u,
                    bin_dir=config.bin_dir,
                )
                if res.is_drm or not res.stream_url:
                    last_err = res.drm_reason or "DRM"
                    continue
                live_stream = res
                selected_ch = cand
                break
            except Exception as exc:
                last_err = str(exc)
                logger.warning("Evento programado falló en %s: %s", cand.name, last_err[:120])
        if live_stream is None or selected_ch is None:
            return False, mask_url_credentials(last_err or "Señales no disponibles")[:160]

        eff_h = sched.target_height
        eff_lbl = f"{eff_h}p" if eff_h else "⚡ Mejor disponible"
        status_msg = await app.send_message(
            sched.chat_id,
            f"⏳ <b>Iniciando {html.escape(ACTION_LABELS.get(action, action))}</b>\n"
            f"├ <b>Evento:</b> <code>{html.escape(match_obj.title[:60])}</code>\n"
            f"└ <b>Señal:</b> <code>{html.escape(selected_ch.name)}</code>",
            parse_mode=ParseMode.HTML,
        )

        if action == "dvr":
            job_id, pos = await _enqueue_dvr_recording(
                user_id=sched.user_id,
                username="",
                chat_id=sched.chat_id,
                status_message=status_msg,
                match_title=match_obj.title,
                channel_name=selected_ch.name,
                stream_url=live_stream.stream_url,
                headers=live_stream.headers,
                max_height=eff_h,
            )
            return True, f"DVR encolado (#{pos}, ID {job_id}) · {selected_ch.name}"

        failed_chs: set[str] = {selected_ch.name}

        async def _sched_failover(failed_ch_name: str, _reason: str) -> dict[str, Any] | None:
            failed_chs.add(failed_ch_name)
            for alt_ch in candidates:
                if alt_ch.name in failed_chs:
                    continue
                try:
                    alt_st = await resolve_futbol_stream(
                        alt_ch,
                        match_title=match_obj.title,
                        base_url=base_u,
                        bin_dir=config.bin_dir,
                    )
                    if alt_st.is_drm or not alt_st.stream_url:
                        failed_chs.add(alt_ch.name)
                        continue
                    live_session["channel_name"] = alt_ch.name
                    live_session["stream_url"] = alt_st.stream_url
                    live_session["headers"] = dict(alt_st.headers or {})
                    return {
                        "channel_name": alt_ch.name,
                        "hls_url": alt_st.stream_url,
                        "headers": dict(alt_st.headers or {}),
                        "target_height": eff_h,
                        "quality_label": eff_lbl,
                    }
                except Exception as fb_exc:
                    logger.warning("Failover programado falló (%s): %s", alt_ch.name, fb_exc)
                    failed_chs.add(alt_ch.name)
            return None

        rtmp_u, rtmp_k, dest_label, target_chat_id, target_username = await _ensure_auto_rtmp_credentials(
            sched.user_id, match_obj.title
        )
        if not rtmp_u or not rtmp_k:
            return False, "No hay destino RTMP configurado ni canal conectado en /canal + /login."

        state = await rtmp_manager.start_stream(
            match_title=match_obj.title,
            channel_name=selected_ch.name,
            hls_url=live_stream.stream_url,
            rtmp_url=rtmp_u,
            stream_key=rtmp_k,
            headers=live_stream.headers,
            target_height=eff_h,
            quality_label=eff_lbl,
            failover_cb=_sched_failover,
        )
        live_session.update({
            "agenda_id": "",
            "match_idx": None,
            "match_title": match_obj.title,
            "channel_idx": None,
            "channel_name": selected_ch.name,
            "base_url": base_u,
            "stream_url": live_stream.stream_url,
            "headers": dict(live_stream.headers or {}),
            "probe": None,
            "quality_opt": None,
            "dvr_job_id": "",
            "user_id": sched.user_id,
            "username": "",
            "chat_id": sched.chat_id,
            "status_msg": status_msg,
        })
        dvr_note = ""
        if action == "livedvr":
            try:
                dvr_msg = await app.send_message(
                    sched.chat_id,
                    "🎥 <b>Iniciando grabación DVR en paralelo...</b>",
                    parse_mode=ParseMode.HTML,
                )
                dvr_id, _p = await _enqueue_dvr_recording(
                    user_id=sched.user_id,
                    username="",
                    chat_id=sched.chat_id,
                    status_message=dvr_msg,
                    match_title=match_obj.title,
                    channel_name=selected_ch.name,
                    stream_url=live_stream.stream_url,
                    headers=live_stream.headers,
                    max_height=eff_h,
                )
                live_session["dvr_job_id"] = dvr_id
                rtmp_manager.set_dvr_job_id(dvr_id)
                dvr_note = f" + DVR ({dvr_id})"
            except Exception as dvr_exc:
                logger.warning("No se pudo iniciar DVR paralelo programado: %s", dvr_exc)
        if target_chat_id:
            await _announce_live_in_channel(target_chat_id, match_obj.title, selected_ch.name, target_username)
        await _safe_edit_html(
            status_msg,
            _format_live_status_text(state),
            reply_markup=_live_kb_for_state("", active=True),
        )
        _spawn_live_watcher(status_msg, "")
        return True, f"Live iniciado en {dest_label or 'RTMP'} · {selected_ch.name}{dvr_note}"

    if futbol_scheduler is not None and hasattr(futbol_scheduler, "set_runner"):
        futbol_scheduler.set_runner(_execute_scheduled_event)

    async def _open_agenda_panel(
        message: Message,
        *,
        show_channels_first: bool = False,
        user_id_override: int | None = None,
        edit_existing: bool = False,
        filter_query: str = "",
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

        if futbol_scheduler is not None and hasattr(futbol_scheduler, "update_cached_agenda"):
            futbol_scheduler.update_cached_agenda(active_base, matches, target_tz)

        _cleanup_agendas()
        agenda_id = secrets.token_hex(4)
        pending_futbol_agendas[agenda_id] = {
            "user_id": uid,
            "chat_id": message.chat.id,
            "base_url": active_base,
            "matches": matches,
            "channels_247": channels_247,
            "target_tz": target_tz,
            "filter_query": filter_query[:50],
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
                filter_query=filter_query[:50],
            )
            kb = build_futbol_agenda_keyboard(
                agenda_id,
                matches,
                page=0,
                live_active=rtmp_manager.is_active(),
                filter_query=filter_query[:50],
            )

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

        if sub in {"fav", "favoritos", "favorito"}:
            uid = message.from_user.id
            is_owner = uid == config.owner_id
            kw_arg = " ".join(parts[2:]).strip()
            if kw_arg:
                kw_norm = normalize_futbol_keyword(kw_arg)
                if not kw_norm:
                    await message.reply_text("⚠️ Escribe un equipo o liga válida. Ej: <code>/futbol fav Real Madrid</code>", parse_mode=ParseMode.HTML)
                    return
                fav_rec = await db.add_futbol_favorite(
                    user_id=uid,
                    chat_id=message.chat.id,
                    keyword=kw_arg,
                    keyword_norm=kw_norm,
                    lead_minutes=10,
                    action="alert",
                )
                await message.reply_text(
                    f"⭐ <b>Favorito guardado</b>\n"
                    f"├ <b>Filtro:</b> <code>{html.escape(fav_rec.keyword)}</code>\n"
                    f"├ <b>Aviso:</b> <code>{fav_rec.lead_minutes} min antes</code>\n"
                    f"└ Gestiona todos en <code>/futbol fav</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return
            fav_txt, fav_kb = await _render_favorites_view("", uid, is_owner)
            await message.reply_text(fav_txt, parse_mode=ParseMode.HTML, reply_markup=fav_kb)
            return

        if sub in {"programados", "alertas", "agenda"}:
            uid = message.from_user.id
            target_tz = await _get_futbol_tz()
            sc_txt, sc_kb = await _render_schedules_view("", uid, target_tz)
            await message.reply_text(sc_txt, parse_mode=ParseMode.HTML, reply_markup=sc_kb)
            return

        if sub in {"buscar", "filtrar"}:
            query_txt = " ".join(parts[2:]).strip()
            if not query_txt:
                await message.reply_text("🔎 Uso: <code>/futbol buscar Real Madrid</code>", parse_mode=ParseMode.HTML)
                return
            await _open_agenda_panel(message, show_channels_first=False, filter_query=query_txt)
            return

        await _open_agenda_panel(message, show_channels_first=False)

    async def handle_futbol_text_input(_client: Client, message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        prompt = pending_futbol_prompts.get(uid)
        if not prompt:
            return
        if time.time() - float(prompt.get("ts") or 0) > 120.0:
            pending_futbol_prompts.pop(uid, None)
            return
        text = (message.text or "").strip()
        if not text:
            return
        if text.startswith("/"):
            pending_futbol_prompts.pop(uid, None)
            if text.lower().split()[0] in {"/cancel", "/cancelar"}:
                await message.reply_text("❌ Acción de /futbol cancelada.", parse_mode=ParseMode.HTML)
                try:
                    await message.stop_propagation()
                except Exception as exc:
                    logger.debug("stop_propagation tras /cancel en /futbol: %s", exc)
            return
        if not await _authorized(message):
            pending_futbol_prompts.pop(uid, None)
            return
        pending_futbol_prompts.pop(uid, None)
        try:
            await message.stop_propagation()
        except Exception as exc:
            logger.debug("stop_propagation en prompt /futbol: %s", exc)
        p_mode = str(prompt.get("mode") or "")
        p_aid = str(prompt.get("agenda_id") or "")
        if p_mode == "favadd":
            kw_norm = normalize_futbol_keyword(text)
            if not kw_norm:
                await message.reply_text("⚠️ Palabra clave inválida.", parse_mode=ParseMode.HTML)
                return
            await db.add_futbol_favorite(
                user_id=uid,
                chat_id=message.chat.id,
                keyword=text[:60],
                keyword_norm=kw_norm,
                lead_minutes=10,
                action="alert",
            )
            fav_txt, fav_kb = await _render_favorites_view(p_aid, uid, uid == config.owner_id)
            await message.reply_text(fav_txt, parse_mode=ParseMode.HTML, reply_markup=fav_kb)
            return
        if p_mode == "search":
            ctx = pending_futbol_agendas.get(p_aid)
            if not ctx:
                await _open_agenda_panel(message, show_channels_first=False, filter_query=text[:50])
                return
            ctx["filter_query"] = text[:50]
            ctx["ts"] = time.time()
            target_tz = str(ctx.get("target_tz") or await _get_futbol_tz())
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=0,
                live_state=rtmp_manager.get_status(),
                target_tz=target_tz,
                filter_query=ctx["filter_query"],
            )
            kb = build_futbol_agenda_keyboard(
                p_aid,
                ctx["matches"],
                page=0,
                live_active=rtmp_manager.is_active(),
                filter_query=ctx["filter_query"],
            )
            await message.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)

    _on_msg_params = inspect.signature(app.on_message).parameters
    if "group" in _on_msg_params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in _on_msg_params.values()):
        app.on_message(filters.text, group=-1)(handle_futbol_text_input)

    def _selected_quality_for(ctx: dict[str, Any], m_idx: int | None, c_idx: int | None) -> HLSQualityOption | None:
        q_map = ctx.get("qual_choice") or {}
        if m_idx is not None and c_idx is not None and f"{m_idx}:{c_idx}" in q_map:
            return q_map[f"{m_idx}:{c_idx}"]
        m_map = ctx.get("match_qual") or {}
        if m_idx is not None and m_idx in m_map:
            return m_map[m_idx]
        return None

    def _effective_stream_and_quality(
        stream_url: str,
        q_opt: HLSQualityOption | None,
    ) -> tuple[str, int | None, str]:
        if q_opt is None or q_opt.source == "auto":
            return stream_url, None, "⚡ Mejor disponible"
        if q_opt.source == "hls_real" and q_opt.url:
            return q_opt.url, None, q_opt.label
        if q_opt.key == "orig":
            return stream_url, None, q_opt.label
        if q_opt.height > 0:
            return stream_url, int(q_opt.height), q_opt.label
        return stream_url, None, q_opt.label

    def _match_probe_badges(ctx: dict[str, Any], m_idx: int) -> dict[int, str]:
        probes = ctx.get("probes") or {}
        out: dict[int, str] = {}
        prefix = f"{m_idx}:"
        for pk, pinfo in probes.items():
            if pk.startswith(prefix):
                try:
                    ci = int(pk.split(":", 1)[1])
                    out[ci] = pinfo.badge()
                except ValueError as exc:
                    logger.warning("Clave de sonda inválida (%s): %s", pk, exc)
        return out

    def _match_quality_badges(ctx: dict[str, Any], m_idx: int) -> dict[int, str]:
        q_map = ctx.get("qual_choice") or {}
        out: dict[int, str] = {}
        prefix = f"{m_idx}:"
        for qk, qopt in q_map.items():
            if qk.startswith(prefix):
                try:
                    ci = int(qk.split(":", 1)[1])
                    lbl = qopt.label.replace("⚡ ", "").replace("🎯 ", "")
                    out[ci] = lbl[:18]
                except ValueError as exc:
                    logger.warning("Clave de calidad inválida (%s): %s", qk, exc)
        return out

    async def _enqueue_dvr_recording(
        *,
        user_id: int,
        username: str,
        chat_id: int,
        status_message: Message,
        match_title: str,
        channel_name: str,
        stream_url: str,
        headers: dict[str, str],
        max_height: int | None,
    ) -> tuple[str, int]:
        u = await db.get_user(user_id)
        saved = await db.get_default_options(user_id)
        opts = CompressionOptions.from_saved_dict(
            saved,
            watermark_text=u.watermark_text if u else "",
            watermark_pos=u.watermark_pos if u else "br",
            send_as_document=u.send_as_document if u else False,
        )
        safe_title = "".join(
            c if c.isalnum() or c in " -_." else "_"
            for c in f"{match_title} - {channel_name}"
        ).strip(" .")[:80] or "futbol_live"
        job_id = secrets.token_hex(4)
        job = CompressionJob(
            job_id=job_id,
            user_id=user_id,
            user_label=f"@{username}" if username else str(user_id),
            chat_id=chat_id,
            status_message=status_message,
            filename=f"{safe_title}.mp4",
            options=opts,
            source_url=stream_url,
            download_headers=dict(headers or {}),
            download_max_height=max_height,
            action_kind="record_live_raw",
            try_dvr=True,
            dedup_key=make_canonical_item_key(stream_url),
        )
        pos = await queue_mgr.enqueue(job)
        return job_id, pos

    async def _launch_channel_action(
        query: CallbackQuery,
        agenda_id: str,
        ctx: dict[str, Any],
        ch_opt: FutbolChannelOption,
        match_title: str,
        *,
        mode: str,  # "live" | "dvr" | "livedvr"
        back_match_idx: int | None = None,
        channel_idx: int | None = None,
    ) -> None:
        assert query.from_user is not None
        is_owner = query.from_user.id == config.owner_id
        rtmp_ready = await _is_rtmp_ready(query.from_user.id)

        if mode in {"live", "livedvr"} and (not rtmp_ready or not is_owner):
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

        live_stream: FutbolLiveStream | None = None
        selected_ch = ch_opt
        selected_c_idx = channel_idx
        last_err_msg = ""
        last_drm_reason = ""
        base_u = str(ctx.get("base_url") or DEFAULT_FUTBOL_BASE)

        for attempt_idx, cand in enumerate(candidates):
            selected_ch = cand
            if back_match_idx is not None and 0 <= back_match_idx < len(ctx.get("matches") or []):
                match_chs = ctx["matches"][back_match_idx].channels
                if cand in match_chs:
                    selected_c_idx = match_chs.index(cand)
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

        chosen_q = _selected_quality_for(ctx, back_match_idx, selected_c_idx)
        eff_url, eff_height, eff_qlabel = _effective_stream_and_quality(live_stream.stream_url, chosen_q)

        if mode == "dvr":
            job_id, pos = await _enqueue_dvr_recording(
                user_id=query.from_user.id,
                username=query.from_user.username or "",
                chat_id=query.message.chat.id,
                status_message=query.message,
                match_title=match_title,
                channel_name=selected_ch.name,
                stream_url=eff_url,
                headers=live_stream.headers,
                max_height=eff_height,
            )
            await _safe_edit_html(
                query.message,
                f"🎥 <b>Grabación DVR encolada (#{pos})</b>\n"
                f"├ <b>ID:</b> <code>{html.escape(job_id)}</code>\n"
                f"├ <b>Evento:</b> <code>{html.escape(match_title)}</code>\n"
                f"├ <b>Calidad:</b> <code>{html.escape(eff_qlabel)}</code>\n"
                f"└ <b>Canal:</b> <code>{html.escape(selected_ch.name)}</code>",
            )
            return

        # Auto-failover callback para cambiar a OP2/OP3 sin cerrar la llamada de Telegram
        failed_channels: set[str] = {selected_ch.name}

        async def _auto_failover(failed_ch_name: str, _reason: str) -> dict[str, Any] | None:
            failed_channels.add(failed_ch_name)
            if back_match_idx is None or not (0 <= back_match_idx < len(ctx.get("matches") or [])):
                return None
            match_chs = ctx["matches"][back_match_idx].channels
            for ci, alt_ch in enumerate(match_chs):
                if alt_ch.is_drm or alt_ch.name in failed_channels:
                    continue
                try:
                    alt_stream = await resolve_futbol_stream(
                        alt_ch,
                        match_title=match_title,
                        base_url=base_u,
                        bin_dir=config.bin_dir,
                    )
                    if alt_stream.is_drm or not alt_stream.stream_url:
                        failed_channels.add(alt_ch.name)
                        continue
                    live_session["channel_idx"] = ci
                    live_session["channel_name"] = alt_ch.name
                    live_session["stream_url"] = alt_stream.stream_url
                    live_session["headers"] = dict(alt_stream.headers or {})
                    return {
                        "channel_name": alt_ch.name,
                        "hls_url": alt_stream.stream_url,
                        "headers": dict(alt_stream.headers or {}),
                        "target_height": eff_height,
                        "quality_label": eff_qlabel,
                    }
                except Exception as exc:
                    logger.warning("Auto-failover no pudo resolver %s: %s", alt_ch.name, exc)
                    failed_channels.add(alt_ch.name)
            return None

        rtmp_k = ""
        target_chat_id = 0
        target_username = ""
        try:
            await _safe_edit_html(
                query.message,
                f"📡 <b>Creando transmisión RTMP en Telegram...</b>\n"
                f"├ <b>Evento:</b> <code>{html.escape(match_title)}</code>\n"
                f"├ <b>Calidad:</b> <code>{html.escape(eff_qlabel)}</code>\n"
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
                hls_url=eff_url,
                rtmp_url=rtmp_u,
                stream_key=rtmp_k,
                headers=live_stream.headers,
                target_height=eff_height,
                quality_label=eff_qlabel,
                failover_cb=_auto_failover if back_match_idx is not None else None,
            )
        except Exception as exc:
            await _stop_live_and_cleanup()
            await _safe_edit_html(
                query.message,
                f"❌ <b>Error iniciando directo RTMP</b>\n"
                f"<code>{html.escape(mask_url_credentials(str(exc), rtmp_k)[:260])}</code>",
            )
            return

        live_session.update({
            "agenda_id": agenda_id,
            "match_idx": back_match_idx,
            "match_title": match_title,
            "channel_idx": selected_c_idx,
            "channel_name": selected_ch.name,
            "base_url": base_u,
            "stream_url": live_stream.stream_url,
            "headers": dict(live_stream.headers or {}),
            "probe": (ctx.get("probes") or {}).get(f"{back_match_idx}:{selected_c_idx}") if back_match_idx is not None and selected_c_idx is not None else None,
            "quality_opt": chosen_q,
            "dvr_job_id": "",
            "user_id": query.from_user.id,
            "username": query.from_user.username or "",
            "chat_id": query.message.chat.id,
            "status_msg": query.message,
        })

        if mode == "livedvr":
            try:
                dvr_msg = await query.message.reply_text(
                    "🎥 <b>Iniciando grabación DVR en paralelo...</b>",
                    parse_mode=ParseMode.HTML,
                )
                dvr_id, _pos = await _enqueue_dvr_recording(
                    user_id=query.from_user.id,
                    username=query.from_user.username or "",
                    chat_id=query.message.chat.id,
                    status_message=dvr_msg,
                    match_title=match_title,
                    channel_name=selected_ch.name,
                    stream_url=eff_url,
                    headers=live_stream.headers,
                    max_height=eff_height,
                )
                live_session["dvr_job_id"] = dvr_id
                rtmp_manager.set_dvr_job_id(dvr_id)
            except Exception as dvr_exc:
                logger.warning("No se pudo iniciar DVR paralelo: %s", dvr_exc)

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
            reply_markup=_live_kb_for_state(agenda_id, active=True),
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

        if action == "schrun" and len(parts) > 3:
            sched_id = parts[2]
            run_mode = parts[3]
            sched = await db.get_futbol_schedule(sched_id)
            if sched is None:
                await _safe_answer_cb(query, "Programación no encontrada o ya eliminada.", show_alert=True)
                return
            assert query.from_user is not None
            is_owner = query.from_user.id == config.owner_id
            if run_mode == "skip":
                await db.update_futbol_schedule_status(sched_id, "cancelled")
                await _safe_edit_html(query.message, f"🗑 Aviso cancelado para <b>{html.escape(sched.match_title)}</b>.")
                await _safe_answer_cb(query, "Cancelado.")
                return
            if run_mode in {"live", "livedvr", "replace"} and not is_owner:
                await _safe_answer_cb(query, "Solo el dueño puede iniciar el live RTMP del canal.", show_alert=True)
                return
            force_rep = run_mode == "replace"
            eff_action = sched.action if run_mode == "replace" else run_mode
            if eff_action not in {"dvr", "live", "livedvr"}:
                eff_action = "dvr"
            await _safe_answer_cb(query, f"Iniciando {ACTION_LABELS.get(eff_action, eff_action)}...")
            await db.update_futbol_schedule_status(sched_id, "running", action=eff_action)
            sched.action = eff_action
            ok, detail = await _execute_scheduled_event(sched, None, force_replace=force_rep)
            if ok:
                await db.update_futbol_schedule_status(sched_id, "done")
                await _safe_edit_html(
                    query.message,
                    f"✅ <b>{html.escape(sched.match_title)}</b>\n└ {html.escape(mask_url_credentials(detail)[:200])}",
                )
            else:
                await db.update_futbol_schedule_status(sched_id, "failed", last_error=mask_url_credentials(detail)[:180])
                await _safe_edit_html(
                    query.message,
                    f"❌ <b>No se pudo iniciar {html.escape(sched.match_title)}</b>\n└ <code>{html.escape(mask_url_credentials(detail)[:200])}</code>",
                )
            return

        if action in {"favs", "favadd", "favtog", "favlead", "favact", "favdel"}:
            assert query.from_user is not None
            uid = query.from_user.id
            is_owner = uid == config.owner_id
            if action == "favadd":
                pending_futbol_prompts[uid] = {
                    "mode": "favadd",
                    "agenda_id": agenda_id,
                    "chat_id": query.message.chat.id,
                    "ts": time.time(),
                }
                await _safe_edit_html(
                    query.message,
                    "⭐ <b>Añadir equipo o liga favorito</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "Escribe el nombre a seguir (ej. <code>Real Madrid</code>, <code>NHL</code>, <code>Champions</code>).\n"
                    "<i>Envía /cancel para cancelar.</i>",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver", callback_data=f"fut:favs:{agenda_id}")]]),
                )
                await _safe_answer_cb(query, "Escribe tu equipo o liga...")
                return
            if action in {"favtog", "favlead", "favact", "favdel"} and len(parts) > 3 and parts[3].isdigit():
                fav_id = int(parts[3])
                fav_rec = await db.get_futbol_favorite(fav_id)
                if fav_rec is None or int(fav_rec.user_id) != uid:
                    await _safe_answer_cb(query, "Favorito no disponible.", show_alert=True)
                    return
                if action == "favtog":
                    await db.update_futbol_favorite(fav_id, user_id=uid, enabled=(not fav_rec.enabled))
                    await _safe_answer_cb(query, "Pausado" if fav_rec.enabled else "Activado")
                elif action == "favlead":
                    new_lead = cycle_lead_minutes(fav_rec.lead_minutes)
                    await db.update_futbol_favorite(fav_id, user_id=uid, lead_minutes=new_lead)
                    await _safe_answer_cb(query, f"Aviso: {new_lead} min antes")
                elif action == "favact":
                    new_act = cycle_action(fav_rec.action, is_owner=is_owner)
                    await db.update_futbol_favorite(fav_id, user_id=uid, action=new_act)
                    await _safe_answer_cb(query, ACTION_LABELS.get(new_act, new_act))
                elif action == "favdel":
                    await db.delete_futbol_favorite(fav_id, user_id=uid)
                    await _safe_answer_cb(query, "Favorito eliminado.")
            else:
                await _safe_answer_cb(query)
            fav_txt, fav_kb = await _render_favorites_view(agenda_id, uid, is_owner)
            await _safe_edit_html(query.message, fav_txt, reply_markup=fav_kb)
            return

        if action in {"scheds", "scheddel"}:
            assert query.from_user is not None
            uid = query.from_user.id
            if action == "scheddel" and len(parts) > 3:
                await db.delete_futbol_schedule(parts[3], user_id=uid)
                await _safe_answer_cb(query, "Programación cancelada.")
            else:
                await _safe_answer_cb(query)
            target_tz = await _get_futbol_tz()
            sc_txt, sc_kb = await _render_schedules_view(agenda_id, uid, target_tz)
            await _safe_edit_html(query.message, sc_txt, reply_markup=sc_kb)
            return

        ctx = pending_futbol_agendas.get(agenda_id)
        if not ctx:
            await _safe_answer_cb(query, "Agenda expirada. Ejecuta /futbol de nuevo.", show_alert=True)
            return

        rtmp_ready = await _is_rtmp_ready(query.from_user.id)
        target_tz = str(ctx.get("target_tz") or await _get_futbol_tz())
        active_filter = str(ctx.get("filter_query") or "")

        if action == "search":
            assert query.from_user is not None
            pending_futbol_prompts[query.from_user.id] = {
                "mode": "search",
                "agenda_id": agenda_id,
                "chat_id": query.message.chat.id,
                "ts": time.time(),
            }
            await _safe_edit_html(
                query.message,
                "🔎 <b>Buscar en la agenda de hoy</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Escribe un equipo o liga (ej. <code>Barcelona</code>, <code>NBA</code>, <code>Flyers</code>).\n"
                "<i>Envía /cancel para cancelar.</i>",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Agenda", callback_data=f"fut:pg:{agenda_id}:0")]]),
            )
            await _safe_answer_cb(query, "Escribe qué buscar...")
            return

        if action == "clearf":
            ctx["filter_query"] = ""
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=0,
                live_state=rtmp_manager.get_status(),
                target_tz=target_tz,
            )
            kb = build_futbol_agenda_keyboard(agenda_id, ctx["matches"], page=0, live_active=rtmp_manager.is_active())
            await _safe_edit_html(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(query, "Filtro limpiado.")
            return

        if action == "schedm" and len(parts) > 3 and parts[3].isdigit():
            m_idx = int(parts[3])
            matches = ctx["matches"]
            if m_idx < 0 or m_idx >= len(matches):
                await _safe_answer_cb(query, "Partido no disponible.", show_alert=True)
                return
            assert query.from_user is not None
            sel_q = _selected_quality_for(ctx, m_idx, None)
            sc_txt, sc_kb = _render_schedule_menu(
                agenda_id,
                m_idx,
                matches[m_idx],
                target_tz,
                query.from_user.id == config.owner_id,
                sel_q.label if sel_q else "⚡ Mejor disponible",
            )
            await _safe_edit_html(query.message, sc_txt, reply_markup=sc_kb)
            await _safe_answer_cb(query)
            return

        if action == "schedset" and len(parts) > 5 and parts[3].isdigit() and parts[5].isdigit():
            m_idx = int(parts[3])
            sched_act = parts[4]
            lead_min = max(1, min(120, int(parts[5])))
            matches = ctx["matches"]
            if m_idx < 0 or m_idx >= len(matches):
                await _safe_answer_cb(query, "Partido no disponible.", show_alert=True)
                return
            assert query.from_user is not None
            is_owner = query.from_user.id == config.owner_id
            if sched_act in {"live", "livedvr"} and not is_owner:
                await _safe_answer_cb(query, "Solo el dueño puede programar Auto-Live RTMP.", show_alert=True)
                return
            if sched_act not in {"alert", "dvr", "live", "livedvr"}:
                await _safe_answer_cb(query, "Acción inválida.", show_alert=True)
                return
            match_obj = matches[m_idx]
            start_ts = parse_match_start_ts(match_obj.time_str, tz_name=target_tz)
            if start_ts is None:
                start_ts = int(time.time()) + (lead_min * 60)
            ev_key = build_event_key(match_obj, start_ts, target_tz)
            sel_q = _selected_quality_for(ctx, m_idx, None)
            t_height = int(sel_q.height) if (sel_q and sel_q.height > 0 and sel_q.source != "auto") else None
            sched_rec = await db.upsert_futbol_schedule(
                schedule_id=secrets.token_hex(4),
                user_id=query.from_user.id,
                chat_id=query.message.chat.id,
                event_key=ev_key,
                match_title=match_obj.title,
                sport=match_obj.sport,
                time_str=match_obj.time_str,
                start_ts=start_ts,
                lead_minutes=lead_min,
                action=sched_act,
                target_height=t_height,
                channel_hint=match_obj.channels[0].name if match_obj.channels else "",
                source="manual",
            )
            when_txt = format_local_time_hm(sched_rec.start_ts, target_tz)
            await _safe_answer_cb(query, f"Programado: {ACTION_LABELS.get(sched_act, sched_act)}")
            await _safe_edit_html(
                query.message,
                f"✅ <b>Partido programado</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"├ <b>Evento:</b> <b>{html.escape(sched_rec.match_title)}</b>\n"
                f"├ <b>Hora:</b> <code>{html.escape(when_txt)}</code>\n"
                f"├ <b>Acción:</b> <code>{html.escape(ACTION_LABELS.get(sched_act, sched_act))}</code>\n"
                f"└ <b>Aviso previo:</b> <code>{sched_rec.lead_minutes} min antes</code>",
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("🗓 Ver programados", callback_data=f"fut:scheds:{agenda_id}"),
                        InlineKeyboardButton("🗑 Cancelar", callback_data=f"fut:scheddel:{agenda_id}:{sched_rec.schedule_id}"),
                    ],
                    [InlineKeyboardButton("⬅️ Volver al partido", callback_data=f"fut:match:{agenda_id}:{m_idx}")],
                ]),
            )
            return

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
                if futbol_scheduler is not None and hasattr(futbol_scheduler, "update_cached_agenda"):
                    futbol_scheduler.update_cached_agenda(active_base, matches, target_tz)
            except Exception as exc:
                await _safe_answer_cb(query, f"Error actualizando: {str(exc)[:100]}", show_alert=True)
                return
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=0,
                live_state=rtmp_manager.get_status(),
                target_tz=target_tz,
                filter_query=active_filter,
            )
            kb = build_futbol_agenda_keyboard(
                agenda_id,
                ctx["matches"],
                page=0,
                live_active=rtmp_manager.is_active(),
                filter_query=active_filter,
            )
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
                filter_query=active_filter,
            )
            kb = build_futbol_agenda_keyboard(
                agenda_id,
                ctx["matches"],
                page=pg,
                live_active=rtmp_manager.is_active(),
                filter_query=active_filter,
            )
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
            sel_q = _selected_quality_for(ctx, m_idx, None)
            await _safe_edit_html(
                query.message,
                _format_match_channels_caption(
                    match_obj,
                    rtmp_configured=rtmp_ready,
                    selected_quality_label=sel_q.label if sel_q else "⚡ Mejor disponible",
                ),
                reply_markup=build_match_channels_keyboard(
                    agenda_id,
                    m_idx,
                    match_obj.channels,
                    rtmp_configured=rtmp_ready,
                    probe_badges=_match_probe_badges(ctx, m_idx),
                    quality_badges=_match_quality_badges(ctx, m_idx),
                ),
            )
            await _safe_answer_cb(query)
            return

        if action == "probe" and len(parts) > 3 and parts[3].isdigit():
            m_idx = int(parts[3])
            matches = ctx["matches"]
            if m_idx < 0 or m_idx >= len(matches):
                await _safe_answer_cb(query, "Partido no disponible.", show_alert=True)
                return
            match_obj = matches[m_idx]
            await _safe_answer_cb(query, "Midiendo resolución y FPS reales...")
            await _safe_edit_html(
                query.message,
                f"🔎 <b>Midiendo señales de <code>{html.escape(match_obj.title[:56])}</code>...</b>\n"
                "<i>Consultando playlists HLS y ffprobe (puede tardar 5–12 s)...</i>",
            )
            base_u = str(ctx.get("base_url") or DEFAULT_FUTBOL_BASE)
            sem = asyncio.Semaphore(3)
            probes_map = ctx.setdefault("probes", {})

            async def _probe_one(ci: int, ch_o: FutbolChannelOption) -> None:
                if ch_o.is_drm:
                    return
                async with sem:
                    try:
                        st_res = await resolve_futbol_stream(
                            ch_o,
                            match_title=match_obj.title,
                            base_url=base_u,
                            bin_dir=config.bin_dir,
                        )
                        if st_res.is_drm or not st_res.stream_url:
                            probes_map[f"{m_idx}:{ci}"] = SignalProbeInfo(
                                stream_url="", error=st_res.drm_reason or "DRM"
                            )
                            return
                        pinfo = await probe_futbol_stream_signal(
                            st_res,
                            bin_dir=config.bin_dir,
                            timeout_sec=8.0,
                        )
                        probes_map[f"{m_idx}:{ci}"] = pinfo
                    except Exception as p_exc:
                        logger.warning("Sondeo señal falló (%s): %s", ch_o.name, p_exc)
                        probes_map[f"{m_idx}:{ci}"] = SignalProbeInfo(
                            stream_url="", error=str(p_exc)[:80]
                        )

            await asyncio.gather(*(_probe_one(ci, ch) for ci, ch in enumerate(match_obj.channels[:12])))
            sel_q = _selected_quality_for(ctx, m_idx, None)
            await _safe_edit_html(
                query.message,
                _format_match_channels_caption(
                    match_obj,
                    rtmp_configured=rtmp_ready,
                    selected_quality_label=sel_q.label if sel_q else "⚡ Mejor disponible",
                ),
                reply_markup=build_match_channels_keyboard(
                    agenda_id,
                    m_idx,
                    match_obj.channels,
                    rtmp_configured=rtmp_ready,
                    probe_badges=_match_probe_badges(ctx, m_idx),
                    quality_badges=_match_quality_badges(ctx, m_idx),
                ),
            )
            return

        if action == "qsel" and len(parts) > 4 and parts[3].isdigit() and parts[4].isdigit():
            m_idx = int(parts[3])
            c_idx = int(parts[4])
            matches = ctx["matches"]
            if m_idx < 0 or m_idx >= len(matches) or c_idx < 0 or c_idx >= len(matches[m_idx].channels):
                await _safe_answer_cb(query, "Canal no disponible.", show_alert=True)
                return
            match_obj = matches[m_idx]
            ch_opt = match_obj.channels[c_idx]
            if ch_opt.is_drm:
                await _safe_answer_cb(query, "Canal protegido con DRM.", show_alert=True)
                return
            await _safe_answer_cb(query, f"Leyendo calidades de {ch_opt.name}...")
            base_u = str(ctx.get("base_url") or DEFAULT_FUTBOL_BASE)
            probes_map = ctx.setdefault("probes", {})
            pinfo: SignalProbeInfo | None = probes_map.get(f"{m_idx}:{c_idx}")
            if pinfo is None:
                try:
                    st_res = await resolve_futbol_stream(
                        ch_opt,
                        match_title=match_obj.title,
                        base_url=base_u,
                        bin_dir=config.bin_dir,
                    )
                    if not st_res.is_drm and st_res.stream_url:
                        pinfo = await probe_futbol_stream_signal(
                            st_res, bin_dir=config.bin_dir, timeout_sec=8.0
                        )
                        probes_map[f"{m_idx}:{c_idx}"] = pinfo
                except Exception as q_exc:
                    logger.warning("No se pudo sondear calidad de %s: %s", ch_opt.name, q_exc)
            q_opts = build_signal_quality_options(pinfo)
            ctx.setdefault("qual_opts", {})[f"{m_idx}:{c_idx}"] = {o.key: o for o in q_opts}
            cur_q = _selected_quality_for(ctx, m_idx, c_idx)
            badge_txt = pinfo.badge() if pinfo else "desconocida"
            mode_txt = (
                "variantes HLS reales del servidor"
                if (pinfo and pinfo.is_master and pinfo.variants)
                else "señal fija — presets de salida"
            )
            await _safe_edit_html(
                query.message,
                f"🎚 <b>Calidad · <code>{html.escape(ch_opt.name)}</code></b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"├ <b>Señal detectada:</b> <code>{html.escape(badge_txt)}</code>\n"
                f"└ <b>Opciones:</b> <i>{mode_txt}</i>",
                reply_markup=build_quality_selector_keyboard(
                    q_opts,
                    selected_key=cur_q.key if cur_q else "auto",
                    select_prefix=f"fut:qset:{agenda_id}:{m_idx}:{c_idx}",
                    back_callback=f"fut:match:{agenda_id}:{m_idx}",
                ),
            )
            return

        if action == "qset" and len(parts) > 5 and parts[3].isdigit() and parts[4].isdigit():
            m_idx = int(parts[3])
            c_idx = int(parts[4])
            q_key = parts[5]
            matches = ctx["matches"]
            if m_idx < 0 or m_idx >= len(matches) or c_idx < 0 or c_idx >= len(matches[m_idx].channels):
                await _safe_answer_cb(query, "Canal no disponible.", show_alert=True)
                return
            opt_map = (ctx.get("qual_opts") or {}).get(f"{m_idx}:{c_idx}") or {}
            chosen = opt_map.get(q_key)
            if chosen is None:
                await _safe_answer_cb(query, "Opción de calidad expirada.", show_alert=True)
                return
            ctx.setdefault("qual_choice", {})[f"{m_idx}:{c_idx}"] = chosen
            ctx.setdefault("match_qual", {})[m_idx] = chosen
            match_obj = matches[m_idx]
            await _safe_answer_cb(query, f"Calidad: {chosen.label}")
            await _safe_edit_html(
                query.message,
                _format_match_channels_caption(
                    match_obj,
                    rtmp_configured=rtmp_ready,
                    selected_quality_label=chosen.label,
                ),
                reply_markup=build_match_channels_keyboard(
                    agenda_id,
                    m_idx,
                    match_obj.channels,
                    rtmp_configured=rtmp_ready,
                    probe_badges=_match_probe_badges(ctx, m_idx),
                    quality_badges=_match_quality_badges(ctx, m_idx),
                ),
            )
            return

        if action == "lqsel":
            if query.from_user.id != config.owner_id:
                await _safe_answer_cb(query, "Solo el dueño puede cambiar la calidad del live.", show_alert=True)
                return
            if not rtmp_manager.is_active() or not live_session.get("stream_url"):
                await _safe_answer_cb(query, "No hay transmisión activa.", show_alert=True)
                return
            pinfo_live: SignalProbeInfo | None = live_session.get("probe")
            if pinfo_live is None:
                try:
                    tmp_st = FutbolLiveStream(
                        channel_name=str(live_session.get("channel_name") or ""),
                        match_title=str(live_session.get("match_title") or ""),
                        page_url=str(live_session.get("base_url") or DEFAULT_FUTBOL_BASE),
                        embed_url=str(live_session.get("base_url") or DEFAULT_FUTBOL_BASE),
                        stream_url=str(live_session["stream_url"]),
                        headers=dict(live_session.get("headers") or {}),
                    )
                    pinfo_live = await probe_futbol_stream_signal(tmp_st, bin_dir=config.bin_dir, timeout_sec=8.0)
                    live_session["probe"] = pinfo_live
                except Exception as exc:
                    logger.warning("No se pudo sondear señal en vivo: %s", exc)
            q_opts = build_signal_quality_options(pinfo_live)
            live_session["live_qual_opts"] = {o.key: o for o in q_opts}
            cur_q = live_session.get("quality_opt")
            await _safe_edit_html(
                query.message,
                f"🎚 <b>Cambiar calidad EN VIVO (sin cortar)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"├ <b>Canal:</b> <code>{html.escape(str(live_session.get('channel_name') or ''))}</code>\n"
                f"└ <b>Señal:</b> <code>{html.escape(pinfo_live.badge() if pinfo_live else 'HLS')}</code>",
                reply_markup=build_quality_selector_keyboard(
                    q_opts,
                    selected_key=cur_q.key if cur_q else "auto",
                    select_prefix=f"fut:lqset:{agenda_id}",
                    back_callback=f"fut:lback:{agenda_id}",
                ),
            )
            await _safe_answer_cb(query)
            return

        if action == "lqset" and len(parts) > 3:
            if query.from_user.id != config.owner_id:
                await _safe_answer_cb(query, "Solo el dueño puede cambiar la calidad del live.", show_alert=True)
                return
            q_key = parts[3]
            chosen = (live_session.get("live_qual_opts") or {}).get(q_key)
            if chosen is None or not live_session.get("stream_url"):
                await _safe_answer_cb(query, "Opción de calidad no disponible.", show_alert=True)
                return
            eff_url, eff_h, eff_lbl = _effective_stream_and_quality(str(live_session["stream_url"]), chosen)
            await _safe_answer_cb(query, f"Cambiando a {eff_lbl}...")
            try:
                st = await rtmp_manager.switch_stream(
                    hls_url=eff_url,
                    headers=dict(live_session.get("headers") or {}),
                    target_height=eff_h,
                    quality_label=eff_lbl,
                )
                live_session["quality_opt"] = chosen
            except Exception as sw_exc:
                st = rtmp_manager.get_status()
                await _safe_answer_cb(query, f"Error cambiando calidad: {str(sw_exc)[:120]}", show_alert=True)
                if st is not None:
                    await _safe_edit_html(
                        query.message,
                        _format_live_status_text(st),
                        reply_markup=_live_kb_for_state(agenda_id, active=st.active),
                    )
                return
            await _safe_edit_html(
                query.message,
                _format_live_status_text(st),
                reply_markup=_live_kb_for_state(agenda_id, active=True),
            )
            return

        if action == "lsrv":
            if query.from_user.id != config.owner_id:
                await _safe_answer_cb(query, "Solo el dueño puede cambiar de servidor.", show_alert=True)
                return
            m_idx = live_session.get("match_idx")
            if m_idx is None or not (0 <= int(m_idx) < len(ctx.get("matches") or [])):
                await _safe_answer_cb(query, "No hay servidores alternativos para este canal.", show_alert=True)
                return
            match_obj = ctx["matches"][int(m_idx)]
            badges = _match_probe_badges(ctx, int(m_idx))
            cur_ch_name = str(live_session.get("channel_name") or "")
            srv_rows: list[list[InlineKeyboardButton]] = []
            for ci, ch in enumerate(match_obj.channels[:12]):
                if ch.is_drm:
                    continue
                mark = "🟢 " if ch.name == cur_ch_name else "📡 "
                b_txt = f" ({badges[ci]})" if ci in badges else ""
                srv_rows.append([
                    InlineKeyboardButton(
                        f"{mark}{ch.name}{b_txt}"[:48],
                        callback_data=f"fut:lsrvgo:{agenda_id}:{ci}",
                    )
                ])
            srv_rows.append([InlineKeyboardButton("⬅️ Volver al live", callback_data=f"fut:lback:{agenda_id}")])
            await _safe_edit_html(
                query.message,
                f"🔀 <b>Cambiar servidor EN VIVO (sin cortar)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"├ <b>Evento:</b> <code>{html.escape(match_obj.title[:60])}</code>\n"
                f"└ <b>Actual:</b> <code>{html.escape(cur_ch_name)}</code>",
                reply_markup=InlineKeyboardMarkup(srv_rows),
            )
            await _safe_answer_cb(query)
            return

        if action == "lsrvgo" and len(parts) > 3 and parts[3].isdigit():
            if query.from_user.id != config.owner_id:
                await _safe_answer_cb(query, "Solo el dueño puede cambiar de servidor.", show_alert=True)
                return
            ci = int(parts[3])
            m_idx = live_session.get("match_idx")
            if m_idx is None or not (0 <= int(m_idx) < len(ctx.get("matches") or [])):
                await _safe_answer_cb(query, "Partido no disponible.", show_alert=True)
                return
            match_chs = ctx["matches"][int(m_idx)].channels
            if ci < 0 or ci >= len(match_chs):
                await _safe_answer_cb(query, "Servidor no disponible.", show_alert=True)
                return
            target_ch = match_chs[ci]
            await _safe_answer_cb(query, f"Cambiando a {target_ch.name}...")
            base_u = str(ctx.get("base_url") or DEFAULT_FUTBOL_BASE)
            try:
                new_res = await resolve_futbol_stream(
                    target_ch,
                    match_title=str(live_session.get("match_title") or target_ch.name),
                    base_url=base_u,
                    bin_dir=config.bin_dir,
                )
                if new_res.is_drm or not new_res.stream_url:
                    raise RuntimeError(new_res.drm_reason or "Canal sin señal HLS válida.")
                cur_q = live_session.get("quality_opt")
                eff_url, eff_h, eff_lbl = _effective_stream_and_quality(new_res.stream_url, cur_q)
                st = await rtmp_manager.switch_stream(
                    hls_url=eff_url,
                    headers=new_res.headers,
                    channel_name=target_ch.name,
                    target_height=eff_h,
                    quality_label=eff_lbl,
                )
                live_session["channel_idx"] = ci
                live_session["channel_name"] = target_ch.name
                live_session["stream_url"] = new_res.stream_url
                live_session["headers"] = dict(new_res.headers or {})
                live_session["probe"] = (ctx.get("probes") or {}).get(f"{int(m_idx)}:{ci}")
            except Exception as sw_exc:
                st = rtmp_manager.get_status()
                await _safe_answer_cb(query, f"No se pudo cambiar: {str(sw_exc)[:120]}", show_alert=True)
                if st is not None:
                    await _safe_edit_html(
                        query.message,
                        _format_live_status_text(st),
                        reply_markup=_live_kb_for_state(agenda_id, active=st.active),
                    )
                return
            await _safe_edit_html(
                query.message,
                _format_live_status_text(st),
                reply_markup=_live_kb_for_state(agenda_id, active=True),
            )
            return

        if action == "lback":
            st = rtmp_manager.get_status()
            if st is not None:
                await _safe_edit_html(
                    query.message,
                    _format_live_status_text(st),
                    reply_markup=_live_kb_for_state(agenda_id, active=st.active),
                )
            await _safe_answer_cb(query)
            return

        if action == "ldvr":
            if not live_session.get("stream_url"):
                await _safe_answer_cb(query, "No hay transmisión activa para grabar.", show_alert=True)
                return
            if live_session.get("dvr_job_id"):
                await _safe_answer_cb(query, "Ya hay un DVR paralelo grabando.")
                return
            try:
                cur_q = live_session.get("quality_opt")
                eff_url, eff_h, _eff_lbl = _effective_stream_and_quality(str(live_session["stream_url"]), cur_q)
                dvr_msg = await query.message.reply_text(
                    "🎥 <b>Iniciando grabación DVR en paralelo...</b>",
                    parse_mode=ParseMode.HTML,
                )
                dvr_id, _pos = await _enqueue_dvr_recording(
                    user_id=query.from_user.id,
                    username=query.from_user.username or "",
                    chat_id=query.message.chat.id,
                    status_message=dvr_msg,
                    match_title=str(live_session.get("match_title") or "Evento"),
                    channel_name=str(live_session.get("channel_name") or "Live"),
                    stream_url=eff_url,
                    headers=dict(live_session.get("headers") or {}),
                    max_height=eff_h,
                )
                live_session["dvr_job_id"] = dvr_id
                rtmp_manager.set_dvr_job_id(dvr_id)
                await _safe_answer_cb(query, f"DVR paralelo iniciado ({dvr_id}).")
            except Exception as exc:
                logger.warning("Error iniciando DVR paralelo: %s", exc)
                await _safe_answer_cb(query, f"No se pudo iniciar DVR: {str(exc)[:100]}", show_alert=True)
                return
            st = rtmp_manager.get_status()
            if st is not None:
                await _safe_edit_html(
                    query.message,
                    _format_live_status_text(st),
                    reply_markup=_live_kb_for_state(agenda_id, active=st.active),
                )
            return

        if action == "ldvrstop":
            dvr_id = str(live_session.get("dvr_job_id") or "")
            if dvr_id and hasattr(queue_mgr, "stop_dvr_job"):
                queue_mgr.stop_dvr_job(dvr_id)
            live_session["dvr_job_id"] = ""
            rtmp_manager.set_dvr_job_id("")
            st = rtmp_manager.get_status()
            if st is not None:
                await _safe_edit_html(
                    query.message,
                    _format_live_status_text(st),
                    reply_markup=_live_kb_for_state(agenda_id, active=st.active),
                )
            await _safe_answer_cb(query, "DVR paralelo detenido; enviando video..." if dvr_id else "Sin DVR paralelo.")
            return

        if action in {"play", "dvr", "livedvr"} and len(parts) > 4 and parts[3].isdigit() and parts[4].isdigit():
            m_idx = int(parts[3])
            c_idx = int(parts[4])
            matches = ctx["matches"]
            if m_idx < 0 or m_idx >= len(matches) or c_idx < 0 or c_idx >= len(matches[m_idx].channels):
                await _safe_answer_cb(query, "Canal no disponible.", show_alert=True)
                return
            match_obj = matches[m_idx]
            ch_opt = match_obj.channels[c_idx]
            mode_val = "livedvr" if action == "livedvr" else ("dvr" if action == "dvr" else "live")
            await _launch_channel_action(
                query,
                agenda_id,
                ctx,
                ch_opt,
                match_obj.title,
                mode=mode_val,
                back_match_idx=m_idx,
                channel_idx=c_idx,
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
                channel_idx=c_idx,
            )
