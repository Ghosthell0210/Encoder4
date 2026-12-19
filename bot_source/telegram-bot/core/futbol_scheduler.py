"""Planificador en segundo plano de favoritos, alertas y arranque automático para /futbol."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import html
import logging
import re
import secrets
import time
import unicodedata
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from hydrogram.enums import ParseMode
from hydrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.database import FutbolFavoriteRecord, FutbolScheduleRecord
from core.futbollibre import (
    DEFAULT_FUTBOL_BASE,
    DEFAULT_FUTBOL_TIMEZONE,
    FutbolMatch,
    fetch_futbol_agenda,
    normalize_futbol_domain,
)
from core.rtmp_streamer import mask_url_credentials

logger = logging.getLogger("hydrocompress.futbol_scheduler")

LEAD_MINUTE_OPTIONS: tuple[int, ...] = (5, 10, 15, 30)
ACTION_LABELS: dict[str, str] = {
    "alert": "🔔 Aviso",
    "dvr": "🎥 Auto-DVR",
    "live": "🔴 Auto-Live",
    "livedvr": "🔴+🎥 Live+DVR",
}


def normalize_futbol_keyword(text: str) -> str:
    """Normaliza equipos, ligas y títulos para búsquedas sin tildes ni puntuación."""
    raw = unicodedata.normalize("NFKD", str(text or ""))
    no_marks = "".join(ch for ch in raw if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", no_marks.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def match_favorite_keyword(match: FutbolMatch, keyword_norm: str) -> bool:
    """Devuelve True si el título o la liga contienen todos los términos del favorito."""
    kw = normalize_futbol_keyword(keyword_norm)
    if not kw:
        return False
    haystack = normalize_futbol_keyword(f"{match.sport} {match.title}")
    if kw in haystack:
        return True
    tokens = kw.split()
    return bool(tokens) and all(tok in haystack for tok in tokens)


def filter_futbol_matches(matches: list[FutbolMatch], query: str) -> list[FutbolMatch]:
    """Filtra una lista de partidos por equipo, torneo o texto libre."""
    kw = normalize_futbol_keyword(query)
    if not kw:
        return list(matches)
    return [m for m in matches if match_favorite_keyword(m, kw)]


def _safe_zoneinfo(tz_name: str) -> timezone | ZoneInfo:
    clean = (tz_name or DEFAULT_FUTBOL_TIMEZONE).strip() or DEFAULT_FUTBOL_TIMEZONE
    try:
        return ZoneInfo(clean)
    except Exception as exc:
        logger.warning("Zona horaria inválida (%s), usando UTC-4: %s", clean, exc)
        return timezone(timedelta(hours=-4))


def parse_match_start_ts(
    time_str: str,
    *,
    tz_name: str = DEFAULT_FUTBOL_TIMEZONE,
    now_ts: float | None = None,
) -> int | None:
    """Convierte HH:MM local de la agenda a timestamp UTC razonable (hoy o mañana)."""
    raw = str(time_str or "").strip()
    m = re.search(r"\b(\d{1,2}):(\d{2})\b", raw)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    tz = _safe_zoneinfo(tz_name)
    now_dt = datetime.fromtimestamp(float(now_ts if now_ts is not None else time.time()), tz=tz)
    cand = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    # Si la hora ya pasó hace más de 3 horas, corresponde a la jornada del día siguiente.
    if cand < now_dt - timedelta(hours=3):
        cand += timedelta(days=1)
    elif cand > now_dt + timedelta(hours=21):
        cand -= timedelta(days=1)
    return int(cand.timestamp())


def build_event_key(match: FutbolMatch, start_ts: int, tz_name: str = DEFAULT_FUTBOL_TIMEZONE) -> str:
    """Llave determinista diaria para evitar alertas o auto-inicios duplicados."""
    tz = _safe_zoneinfo(tz_name)
    day_str = datetime.fromtimestamp(int(start_ts), tz=tz).strftime("%Y-%m-%d")
    title_norm = normalize_futbol_keyword(match.title)[:72]
    sport_norm = normalize_futbol_keyword(match.sport)[:28]
    digest = hashlib.sha1(f"{day_str}|{sport_norm}|{title_norm}".encode("utf-8", errors="ignore")).hexdigest()[:12]
    return f"{day_str}:{digest}"


def format_local_time_hm(ts: int, tz_name: str = DEFAULT_FUTBOL_TIMEZONE) -> str:
    tz = _safe_zoneinfo(tz_name)
    return datetime.fromtimestamp(int(ts), tz=tz).strftime("%d/%m %H:%M")


def cycle_lead_minutes(current: int) -> int:
    try:
        idx = LEAD_MINUTE_OPTIONS.index(int(current))
    except ValueError:
        return 10
    return LEAD_MINUTE_OPTIONS[(idx + 1) % len(LEAD_MINUTE_OPTIONS)]


def cycle_action(current: str, *, is_owner: bool) -> str:
    order = ("alert", "dvr", "live", "livedvr") if is_owner else ("alert", "dvr")
    try:
        idx = order.index(current)
    except ValueError:
        return "alert"
    return order[(idx + 1) % len(order)]


def build_reminder_keyboard(
    sched: FutbolScheduleRecord,
    *,
    is_owner: bool,
    conflict: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if conflict and is_owner:
        rows.append([
            InlineKeyboardButton("🔀 Cambiar al nuevo", callback_data=f"fut:schrun:{sched.schedule_id}:replace"),
            InlineKeyboardButton("🎥 Solo grabar DVR", callback_data=f"fut:schrun:{sched.schedule_id}:dvr"),
        ])
        rows.append([
            InlineKeyboardButton("⏭ Ignorar", callback_data=f"fut:schrun:{sched.schedule_id}:skip"),
        ])
        return InlineKeyboardMarkup(rows)

    if is_owner:
        rows.append([
            InlineKeyboardButton("🔴 Live RTMP", callback_data=f"fut:schrun:{sched.schedule_id}:live"),
            InlineKeyboardButton("🎥 Grabar DVR", callback_data=f"fut:schrun:{sched.schedule_id}:dvr"),
        ])
        rows.append([
            InlineKeyboardButton("🔴+🎥 Live+DVR", callback_data=f"fut:schrun:{sched.schedule_id}:livedvr"),
            InlineKeyboardButton("⚽ Ver agenda", callback_data="fut:open"),
        ])
    else:
        rows.append([
            InlineKeyboardButton("🎥 Grabar DVR", callback_data=f"fut:schrun:{sched.schedule_id}:dvr"),
            InlineKeyboardButton("⚽ Ver agenda", callback_data="fut:open"),
        ])
    rows.append([
        InlineKeyboardButton("🗑 Cancelar aviso", callback_data=f"fut:schrun:{sched.schedule_id}:skip"),
    ])
    return InlineKeyboardMarkup(rows)


ScheduledRunner = Callable[[FutbolScheduleRecord, FutbolMatch | None, bool], Awaitable[tuple[bool, str]]]


class FutbolScheduler:
    """Ciclo ligero en segundo plano que sincroniza favoritos, envía alertas y dispara eventos."""

    def __init__(
        self,
        *,
        client: Any,
        config: Any,
        db: Any,
        rtmp_manager: Any,
        poll_interval_sec: float = 60.0,
        agenda_cache_sec: float = 900.0,
    ) -> None:
        self.client = client
        self.config = config
        self.db = db
        self.rtmp_manager = rtmp_manager
        self.poll_interval_sec = max(10.0, float(poll_interval_sec))
        self.agenda_cache_sec = max(60.0, float(agenda_cache_sec))
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._cached_base: str = DEFAULT_FUTBOL_BASE
        self._cached_matches: list[FutbolMatch] = []
        self._cached_at: float = 0.0
        self._cached_tz: str = DEFAULT_FUTBOL_TIMEZONE
        self._runner_cb: ScheduledRunner | None = None

    def set_runner(self, runner_cb: ScheduledRunner) -> None:
        self._runner_cb = runner_cb

    def update_cached_agenda(self, base_url: str, matches: list[FutbolMatch], target_tz: str) -> None:
        self._cached_base = base_url or DEFAULT_FUTBOL_BASE
        self._cached_matches = list(matches or [])
        self._cached_tz = target_tz or DEFAULT_FUTBOL_TIMEZONE
        self._cached_at = time.time()

    def get_cached_agenda(self) -> tuple[str, list[FutbolMatch], str]:
        return self._cached_base, list(self._cached_matches), self._cached_tz

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop())
        logger.info("Planificador /futbol iniciado (intervalo=%.0fs).", self.poll_interval_sec)

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                return

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Error en tick del planificador /futbol: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval_sec)
            except asyncio.TimeoutError:
                continue

    async def _get_domain_and_tz(self) -> tuple[str, str]:
        raw_dom = (await self.db.get_setting("futbol_domain", "")).strip()
        try:
            dom = normalize_futbol_domain(raw_dom) if raw_dom else DEFAULT_FUTBOL_BASE
        except ValueError as exc:
            logger.warning("Dominio /futbol inválido en settings (%s); usando defecto.", exc)
            dom = DEFAULT_FUTBOL_BASE
        tz = (await self.db.get_setting("futbol_tz", DEFAULT_FUTBOL_TIMEZONE)).strip() or DEFAULT_FUTBOL_TIMEZONE
        return dom, tz

    async def _ensure_agenda(self, *, force: bool = False) -> tuple[str, list[FutbolMatch], str]:
        dom, tz = await self._get_domain_and_tz()
        now = time.time()
        if (
            not force
            and self._cached_matches
            and self._cached_tz == tz
            and (now - self._cached_at) < self.agenda_cache_sec
        ):
            return self._cached_base, list(self._cached_matches), self._cached_tz
        try:
            active_base, matches, _channels_247 = await fetch_futbol_agenda(dom, target_tz=tz)
            self.update_cached_agenda(active_base, matches, tz)
        except Exception as exc:
            logger.warning("No se pudo refrescar la agenda para favoritos/programación: %s", exc)
        return self._cached_base, list(self._cached_matches), tz

    def find_matching_event(self, sched: FutbolScheduleRecord, matches: list[FutbolMatch], tz_name: str) -> FutbolMatch | None:
        target_norm = normalize_futbol_keyword(sched.match_title)
        for m in matches:
            m_ts = parse_match_start_ts(m.time_str, tz_name=tz_name, now_ts=float(sched.start_ts))
            if m_ts is not None and build_event_key(m, m_ts, tz_name) == sched.event_key:
                return m
        for m in matches:
            if target_norm and normalize_futbol_keyword(m.title) == target_norm:
                return m
        for m in matches:
            if target_norm and match_favorite_keyword(m, target_norm):
                return m
        return None

    async def _send_html(
        self,
        chat_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> bool:
        try:
            await self.client.send_message(
                chat_id,
                text[:4090],
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
            return True
        except Exception as exc:
            logger.warning("No se pudo enviar aviso /futbol al chat %s: %s", chat_id, exc)
            return False

    async def _sync_favorites_to_schedules(
        self,
        favorites: list[FutbolFavoriteRecord],
        matches: list[FutbolMatch],
        tz_name: str,
        now_ts: float,
    ) -> None:
        owner_id = int(getattr(self.config, "owner_id", 0) or 0)
        for fav in favorites:
            for m in matches:
                if not match_favorite_keyword(m, fav.keyword_norm):
                    continue
                start_ts = parse_match_start_ts(m.time_str, tz_name=tz_name, now_ts=now_ts)
                if start_ts is None:
                    if m.is_live:
                        start_ts = int(now_ts)
                    else:
                        continue
                # Ignorar partidos viejos (más de 45 min pasados sin ser live).
                if not m.is_live and start_ts < int(now_ts) - 2700:
                    continue
                ev_key = build_event_key(m, start_ts, tz_name)
                if fav.last_event_key == ev_key:
                    continue
                action = fav.action
                if action in {"live", "livedvr"} and int(fav.user_id) != owner_id:
                    action = "alert"
                try:
                    await self.db.upsert_futbol_schedule(
                        schedule_id=secrets.token_hex(4),
                        user_id=fav.user_id,
                        chat_id=fav.chat_id,
                        event_key=ev_key,
                        match_title=m.title,
                        sport=m.sport,
                        time_str=m.time_str,
                        start_ts=start_ts,
                        lead_minutes=fav.lead_minutes,
                        action=action,
                        target_height=fav.target_height,
                        channel_hint=m.channels[0].name if m.channels else "",
                        source="favorite",
                    )
                    await self.db.update_futbol_favorite(fav.id, last_event_key=ev_key)
                except Exception as exc:
                    logger.warning("Error creando programación desde favorito '%s': %s", fav.keyword, exc)

    async def tick(self, *, now_ts: float | None = None, force_refresh: bool = False) -> dict[str, int]:
        """Ejecuta una pasada del planificador (usable directamente en tests)."""
        now = float(now_ts if now_ts is not None else time.time())
        counts = {"matched": 0, "reminded": 0, "executed": 0, "conflicts": 0, "failed": 0}
        owner_id = int(getattr(self.config, "owner_id", 0) or 0)

        favorites = await self.db.list_futbol_favorites(enabled_only=True)
        schedules = await self.db.list_futbol_schedules(statuses=("pending", "reminded"), limit=100)
        if not favorites and not schedules:
            return counts

        has_imminent = any(s.start_ts <= int(now) + 1200 for s in schedules)
        _base, matches, tz_name = await self._ensure_agenda(force=(force_refresh or has_imminent))
        if favorites and matches:
            before_ids = len(schedules)
            await self._sync_favorites_to_schedules(favorites, matches, tz_name, now)
            schedules = await self.db.list_futbol_schedules(statuses=("pending", "reminded"), limit=100)
            counts["matched"] = max(0, len(schedules) - before_ids)

        for sched in schedules:
            is_owner = int(sched.user_id) == owner_id
            remind_at = int(sched.start_ts) - (max(1, int(sched.lead_minutes)) * 60)

            # 1) Ventana de recordatorio previo
            if sched.status == "pending" and int(now) >= remind_at and int(now) < int(sched.start_ts) + 3600:
                when_txt = format_local_time_hm(sched.start_ts, tz_name)
                act_lbl = ACTION_LABELS.get(sched.action, sched.action)
                q_lbl = f"{sched.target_height}p" if sched.target_height else "Mejor disponible"
                note = (
                    "Se iniciará automáticamente a la hora marcada."
                    if sched.action in {"dvr", "live", "livedvr"}
                    else "Pulsa un botón abajo para abrir el partido:"
                )
                msg_txt = (
                    f"⏰ <b>Recordatorio de partido</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"├ <b>Evento:</b> <b>{html.escape(sched.match_title)}</b>\n"
                    f"├ <b>Liga:</b> <code>{html.escape(sched.sport or 'Deportes')}</code>\n"
                    f"├ <b>Hora:</b> <code>{html.escape(when_txt)}</code>\n"
                    f"├ <b>Acción:</b> <code>{html.escape(act_lbl)}</code> · <code>{html.escape(q_lbl)}</code>\n"
                    f"└ {note}"
                )
                await self._send_html(
                    sched.chat_id,
                    msg_txt,
                    reply_markup=build_reminder_keyboard(sched, is_owner=is_owner),
                )
                new_st = "done" if sched.action == "alert" else "reminded"
                await self.db.update_futbol_schedule_status(sched.schedule_id, new_st)
                counts["reminded"] += 1
                if sched.action == "alert":
                    continue
                sched.status = "reminded"

            # 2) Hora de arranque automático (DVR / Live RTMP / Live+DVR)
            if sched.action in {"dvr", "live", "livedvr"} and sched.status in {"pending", "reminded"} and int(now) >= int(sched.start_ts):
                if int(now) > int(sched.start_ts) + 5400:
                    await self.db.update_futbol_schedule_status(
                        sched.schedule_id,
                        "failed",
                        last_error="Evento vencido (>90 min desde hora programada).",
                    )
                    counts["failed"] += 1
                    continue

                if sched.action in {"live", "livedvr"} and not is_owner:
                    await self.db.update_futbol_schedule_status(
                        sched.schedule_id,
                        "failed",
                        last_error="Solo el dueño puede iniciar transmisiones Live RTMP.",
                    )
                    counts["failed"] += 1
                    continue

                if sched.action in {"live", "livedvr"} and self.rtmp_manager is not None and self.rtmp_manager.is_active():
                    cur_st = self.rtmp_manager.get_status()
                    cur_name = cur_st.match_title if cur_st else "Directo activo"
                    await self._send_html(
                        sched.chat_id,
                        f"⚠️ <b>Conflicto de horario RTMP</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"├ <b>En curso:</b> <code>{html.escape(cur_name[:60])}</code>\n"
                        f"├ <b>Programado:</b> <b>{html.escape(sched.match_title)}</b>\n"
                        f"└ No se cortó la transmisión actual. Elige qué hacer:",
                        reply_markup=build_reminder_keyboard(sched, is_owner=is_owner, conflict=True),
                    )
                    await self.db.update_futbol_schedule_status(
                        sched.schedule_id,
                        "skipped_conflict",
                        last_error="Ya había otro directo RTMP activo.",
                    )
                    counts["conflicts"] += 1
                    continue

                matched_ev = self.find_matching_event(sched, matches, tz_name)
                if self._runner_cb is None:
                    await self.db.update_futbol_schedule_status(
                        sched.schedule_id,
                        "failed",
                        last_error="Ejecutor de eventos no conectado.",
                    )
                    counts["failed"] += 1
                    continue

                await self.db.update_futbol_schedule_status(sched.schedule_id, "running")
                try:
                    ok, detail = await self._runner_cb(sched, matched_ev, False)
                except Exception as exc:
                    safe_err = mask_url_credentials(str(exc))[:180]
                    logger.warning("Fallo ejecutando programación %s (%s): %s", sched.schedule_id, sched.match_title, safe_err)
                    ok, detail = False, safe_err

                if ok:
                    await self.db.update_futbol_schedule_status(sched.schedule_id, "done")
                    counts["executed"] += 1
                    await self._send_html(
                        sched.chat_id,
                        f"✅ <b>Evento programado iniciado</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"├ <b>Evento:</b> <b>{html.escape(sched.match_title)}</b>\n"
                        f"├ <b>Acción:</b> <code>{html.escape(ACTION_LABELS.get(sched.action, sched.action))}</code>\n"
                        f"└ {html.escape(mask_url_credentials(detail)[:180])}",
                    )
                else:
                    safe_detail = mask_url_credentials(detail)[:180]
                    await self.db.update_futbol_schedule_status(
                        sched.schedule_id,
                        "failed",
                        last_error=safe_detail,
                    )
                    counts["failed"] += 1
                    await self._send_html(
                        sched.chat_id,
                        f"❌ <b>No se pudo iniciar evento programado</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"├ <b>Evento:</b> <b>{html.escape(sched.match_title)}</b>\n"
                        f"└ <code>{html.escape(safe_detail or 'Sin señales disponibles')}</code>",
                    )

        return counts
