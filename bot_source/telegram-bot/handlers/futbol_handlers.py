"""Manejadores de Telegram para Fútbol Libre (/futbol) y retransmisión en vivo por RTMP o DVR."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timezone
import html
import inspect
import logging
from pathlib import Path
import secrets
import shutil
import tempfile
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
    MAX_CONCURRENT_RTMP_STREAMS,
    RtmpLiveManager,
    RtmpStreamState,
    mask_stream_key,
    mask_url_credentials,
    sanitize_rtmp_credentials,
)
from handlers.callback_auth import authorize_callback_owner

logger = logging.getLogger("hydrocompress.futbol_handlers")

pending_futbol_agendas: dict[str, dict[str, Any]] = {}
_AGENDA_TTL_SEC = 900.0
_MAX_PENDING_AGENDAS = 40
_MATCHES_PER_PAGE = 7
_CHANNELS_PER_PAGE = 8

_ACTIVE_LIVE_WATCHER: asyncio.Task[None] | None = None
_FAILOVER_COOLDOWN_SEC = 90.0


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


def _format_live_status_text(
    state: RtmpStreamState,
    *,
    active_count: int = 1,
    max_concurrent: int = MAX_CONCURRENT_RTMP_STREAMS,
) -> str:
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
    if state.owner_label or state.dest_label:
        who = html.escape(state.owner_label or f"ID {state.user_id}")
        where = f" · <code>{html.escape(state.dest_label)}</code>" if state.dest_label and state.dest_label != "manual" else ""
        lines.append(f"├ <b>Emisor:</b> <code>{who}</code>{where}")
    if state.active and active_count > 1:
        lines.append(f"├ <b>Directos en servidor:</b> <code>{active_count}/{max_concurrent}</code>")
    if state.reconnects > 0:
        lines.append(f"├ <b>Reconexiones:</b> <code>{state.reconnects}</code>")
    if state.switches > 0 and state.last_switch_note:
        lines.append(f"├ <b>Último cambio:</b> <code>{html.escape(state.last_switch_note)}</code> (#{state.switches})")
    if state.dvr_job_id:
        lines.append(f"├ <b>DVR paralelo:</b> 🔴 Grabando (<code>{html.escape(state.dvr_job_id)}</code>)")
    if state.tg_recording:
        lines.append("├ <b>Grabación TG:</b> 🔴 En curso (Horizontal)")
    elif state.tg_record_note:
        lines.append(f"├ <b>Grabación TG:</b> <code>{html.escape(state.tg_record_note)}</code>")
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
    tg_recording: bool = False,
    stream_id: str = "",
) -> InlineKeyboardMarkup:
    sid_suf = f":{stream_id}" if stream_id else ""
    rows: list[list[InlineKeyboardButton]] = []
    if active and has_live_controls:
        rows.append([
            InlineKeyboardButton("🎚 Calidad", callback_data=f"fut:lqsel:{agenda_id}{sid_suf}"),
            InlineKeyboardButton("🔀 Servidor", callback_data=f"fut:lsrv:{agenda_id}{sid_suf}"),
        ])
        if dvr_active:
            rows.append([InlineKeyboardButton("⏹ Detener DVR paralelo", callback_data=f"fut:ldvrstop:{agenda_id}{sid_suf}")])
        else:
            rows.append([InlineKeyboardButton("🎥 Grabar DVR en paralelo", callback_data=f"fut:ldvr:{agenda_id}{sid_suf}")])
    if active:
        if tg_recording:
            rows.append([InlineKeyboardButton("⏹️ Detener grab. Telegram", callback_data=f"fut:ltgstop:{agenda_id}{sid_suf}")])
        else:
            rows.append([InlineKeyboardButton("⏺️ Grabar en Telegram", callback_data=f"fut:ltgrec:{agenda_id}{sid_suf}")])
        rows.append([InlineKeyboardButton("⏹️ Detener Transmisión Live", callback_data=f"fut:stop:{agenda_id}{sid_suf}")])
    rows.append([InlineKeyboardButton("⚽ Volver a Agenda", callback_data=f"fut:pg:{agenda_id}:0")])
    return InlineKeyboardMarkup(rows)


def _format_agenda_summary(
    matches: list[FutbolMatch],
    *,
    base_url: str,
    page: int = 0,
    live_state: RtmpStreamState | None = None,
    active_states: list[RtmpStreamState] | None = None,
    max_concurrent: int = MAX_CONCURRENT_RTMP_STREAMS,
    rtmp_source_hint: str = "",
    target_tz: str = DEFAULT_FUTBOL_TIMEZONE,
    filter_query: str = "",
    tg_autorecord: bool = False,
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
    if rtmp_source_hint:
        lines.append(f"📡 Tu RTMP: <code>{html.escape(rtmp_source_hint)}</code>")
    lines.append(f"⏺️ Auto-Grabación TG: <b>{'Activada' if tg_autorecord else 'Desactivada'}</b>")
    if filter_query:
        lines.append(f"🔎 Filtro activo: <code>{html.escape(filter_query[:40])}</code>")
    running_list = [s for s in (active_states or []) if s.active]
    if not running_list and live_state and live_state.active:
        running_list = [live_state]
    if len(running_list) == 1:
        st0 = running_list[0]
        who = f" ({html.escape(st0.owner_label)})" if st0.owner_label else ""
        lines.append(
            f"🔴 <b>Live activo (1/{max_concurrent}):</b> <code>{html.escape(st0.match_title[:38])}</code>{who} · {_format_elapsed(st0.started_at)}"
        )
    elif len(running_list) > 1:
        summary_items = ", ".join(
            f"{html.escape(s.match_title[:20])} ({html.escape(s.owner_label or str(s.user_id))})"
            for s in running_list[:3]
        )
        lines.append(
            f"🔴 <b>Directos activos ({len(running_list)}/{max_concurrent}):</b> <code>{summary_items}</code>"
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
    tg_autorecord: bool = False,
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
        InlineKeyboardButton(
            "⏺️ Auto-Grab TG: ON" if tg_autorecord else "⚪ Auto-Grab TG: OFF",
            callback_data=f"fut:tgautorec:{agenda_id}",
        ),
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
    rtmp_hint: str = "",
) -> str:
    t_line = f"├ <b>Horario:</b> <code>{html.escape(match.time_str)}</code>\n" if match.time_str else ""
    if rtmp_configured:
        hint_suffix = f" ({html.escape(rtmp_hint)})" if rtmp_hint else ""
        rtmp_line = f"├ <b>RTMP Telegram:</b> ✅ Listo para transmitir en vivo{hint_suffix}\n"
    else:
        rtmp_line = "├ <b>RTMP Telegram:</b> ⚠️ Sin configurar (usa <code>/futbol rtmp &lt;url&gt; &lt;clave&gt;</code> o graba DVR)\n"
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
    auto_live_metas: dict[str, dict[str, Any]] = {}
    pending_futbol_prompts: dict[int, dict[str, Any]] = {}
    live_sessions: dict[str, dict[str, Any]] = {}
    live_watchers: dict[str, asyncio.Task[None]] = {}
    live_record_collectors: dict[str, asyncio.Task[None]] = {}
    forwarded_saved_msg_ids: set[int] = set()

    def _can_control_live(sess: dict[str, Any] | None, uid: int) -> bool:
        if uid == config.owner_id:
            return True
        if not sess:
            return False
        return int(sess.get("user_id") or 0) == int(uid)

    def _pick_live_session(stream_id: str | None = None, uid: int = 0) -> tuple[str, dict[str, Any] | None]:
        if stream_id and stream_id in live_sessions:
            return stream_id, live_sessions[stream_id]
        st_match = (
            rtmp_manager.get_status(stream_id, user_id=uid if (not stream_id and uid and uid != config.owner_id) else None)
            if hasattr(rtmp_manager, "get_status")
            else None
        )
        if st_match is not None and st_match.stream_id in live_sessions:
            return st_match.stream_id, live_sessions[st_match.stream_id]
        for sid, sdict in reversed(list(live_sessions.items())):
            if uid and int(sdict.get("user_id") or 0) == int(uid):
                return sid, sdict
        if uid == config.owner_id and live_sessions:
            sid, sdict = next(reversed(list(live_sessions.items())))
            return sid, sdict
        if st_match is not None and getattr(st_match, "active", False):
            fallback_sess = {
                "user_id": getattr(st_match, "user_id", 0) or config.owner_id,
                "match_title": getattr(st_match, "match_title", "Transmisión en Vivo"),
                "channel_name": getattr(st_match, "channel_name", "Live"),
                "stream_id": st_match.stream_id,
            }
            live_sessions[st_match.stream_id] = fallback_sess
            return st_match.stream_id, fallback_sess
        return "", None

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

    async def _get_user_personal_rtmp(uid: int) -> tuple[str, str]:
        if hasattr(db, "get_user_futbol_rtmp"):
            try:
                u, k = await db.get_user_futbol_rtmp(uid)
                return (u or "").strip(), (k or "").strip()
            except Exception as exc:
                logger.debug("No se pudo leer RTMP personal de usuario %s: %s", uid, exc)
        return "", ""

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

    async def _get_tg_autorecord() -> bool:
        try:
            raw_v = (await db.get_setting("futbol_tg_autorecord", "0")).strip().lower()
            return raw_v in {"1", "true", "on", "si", "sí"}
        except Exception as exc:
            logger.warning("No se pudo leer futbol_tg_autorecord: %s", exc)
            return False

    async def _resolve_auto_rtmp_channel(uid: int) -> tuple[int, str]:
        if (
            user_session is None
            or not getattr(user_session, "is_connected", False)
            or getattr(user_session, "client", None) is None
        ):
            return 0, ""
        is_owner = int(uid) == int(config.owner_id)
        default_cid = _safe_default_channel_id() if is_owner else 0
        cid = 0
        title = ""
        if is_owner and hasattr(db, "get_effective_output_channel"):
            try:
                eff_cid, eff_title = await db.get_effective_output_channel(uid, default_cid)
                cid = int(eff_cid or 0)
                title = str(eff_title or "")
            except Exception as exc:
                logger.warning("Error consultando /canal para auto-live: %s", exc)
                cid = 0
        elif not is_owner and hasattr(db, "get_output_channel"):
            try:
                eff_cid, eff_title = await db.get_output_channel(uid)
                cid = int(eff_cid or 0)
                title = str(eff_title or "")
            except Exception as exc:
                logger.warning("Error consultando /canal personal para auto-live: %s", exc)
                cid = 0
        if not cid and is_owner:
            cid = default_cid
            raw_title = getattr(config, "default_output_channel_title", "")
            title = raw_title if isinstance(raw_title, str) else ""
        if cid == 0 or cid == uid:
            return 0, ""
        return int(cid), (title or str(cid))

    async def _is_rtmp_ready(uid: int) -> bool:
        p_u, p_k = await _get_user_personal_rtmp(uid)
        if p_u and p_k:
            return True
        auto_cid, _ = await _resolve_auto_rtmp_channel(uid)
        if auto_cid != 0:
            return True
        rtmp_u, rtmp_k = await _get_rtmp_config()
        return bool(rtmp_u and rtmp_k)

    async def _rtmp_source_hint(uid: int) -> str:
        p_u, p_k = await _get_user_personal_rtmp(uid)
        if p_u and p_k:
            return f"Tu grupo/canal ({mask_stream_key(p_k)})"
        auto_cid, ch_title = await _resolve_auto_rtmp_channel(uid)
        if auto_cid:
            return f"Auto-Live · {ch_title[:24]}"
        g_u, g_k = await _get_rtmp_config()
        if g_u and g_k:
            return f"RTMP global ({mask_stream_key(g_k)})"
        return "Sin configurar (/futbol rtmp)"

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

    async def _ensure_auto_rtmp_credentials(
        uid: int,
        match_title: str,
        *,
        meta_key: str = "",
    ) -> tuple[str, str, str, int, str]:
        """Devuelve `(rtmp_url, rtmp_key, destino_label, chat_id, username)` por usuario con respaldo global."""
        is_owner = int(uid) == int(config.owner_id)
        mkey = meta_key or str(uid)

        # Para usuarios no dueños, priorizar su RTMP personal configurado vía /futbol rtmp
        if not is_owner:
            p_u, p_k = await _get_user_personal_rtmp(uid)
            if p_u and p_k:
                auto_live_metas[mkey] = {"chat_id": 0, "auto_created": False, "username": "", "user_id": uid}
                return p_u, p_k, "RTMP personal", 0, ""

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

                auto_live_metas[mkey] = {
                    "chat_id": auto_cid,
                    "auto_created": True,
                    "username": chat_username,
                    "user_id": uid,
                }
                return clean_u, clean_k, ch_title, auto_cid, chat_username

        if is_owner:
            p_u, p_k = await _get_user_personal_rtmp(uid)
            if p_u and p_k:
                auto_live_metas[mkey] = {"chat_id": 0, "auto_created": False, "username": "", "user_id": uid}
                return p_u, p_k, "RTMP personal", 0, ""

        rtmp_u, rtmp_k = await _get_rtmp_config()
        if rtmp_u and rtmp_k:
            auto_live_metas[mkey] = {"chat_id": 0, "auto_created": False, "username": "", "user_id": uid}
            return rtmp_u, rtmp_k, ("manual" if is_owner else "RTMP global"), 0, ""

        return "", "", "", 0, ""

    async def _discard_auto_groupcall(meta_key: str) -> None:
        meta = auto_live_metas.pop(meta_key, None)
        if not meta or not meta.get("auto_created") or not meta.get("chat_id"):
            return
        cid = int(meta["chat_id"])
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

    async def _resolve_live_call_target(
        uid: int,
        sess: dict[str, Any] | None,
    ) -> tuple[Any, Any, int, int, str]:
        """Valida /login, resuelve el canal/chat del directo y devuelve `(u_client, call_obj, live_cid, delivery_cid, username)`."""
        u_client = getattr(user_session, "client", None)
        if not getattr(user_session, "is_connected", False) or u_client is None:
            raise RuntimeError(
                "No hay cuenta vinculada con /login. Conecta una cuenta administradora en /login para grabar en Telegram."
            )

        mkey = str((sess or {}).get("auto_meta_key") or f"u:{uid}")
        meta = auto_live_metas.get(mkey) or {}
        live_cid = int((sess or {}).get("live_chat_id") or meta.get("chat_id") or 0)
        live_username = str((sess or {}).get("live_username") or meta.get("username") or "").strip()

        resolved_cid, _resolved_title = await _resolve_auto_rtmp_channel(uid)
        if not live_cid:
            live_cid = resolved_cid
        if not live_cid:
            raise RuntimeError(
                "No hay un canal identificable para esta transmisión RTMP. Configura /canal y usa Auto-Live con /login."
            )

        delivery_cid = int((sess or {}).get("tg_delivery_chat_id") or resolved_cid or live_cid)
        from hydrogram import raw  # type: ignore

        try:
            peer = await u_client.resolve_peer(live_cid)
        except Exception as peer_exc:
            raise RuntimeError(_explain_groupcall_error(peer_exc)) from peer_exc

        call_obj = None
        try:
            full = await u_client.invoke(raw.functions.channels.GetFullChannel(channel=peer))
            call_obj = getattr(getattr(full, "full_chat", None), "call", None)
        except Exception as ch_exc:
            try:
                basic_id = abs(int(live_cid))
                full_b = await u_client.invoke(raw.functions.messages.GetFullChat(chat_id=basic_id))
                call_obj = getattr(getattr(full_b, "full_chat", None), "call", None)
            except Exception as grp_exc:
                logger.warning("Fallo consultando videochat activo en %s (%s / %s)", live_cid, ch_exc, grp_exc)
                raise RuntimeError(_explain_groupcall_error(ch_exc)) from grp_exc

        if call_obj is None:
            raise RuntimeError("No hay una transmisión RTMP/videochat activa en Telegram en este canal.")
        return u_client, call_obj, live_cid, delivery_cid, live_username

    def _msg_unix_ts(msg: Any) -> float:
        raw_d = getattr(msg, "date", None)
        if raw_d is None:
            return 0.0
        if isinstance(raw_d, (int, float)):
            return float(raw_d)
        if hasattr(raw_d, "timestamp"):
            try:
                if getattr(raw_d, "tzinfo", None) is None:
                    return float(raw_d.replace(tzinfo=timezone.utc).timestamp())
                return float(raw_d.timestamp())
            except Exception:
                return 0.0
        return 0.0

    def _build_delivered_msg_link(chat_id: int, username: str, msg_id: int) -> str:
        if not msg_id:
            return ""
        clean_u = (username or "").strip().lstrip("@")
        if clean_u:
            return f"https://t.me/{clean_u}/{msg_id}"
        cid_s = str(int(chat_id))
        if cid_s.startswith("-100") and len(cid_s) > 4:
            return f"https://t.me/c/{cid_s[4:]}/{msg_id}"
        return ""

    async def _get_latest_saved_msg_id(u_client: Any) -> int:
        if not hasattr(u_client, "get_chat_history"):
            return 0
        try:
            async for item in u_client.get_chat_history("me", limit=1):
                return int(getattr(item, "id", 0) or 0)
        except Exception as exc:
            logger.warning("No se pudo inspeccionar Mensajes Guardados antes de grabar: %s", exc)
        return 0

    async def _start_tg_cloud_record(
        uid: int,
        stream_id: str,
        sess: dict[str, Any],
    ) -> None:
        if sess.get("tg_record_active"):
            return
        u_client, call_obj, live_cid, delivery_cid, live_username = await _resolve_live_call_target(uid, sess)
        from hydrogram import raw  # type: ignore

        started_ts = int(time.time())
        baseline_id = await _get_latest_saved_msg_id(u_client)
        rec_title = str(sess.get("match_title") or "Transmisión en Vivo").strip()[:128] or "Transmisión en Vivo"

        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                await u_client.invoke(
                    raw.functions.phone.ToggleGroupCallRecord(
                        call=call_obj,
                        start=True,
                        video=True,
                        video_portrait=False,
                        title=rec_title,
                    )
                )
                last_exc = None
                break
            except Exception as rec_exc:
                up = str(rec_exc).upper()
                if "GROUPCALL_NOT_MODIFIED" in up:
                    last_exc = None
                    break
                if any(tok in up for tok in ("VIDEO_WAIT", "NOT_READY", "NO_STREAM", "WAIT")) and attempt < 2:
                    last_exc = rec_exc
                    await asyncio.sleep(2.5)
                    continue
                last_exc = rec_exc
                break

        if last_exc is not None:
            logger.warning("No se pudo iniciar grabación nativa TG en %s: %s", live_cid, last_exc)
            raise RuntimeError(_explain_groupcall_error(last_exc)) from last_exc

        sess["tg_record_active"] = True
        sess["tg_record_started_at"] = started_ts
        sess["tg_record_baseline_id"] = baseline_id
        sess["live_chat_id"] = live_cid
        sess["live_username"] = live_username
        sess["tg_delivery_chat_id"] = delivery_cid
        if hasattr(rtmp_manager, "set_tg_recording"):
            rtmp_manager.set_tg_recording(True, "🔴 En curso (Horizontal)", stream_id=stream_id)

    async def _collect_and_forward_tg_recording(
        *,
        u_client: Any,
        stream_id: str,
        started_ts: int,
        baseline_id: int,
        delivery_chat_id: int,
        control_chat_id: int,
        match_title: str,
        channel_name: str,
        live_username: str,
    ) -> None:
        delays = (2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 15.0, 15.0, 20.0, 20.0, 25.0, 30.0, 30.0, 35.0)
        found_msg: Any = None
        try:
            for wait_s in delays:
                await asyncio.sleep(wait_s)
                if not hasattr(u_client, "get_chat_history"):
                    break
                try:
                    candidates: list[Any] = []
                    async for msg in u_client.get_chat_history("me", limit=10):
                        msg_id = int(getattr(msg, "id", 0) or 0)
                        if msg_id <= 0 or msg_id in forwarded_saved_msg_ids:
                            continue
                        if not (getattr(msg, "video", None) or getattr(msg, "document", None)):
                            continue
                        msg_ts = _msg_unix_ts(msg)
                        if (baseline_id > 0 and msg_id > baseline_id) or (msg_ts > 0 and msg_ts >= (started_ts - 15)):
                            candidates.append(msg)
                    if candidates:
                        candidates.sort(key=lambda m: int(getattr(m, "id", 0) or 0), reverse=True)
                        found_msg = candidates[0]
                        break
                except Exception as hist_exc:
                    logger.warning("Error consultando Mensajes Guardados para grabación TG (%s): %s", stream_id, hist_exc)

            if found_msg is None:
                if hasattr(rtmp_manager, "set_tg_recording"):
                    rtmp_manager.set_tg_recording(False, "Guardada en /login (esperando archivo)", stream_id=stream_id)
                if control_chat_id:
                    with contextlib.suppress(Exception):
                        await app.send_message(
                            control_chat_id,
                            "⏳ <b>Grabación nativa de Telegram detenida</b>\n"
                            f"├ <b>Evento:</b> <code>{html.escape(match_title)}</code>\n"
                            "└ Telegram sigue procesando el video o lo dejó en <b>Mensajes Guardados</b> de tu cuenta <code>/login</code>.",
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
                return

            found_id = int(getattr(found_msg, "id", 0) or 0)
            forwarded_saved_msg_ids.add(found_id)
            target_cid = int(delivery_chat_id or control_chat_id or 0)
            cap_html = (
                "🎥 <b>Grabación del Directo (Horizontal)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"⚽ <b>Partido:</b> {html.escape(match_title)}\n"
                f"📡 <b>Señal:</b> <code>{html.escape(channel_name)}</code>"
            )
            sent_msg: Any = None
            dest_used = target_cid

            async def _deliver_to(dest_chat: int) -> Any:
                if hasattr(u_client, "copy_message"):
                    try:
                        return await u_client.copy_message(
                            chat_id=dest_chat,
                            from_chat_id="me",
                            message_id=found_id,
                            caption=cap_html,
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception as copy_exc:
                        logger.warning("copy_message desde Mensajes Guardados hacia %s falló (%s); intentando reenvío vía bot.", dest_chat, copy_exc)
                if hasattr(u_client, "download_media"):
                    tmp_dir = Path(tempfile.mkdtemp(prefix="tg_rec_"))
                    try:
                        local_f = await u_client.download_media(found_msg, file_name=str(tmp_dir / "grabacion_live.mp4"))
                        if local_f and Path(local_f).is_file():
                            return await app.send_video(
                                dest_chat,
                                video=str(local_f),
                                caption=cap_html,
                                parse_mode=ParseMode.HTML,
                                supports_streaming=True,
                            )
                    finally:
                        await asyncio.to_thread(shutil.rmtree, tmp_dir, True)
                return None

            if target_cid:
                sent_msg = await _deliver_to(target_cid)
            if sent_msg is None and control_chat_id and control_chat_id != target_cid:
                dest_used = control_chat_id
                sent_msg = await _deliver_to(control_chat_id)

            if sent_msg is not None:
                if hasattr(rtmp_manager, "set_tg_recording"):
                    rtmp_manager.set_tg_recording(False, "Entregado al canal ✅", stream_id=stream_id)
                sent_id = int(getattr(sent_msg, "id", 0) or 0)
                link_u = _build_delivered_msg_link(dest_used, live_username if dest_used == delivery_chat_id else "", sent_id)
                if control_chat_id:
                    notice = (
                        "✅ <b>Grabación nativa de Telegram entregada</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"├ <b>Evento:</b> <code>{html.escape(match_title)}</code>\n"
                        f"└ <b>Destino:</b> <code>{dest_used}</code>"
                    )
                    if link_u:
                        notice += f"\n👉 <a href=\"{html.escape(link_u)}\">Ver video publicado</a>"
                    with contextlib.suppress(Exception):
                        await app.send_message(
                            control_chat_id,
                            notice,
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
            else:
                if hasattr(rtmp_manager, "set_tg_recording"):
                    rtmp_manager.set_tg_recording(False, "Solo en Mensajes Guardados", stream_id=stream_id)
                if control_chat_id:
                    with contextlib.suppress(Exception):
                        await app.send_message(
                            control_chat_id,
                            "⚠️ <b>Telegram generó la grabación en Mensajes Guardados</b>, "
                            "pero no se pudo copiar automáticamente al canal destino. Revisa los permisos de publicación de <code>/login</code> o el bot.",
                            parse_mode=ParseMode.HTML,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Recolector de grabación TG falló (%s): %s", stream_id, exc)

    async def _stop_tg_cloud_record(
        uid: int,
        stream_id: str,
        sess: dict[str, Any] | None,
        *,
        spawn_collector: bool = True,
    ) -> bool:
        if not sess or not sess.get("tg_record_active"):
            return False
        started_ts = int(sess.get("tg_record_started_at") or time.time())
        baseline_id = int(sess.get("tg_record_baseline_id") or 0)
        delivery_cid = int(sess.get("tg_delivery_chat_id") or sess.get("live_chat_id") or 0)
        control_cid = int(sess.get("chat_id") or 0)
        match_title = str(sess.get("match_title") or "Transmisión en Vivo")
        channel_name = str(sess.get("channel_name") or "Live")
        live_username = str(sess.get("live_username") or "")

        u_client, call_obj, live_cid, delivery_resolved, resolved_uname = await _resolve_live_call_target(uid, sess)
        delivery_cid = delivery_cid or delivery_resolved or live_cid
        live_username = live_username or resolved_uname
        from hydrogram import raw  # type: ignore

        try:
            await u_client.invoke(
                raw.functions.phone.ToggleGroupCallRecord(
                    call=call_obj,
                    start=False,
                    video=True,
                    video_portrait=False,
                )
            )
        except Exception as stop_exc:
            if "GROUPCALL_NOT_MODIFIED" not in str(stop_exc).upper():
                logger.warning("Error deteniendo grabación nativa TG en %s: %s", live_cid, stop_exc)
                raise RuntimeError(_explain_groupcall_error(stop_exc)) from stop_exc

        sess["tg_record_active"] = False
        if hasattr(rtmp_manager, "set_tg_recording"):
            rtmp_manager.set_tg_recording(False, "Procesando en Telegram...", stream_id=stream_id)

        if spawn_collector:
            prev_t = live_record_collectors.pop(stream_id, None)
            if prev_t is not None and not prev_t.done():
                prev_t.cancel()
            task = asyncio.create_task(
                _collect_and_forward_tg_recording(
                    u_client=u_client,
                    stream_id=stream_id,
                    started_ts=started_ts,
                    baseline_id=baseline_id,
                    delivery_chat_id=delivery_cid,
                    control_chat_id=control_cid,
                    match_title=match_title,
                    channel_name=channel_name,
                    live_username=live_username,
                )
            )
            live_record_collectors[stream_id] = task
        return True

    async def _stop_live_and_cleanup(stream_id: str | None = None, *, user_id: int | None = None) -> bool:
        async def _safe_stop_tg_for_session(sid_k: str, sess_obj: dict[str, Any] | None) -> None:
            if not sess_obj or not sess_obj.get("tg_record_active"):
                return
            try:
                owner_uid = int(sess_obj.get("user_id") or config.owner_id)
                stopped_rec = await _stop_tg_cloud_record(owner_uid, sid_k, sess_obj, spawn_collector=True)
                if stopped_rec:
                    await asyncio.sleep(1.0)
            except Exception as tg_stop_exc:
                logger.warning("No se pudo cerrar grabación TG previa al cierre RTMP (%s): %s", sid_k, tg_stop_exc)

        if stream_id:
            s_obj = live_sessions.get(stream_id)
            await _safe_stop_tg_for_session(stream_id, s_obj)
            stopped = await rtmp_manager.stop(stream_id)
            mkey = str((s_obj or {}).get("auto_meta_key") or stream_id)
            await _discard_auto_groupcall(mkey)
            w = live_watchers.pop(stream_id, None)
            if w is not None and not w.done():
                w.cancel()
            return stopped
        if user_id is not None:
            for sid, sdict in list(live_sessions.items()):
                if int(sdict.get("user_id") or 0) == int(user_id):
                    await _safe_stop_tg_for_session(sid, sdict)
            stopped = await rtmp_manager.stop(user_id=user_id)
            for mk, mv in list(auto_live_metas.items()):
                if int(mv.get("user_id") or 0) == int(user_id) or mk == str(user_id):
                    await _discard_auto_groupcall(mk)
            for sid, sdict in list(live_sessions.items()):
                if int(sdict.get("user_id") or 0) == int(user_id):
                    w = live_watchers.pop(sid, None)
                    if w is not None and not w.done():
                        w.cancel()
            return stopped
        for sid, sdict in list(live_sessions.items()):
            await _safe_stop_tg_for_session(sid, sdict)
        stopped = await rtmp_manager.stop()
        for mk in list(auto_live_metas.keys()):
            await _discard_auto_groupcall(mk)
        for sid, w in list(live_watchers.items()):
            live_watchers.pop(sid, None)
            if w is not None and not w.done():
                w.cancel()
        return stopped

    def _build_circular_failover_cb(
        *,
        candidates: list[FutbolChannelOption],
        match_chs: list[FutbolChannelOption],
        match_title: str,
        base_url: str,
        target_height: int | None,
        quality_label: str,
        session_holder: dict[str, Any],
    ) -> Any:
        cooldown_until: dict[str, float] = {}

        async def _rotate_failover(failed_ch_name: str, _reason: str) -> dict[str, Any] | None:
            nonlocal candidates
            now = time.monotonic()
            if failed_ch_name:
                cooldown_until[failed_ch_name] = now + _FAILOVER_COOLDOWN_SEC
            avail = [c for c in candidates if not c.is_drm]
            if not avail:
                return None

            # Ordenar circularmente empezando después del canal recién caído
            start_idx = 0
            for idx, ch in enumerate(avail):
                if ch.name == failed_ch_name:
                    start_idx = (idx + 1) % len(avail)
                    break
            ordered = avail[start_idx:] + avail[:start_idx]

            # Ronda 1: probar servidores que no estén en cooldown; Ronda 2: limpiar cooldowns para re-extraer tokens frescos
            passes = [
                [c for c in ordered if now >= cooldown_until.get(c.name, 0.0)],
            ]
            # Siempre agregar ronda completa al final si todos estaban en cooldown o por si el actual renovó token
            if len(passes[0]) < len(ordered):
                passes.append(ordered)

            for round_idx, group in enumerate(passes):
                if round_idx == 1:
                    cooldown_until.clear()
                for alt_ch in group:
                    try:
                        alt_stream = await resolve_futbol_stream(
                            alt_ch,
                            match_title=match_title,
                            base_url=base_url,
                            bin_dir=config.bin_dir,
                        )
                        if alt_stream.is_drm or not alt_stream.stream_url:
                            cooldown_until[alt_ch.name] = time.monotonic() + _FAILOVER_COOLDOWN_SEC
                            continue
                        ci = match_chs.index(alt_ch) if alt_ch in match_chs else session_holder.get("channel_idx")
                        session_holder["channel_idx"] = ci
                        session_holder["channel_name"] = alt_ch.name
                        session_holder["stream_url"] = alt_stream.stream_url
                        session_holder["headers"] = dict(alt_stream.headers or {})
                        return {
                            "channel_name": alt_ch.name,
                            "hls_url": alt_stream.stream_url,
                            "headers": dict(alt_stream.headers or {}),
                            "target_height": target_height,
                            "quality_label": quality_label,
                        }
                    except Exception as exc:
                        logger.warning("Auto-failover circular no pudo resolver %s: %s", alt_ch.name, exc)
                        cooldown_until[alt_ch.name] = time.monotonic() + _FAILOVER_COOLDOWN_SEC
            return None

        return _rotate_failover

    def _live_kb_for_state(agenda_id: str, active: bool, stream_id: str = "") -> InlineKeyboardMarkup:
        sess = live_sessions.get(stream_id) if stream_id else _pick_live_session(None)[1]
        return build_futbol_live_keyboard(
            agenda_id,
            active=active,
            has_live_controls=bool(active and sess and sess.get("stream_url")),
            dvr_active=bool(sess and sess.get("dvr_job_id")),
            tg_recording=bool(sess and sess.get("tg_record_active")),
            stream_id=stream_id,
        )

    def _max_rtmp_slots() -> int:
        return int(getattr(rtmp_manager, "max_concurrent", MAX_CONCURRENT_RTMP_STREAMS) or MAX_CONCURRENT_RTMP_STREAMS)

    def _active_rtmp_count() -> int:
        if hasattr(rtmp_manager, "active_count"):
            return int(rtmp_manager.active_count())
        return 1 if rtmp_manager.is_active() else 0

    def _list_active_rtmp_states() -> list[RtmpStreamState]:
        if hasattr(rtmp_manager, "list_active_states"):
            return list(rtmp_manager.list_active_states())
        st = rtmp_manager.get_status()
        return [st] if (st is not None and st.active) else []

    def _spawn_live_watcher(panel_msg: Message, agenda_id: str, stream_id: str = "") -> None:
        global _ACTIVE_LIVE_WATCHER
        wkey = stream_id or "__default__"
        prev = live_watchers.pop(wkey, None)
        if prev is not None and not prev.done():
            prev.cancel()

        async def _loop() -> None:
            try:
                while (rtmp_manager.is_active(stream_id) if stream_id else rtmp_manager.is_active()):
                    await asyncio.sleep(15.0)
                    st = rtmp_manager.get_status(stream_id) if stream_id else rtmp_manager.get_status()
                    if st is None:
                        break
                    await _safe_edit_html(
                        panel_msg,
                        _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                        reply_markup=_live_kb_for_state(agenda_id, active=st.active, stream_id=st.stream_id),
                    )
                    if not st.active:
                        break
                st_end = rtmp_manager.get_status(stream_id) if stream_id else rtmp_manager.get_status()
                if st_end is not None and not st_end.active:
                    await _safe_edit_html(
                        panel_msg,
                        _format_live_status_text(st_end, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                        reply_markup=_live_kb_for_state(agenda_id, active=False, stream_id=st_end.stream_id),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Actualizador panel live /futbol detenido: %s", exc)

        task = asyncio.create_task(_loop())
        live_watchers[wkey] = task
        _ACTIVE_LIVE_WATCHER = task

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
            enabled_count = sum(1 for fav in favs if fav.enabled)
            lines.extend([
                f"📌 <b>FAVORITOS · {len(favs)}</b>",
                f"🟢 Activos: <b>{enabled_count}</b>  ·  ⏸ Pausados: <b>{len(favs) - enabled_count}</b>",
                "━━━━━━━━━━━━━━━━━━━━",
            ])
            for f in favs[:10]:
                state_ic = "🟢" if f.enabled else "⏸"
                act_lbl = ACTION_LABELS.get(f.action, f.action)
                lines.append(
                    f"{state_ic} <b>{html.escape(f.keyword)}</b>\n"
                    f"   └ <code>{f.lead_minutes} min</code> · <code>{html.escape(act_lbl)}</code>"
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
            status_counts = {
                key: sum(1 for schedule in scheds if schedule.status == key)
                for key in st_icons
            }
            lines.extend([
                f"📋 <b>RESUMEN · {len(scheds)}</b>",
                f"⏳ Pendientes: <b>{status_counts['pending']}</b>  ·  🔔 Avisados: <b>{status_counts['reminded']}</b>",
                f"▶️ En curso: <b>{status_counts['running']}</b>  ·  ⚠️ Conflictos: <b>{status_counts['skipped_conflict']}</b>",
                f"❌ Fallidos: <b>{status_counts['failed']}</b>",
                "━━━━━━━━━━━━━━━━━━━━",
                "🗓 <b>PRÓXIMOS EVENTOS</b>",
            ])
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

        sess_holder: dict[str, Any] = {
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
            "auto_meta_key": f"sched:{sched.schedule_id}",
        }
        _sched_failover = _build_circular_failover_cb(
            candidates=candidates,
            match_chs=match_obj.channels,
            match_title=match_obj.title,
            base_url=base_u,
            target_height=eff_h,
            quality_label=eff_lbl,
            session_holder=sess_holder,
        )

        rtmp_u, rtmp_k, dest_label, target_chat_id, target_username = await _ensure_auto_rtmp_credentials(
            sched.user_id, match_obj.title, meta_key=sess_holder["auto_meta_key"]
        )
        if not rtmp_u or not rtmp_k:
            return False, "No hay destino RTMP configurado ni canal conectado en /canal + /login."

        start_kwargs: dict[str, Any] = {
            "match_title": match_obj.title,
            "channel_name": selected_ch.name,
            "hls_url": live_stream.stream_url,
            "rtmp_url": rtmp_u,
            "stream_key": rtmp_k,
            "headers": live_stream.headers,
            "target_height": eff_h,
            "quality_label": eff_lbl,
            "failover_cb": _sched_failover,
        }
        if "user_id" in inspect.signature(rtmp_manager.start_stream).parameters:
            start_kwargs.update({
                "user_id": int(sched.user_id),
                "owner_label": "Programado",
                "dest_label": dest_label,
            })
        state = await rtmp_manager.start_stream(**start_kwargs)
        sess_holder["live_chat_id"] = int(target_chat_id or 0)
        sess_holder["live_username"] = str(target_username or "")
        sess_holder["tg_delivery_chat_id"] = int(target_chat_id or 0)
        live_sessions[state.stream_id] = sess_holder
        dvr_note = ""
        if action == "livedvr":
            async def _sched_dvr_refresh() -> tuple[str, dict[str, str]] | None:
                res_fb = await _sched_failover(str(sess_holder.get("channel_name") or ""), "dvr_refresh")
                if res_fb and res_fb.get("hls_url"):
                    return str(res_fb["hls_url"]), dict(res_fb.get("headers") or {})
                return None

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
                    refresh_url_cb=_sched_dvr_refresh,
                )
                sess_holder["dvr_job_id"] = dvr_id
                try:
                    rtmp_manager.set_dvr_job_id(dvr_id, stream_id=state.stream_id)
                except TypeError:
                    rtmp_manager.set_dvr_job_id(dvr_id)
                dvr_note = f" + DVR ({dvr_id})"
            except Exception as dvr_exc:
                logger.warning("No se pudo iniciar DVR paralelo programado: %s", dvr_exc)
        if await _get_tg_autorecord():
            try:
                await asyncio.sleep(1.5)
                await _start_tg_cloud_record(sched.user_id, state.stream_id, sess_holder)
                dvr_note += " + Grabación TG"
            except Exception as tg_rec_exc:
                logger.warning("Auto-Grabación TG falló en directo programado (%s): %s", state.stream_id, tg_rec_exc)
                if hasattr(rtmp_manager, "set_tg_recording"):
                    rtmp_manager.set_tg_recording(False, "⚠️ Auto-Grab falló", stream_id=state.stream_id)
                with contextlib.suppress(Exception):
                    await app.send_message(
                        sched.chat_id,
                        f"⚠️ <b>No se pudo iniciar Auto-Grabación en Telegram</b>\n└ <code>{html.escape(str(tg_rec_exc)[:220])}</code>",
                        parse_mode=ParseMode.HTML,
                    )
        if target_chat_id:
            await _announce_live_in_channel(target_chat_id, match_obj.title, selected_ch.name, target_username)
        await _safe_edit_html(
            status_msg,
            _format_live_status_text(state, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
            reply_markup=_live_kb_for_state("", active=True, stream_id=state.stream_id),
        )
        _spawn_live_watcher(status_msg, "", state.stream_id)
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
            tg_auto = await _get_tg_autorecord()
            txt = _format_agenda_summary(
                matches,
                base_url=active_base,
                page=0,
                live_state=st,
                active_states=_list_active_rtmp_states(),
                max_concurrent=_max_rtmp_slots(),
                rtmp_source_hint=await _rtmp_source_hint(uid),
                target_tz=target_tz,
                filter_query=filter_query[:50],
                tg_autorecord=tg_auto,
            )
            kb = build_futbol_agenda_keyboard(
                agenda_id,
                matches,
                page=0,
                live_active=rtmp_manager.is_active(),
                filter_query=filter_query[:50],
                tg_autorecord=tg_auto,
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
            uid = message.from_user.id
            is_owner = uid == config.owner_id
            arg = parts[2].strip() if len(parts) > 2 else ""
            if is_owner:
                if arg.lower() in {"all", "todos"}:
                    stopped = await _stop_live_and_cleanup()
                elif arg:
                    stopped = await _stop_live_and_cleanup(stream_id=arg)
                else:
                    own_st = rtmp_manager.get_session_for_user(uid) if hasattr(rtmp_manager, "get_session_for_user") else None
                    active_list = _list_active_rtmp_states()
                    if own_st is not None:
                        stopped = await _stop_live_and_cleanup(stream_id=own_st.stream_id)
                    elif len(active_list) <= 1:
                        stopped = await _stop_live_and_cleanup()
                    else:
                        lines = ["🛑 <b>Directos RTMP activos</b>", "━━━━━━━━━━━━━━━━━━━━"]
                        for s_item in active_list:
                            lines.append(
                                f"├ <code>{html.escape(s_item.stream_id)}</code> · <b>{html.escape(s_item.match_title[:36])}</b> "
                                f"({html.escape(s_item.owner_label or str(s_item.user_id))})"
                            )
                        lines.append("\nUsa <code>/futbol stop &lt;id&gt;</code> o <code>/futbol stop all</code>.")
                        await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
                        return
            else:
                stopped = await _stop_live_and_cleanup(user_id=uid)
            await message.reply_text(
                "⏹️ <b>Transmisión RTMP detenida limpiamente.</b>" if stopped else "ℹ️ No tenías ninguna transmisión RTMP activa.",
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
                    f"🟢 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"🌐 <b>DOMINIO ACTUAL</b>\n"
                    f"<code>{html.escape(cur)}</code>\n\n"
                    "⚙️ <b>CAMBIAR DOMINIO</b>\n"
                    "<code>/futbol dominio https://nuevo-dominio</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            try:
                norm_dom = normalize_futbol_domain(parts[2])
            except ValueError as exc:
                await message.reply_text(
                    f"🔴 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"⚠️ <b>DOMINIO NO VÁLIDO</b>\n"
                    f"<code>{html.escape(str(exc))}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            await db.set_setting("futbol_domain", norm_dom)
            await message.reply_text(
                f"🟢 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🌐 <b>DOMINIO ACTUALIZADO</b>\n"
                f"<code>{html.escape(norm_dom)}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        if sub == "rtmp":
            uid = message.from_user.id
            is_owner = uid == config.owner_id
            with contextlib.suppress(Exception):
                await message.delete()
            if len(parts) >= 3 and parts[2].lower() in {"off", "clear", "borrar"}:
                if is_owner:
                    await db.set_setting("futbol_rtmp_url", "")
                    await db.set_setting("futbol_rtmp_key", "")
                if hasattr(db, "clear_user_futbol_rtmp"):
                    await db.clear_user_futbol_rtmp(uid)
                await message.reply_text(
                    (
                        "🟢 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "🗑️ <b>CONFIGURACIÓN RTMP ELIMINADA</b>\n"
                        "La configuración global fue borrada."
                    )
                    if is_owner
                    else (
                        "🟢 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "🗑️ <b>RTMP PERSONAL ELIMINADO</b>\n"
                        "Se usará el RTMP global cuando esté disponible."
                    ),
                    parse_mode=ParseMode.HTML,
                )
                return
            if len(parts) < 4:
                p_u, p_k = await _get_user_personal_rtmp(uid)
                g_u, g_k = await _get_rtmp_config()
                if p_u and p_k:
                    await message.reply_text(
                        f"🟢 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"📡 <b>RTMP PERSONAL</b>\n"
                        f"├ Servidor: <code>{html.escape(mask_url_credentials(p_u))}</code>\n"
                        f"└ Clave: <code>{html.escape(mask_stream_key(p_k))}</code>\n\n"
                        "⚙️ <b>ACCIONES</b>\n"
                        "Cambiar: <code>/futbol rtmp rtmps://... tu_stream_key</code>\n"
                        "Eliminar y usar el global: <code>/futbol rtmp off</code>",
                        parse_mode=ParseMode.HTML,
                    )
                elif g_u and g_k:
                    src_note = "RTMP global configurado" if is_owner else "Usando RTMP global como respaldo"
                    await message.reply_text(
                        f"🟢 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"📡 <b>{html.escape(src_note.upper())}</b>\n"
                        f"├ Servidor: <code>{html.escape(mask_url_credentials(g_u))}</code>\n"
                        f"└ Clave: <code>{html.escape(mask_stream_key(g_k))}</code>\n\n"
                        "⚙️ <b>CONFIGURACIÓN PERSONAL</b>\n"
                        "Para usar tu propio grupo/canal envía:\n"
                        "<code>/futbol rtmp rtmps://... tu_stream_key</code>\n"
                        + ("Eliminar la configuración: <code>/futbol rtmp off</code>" if is_owner else ""),
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await message.reply_text(
                        "🟡 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "📡 <b>RTMP SIN CONFIGURAR</b>\n\n"
                        "📋 <b>CONFIGURACIÓN</b>\n"
                        "1. En tu canal o grupo abre un <b>Video Chat / Directo</b>.\n"
                        "2. Selecciona <b>Transmitir con OBS / FFmpeg</b>.\n"
                        "3. Copia la URL del servidor (<code>rtmps://...</code>) y la Stream Key.\n\n"
                        "▶️ <b>COMANDO</b>\n"
                        "<code>/futbol rtmp rtmps://url_servidor stream_key</code>",
                        parse_mode=ParseMode.HTML,
                    )
                return
            try:
                clean_u, clean_k = sanitize_rtmp_credentials(parts[2], parts[3])
            except ValueError as exc:
                await message.reply_text(
                    "🔴 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "⚠️ <b>CONFIGURACIÓN RTMP NO VÁLIDA</b>\n"
                    f"<code>{html.escape(str(exc))}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            if is_owner:
                await db.set_setting("futbol_rtmp_url", clean_u)
                await db.set_setting("futbol_rtmp_key", clean_k)
            elif hasattr(db, "set_user_futbol_rtmp"):
                await db.set_user_futbol_rtmp(uid, clean_u, clean_k)
            else:
                await db.set_setting("futbol_rtmp_url", clean_u)
                await db.set_setting("futbol_rtmp_key", clean_k)
            scope_lbl = "global" if is_owner else "personal (tu grupo/canal)"
            await message.reply_text(
                f"🟢 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📡 <b>DESTINO RTMP {scope_lbl.upper()} GUARDADO</b>\n"
                f"├ Servidor: <code>{html.escape(mask_url_credentials(clean_u))}</code>\n"
                f"└ Clave: <code>{html.escape(mask_stream_key(clean_k))}</code>\n\n"
                "▶️ <b>PRÓXIMO PASO</b>\n"
                "Entra a <code>/futbol</code> y elige un partido para iniciar la transmisión.",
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
                    f"🟢 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"🕒 <b>ZONA HORARIA ACTUAL</b>\n"
                    f"<code>{html.escape(cur_tz)}</code>\n\n"
                    "⚙️ <b>CAMBIAR ZONA HORARIA</b>\n"
                    "<code>/futbol tz America/Caracas</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            new_tz = parts[2].strip()
            await db.set_setting("futbol_tz", new_tz)
            await message.reply_text(
                f"🟢 <b>HYDROCOMPRESS · FÚTBOL</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🕒 <b>ZONA HORARIA ACTUALIZADA</b>\n"
                f"<code>{html.escape(new_tz)}</code>",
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
            tg_auto = await _get_tg_autorecord()
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=0,
                live_state=rtmp_manager.get_status(),
                active_states=_list_active_rtmp_states(),
                max_concurrent=_max_rtmp_slots(),
                rtmp_source_hint=await _rtmp_source_hint(uid),
                target_tz=target_tz,
                filter_query=ctx["filter_query"],
                tg_autorecord=tg_auto,
            )
            kb = build_futbol_agenda_keyboard(
                p_aid,
                ctx["matches"],
                page=0,
                live_active=rtmp_manager.is_active(),
                filter_query=ctx["filter_query"],
                tg_autorecord=tg_auto,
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
        refresh_url_cb: Any = None,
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
        meta: dict[str, Any] = {}
        if callable(refresh_url_cb):
            meta["_dvr_refresh_cb"] = refresh_url_cb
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
            media_meta=meta,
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
        uid = query.from_user.id
        uname = query.from_user.username or ""
        is_owner = uid == config.owner_id
        rtmp_ready = await _is_rtmp_ready(uid)

        if mode in {"live", "livedvr"} and not rtmp_ready:
            kb_rows: list[list[InlineKeyboardButton]] = []
            if back_match_idx is not None:
                ch_list = ctx["matches"][back_match_idx].channels
                if ch_opt in ch_list:
                    c_i = ch_list.index(ch_opt)
                    kb_rows.append([
                        InlineKeyboardButton("🎥 Grabar DVR y enviar a Telegram", callback_data=f"fut:dvr:{agenda_id}:{back_match_idx}:{c_i}")
                    ])
                kb_rows.append([InlineKeyboardButton("⬅️ Volver al partido", callback_data=f"fut:match:{agenda_id}:{back_match_idx}")])
            setup_hint = (
                "• Configura tu canal destino con <code>/canal</code> y vincula tu cuenta admin con <code>/login</code> (auto-live automático).\n"
                if is_owner
                else "• Abre un Video Chat en tu grupo/canal → <b>Transmitir con (OBS/FFmpeg)</b> y envía aquí:\n"
            )
            await _safe_edit_html(
                query.message,
                "⚙️ <b>RTMP no configurado todavía</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Opciones para emitir en vivo en Telegram:\n"
                f"{setup_hint}"
                "• Configura tu destino con: <code>/futbol rtmp &lt;url_rtmps&gt; &lt;stream_key&gt;</code>.\n\n"
                "También puedes pulsar <b>🎥 Grabar DVR</b> para recibir el video.",
                reply_markup=InlineKeyboardMarkup(kb_rows) if kb_rows else None,
            )
            await _safe_answer_cb(query, "Configura /futbol rtmp primero.")
            return

        if mode in {"live", "livedvr"}:
            has_own_live = (
                rtmp_manager.get_session_for_user(uid) is not None
                if hasattr(rtmp_manager, "get_session_for_user")
                else False
            )
            if not has_own_live and _active_rtmp_count() >= _max_rtmp_slots():
                await _safe_answer_cb(
                    query,
                    f"Límite alcanzado: {_active_rtmp_count()}/{_max_rtmp_slots()} directos activos en el servidor.",
                    show_alert=True,
                )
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
        match_chs_all = (
            list(ctx["matches"][back_match_idx].channels)
            if back_match_idx is not None and 0 <= back_match_idx < len(ctx.get("matches") or [])
            else [selected_ch]
        )

        if mode == "dvr":
            dvr_holder: dict[str, Any] = {
                "channel_idx": selected_c_idx,
                "channel_name": selected_ch.name,
                "stream_url": live_stream.stream_url,
                "headers": dict(live_stream.headers or {}),
            }
            dvr_rotator = _build_circular_failover_cb(
                candidates=candidates,
                match_chs=match_chs_all,
                match_title=match_title,
                base_url=base_u,
                target_height=eff_height,
                quality_label=eff_qlabel,
                session_holder=dvr_holder,
            )

            async def _dvr_refresh() -> tuple[str, dict[str, str]] | None:
                fb = await dvr_rotator(str(dvr_holder.get("channel_name") or ""), "dvr_expired")
                if fb and fb.get("hls_url"):
                    u_eff, _h_eff, _l_eff = _effective_stream_and_quality(str(fb["hls_url"]), chosen_q)
                    return u_eff, dict(fb.get("headers") or {})
                return None

            job_id, pos = await _enqueue_dvr_recording(
                user_id=uid,
                username=uname,
                chat_id=query.message.chat.id,
                status_message=query.message,
                match_title=match_title,
                channel_name=selected_ch.name,
                stream_url=eff_url,
                headers=live_stream.headers,
                max_height=eff_height,
                refresh_url_cb=_dvr_refresh,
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

        meta_key = f"u:{uid}"
        sess_holder: dict[str, Any] = {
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
            "user_id": uid,
            "username": uname,
            "chat_id": query.message.chat.id,
            "status_msg": query.message,
            "auto_meta_key": meta_key,
        }

        _auto_failover = _build_circular_failover_cb(
            candidates=candidates,
            match_chs=match_chs_all,
            match_title=match_title,
            base_url=base_u,
            target_height=eff_height,
            quality_label=eff_qlabel,
            session_holder=sess_holder,
        )

        rtmp_k = ""
        target_chat_id = 0
        target_username = ""
        dest_label = ""
        try:
            await _safe_edit_html(
                query.message,
                f"📡 <b>Creando transmisión RTMP en Telegram...</b>\n"
                f"├ <b>Evento:</b> <code>{html.escape(match_title)}</code>\n"
                f"├ <b>Calidad:</b> <code>{html.escape(eff_qlabel)}</code>\n"
                f"└ <b>Señal:</b> <code>{html.escape(selected_ch.name)}</code>\n\n"
                "<i>Verificando arranque de FFmpeg y estado del destino (3–5 s)...</i>",
            )
            rtmp_u, rtmp_k, dest_label, target_chat_id, target_username = await _ensure_auto_rtmp_credentials(
                uid, match_title, meta_key=meta_key
            )
            if not rtmp_u or not rtmp_k:
                raise RuntimeError("No hay destino RTMP configurado. Usa /futbol rtmp <url> <clave>.")
            if hasattr(rtmp_manager, "is_destination_in_use"):
                conflict_st = rtmp_manager.is_destination_in_use(rtmp_u, rtmp_k, exclude_user_id=uid)
                if conflict_st is not None:
                    raise RuntimeError(
                        f"Ese destino RTMP ya está en uso por {conflict_st.owner_label or 'otro usuario'} "
                        f"({conflict_st.match_title[:36]}). Configura tu propio grupo con /futbol rtmp."
                    )

            start_kwargs: dict[str, Any] = {
                "match_title": match_title,
                "channel_name": selected_ch.name,
                "hls_url": eff_url,
                "rtmp_url": rtmp_u,
                "stream_key": rtmp_k,
                "headers": live_stream.headers,
                "target_height": eff_height,
                "quality_label": eff_qlabel,
                "failover_cb": _auto_failover,
            }
            if "user_id" in inspect.signature(rtmp_manager.start_stream).parameters:
                start_kwargs.update({
                    "user_id": int(uid),
                    "owner_label": f"@{uname}" if uname else f"ID {uid}",
                    "dest_label": dest_label,
                })
            state = await rtmp_manager.start_stream(**start_kwargs)
        except Exception as exc:
            await _stop_live_and_cleanup(user_id=uid)
            await _safe_edit_html(
                query.message,
                f"❌ <b>Error iniciando directo RTMP</b>\n"
                f"<code>{html.escape(mask_url_credentials(str(exc), rtmp_k)[:260])}</code>",
            )
            return

        sess_holder["failover_cb"] = _auto_failover
        sess_holder["live_chat_id"] = int(target_chat_id or 0)
        sess_holder["live_username"] = str(target_username or "")
        sess_holder["tg_delivery_chat_id"] = int(target_chat_id or 0)
        live_sessions[state.stream_id] = sess_holder

        if mode == "livedvr":
            async def _livedvr_refresh() -> tuple[str, dict[str, str]] | None:
                latest_url = str(sess_holder.get("stream_url") or "")
                latest_hdrs = dict(sess_holder.get("headers") or {})
                if latest_url and latest_url != live_stream.stream_url:
                    u_eff, _h, _l = _effective_stream_and_quality(latest_url, sess_holder.get("quality_opt"))
                    return u_eff, latest_hdrs
                fb = await _auto_failover(str(sess_holder.get("channel_name") or ""), "dvr_expired")
                if fb and fb.get("hls_url"):
                    u_eff, _h, _l = _effective_stream_and_quality(str(fb["hls_url"]), sess_holder.get("quality_opt"))
                    return u_eff, dict(fb.get("headers") or {})
                return None

            try:
                dvr_msg = await query.message.reply_text(
                    "🎥 <b>Iniciando grabación DVR en paralelo...</b>",
                    parse_mode=ParseMode.HTML,
                )
                dvr_id, _pos = await _enqueue_dvr_recording(
                    user_id=uid,
                    username=uname,
                    chat_id=query.message.chat.id,
                    status_message=dvr_msg,
                    match_title=match_title,
                    channel_name=selected_ch.name,
                    stream_url=eff_url,
                    headers=live_stream.headers,
                    max_height=eff_height,
                    refresh_url_cb=_livedvr_refresh,
                )
                sess_holder["dvr_job_id"] = dvr_id
                try:
                    rtmp_manager.set_dvr_job_id(dvr_id, stream_id=state.stream_id)
                except TypeError:
                    rtmp_manager.set_dvr_job_id(dvr_id)
            except Exception as dvr_exc:
                logger.warning("No se pudo iniciar DVR paralelo: %s", dvr_exc)

        if await _get_tg_autorecord():
            try:
                await asyncio.sleep(1.5)
                await _start_tg_cloud_record(uid, state.stream_id, sess_holder)
            except Exception as tg_rec_exc:
                logger.warning("Auto-Grabación TG falló (%s): %s", state.stream_id, tg_rec_exc)
                if hasattr(rtmp_manager, "set_tg_recording"):
                    rtmp_manager.set_tg_recording(False, "⚠️ Auto-Grab falló", stream_id=state.stream_id)
                with contextlib.suppress(Exception):
                    await query.message.reply_text(
                        f"⚠️ <b>No se pudo iniciar la Auto-Grabación en Telegram</b>\n└ <code>{html.escape(str(tg_rec_exc)[:220])}</code>",
                        parse_mode=ParseMode.HTML,
                    )

        announced = False
        if target_chat_id:
            announced = await _announce_live_in_channel(
                target_chat_id,
                match_title,
                selected_ch.name,
                target_username,
            )

        status_txt = _format_live_status_text(
            state, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()
        )
        if target_chat_id and dest_label:
            status_txt += f"\n📡 <b>Canal Telegram:</b> <code>{html.escape(dest_label)}</code> (Auto-Live)"
            if announced:
                status_txt += "\n📢 <i>Aviso con enlace al directo publicado en el canal.</i>"
        await _safe_edit_html(
            query.message,
            status_txt,
            reply_markup=_live_kb_for_state(agenda_id, active=True, stream_id=state.stream_id),
        )
        _spawn_live_watcher(query.message, agenda_id, state.stream_id)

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
            uid = query.from_user.id
            sid_arg = parts[3] if len(parts) > 3 else None
            sid, sess = _pick_live_session(sid_arg, uid=uid)
            if not _can_control_live(sess, uid):
                await _safe_answer_cb(query, "Solo el dueño o quien inició este directo puede detenerlo.", show_alert=True)
                return
            if sid:
                stopped = await _stop_live_and_cleanup(stream_id=sid)
                st = rtmp_manager.get_status(sid)
            else:
                stopped = await _stop_live_and_cleanup(user_id=None if uid == config.owner_id else uid)
                st = rtmp_manager.get_status()
            if st is not None:
                await _safe_edit_html(
                    query.message,
                    _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                    reply_markup=build_futbol_live_keyboard(agenda_id, active=False, stream_id=st.stream_id)
                    if agenda_id in pending_futbol_agendas
                    else None,
                )
            else:
                await _safe_edit_html(query.message, "⏹️ <b>Transmisión RTMP detenida.</b>")
            await _safe_answer_cb(query, "Live detenido." if stopped else "Sin transmisión activa.")
            return

        if action == "ltgrec":
            assert query.from_user is not None
            uid = query.from_user.id
            sid_arg = parts[3] if len(parts) > 3 else None
            sid, sess = _pick_live_session(sid_arg, uid=uid)
            if not sess or not (rtmp_manager.is_active(sid) if sid else rtmp_manager.is_active()):
                await _safe_answer_cb(query, "No hay transmisión activa para grabar en Telegram.", show_alert=True)
                return
            if not _can_control_live(sess, uid):
                await _safe_answer_cb(query, "Solo el dueño o quien inició este directo puede grabarlo.", show_alert=True)
                return
            if sess.get("tg_record_active"):
                await _safe_answer_cb(query, "La grabación nativa de Telegram ya está en curso.")
                return
            try:
                await _start_tg_cloud_record(uid, sid, sess)
                await _safe_answer_cb(query, "⏺️ Grabación horizontal iniciada en Telegram.")
            except Exception as exc:
                await _safe_answer_cb(query, str(exc)[:185], show_alert=True)
                return
            st = rtmp_manager.get_status(sid) if sid else rtmp_manager.get_status()
            if st is not None:
                await _safe_edit_html(
                    query.message,
                    _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                    reply_markup=_live_kb_for_state(agenda_id, active=st.active, stream_id=st.stream_id),
                )
            return

        if action == "ltgstop":
            assert query.from_user is not None
            uid = query.from_user.id
            sid_arg = parts[3] if len(parts) > 3 else None
            sid, sess = _pick_live_session(sid_arg, uid=uid)
            if not _can_control_live(sess, uid):
                await _safe_answer_cb(query, "Solo el dueño o quien inició este directo puede detener la grabación.", show_alert=True)
                return
            try:
                stopped_rec = await _stop_tg_cloud_record(uid, sid, sess, spawn_collector=True)
                await _safe_answer_cb(
                    query,
                    "⏹️ Grabación detenida; enviando al canal destino..." if stopped_rec else "No había grabación TG activa.",
                )
            except Exception as exc:
                await _safe_answer_cb(query, str(exc)[:185], show_alert=True)
                return
            st = rtmp_manager.get_status(sid) if sid else rtmp_manager.get_status()
            if st is not None:
                await _safe_edit_html(
                    query.message,
                    _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                    reply_markup=_live_kb_for_state(agenda_id, active=st.active, stream_id=st.stream_id),
                )
            return

        if action == "close":
            ctx = pending_futbol_agendas.get(agenda_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=ctx.get("user_id") if ctx else None,
                bot_owner_id=config.owner_id,
                resource_exists=bool(ctx),
                expired_message="Agenda expirada. Ejecuta /futbol de nuevo.",
                unauthorized_message="No tienes permiso para cerrar esta agenda.",
            ):
                return
            pending_futbol_agendas.pop(agenda_id, None)
            await _safe_edit_html(query.message, "✅ Panel de Fútbol Libre cerrado.")
            await _safe_answer_cb(query)
            return

        if action == "schrun" and len(parts) > 3:
            sched_id = parts[2]
            run_mode = parts[3]
            sched = await db.get_futbol_schedule(sched_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=getattr(sched, "user_id", None) if sched is not None else None,
                bot_owner_id=config.owner_id,
                resource_exists=sched is not None,
                expired_message="Programación no encontrada o ya eliminada.",
                unauthorized_message="Solo el dueño o quien programó este aviso puede gestionarlo.",
            ):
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
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Agenda expirada. Ejecuta /futbol de nuevo.",
            unauthorized_message="No tienes permiso para usar esta agenda.",
        ):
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
            tg_auto = await _get_tg_autorecord()
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=0,
                live_state=rtmp_manager.get_status(),
                active_states=_list_active_rtmp_states(),
                max_concurrent=_max_rtmp_slots(),
                rtmp_source_hint=await _rtmp_source_hint(query.from_user.id),
                target_tz=target_tz,
                tg_autorecord=tg_auto,
            )
            kb = build_futbol_agenda_keyboard(
                agenda_id,
                ctx["matches"],
                page=0,
                live_active=rtmp_manager.is_active(),
                tg_autorecord=tg_auto,
            )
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

        if action == "tgautorec":
            assert query.from_user is not None
            uid = query.from_user.id
            if uid != config.owner_id:
                await _safe_answer_cb(query, "Solo el dueño puede cambiar Auto-Grabación TG.", show_alert=True)
                return
            nxt = not (await _get_tg_autorecord())
            await db.set_setting("futbol_tg_autorecord", "1" if nxt else "0")
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=0,
                live_state=rtmp_manager.get_status(),
                active_states=_list_active_rtmp_states(),
                max_concurrent=_max_rtmp_slots(),
                rtmp_source_hint=await _rtmp_source_hint(uid),
                target_tz=target_tz,
                filter_query=active_filter,
                tg_autorecord=nxt,
            )
            kb = build_futbol_agenda_keyboard(
                agenda_id,
                ctx["matches"],
                page=0,
                live_active=rtmp_manager.is_active(),
                filter_query=active_filter,
                tg_autorecord=nxt,
            )
            await _safe_edit_html(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(query, f"Auto-Grabación TG: {'Activada' if nxt else 'Desactivada'}")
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
            tg_auto = await _get_tg_autorecord()
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=0,
                live_state=rtmp_manager.get_status(),
                active_states=_list_active_rtmp_states(),
                max_concurrent=_max_rtmp_slots(),
                rtmp_source_hint=await _rtmp_source_hint(query.from_user.id),
                target_tz=target_tz,
                filter_query=active_filter,
                tg_autorecord=tg_auto,
            )
            kb = build_futbol_agenda_keyboard(
                agenda_id,
                ctx["matches"],
                page=0,
                live_active=rtmp_manager.is_active(),
                filter_query=active_filter,
                tg_autorecord=tg_auto,
            )
            await _safe_edit_html(query.message, txt, reply_markup=kb)
            return

        if action == "pg":
            pg = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            tg_auto = await _get_tg_autorecord()
            txt = _format_agenda_summary(
                ctx["matches"],
                base_url=ctx["base_url"],
                page=pg,
                live_state=rtmp_manager.get_status(),
                active_states=_list_active_rtmp_states(),
                max_concurrent=_max_rtmp_slots(),
                rtmp_source_hint=await _rtmp_source_hint(query.from_user.id),
                target_tz=target_tz,
                filter_query=active_filter,
                tg_autorecord=tg_auto,
            )
            kb = build_futbol_agenda_keyboard(
                agenda_id,
                ctx["matches"],
                page=pg,
                live_active=rtmp_manager.is_active(),
                filter_query=active_filter,
                tg_autorecord=tg_auto,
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
            cur_hint = await _rtmp_source_hint(query.from_user.id)
            await _safe_edit_html(
                query.message,
                "⚙️ <b>Cómo transmitir partidos en tu canal o grupo de Telegram</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"├ <b>Tu destino actual:</b> <code>{html.escape(cur_hint)}</code>\n"
                f"├ <b>Capacidad simultánea:</b> <code>{_active_rtmp_count()}/{_max_rtmp_slots()} directos activos</code>\n\n"
                "1. Entra a tu canal/grupo de Telegram → <b>Iniciar Directo / Video Chat</b> → <b>Transmitir con (OBS / FFmpeg)</b>.\n"
                "2. Copia la <b>URL del servidor</b> (<code>rtmps://...</code>) y tu <b>Stream Key</b>.\n"
                "3. Envía aquí:\n"
                "<code>/futbol rtmp rtmps://url_servidor stream_key</code>\n\n"
                "El mensaje con tu clave se borrará del chat al instante. Si lo borras con <code>/futbol rtmp off</code>, usarás el RTMP global cuando esté libre.",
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
            rtmp_hint = await _rtmp_source_hint(query.from_user.id)
            await _safe_edit_html(
                query.message,
                _format_match_channels_caption(
                    match_obj,
                    rtmp_configured=rtmp_ready,
                    selected_quality_label=sel_q.label if sel_q else "⚡ Mejor disponible",
                    rtmp_hint=rtmp_hint,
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
            assert query.from_user is not None
            uid = query.from_user.id
            sid_arg = parts[3] if len(parts) > 3 else None
            sid, sess = _pick_live_session(sid_arg, uid=uid)
            if not _can_control_live(sess, uid):
                await _safe_answer_cb(query, "Solo el dueño o quien inició este directo puede cambiar la calidad.", show_alert=True)
                return
            is_running = (rtmp_manager.is_active(sid) if sid else rtmp_manager.is_active())
            if not is_running or not sess or not sess.get("stream_url"):
                await _safe_answer_cb(query, "No hay transmisión activa.", show_alert=True)
                return
            pinfo_live: SignalProbeInfo | None = sess.get("probe")
            if pinfo_live is None:
                try:
                    tmp_st = FutbolLiveStream(
                        channel_name=str(sess.get("channel_name") or ""),
                        match_title=str(sess.get("match_title") or ""),
                        page_url=str(sess.get("base_url") or DEFAULT_FUTBOL_BASE),
                        embed_url=str(sess.get("base_url") or DEFAULT_FUTBOL_BASE),
                        stream_url=str(sess["stream_url"]),
                        headers=dict(sess.get("headers") or {}),
                    )
                    pinfo_live = await probe_futbol_stream_signal(tmp_st, bin_dir=config.bin_dir, timeout_sec=8.0)
                    sess["probe"] = pinfo_live
                except Exception as exc:
                    logger.warning("No se pudo sondear señal en vivo: %s", exc)
            q_opts = build_signal_quality_options(pinfo_live)
            sess["live_qual_opts"] = {o.key: o for o in q_opts}
            cur_q = sess.get("quality_opt")
            sid_suf = f":{sid}" if sid else ""
            await _safe_edit_html(
                query.message,
                f"🎚 <b>Cambiar calidad EN VIVO (sin cortar)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"├ <b>Canal:</b> <code>{html.escape(str(sess.get('channel_name') or ''))}</code>\n"
                f"└ <b>Señal:</b> <code>{html.escape(pinfo_live.badge() if pinfo_live else 'HLS')}</code>",
                reply_markup=build_quality_selector_keyboard(
                    q_opts,
                    selected_key=cur_q.key if cur_q else "auto",
                    select_prefix=f"fut:lqset:{agenda_id}{sid_suf}",
                    back_callback=f"fut:lback:{agenda_id}{sid_suf}",
                ),
            )
            await _safe_answer_cb(query)
            return

        if action == "lqset" and len(parts) > 3:
            assert query.from_user is not None
            uid = query.from_user.id
            if len(parts) > 4 and parts[3] in live_sessions:
                sid_arg = parts[3]
                q_key = parts[4]
            else:
                sid_arg = None
                q_key = parts[3]
            sid, sess = _pick_live_session(sid_arg, uid=uid)
            if not _can_control_live(sess, uid):
                await _safe_answer_cb(query, "Solo el dueño o quien inició este directo puede cambiar la calidad.", show_alert=True)
                return
            chosen = (sess.get("live_qual_opts") or {}).get(q_key) if sess else None
            if chosen is None or not sess or not sess.get("stream_url"):
                await _safe_answer_cb(query, "Opción de calidad no disponible.", show_alert=True)
                return
            eff_url, eff_h, eff_lbl = _effective_stream_and_quality(str(sess["stream_url"]), chosen)
            await _safe_answer_cb(query, f"Cambiando a {eff_lbl}...")
            try:
                sw_kwargs: dict[str, Any] = {
                    "hls_url": eff_url,
                    "headers": dict(sess.get("headers") or {}),
                    "target_height": eff_h,
                    "quality_label": eff_lbl,
                }
                if sid and "stream_id" in inspect.signature(rtmp_manager.switch_stream).parameters:
                    sw_kwargs["stream_id"] = sid
                st = await rtmp_manager.switch_stream(**sw_kwargs)
                sess["quality_opt"] = chosen
            except Exception as sw_exc:
                st = rtmp_manager.get_status(sid) if sid else rtmp_manager.get_status()
                await _safe_answer_cb(query, f"Error cambiando calidad: {str(sw_exc)[:120]}", show_alert=True)
                if st is not None:
                    await _safe_edit_html(
                        query.message,
                        _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                        reply_markup=_live_kb_for_state(agenda_id, active=st.active, stream_id=st.stream_id),
                    )
                return
            await _safe_edit_html(
                query.message,
                _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                reply_markup=_live_kb_for_state(agenda_id, active=True, stream_id=st.stream_id),
            )
            return

        if action == "lsrv":
            assert query.from_user is not None
            uid = query.from_user.id
            sid_arg = parts[3] if len(parts) > 3 else None
            sid, sess = _pick_live_session(sid_arg, uid=uid)
            if not _can_control_live(sess, uid):
                await _safe_answer_cb(query, "Solo el dueño o quien inició este directo puede cambiar de servidor.", show_alert=True)
                return
            m_idx = sess.get("match_idx") if sess else None
            if sess is None or m_idx is None or not (0 <= int(m_idx) < len(ctx.get("matches") or [])):
                await _safe_answer_cb(query, "No hay servidores alternativos para este canal.", show_alert=True)
                return
            match_obj = ctx["matches"][int(m_idx)]
            badges = _match_probe_badges(ctx, int(m_idx))
            cur_ch_name = str(sess.get("channel_name") or "")
            sid_suf = f":{sid}" if sid else ""
            srv_rows: list[list[InlineKeyboardButton]] = []
            for ci, ch in enumerate(match_obj.channels[:12]):
                if ch.is_drm:
                    continue
                mark = "🟢 " if ch.name == cur_ch_name else "📡 "
                b_txt = f" ({badges[ci]})" if ci in badges else ""
                srv_rows.append([
                    InlineKeyboardButton(
                        f"{mark}{ch.name}{b_txt}"[:48],
                        callback_data=f"fut:lsrvgo:{agenda_id}{sid_suf}:{ci}",
                    )
                ])
            srv_rows.append([InlineKeyboardButton("⬅️ Volver al live", callback_data=f"fut:lback:{agenda_id}{sid_suf}")])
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

        if action == "lsrvgo" and len(parts) > 3:
            assert query.from_user is not None
            uid = query.from_user.id
            if len(parts) > 4 and parts[4].isdigit():
                sid_arg = parts[3]
                ci = int(parts[4])
            elif parts[3].isdigit():
                sid_arg = None
                ci = int(parts[3])
            else:
                await _safe_answer_cb(query, "Servidor no disponible.", show_alert=True)
                return
            sid, sess = _pick_live_session(sid_arg, uid=uid)
            if not _can_control_live(sess, uid):
                await _safe_answer_cb(query, "Solo el dueño o quien inició este directo puede cambiar de servidor.", show_alert=True)
                return
            m_idx = sess.get("match_idx") if sess else None
            if sess is None or m_idx is None or not (0 <= int(m_idx) < len(ctx.get("matches") or [])):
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
                    match_title=str(sess.get("match_title") or target_ch.name),
                    base_url=base_u,
                    bin_dir=config.bin_dir,
                )
                if new_res.is_drm or not new_res.stream_url:
                    raise RuntimeError(new_res.drm_reason or "Canal sin señal HLS válida.")
                cur_q = sess.get("quality_opt")
                eff_url, eff_h, eff_lbl = _effective_stream_and_quality(new_res.stream_url, cur_q)
                sw_kwargs = {
                    "hls_url": eff_url,
                    "headers": new_res.headers,
                    "channel_name": target_ch.name,
                    "target_height": eff_h,
                    "quality_label": eff_lbl,
                }
                if sid and "stream_id" in inspect.signature(rtmp_manager.switch_stream).parameters:
                    sw_kwargs["stream_id"] = sid
                st = await rtmp_manager.switch_stream(**sw_kwargs)
                sess["channel_idx"] = ci
                sess["channel_name"] = target_ch.name
                sess["stream_url"] = new_res.stream_url
                sess["headers"] = dict(new_res.headers or {})
                sess["probe"] = (ctx.get("probes") or {}).get(f"{int(m_idx)}:{ci}")
            except Exception as sw_exc:
                st = rtmp_manager.get_status(sid) if sid else rtmp_manager.get_status()
                await _safe_answer_cb(query, f"No se pudo cambiar: {str(sw_exc)[:120]}", show_alert=True)
                if st is not None:
                    await _safe_edit_html(
                        query.message,
                        _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                        reply_markup=_live_kb_for_state(agenda_id, active=st.active, stream_id=st.stream_id),
                    )
                return
            await _safe_edit_html(
                query.message,
                _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                reply_markup=_live_kb_for_state(agenda_id, active=True, stream_id=st.stream_id),
            )
            return

        if action == "lback":
            uid = query.from_user.id if query.from_user else 0
            sid_arg = parts[3] if len(parts) > 3 else None
            sid, _sess = _pick_live_session(sid_arg, uid=uid)
            st = rtmp_manager.get_status(sid) if sid else rtmp_manager.get_status()
            if st is not None:
                await _safe_edit_html(
                    query.message,
                    _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                    reply_markup=_live_kb_for_state(agenda_id, active=st.active, stream_id=st.stream_id),
                )
            await _safe_answer_cb(query)
            return

        if action == "ldvr":
            assert query.from_user is not None
            uid = query.from_user.id
            sid_arg = parts[3] if len(parts) > 3 else None
            sid, sess = _pick_live_session(sid_arg, uid=uid)
            if not sess or not sess.get("stream_url"):
                await _safe_answer_cb(query, "No hay transmisión activa para grabar.", show_alert=True)
                return
            if not _can_control_live(sess, uid):
                await _safe_answer_cb(query, "Solo el dueño o quien inició este directo puede activar su DVR.", show_alert=True)
                return
            if sess.get("dvr_job_id"):
                await _safe_answer_cb(query, "Ya hay un DVR paralelo grabando.")
                return
            try:
                cur_q = sess.get("quality_opt")
                eff_url, eff_h, _eff_lbl = _effective_stream_and_quality(str(sess["stream_url"]), cur_q)
                dvr_msg = await query.message.reply_text(
                    "🎥 <b>Iniciando grabación DVR en paralelo...</b>",
                    parse_mode=ParseMode.HTML,
                )
                dvr_id, _pos = await _enqueue_dvr_recording(
                    user_id=uid,
                    username=query.from_user.username or "",
                    chat_id=query.message.chat.id,
                    status_message=dvr_msg,
                    match_title=str(sess.get("match_title") or "Evento"),
                    channel_name=str(sess.get("channel_name") or "Live"),
                    stream_url=eff_url,
                    headers=dict(sess.get("headers") or {}),
                    max_height=eff_h,
                )
                sess["dvr_job_id"] = dvr_id
                try:
                    rtmp_manager.set_dvr_job_id(dvr_id, stream_id=sid)
                except TypeError:
                    rtmp_manager.set_dvr_job_id(dvr_id)
                await _safe_answer_cb(query, f"DVR paralelo iniciado ({dvr_id}).")
            except Exception as exc:
                logger.warning("Error iniciando DVR paralelo: %s", exc)
                await _safe_answer_cb(query, f"No se pudo iniciar DVR: {str(exc)[:100]}", show_alert=True)
                return
            st = rtmp_manager.get_status(sid) if sid else rtmp_manager.get_status()
            if st is not None:
                await _safe_edit_html(
                    query.message,
                    _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                    reply_markup=_live_kb_for_state(agenda_id, active=st.active, stream_id=st.stream_id),
                )
            return

        if action == "ldvrstop":
            assert query.from_user is not None
            uid = query.from_user.id
            sid_arg = parts[3] if len(parts) > 3 else None
            sid, sess = _pick_live_session(sid_arg, uid=uid)
            if not _can_control_live(sess, uid):
                await _safe_answer_cb(query, "Solo el dueño o quien inició este directo puede detener su DVR.", show_alert=True)
                return
            dvr_id = str((sess or {}).get("dvr_job_id") or "")
            if dvr_id and hasattr(queue_mgr, "stop_dvr_job"):
                queue_mgr.stop_dvr_job(dvr_id)
            if sess is not None:
                sess["dvr_job_id"] = ""
            try:
                rtmp_manager.set_dvr_job_id("", stream_id=sid)
            except TypeError:
                rtmp_manager.set_dvr_job_id("")
            st = rtmp_manager.get_status(sid) if sid else rtmp_manager.get_status()
            if st is not None:
                await _safe_edit_html(
                    query.message,
                    _format_live_status_text(st, active_count=_active_rtmp_count(), max_concurrent=_max_rtmp_slots()),
                    reply_markup=_live_kb_for_state(agenda_id, active=st.active, stream_id=st.stream_id),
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
