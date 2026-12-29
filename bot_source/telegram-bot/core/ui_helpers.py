"""Utilidades de interfaz Telegram: barras de progreso, formateadores y teclados inline."""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import html as _html
import logging
import time
from typing import TYPE_CHECKING, Any

logger = logging.getLogger("hydrocompress.ui_helpers")

from hydrogram.enums import ParseMode
from hydrogram.errors import BadRequest, FloodWait, MessageNotModified
from hydrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

if TYPE_CHECKING:
    from core.animeyt import AnimeYTSearchResult
    from core.apk_stores import ApkAppDetails, ApkSearchResult, ApkVersionOption
    from core.archive_tools import WorkspaceEntry
    from core.compucalitv import CompucaliSearchResult, CompucaliServerCandidate
    from core.database import WatchedChannelRecord
    from core.ffmpeg_engine import CompressionOptions
    from core.host_extractors import HostFolder
    from core.resource_monitor import OwnerTelemetry
    from core.series_extractor import SeasonInfo, SeriesCatalog
    from core.unified_search import UnifiedSearchItem
    from core.uploader import AudioTrackOption, UrlQualityOption
    from core.web_sniffer import DetectedChapter

DIVIDER = "━━━━━━━━━━━━━━━━━━━━"


def safe_code(value: object, max_len: int = 80, fallback: str = "N/D") -> str:
    """Sanitiza texto dinámico antes de insertarlo dentro de spans Markdown (`...`)."""
    raw = str(value if value is not None else "")
    raw = raw.encode("utf-8", "ignore").decode("utf-8", "ignore")
    cleaned = "".join(ch if (ch >= " " and ch != "`") else ("'" if ch == "`" else " ") for ch in raw)
    collapsed = " ".join(cleaned.split()).strip()
    if not collapsed:
        return fallback
    return collapsed[:max(1, max_len)]


def safe_code_words(value: object, max_len: int = 80, fallback: str = "N/D") -> str:
    """Sanitiza texto y corta sin romper a mitad de palabra si excede max_len."""
    raw = str(value if value is not None else "")
    raw = raw.encode("utf-8", "ignore").decode("utf-8", "ignore")
    cleaned = "".join(ch if (ch >= " " and ch != "`") else ("'" if ch == "`" else " ") for ch in raw)
    collapsed = " ".join(cleaned.split()).strip()
    if not collapsed:
        return fallback
    if len(collapsed) <= max_len:
        return collapsed
    cut_idx = max_len - 3
    space_idx = collapsed.rfind(" ", 0, cut_idx)
    if space_idx > max_len // 3:
        return collapsed[:space_idx].strip() + "..."
    return collapsed[:cut_idx].strip() + "..."



def strip_markdown(text: str) -> str:
    """Convierte un mensaje Markdown simple en texto plano seguro ante errores de entidad."""
    return (
        (text or "")
        .replace("**", "")
        .replace("__", "")
        .replace("```", "")
        .replace("`", "")
    )


async def safe_send_message(client: Any, chat_id: int, text: str, **kwargs: Any) -> Any:
    """Envía mensaje con respaldo automático en texto plano ante EntityBoundsInvalid."""
    try:
        return await client.send_message(chat_id, text[:4090], **kwargs)
    except BadRequest as exc:
        err_name = type(exc).__name__.lower()
        err_msg = str(exc).upper()
        if "entity" in err_name or "ENTITY_BOUNDS_INVALID" in err_msg or "PARSE" in err_msg or "TOO_LONG" in err_msg:
            retry_kwargs = dict(kwargs)
            retry_kwargs["parse_mode"] = ParseMode.DISABLED
            return await client.send_message(chat_id, strip_markdown(text)[:4000], **retry_kwargs)
        raise


async def safe_reply_text(message: Any, text: str, **kwargs: Any) -> Any:
    """Responde a un mensaje con respaldo automático en texto plano ante EntityBoundsInvalid."""
    try:
        return await message.reply_text(text[:4090], **kwargs)
    except BadRequest as exc:
        err_name = type(exc).__name__.lower()
        err_msg = str(exc).upper()
        if "entity" in err_name or "ENTITY_BOUNDS_INVALID" in err_msg or "PARSE" in err_msg or "TOO_LONG" in err_msg:
            retry_kwargs = dict(kwargs)
            retry_kwargs["parse_mode"] = ParseMode.DISABLED
            return await message.reply_text(strip_markdown(text)[:4000], **retry_kwargs)
        raise


async def safe_edit_text(message: Any, text: str, **kwargs: Any) -> Any:
    """Edita un mensaje ignorando MessageNotModified y cayendo a texto plano ante EntityBoundsInvalid."""
    try:
        return await message.edit_text(text[:4090], **kwargs)
    except MessageNotModified:
        return None
    except BadRequest as exc:
        err_name = type(exc).__name__.lower()
        err_msg = str(exc).upper()
        if "entity" in err_name or "ENTITY_BOUNDS_INVALID" in err_msg or "PARSE" in err_msg or "TOO_LONG" in err_msg:
            retry_kwargs = dict(kwargs)
            retry_kwargs["parse_mode"] = ParseMode.DISABLED
            return await message.edit_text(strip_markdown(text)[:4000], **retry_kwargs)
        raise


def human_size(num_bytes: float | int) -> str:
    val = max(0.0, float(num_bytes or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


def human_duration(seconds: float | int) -> str:
    total = max(0, int(round(float(seconds or 0))))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}h {m:02d}m {s:02d}s"
    if m > 0:
        return f"{m:d}m {s:02d}s"
    return f"{s:d}s"


def render_progress_bar(percent: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, float(percent)))
    filled = int(round((pct / 100.0) * width))
    return "█" * filled + "░" * (width - filled)


class ProgressUpdater:
    """Actualiza un mensaje de estado en Telegram respetando FloodWait e intervalo mínimo."""

    def __init__(self, message: Any, min_interval_sec: float = 3.5) -> None:
        self.message = message
        self.min_interval_sec = max(2.0, float(min_interval_sec))
        self._last_edit_at = 0.0
        self._last_text = ""
        self._lock = asyncio.Lock()

    async def update(
        self,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        force: bool = False,
    ) -> None:
        if self.message is None:
            return
        async with self._lock:
            now = time.monotonic()
            if not force and (now - self._last_edit_at) < self.min_interval_sec:
                return
            if text == self._last_text and not force:
                return
            try:
                await safe_edit_text(
                    self.message,
                    text,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
                self._last_edit_at = time.monotonic()
                self._last_text = text
            except FloodWait as fw:
                wait_s = min(float(getattr(fw, "value", 5) or 5) + 0.5, 25.0)
                self._last_edit_at = time.monotonic() + wait_s
            except Exception:
                with contextlib.suppress(Exception):
                    self._last_edit_at = time.monotonic()


class TransferProgressTracker:
    """Calcula velocidad sostenida sobre ventana deslizante y tiempo restante estimado (ETA)."""

    def __init__(self, window_sec: float = 6.0) -> None:
        now = time.monotonic()
        self._start_ts = now
        self._window_sec = max(2.0, float(window_sec))
        self._samples: deque[tuple[float, int]] = deque([(now, 0)])
        self._ema_bps = 0.0

    def update(
        self,
        done: int,
        total: int,
        reported_speed: float = 0.0,
    ) -> tuple[float, float]:
        now = time.monotonic()
        done_i = max(0, int(done))

        if self._samples and (now - self._samples[-1][0]) < 0.25:
            self._samples[-1] = (now, done_i)
        else:
            self._samples.append((now, done_i))

        cutoff = now - self._window_sec
        while len(self._samples) > 2 and self._samples[1][0] <= cutoff:
            self._samples.popleft()

        anchor_ts, anchor_bytes = self._samples[0]
        elapsed = now - self._start_ts

        if reported_speed > 0:
            inst_bps = float(reported_speed)
            self._ema_bps = inst_bps if self._ema_bps <= 0 else (0.35 * inst_bps + 0.65 * self._ema_bps)
        elif total > 0 and done_i >= total and elapsed > 0.05:
            avg_bps = done_i / max(0.2, elapsed)
            self._ema_bps = avg_bps if self._ema_bps <= 0 else (0.5 * avg_bps + 0.5 * self._ema_bps)
        elif elapsed < 1.2:
            # Evita inflar la velocidad con ráfagas iniciales del buffer TCP en el primer segundo.
            if elapsed >= 0.8 and done_i > 0:
                self._ema_bps = done_i / max(1.0, elapsed)
        else:
            span = max(0.5, now - anchor_ts)
            win_bps = max(0.0, (done_i - anchor_bytes) / span)
            self._ema_bps = win_bps if self._ema_bps <= 0 else (0.45 * win_bps + 0.55 * self._ema_bps)

        speed = self._ema_bps
        eta = 0.0
        if speed > 64.0 and total > done_i:
            eta = (total - done_i) / speed
        return speed, eta


def format_progress_card(
    *,
    title: str,
    filename: str = "",
    percent: float | None = None,
    done_bytes: int = 0,
    total_bytes: int = 0,
    speed_text: str = "",
    eta_sec: float = 0.0,
    resolution: str = "",
    extra_line: str = "",
    job_id: str = "",
    owner_telemetry: OwnerTelemetry | None = None,
) -> str:
    """Panel de progreso con bloques uniformes y datos operativos agrupados."""
    lines: list[str] = [
        f"📊 **HYDROCOMPRESS · {title}**",
        f"`{DIVIDER}`",
        "📁 **TRABAJO ACTUAL**",
    ]
    if filename:
        lines.append(f"├ Archivo: `{safe_code(filename, 46)}`")
    if resolution and resolution.strip().lower() not in {"archivo", "documento", "n/d"}:
        lines.append(f"└ Resolución: `{safe_code(resolution.strip(), 28)}`")
    if percent is not None:
        pct = max(0.0, min(100.0, float(percent)))
        lines.extend(["", "📈 **PROGRESO**", f"└ `{render_progress_bar(pct)}` `{pct:.1f}%`"])
    if total_bytes > 0 or done_bytes > 0:
        lines.extend(["", "📦 **TRANSFERENCIA**"])
        data_lbl = f"{human_size(done_bytes)} / {human_size(total_bytes)}" if total_bytes > 0 else human_size(done_bytes)
        lines.append(f"├ Datos: `{data_lbl}`")
        spd_lbl = speed_text.strip() or "Calculando..."
        eta_lbl = human_duration(eta_sec) if eta_sec > 0.5 else "Calculando..."
        lines.append(f"└ Velocidad: `{spd_lbl}` · ETA: `{eta_lbl}`")
    elif speed_text or eta_sec > 0.5:
        lines.extend(["", "📦 **TRANSFERENCIA**"])
        spd_lbl = speed_text.strip() or "Calculando..."
        eta_lbl = human_duration(eta_sec) if eta_sec > 0.5 else "Calculando..."
        lines.append(f"└ Velocidad: `{spd_lbl}` · ETA: `{eta_lbl}`")
    if extra_line:
        lines.extend(["", "ℹ️ **DETALLES**", extra_line])
    if owner_telemetry is not None:
        ram_used = human_size(owner_telemetry.ram_used_bytes)
        ram_tot = human_size(owner_telemetry.ram_total_bytes)
        disk_free = human_size(owner_telemetry.disk_free_bytes)
        lines.extend([
            "",
            "🖥️ **TELEMETRÍA DEL SERVIDOR**",
            f"├ CPU: `{owner_telemetry.cpu_pct:.1f}%` · RAM: `{ram_used}/{ram_tot}`",
            f"└ Disco libre: `{disk_free}` · Hilos: `{owner_telemetry.active_threads}`",
        ])
    if job_id:
        lines.extend(["", f"🆔 **TRABAJO:** `{safe_code(job_id, 24)}`"])
    return "\n".join(lines)
def html_esc(value: object, max_len: int = 0) -> str:
    """Escapa texto para mensajes ParseMode.HTML respetando límite opcional."""
    txt = str(value if value is not None else "")
    if max_len > 0 and len(txt) > max_len:
        txt = txt[: max(1, max_len - 1)].rstrip() + "…"
    return _html.escape(txt)


def build_html_nav_footer(
    *,
    back_cb: str = "",
    back_label: str = "⬅️ Volver",
    include_home: bool = True,
    close_cb: str = "",
    close_label: str = "❌ Cerrar",
) -> list[InlineKeyboardButton]:
    """Fila estándar de navegación inferior para teclados unificados."""
    row: list[InlineKeyboardButton] = []
    if back_cb:
        row.append(InlineKeyboardButton(back_label, callback_data=back_cb))
    if include_home:
        row.append(InlineKeyboardButton("🏠 Menú", callback_data="menu:home"))
    if close_cb:
        row.append(InlineKeyboardButton(close_label, callback_data=close_cb))
    return row


def format_status_card(
    kind: str,
    title: str,
    detail: str = "",
    hint: str = "",
) -> str:
    """Panel breve de estado con cabecera y bloques uniformes."""
    icon_map = {
        "ok": "🟢",
        "warn": "🟡",
        "error": "🔴",
        "info": "🔵",
        "wait": "⏳",
    }
    icon = icon_map.get(kind, "🔵")
    lines = [
        f"📋 **HYDROCOMPRESS · {safe_code(title, 100)}**",
        f"`{DIVIDER}`",
        f"{icon} **ESTADO**",
    ]
    if detail:
        lines.extend(["", detail])
    if hint:
        lines.extend(["", f"💡 _{hint}_"])
    return "\n".join(lines)


def format_home_card(
    is_owner: bool,
    *,
    auto_mode: bool = False,
    active_count: int = 0,
    pending_count: int = 0,
    concurrency_limit: int = 1,
    canal_label: str = "Este chat",
    session_label: str = "Desconectada",
) -> str:
    """Panel principal de /start con la misma jerarquía visual del explorador /ls."""
    if active_count or pending_count:
        queue_badge = f"{active_count}/{concurrency_limit} activos · {pending_count} en espera"
        queue_state = "🟡 EN PROCESO"
    else:
        queue_badge = "Libre · 0 en curso"
        queue_state = "🟢 LIBRE"

    auto_badge = "🟢 ACTIVADO" if auto_mode else "⚪ DESACTIVADO"
    session_text = safe_code(session_label, 32)
    session_state = "🟢 VINCULADA" if session_label and session_label.lower() not in {"desconectada", "no vinculada", "sin vincular"} else "⚪ NO VINCULADA"
    role_hdr = "👑 **HYDROCOMPRESS 4.0 · CENTRO DE CONTROL**" if is_owner else "🌊 **HYDROCOMPRESS 4.0**"

    return "\n".join(
        [
            role_hdr,
            f"`{DIVIDER}`",
            "📍 **PANEL PRINCIPAL**",
            "Envía videos, archivos, enlaces, torrents o explora el catálogo.",
            "",
            "📊 **ESTADO DE TRABAJOS**",
            f"├ Cola: `{queue_badge}`",
            f"└ Estado: `{queue_state}`",
            "",
            "⚙️ **CONFIGURACIÓN**",
            f"├ Destino (/canal): `{safe_code(canal_label, 32)}`",
            f"├ Cuenta 4 GB: `{session_text}` · {session_state}",
            f"└ Modo Lotes (/auto): `{auto_badge}`",
            "",
            "🧭 **ACCESO RÁPIDO**",
            "Usa los botones del menú para abrir herramientas, ajustes y catálogo.",
        ]
    )


def build_search_prompt_keyboard(cancel_cb: str = "menu:cancel_input") -> InlineKeyboardMarkup:
    """Teclado ligero cuando el bot espera una consulta de búsqueda por texto."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
                InlineKeyboardButton("❌ Cancelar", callback_data=cancel_cb),
            ]
        ]
    )


def format_user_settings_card(
    *,
    auto_mode: bool,
    canal_label: str,
    has_thumb: bool,
    watermark_text: str = "",
    watermark_pos: str = "br",
    watched_count: int = 0,
    eff_conc: int = 1,
    user_ceiling: int = 1,
    global_user_cap: int = 1,
    has_custom_cap: bool = False,
    active_jobs: int = 0,
    pending_jobs: int = 0,
    send_as_document: bool = False,
    ls_capture_mode: bool = False,
    has_personal_channel: bool = False,
) -> str:
    """Panel de preferencias personales con jerarquía visual uniforme."""
    pos_labels = {"tl": "Arriba Izq.", "tr": "Arriba Der.", "bl": "Abajo Izq.", "br": "Abajo Der."}
    wm_pos_lbl = pos_labels.get((watermark_pos or "br").lower(), watermark_pos or "br")
    wm_lbl = f"{safe_code(watermark_text, 28)} ({wm_pos_lbl})" if watermark_text else "Desactivada"
    conc_note = "estricto en orden" if eff_conc == 1 else "estricto simultáneo"
    ceiling_note = f"asignado · global: {global_user_cap}" if has_custom_cap else "global"
    send_lbl = "Documento" if send_as_document else "Video"
    canal_suffix = " (propio)" if has_personal_channel else ""
    return "\n".join(
        [
            "⚙️ **HYDROCOMPRESS · AJUSTES PERSONALES**",
            f"`{DIVIDER}`",
            "📊 **CAPACIDAD Y ACTIVIDAD**",
            f"├ Simultáneas: `{eff_conc} / {user_ceiling}` *({conc_note})*",
            f"├ Límite permitido: `{user_ceiling}` *({ceiling_note})*",
            f"└ Trabajos: `{active_jobs} activos · {pending_jobs} en cola`",
            "",
            "⚙️ **PREFERENCIAS**",
            f"├ Envío: `{send_lbl}`",
            f"├ Modo Lotes (/auto): `{'🟢 ACTIVADO' if auto_mode else '⚪ DESACTIVADO'}`",
            f"├ Captura (/ls): `{'🟢 ACTIVADA' if ls_capture_mode else '⚪ DESACTIVADA'}`",
            f"└ Canal destino (/canal): `{safe_code(canal_label, 32)}`{canal_suffix}",
            "",
            "🧩 **PERSONALIZACIÓN Y VIGILANCIA**",
            f"├ Canales seguidos: `{watched_count}`",
            f"├ Miniatura: `{'Personalizada' if has_thumb else 'Automática'}`",
            f"└ Marca de agua: `{wm_lbl}`",
            "",
            "💡 _Con límite 1, los archivos se procesan en orden FIFO, uno tras otro._",
        ]
    )

def build_user_settings_keyboard(
    *,
    auto_mode: bool,
    has_thumb: bool,
    has_watermark: bool,
    eff_conc: int = 1,
    user_ceiling: int = 1,
    send_as_document: bool = False,
    ls_capture_mode: bool = False,
    has_personal_channel: bool = False,
    watermark_pos: str = "br",
) -> InlineKeyboardMarkup:
    ceiling = max(1, min(12, int(user_ceiling or 1)))
    cur = max(1, min(ceiling, int(eff_conc or 1)))
    rows: list[list[InlineKeyboardButton]] = []
    if ceiling <= 6:
        conc_row = [
            InlineKeyboardButton(
                f"✅ {n}" if n == cur else f"{n}",
                callback_data=f"menu:ujobs:{n}",
            )
            for n in range(1, ceiling + 1)
        ]
        rows.append(conc_row)
    else:
        dec_val = max(1, cur - 1)
        inc_val = min(ceiling, cur + 1)
        rows.append(
            [
                InlineKeyboardButton("➖ 1", callback_data=f"menu:ujobs:{dec_val}"),
                InlineKeyboardButton(f"Simultáneas: {cur}/{ceiling}", callback_data=f"menu:ujobs:{cur}"),
                InlineKeyboardButton("➕ 1", callback_data=f"menu:ujobs:{inc_val}"),
            ]
        )

    doc_lbl = "📎 Envío: Documento" if send_as_document else "🎬 Envío: Video"
    auto_lbl = "⚡ Lotes /auto: ON" if auto_mode else "⚡ Lotes /auto: OFF"
    ls_cap_lbl = "📁 Captura /ls: ON" if ls_capture_mode else "📁 Captura /ls: OFF"
    rows.append(
        [
            InlineKeyboardButton(doc_lbl, callback_data="menu:toggle_doc"),
            InlineKeyboardButton(auto_lbl, callback_data="menu:toggle_auto_cfg"),
        ]
    )
    rows.append([InlineKeyboardButton(ls_cap_lbl, callback_data="menu:toggle_lscapture")])

    rows.append(
        [
            InlineKeyboardButton("📡 Canales / Series", callback_data="ch:list"),
            InlineKeyboardButton("📊 Estadísticas", callback_data="menu:stats"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("🎯 Guía /canal", callback_data="menu:tip_canal"),
            InlineKeyboardButton("🖼️ Guía Miniatura", callback_data="menu:tip_thumb"),
        ]
    )
    if has_watermark:
        pos_short = (watermark_pos or "br").upper()
        rows.append(
            [
                InlineKeyboardButton(f"📐 Pos. Marca: {pos_short}", callback_data="menu:cycle_wm_pos"),
                InlineKeyboardButton("🗑️ Quitar Marca", callback_data="menu:del_wm"),
            ]
        )
    clear_row: list[InlineKeyboardButton] = []
    if has_thumb:
        clear_row.append(InlineKeyboardButton("🗑️ Quitar Miniatura", callback_data="menu:del_thumb"))
    if has_personal_channel:
        clear_row.append(InlineKeyboardButton("🏠 Quitar Canal", callback_data="menu:clear_canal"))
    if clear_row:
        rows.append(clear_row)
    rows.append([InlineKeyboardButton("⬅️ Volver al Menú", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def format_help_card(category: str = "main", is_owner: bool = False) -> str:
    """Guía interactiva por categorías para /help."""
    cat = (category or "main").strip().lower()
    aliases = {
        "paginas": "sites",
        "páginas": "sites",
        "sitios": "sites",
        "servers": "sites",
        "servidores": "sites",
        "buscadores": "search",
        "archivos": "files",
        "ajustes": "settings",
    }
    cat = aliases.get(cat, cat)
    if cat == "sites":
        return (
            "🌐 **Guía · Páginas y Servidores Compatibles**\n"
            f"`{DIVIDER}`\n"
            "🎬 **Cine, Series y TV en Vivo:**\n"
            "`CompucaliTV` · `Gatonplay` · `Mega-MKV` · `Cuevana3w` · `Fútbol Libre`\n\n"
            "🌸 **Anime, Donghua y Manga:**\n"
            "`AnimeYT` · `AnimeFLV` · `SeriesDonghua` · `DonghuaLife` · `Xiansear` · `SubManhwa` · `Olympus`\n\n"
            "🎮 **Juegos PC, APKs y Libros:**\n"
            "`DODI Repacks` · `Gamezfull` · `Uptodown` · `APKPure` · `Open Library` · `Google Books` · `Gutenberg`\n\n"
            "☁️ **Servidores de Descarga (Archivos y Carpetas):**\n"
            "`MediaFire` · `Mega.nz` · `Google Drive` · `OneDrive` · `Pixeldrain` · `GoFile` · `Buzzheavier` · `FuckingFast` · "
            "`1Fichier` · `TeraBox` · `Dropbox` · `Yandex Disk` · `Krakenfiles` · `Qiwi` · `Bunkr` · `DataNodes` · "
            "`MegaUp` · `VikingFile` · `Transfer.it` · `WeTransfer` · `Filemail` · `SwissTransfer` · `Files.fm` · "
            "`FileDitch` · `Fireload` · `Sendspace` · `Send.cm` · `ShareMods` · `UploadRar` · `DailyUploads` · "
            "`Drop.download` · `DevUploads` · `Racaty` · `Douploads` · `File-Upload` · `Upfiles` · `Workupload` · "
            "`ModsFire` · `Akirabox` · `Ranoz` · `Rootz` · `1Cloudfile` · `Hexload` · `UsersDrive` · `Uploady` · "
            "`DesiUpload` · `Bowfile` · `FileTransfer.io` · `Fastupload.io` · `Ufile.io` · `GigaFile` · `UploadHaven` · "
            "`Catbox` · `TmpFiles` · `Filebin` · `0x0.st` · `Uguu` · `Pomf2` · `Archive.org` · `SourceForge` · `HuggingFace` · `GitHub Raw`\n\n"
            "▶️ **Video, Streaming y Redes:**\n"
            "`YouTube` · `Spotify` · `SoundCloud` · `TikTok (sin marca)` · `Instagram` · `X/Twitter` · `Facebook` · "
            "`Pinterest` · `Reddit` · `Streamtape` · `MixDrop` · `Voe.sx` · `Filemoon` · `Doodstream` · `StreamWish` · "
            "`VidHide` · `Vidoza` · `LuluStream` · `VideoApp` · `HLS/M3U8` · `Magnets/Torrents` · sitios de `yt-dlp` y detección web automática"
        )
    if cat == "search":
        return (
            "🔎 **Guía · Buscadores y Catálogos**\n"
            f"`{DIVIDER}`\n"
            "├ `/buscar <texto>` — Cine, Series, Gatonplay, Anime, Donghuas y Manga\n"
            "├ `/futbol` — Agenda en vivo, emisión RTMP (global o personal) y DVR\n"
            "├ `/gaton <texto|url>` · `/estrenos` · `/ranking`\n"
            "├ `/anime <nombre>` · `/manga <nombre>` (descarga `.cbz`/`.zip`)\n"
            "├ `/youtube <texto>` (o `@bot <texto>` en cualquier chat)\n"
            "├ `/musica <canción|url>` · `/letra <canción>` (con carátula y `.lrc`)\n"
            "├ `/social <url>` — TikTok sin marca, Instagram, X, Facebook, Pinterest, Reddit\n"
            "└ `/apk <app>` · `/pcgames <juego>` · `/libros <título|autor>`"
        )
    if cat == "files":
        return (
            "📁 **Guía · Descargas, Compresión y `/ls`**\n"
            f"`{DIVIDER}`\n"
            "├ **Video directo** — Abre panel H.265 / AV1 / H.264 / 2-Pass / Remux / MP3\n"
            "├ **Archivo o enlace no-video** — Descarga directa y guardado en `/ls`\n"
            "├ `/leech <url|magnet>` — Descarga sin recomprimir\n"
            "├ `/ls` — Explorador del servidor (enlaces HTTP directos y TTL 48h)\n"
            "├ `/pack [ruta]` — Comprime en `.zip`, `.7z` o `.rar` (con clave y partes)\n"
            "├ `/unzip <ruta|url> [clave]` — Extrae `.zip`, `.rar`, `.7z` y multipartes\n"
            "└ `/mediainfo` y `/ss [hd]` — Ficha técnica y capturas (responde a un video)"
        )
    if cat == "settings":
        return (
            "⚙️ **Guía · Ajustes, Canales y Vigilancia**\n"
            f"`{DIVIDER}`\n"
            "├ `/auto` — Encola videos seguidos automáticamente con tu preset\n"
            "├ `/canal <id|@canal|aqui|off>` — Define el chat/canal destino\n"
            "├ `/canales [url]` y `/seguir <url>` — Alertas y descarga de estrenos\n"
            "├ `/futbol rtmp <url> <clave>` — Configura tu RTMP personal o usa el global\n"
            "├ `/setthumb` · `/delthumb` — Miniatura personalizada (responde a foto)\n"
            "└ `/setwatermark [tl|tr|bl|br] texto` · `/delwatermark` — Marca de agua"
        )
    if cat == "admin" and is_owner:
        return (
            "🛠️ **Guía · Administración (Dueño)**\n"
            f"`{DIVIDER}`\n"
            "├ `/admin` — Panel principal, acceso, hilos, alertas y subida >2 GB\n"
            "├ `/live` · `/usage` · `/logs [err|file]` — Monitor y consumo Pelican\n"
            "├ `/audit` · `/incidentes` — Diagnóstico integral de módulos\n"
            "├ `/users` · `/adduser` · `/deluser` — Lista blanca de acceso\n"
            "├ `/proxy` · `/seturl` · `/setdump` · `/login` · `/logout`\n"
            "└ `/update` · `/restart` · `/purge` · `/cancelall`"
        )
    return (
        "❓ **Guía Rápida · HydroCompress 4.0**\n"
        f"`{DIVIDER}`\n"
        "Envía directamente cualquier **video**, **archivo comprimido**, **enlace web** o **magnet**.\n\n"
        "├ **Cola y Estado:** `/queue` · `/stats` · `/cancel` · `/id`\n"
        "├ **Explorador Servidor:** `/ls` · `/pack` · `/unzip` · `/leech`\n"
        "├ **Páginas Compatibles:** pulsa **🌐 Páginas** o envía `/help paginas`\n"
        "└ **Menú Principal:** `/start`\n\n"
        "👇 *Elige una categoría para ver los detalles:*"
    )


def build_help_keyboard(active_cat: str = "main", is_owner: bool = False) -> InlineKeyboardMarkup:
    def _lbl(key: str, text: str) -> str:
        return f"• {text} •" if active_cat == key else text

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(_lbl("main", "🏠 Resumen"), callback_data="menu:help_cat:main"),
            InlineKeyboardButton(_lbl("sites", "🌐 Páginas"), callback_data="menu:help_cat:sites"),
        ],
        [
            InlineKeyboardButton(_lbl("search", "🔎 Buscadores"), callback_data="menu:help_cat:search"),
            InlineKeyboardButton(_lbl("files", "📁 Archivos /ls"), callback_data="menu:help_cat:files"),
        ],
        [
            InlineKeyboardButton(_lbl("settings", "⚙️ Ajustes"), callback_data="menu:help_cat:settings"),
        ],
    ]
    if is_owner:
        rows[-1].append(InlineKeyboardButton(_lbl("admin", "🛠️ Comandos Admin"), callback_data="menu:help_cat:admin"))
    rows.append([InlineKeyboardButton("⬅️ Volver al Menú", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def build_main_menu_keyboard(is_owner: bool, auto_mode: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("🔎 Buscar Todo", callback_data="menu:buscar"),
            InlineKeyboardButton("🌸 Anime", callback_data="menu:animet"),
            InlineKeyboardButton("🎬 Gatonplay", callback_data="menu:gaton"),
        ],
        [
            InlineKeyboardButton("📱 APKs", callback_data="menu:apk"),
            InlineKeyboardButton("📚 Libros", callback_data="menu:libros"),
            InlineKeyboardButton("📖 Manga", callback_data="menu:manga"),
        ],
        [
            InlineKeyboardButton("⚽ Fútbol en Vivo", callback_data="fut:open"),
            InlineKeyboardButton("🎮 Juegos PC", callback_data="menu:pcgames"),
            InlineKeyboardButton("▶️ YouTube", callback_data="menu:youtube"),
        ],
        [
            InlineKeyboardButton("🔥 Estrenos", callback_data="menu:estrenos"),
            InlineKeyboardButton("📁 Archivos /ls", callback_data="ls:open:"),
            InlineKeyboardButton("📋 Cola", callback_data="menu:queue"),
        ],
        [
            InlineKeyboardButton("⚙️ Mis Ajustes", callback_data="menu:settings"),
            InlineKeyboardButton("📡 Canales", callback_data="ch:list"),
            InlineKeyboardButton("❓ Guía", callback_data="menu:help"),
        ],
    ]
    if is_owner:
        rows.append(
            [
                InlineKeyboardButton("🛠️ Centro Admin", callback_data="adm:refresh"),
                InlineKeyboardButton("📈 Monitor /live", callback_data="adm:live"),
                InlineKeyboardButton("🔄 Actualizar", callback_data="adm:update"),
            ]
        )
    return InlineKeyboardMarkup(rows)


def build_job_cancel_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛑 Cancelar trabajo", callback_data=f"job:cancel:{job_id}")]]
    )


def build_archive_password_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⏭️ Omitir / Probar otro servidor", callback_data=f"pw:skip:{job_id}")],
            [InlineKeyboardButton("❌ Cancelar trabajo", callback_data=f"pw:cancel:{job_id}")],
        ]
    )


def build_live_recording_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⏹️ Finalizar y Procesar", callback_data=f"job:stop_dvr:{job_id}"),
                InlineKeyboardButton("🛑 Cancelar DVR", callback_data=f"job:cancel:{job_id}"),
            ]
        ]
    )


PART_SIZE_CYCLE: tuple[int, ...] = (0, -1, 250, 500, 950, 1500)


def format_parts_mode_label(split_parts_mb: int, *, short: bool = False) -> str:
    if split_parts_mb < 0:
        return "Auto" if short else "Auto (TG/Disco)"
    if split_parts_mb > 0:
        return f"{split_parts_mb} MB"
    return "OFF" if short else "OFF (Solo falta disco)"


def build_compress_options_keyboard(
    job_id: str,
    opts: CompressionOptions,
    save_to_server: bool = False,
) -> InlineKeyboardMarkup:
    codec_lbl = {"x265": "H.265", "x264": "H.264", "av1": "AV1 10-bit"}.get(opts.codec, opts.codec)
    res_lbl = "Original" if opts.resolution == "original" else f"{opts.resolution}p"
    rate_lbl = f"{opts.target_mb} MB (2-Pass)" if opts.target_mb > 0 else f"CRF {opts.crf}"
    audio_lbl = {
        "aac_128": "AAC 128k",
        "aac_96": "AAC 96k",
        "opus_96": "Opus 96k",
        "copy": "Copiar",
        "mute": "Sin audio",
    }.get(opts.audio_mode, opts.audio_mode)
    fps_lbl = "Orig FPS" if opts.fps_limit == 0 else f"{opts.fps_limit} FPS"
    send_lbl = "📄 Documento" if opts.send_as_document else "🎬 Video"
    parts_lbl = format_parts_mode_label(getattr(opts, "split_parts_mb", 0))
    dest_lbl = "💾 Servidor (/ls · 48h)" if save_to_server else "📦 Enviar a Telegram"

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("▶️ COMPRIMIR AHORA", callback_data=f"opt:go:{job_id}"),
                InlineKeyboardButton("🎞️ Muestra 15s", callback_data=f"opt:sample:{job_id}"),
            ],
            [
                InlineKeyboardButton(f"Códec: {codec_lbl}", callback_data=f"opt:codec:{job_id}"),
                InlineKeyboardButton(f"Calidad: {rate_lbl}", callback_data=f"opt:crf:{job_id}"),
            ],
            [
                InlineKeyboardButton(f"Resolución: {res_lbl}", callback_data=f"opt:res:{job_id}"),
                InlineKeyboardButton(f"Preset: {opts.preset}", callback_data=f"opt:preset:{job_id}"),
            ],
            [
                InlineKeyboardButton(f"Audio: {audio_lbl}", callback_data=f"opt:audio:{job_id}"),
                InlineKeyboardButton(f"Contenedor: {opts.container.upper()}", callback_data=f"opt:cont:{job_id}"),
            ],
            [
                InlineKeyboardButton(f"FPS: {fps_lbl}", callback_data=f"opt:fps:{job_id}"),
                InlineKeyboardButton(f"Envío: {send_lbl}", callback_data=f"opt:doc:{job_id}"),
            ],
            [
                InlineKeyboardButton(
                    f"{'✅' if opts.hdr_to_sdr else '⬜'} HDR→SDR",
                    callback_data=f"opt:hdr:{job_id}",
                ),
                InlineKeyboardButton(
                    f"{'✅' if opts.auto_crop else '⬜'} AutoCrop",
                    callback_data=f"opt:crop:{job_id}",
                ),
                InlineKeyboardButton(
                    f"{'✅' if opts.burn_subtitles else '⬜'} Subs",
                    callback_data=f"opt:subs:{job_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"{'✅' if opts.loudnorm else '⬜'} Loudnorm",
                    callback_data=f"opt:loud:{job_id}",
                ),
                InlineKeyboardButton(
                    f"{'✅' if opts.deband else '⬜'} Deband",
                    callback_data=f"opt:deband:{job_id}",
                ),
                InlineKeyboardButton(
                    f"{'✅' if opts.anti_bloat else '⬜'} Anti-Engorde",
                    callback_data=f"opt:bloat:{job_id}",
                ),
            ],
            [
                InlineKeyboardButton(f"🧩 Partes al vuelo: {parts_lbl}", callback_data=f"opt:parts:{job_id}"),
            ],
            [
                InlineKeyboardButton(f"Destino: {dest_lbl}", callback_data=f"opt:dest:{job_id}"),
            ],
            [
                InlineKeyboardButton("🧹 Limpiar / Remux", callback_data=f"opt:remux_ui:{job_id}"),
                InlineKeyboardButton("⚡ Solo Remux MP4", callback_data=f"opt:remux_mp4:{job_id}"),
            ],
            [
                InlineKeyboardButton("🎵 Extraer Audio", callback_data=f"opt:audio_mp3:{job_id}"),
            ],
            [
                InlineKeyboardButton("📦 Empaquetar tal cual (ZIP/7z/RAR)", callback_data=f"opt:pack:{job_id}"),
            ],
            [
                InlineKeyboardButton("💾 Guardar como Preset", callback_data=f"opt:save:{job_id}"),
                InlineKeyboardButton("❌ Cancelar", callback_data=f"opt:cancel:{job_id}"),
            ],
        ]
    )


def build_url_quality_keyboard(
    job_id: str,
    qualities: list[UrlQualityOption],
    has_chapters: bool = False,
    audio_tracks: list[AudioTrackOption] | None = None,
    selected_audio_lang: str = "",
    is_non_video: bool = False,
    split_parts_mb: int = 0,
    save_to_server: bool = False,
    show_save_option: bool = False,
    has_parent_series: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if is_non_video:
        rows.append([InlineKeyboardButton("📥 Descargar (Leech · Documento)", callback_data=f"urlq:raw:{job_id}:0")])
        if show_save_option:
            rows.append([InlineKeyboardButton("💾 Guardar en Servidor (/ls · 48h)", callback_data=f"urlq:save:{job_id}:0")])
        rows.append([InlineKeyboardButton("❌ Cancelar", callback_data=f"urlq:cancel:{job_id}")])
        return InlineKeyboardMarkup(rows)

    if audio_tracks and len(audio_tracks) > 1:
        audio_row: list[InlineKeyboardButton] = []
        for tr in audio_tracks[:6]:
            is_sel = (selected_audio_lang == tr.lang_code) or (not selected_audio_lang and tr == audio_tracks[0])
            prefix = "✅" if is_sel else "🔊"
            audio_row.append(
                InlineKeyboardButton(
                    f"{prefix} {tr.label[:14]}",
                    callback_data=f"urlq:alang:{job_id}:{tr.lang_code[:12]}",
                )
            )
            if len(audio_row) == 3:
                rows.append(audio_row)
                audio_row = []
        if audio_row:
            rows.append(audio_row)

    for q in qualities[:6]:
        size_txt = f" (~{human_size(q.estimated_bytes)})" if q.estimated_bytes > 0 else ""
        rows.append(
            [
                InlineKeyboardButton(
                    f"🎬 {q.label}{size_txt} → Comprimir",
                    callback_data=f"urlq:comp:{job_id}:{q.height}",
                ),
                InlineKeyboardButton(
                    f"📥 {q.label} Leech",
                    callback_data=f"urlq:raw:{job_id}:{q.height}",
                ),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton("🎬 Mejor → Comprimir", callback_data=f"urlq:comp:{job_id}:0"),
            InlineKeyboardButton("📥 Mejor → Leech", callback_data=f"urlq:raw:{job_id}:0"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("🎵 Audio MP3", callback_data=f"urlq:mp3:{job_id}:0"),
        ]
    )
    parts_lbl = format_parts_mode_label(split_parts_mb)
    rows.append(
        [
            InlineKeyboardButton(
                f"🧩 Comprimir en partes: {parts_lbl}",
                callback_data=f"urlq:parts:{job_id}",
            )
        ]
    )
    if show_save_option:
        dest_lbl = "💾 Destino: Servidor (/ls · 48h)" if save_to_server else "📦 Destino: Enviar a Telegram"
        rows.append([InlineKeyboardButton(dest_lbl, callback_data=f"urlq:dest:{job_id}")])
    if has_chapters:
        rows.append([InlineKeyboardButton("📚 Ver Capítulos Detectados", callback_data=f"chap:list:{job_id}")])
    if has_parent_series:
        rows.append([InlineKeyboardButton("📺 Ver serie completa", callback_data=f"urlq:series:{job_id}")])
    rows.append([InlineKeyboardButton("❌ Cancelar", callback_data=f"urlq:cancel:{job_id}")])
    return InlineKeyboardMarkup(rows)


_SERVER_PROVIDER_NAMES: dict[str, str] = {
    "": "Auto",
    "auto": "Auto",
    "pixeldrain": "Pixeldrain",
    "gofile": "GoFile",
    "mediafire": "MediaFire",
    "mega": "Mega",
    "buzzheavier": "Buzzheavier",
    "1fichier": "1Fichier",
    "krakenfiles": "KrakenFiles",
    "transfer": "Transfer.it",
    "transferit": "Transfer.it",
    "megaup": "MegaUp",
    "vikingfile": "VikingFile",
    "datanodes": "DataNodes",
    "qiwi": "Qiwi.gg",
    "terabox": "TeraBox",
    "yandex": "Yandex Disk",
    "archive": "Archive.org",
    "sendcm": "Send.cm",
    "workupload": "Workupload",
    "modsfire": "ModsFire",
    "akirabox": "AkiraBox",
    "ranoz": "Ranoz",
    "rootz": "Rootz",
    "1cloudfile": "1CloudFile",
    "hexload": "HexLoad",
    "usersdrive": "UsersDrive",
    "uploady": "Uploady",
    "desiupload": "DesiUpload",
    "bowfile": "BowFile",
    "sharemods": "ShareMods",
    "uploadrar": "UploadRar",
    "dailyuploads": "DailyUploads",
    "dropdownload": "Drop.download",
    "devuploads": "DevUploads",
    "racaty": "Racaty",
    "douploads": "Douploads",
    "fileupload": "File-Upload",
    "upfiles": "Upfiles",
    "swisstransfer": "SwissTransfer",
    "wetransfer": "WeTransfer",
    "filemail": "Filemail",
    "filesfm": "Files.fm",
    "fileditch": "FileDitch",
    "fireload": "Fireload",
    "sendspace": "Sendspace",
    "filetransfer": "FileTransfer.io",
    "fastupload": "Fastupload.io",
    "ufile": "Ufile.io",
    "gigafile": "GigaFile",
    "onedrive": "OneDrive",
    "sourceforge": "SourceForge",
    "huggingface": "HuggingFace",
    "directbin": "Directo",
    "uploadhaven": "UploadHaven",
    "catbox": "Catbox",
    "tmpfiles": "TmpFiles",
    "filebin": "Filebin",
    "streamtape": "Streamtape",
    "mixdrop": "MixDrop",
    "voe": "VOE",
    "filemoon": "Filemoon",
    "doodstream": "Doodstream",
    "streamwish": "StreamWish",
    "vidhide": "VidHide",
    "vidoza": "Vidoza",
    "lulustream": "LuluStream",
    "embed": "Embeds",
    "magnet": "Magnet",
}


def format_server_provider_label(provider: str) -> str:
    p = (provider or "").strip().lower()
    return _SERVER_PROVIDER_NAMES.get(p, p.capitalize() if p else "Auto")


def build_server_select_keyboard(
    job_id: str,
    candidates: list[CompucaliServerCandidate],
    *,
    selected_height: int | None = None,
    max_buttons: int = 12,
) -> InlineKeyboardMarkup:
    """Construye el teclado de selección de servidor (Paso 2 tras elegir calidad)."""
    res_tag = f" ({selected_height}p)" if selected_height and selected_height > 0 else ""
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(f"⚡ Auto · Mejor servidor{res_tag}", callback_data=f"srv:auto:{job_id}")]
    ]
    shown = 0
    for idx, cand in enumerate(candidates):
        if shown >= max_buttons:
            break
        lbl = str(getattr(cand, "button_label", "") or getattr(cand, "label", "") or f"Servidor {idx + 1}")[:48]
        rows.append([InlineKeyboardButton(lbl, callback_data=f"srv:pick:{job_id}:{idx}")])
        shown += 1

    rows.append(
        [
            InlineKeyboardButton("⬅️ Cambiar calidad", callback_data=f"srv:back:{job_id}"),
            InlineKeyboardButton("❌ Cancelar", callback_data=f"srv:cancel:{job_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_secondary_server_retry_keyboard(
    retry_token: str,
    candidates: list[CompucaliServerCandidate],
    *,
    selected_height: int | None = None,
    max_buttons: int = 10,
) -> InlineKeyboardMarkup:
    """Teclado de respaldo tras fallo para reintentar al instante en otro servidor."""
    rows: list[list[InlineKeyboardButton]] = []
    if len(candidates) > 1:
        res_tag = f" ({selected_height}p)" if selected_height and selected_height > 0 else ""
        rows.append(
            [
                InlineKeyboardButton(
                    f"⚡ Probar auto restantes{res_tag}",
                    callback_data=f"srvr:auto:{retry_token}",
                )
            ]
        )
    for idx, cand in enumerate(candidates[:max_buttons]):
        lbl = str(getattr(cand, "button_label", "") or getattr(cand, "label", "") or f"Servidor {idx + 1}")[:48]
        rows.append([InlineKeyboardButton(f"🔁 {lbl}", callback_data=f"srvr:pick:{retry_token}:{idx}")])

    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"srvr:cancel:{retry_token}")])
    return InlineKeyboardMarkup(rows)


def build_sniffer_chapters_keyboard(
    job_id: str,
    chapters: list[DetectedChapter],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    chunk: list[InlineKeyboardButton] = []
    for ch in chapters[:16]:
        chunk.append(
            InlineKeyboardButton(
                f"Cap {ch.number}",
                callback_data=f"chap:one:{job_id}:{ch.index}",
            )
        )
        if len(chunk) == 4:
            rows.append(chunk)
            chunk = []
    if chunk:
        rows.append(chunk)

    rows.append(
        [
            InlineKeyboardButton("📥 Todos (Leech)", callback_data=f"chap:all_raw:{job_id}"),
            InlineKeyboardButton("🎬 Todos (Comprimir)", callback_data=f"chap:all_comp:{job_id}"),
        ]
    )
    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"chap:cancel:{job_id}")])
    return InlineKeyboardMarkup(rows)


SERIES_RESOLUTION_CYCLE: tuple[int, ...] = (0, 1080, 720, 480, 360)


def format_series_res_label(max_height: int, short: bool = False) -> str:
    if max_height and max_height > 0:
        return f"{max_height}p"
    return "Máx" if short else "Máxima"


def build_series_seasons_keyboard(
    job_id: str,
    catalog: SeriesCatalog,
    max_height: int = 0,
    action_kind: str = "leech",
    *,
    defer_upload: bool = False,
    can_watch: bool = True,
    save_to_server: bool = False,
    preferred_provider: str = "",
    show_provider_toggle: bool = False,
) -> InlineKeyboardMarkup:
    res_lbl = format_series_res_label(max_height, short=False)
    res_short = format_series_res_label(max_height, short=True)
    mode_lbl = "🎬 Comprimir" if action_kind == "compress" else "⚡ Leech"
    batch_lbl = "📦 Esperar lote → En orden" if defer_upload else "⚡ Subir al instante"
    dest_lbl = "💾 Servidor (48h)" if save_to_server else "📦 Telegram"
    rows: list[list[InlineKeyboardButton]] = []
    if catalog.current_episode is not None:
        cur = catalog.current_episode
        cur_tag = f"T{cur.season:02d}{cur.episode_label}"
        rows.append(
            [
                InlineKeyboardButton(
                    f"📥 Cap {cur_tag} ({res_short} · Leech)",
                    callback_data=f"ser:cur_raw:{job_id}",
                ),
                InlineKeyboardButton(
                    f"🎬 Comprimir {cur_tag} ({res_short})",
                    callback_data=f"ser:cur_comp:{job_id}",
                ),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(f"🎞️ Res: {res_lbl}", callback_data=f"ser:res:{job_id}"),
            InlineKeyboardButton(f"⚙️ Modo: {mode_lbl}", callback_data=f"ser:act:{job_id}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(f"📦 Entrega: {batch_lbl}", callback_data=f"ser:batch:{job_id}"),
            InlineKeyboardButton(f"Destino: {dest_lbl}", callback_data=f"ser:dest:{job_id}"),
        ]
    )
    if show_provider_toggle:
        prov_lbl = format_server_provider_label(preferred_provider)
        rows.append([InlineKeyboardButton(f"🔌 Servidor: {prov_lbl}", callback_data=f"ser:srv:{job_id}")])

    chunk: list[InlineKeyboardButton] = []
    for sea in catalog.seasons[:20]:
        cnt = len(sea.episodes)
        chunk.append(
            InlineKeyboardButton(
                f"📂 T{sea.season_number} ({cnt} caps)",
                callback_data=f"ser:s:{job_id}:{sea.season_number}",
            )
        )
        if len(chunk) == 2:
            rows.append(chunk)
            chunk = []
    if chunk:
        rows.append(chunk)

    if can_watch and (catalog.series_url or "").startswith(("http://", "https://")):
        rows.append(
            [
                InlineKeyboardButton("🔔 Seguir estrenos", callback_data=f"ser:watch:{job_id}"),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton("🔄 Re-escanear (Playwright)", callback_data=f"ser:rescan:{job_id}"),
            InlineKeyboardButton("❌ Cancelar", callback_data=f"ser:cancel:{job_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_series_episodes_keyboard(
    job_id: str,
    season: SeasonInfo,
    page: int = 0,
    per_page: int = 16,
    max_height: int = 0,
    action_kind: str = "leech",
    *,
    select_mode: bool = False,
    selected_indices: set[int] | None = None,
    defer_upload: bool = False,
    save_to_server: bool = False,
    preferred_provider: str = "",
    show_provider_toggle: bool = False,
) -> InlineKeyboardMarkup:
    eps = season.episodes
    total = len(eps)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_eps = eps[start : start + per_page]

    res_lbl = format_series_res_label(max_height, short=False)
    res_short = format_series_res_label(max_height, short=True)
    is_comp = action_kind == "compress"
    mode_lbl = "🎬 Comprimir" if is_comp else "⚡ Leech"
    act_emoji = "🎬" if is_comp else "📥"
    act_word = "Comprimir" if is_comp else "Leech"
    sel_verb = "Comprimir" if is_comp else "Descargar"
    batch_lbl = "📦 Esperar lote → En orden" if defer_upload else "⚡ Subir al instante"
    dest_lbl = "💾 Servidor (48h)" if save_to_server else "📦 Telegram"

    sel_set = {i for i in (selected_indices or set()) if 0 <= i < total}
    sel_count = len(sel_set)
    show_checks = bool(select_mode or sel_count > 0)
    msel_lbl = "☑️ Selección: ON" if select_mode else "☑️ Modo Selección"

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"🎞️ Res: {res_lbl}",
                callback_data=f"ser:res:{job_id}:{season.season_number}:{page}",
            ),
            InlineKeyboardButton(
                f"⚙️ Modo: {mode_lbl}",
                callback_data=f"ser:act:{job_id}:{season.season_number}:{page}",
            ),
        ],
        [
            InlineKeyboardButton(
                f"📦 Entrega: {batch_lbl}",
                callback_data=f"ser:batch:{job_id}:{season.season_number}:{page}",
            ),
            InlineKeyboardButton(
                f"Destino: {dest_lbl}",
                callback_data=f"ser:dest:{job_id}:{season.season_number}:{page}",
            ),
        ],
    ]
    if show_provider_toggle:
        prov_lbl = format_server_provider_label(preferred_provider)
        rows.append(
            [
                InlineKeyboardButton(
                    f"🔌 Servidor: {prov_lbl}",
                    callback_data=f"ser:srv:{job_id}:{season.season_number}:{page}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                msel_lbl,
                callback_data=f"ser:msel:{job_id}:{season.season_number}:{page}",
            ),
            InlineKeyboardButton(
                "⌨️ Escribir ej. 1,3,7,9",
                callback_data=f"ser:txt:{job_id}:{season.season_number}:{page}",
            ),
        ]
    )

    chunk: list[InlineKeyboardButton] = []
    for offset, ep in enumerate(slice_eps):
        abs_idx = start + offset
        if show_checks:
            mark = "✅" if abs_idx in sel_set else "▫️"
            btn_lbl = f"{mark} E{ep.episode:02d}"
        else:
            btn_lbl = f"T{ep.season:02d}{ep.episode_label}"
        chunk.append(
            InlineKeyboardButton(
                btn_lbl,
                callback_data=f"ser:ep:{job_id}:{season.season_number}:{abs_idx}:{page}",
            )
        )
        if len(chunk) == 4:
            rows.append(chunk)
            chunk = []
    if chunk:
        rows.append(chunk)

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"ser:p:{job_id}:{season.season_number}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"ser:noop:{job_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"ser:p:{job_id}:{season.season_number}:{page + 1}"))
        rows.append(nav)

    if sel_count > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    f"{act_emoji} {sel_verb} elegidos ({sel_count})",
                    callback_data=f"ser:selgo:{job_id}:{season.season_number}",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "☑️ Marcar todos",
                    callback_data=f"ser:selall:{job_id}:{season.season_number}:{page}",
                ),
                InlineKeyboardButton(
                    "🧹 Limpiar",
                    callback_data=f"ser:clear:{job_id}:{season.season_number}:{page}",
                ),
            ]
        )
    elif select_mode:
        rows.append(
            [
                InlineKeyboardButton(
                    f"☑️ Marcar todos ({total})",
                    callback_data=f"ser:selall:{job_id}:{season.season_number}:{page}",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                f"{act_emoji} Toda la T{season.season_number} ({total} caps · {act_word} · {res_short})",
                callback_data=f"ser:all:{job_id}:{season.season_number}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("🔙 Temporadas", callback_data=f"ser:back:{job_id}"),
            InlineKeyboardButton("🔄 Re-escanear", callback_data=f"ser:rescan:{job_id}:{season.season_number}:{page}"),
            InlineKeyboardButton("❌ Cerrar", callback_data=f"ser:cancel:{job_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_admin_keyboard(
    access_mode: str,
    max_jobs: int,
    threads: int,
    uploader: str,
    error_alerts: bool,
) -> InlineKeyboardMarkup:
    mode_lbl = "🔓 Público" if access_mode == "public" else "🔒 Privado"
    alert_lbl = "🔔 Alertas: ON" if error_alerts else "🔕 Alertas: OFF"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"Acceso: {mode_lbl}", callback_data="adm:access"),
                InlineKeyboardButton(f"Concurrencia: {max_jobs}", callback_data="adm:jobs"),
            ],
            [
                InlineKeyboardButton(f"Hilos FFmpeg: {threads}", callback_data="adm:threads"),
                InlineKeyboardButton(f"Subida >2GB: {uploader}", callback_data="adm:uploader"),
            ],
            [
                InlineKeyboardButton("🎛️ Límites Exactos (RAM/CPU/Disco)", callback_data="adm:limits"),
            ],
            [
                InlineKeyboardButton(alert_lbl, callback_data="adm:alerts"),
                InlineKeyboardButton("🧪 Auditar Módulos", callback_data="adm:audit"),
            ],
            [
                InlineKeyboardButton("📈 En Vivo (/live)", callback_data="adm:live"),
                InlineKeyboardButton("📊 Consumo (/usage)", callback_data="adm:usage"),
                InlineKeyboardButton("📜 Logs", callback_data="adm:logs"),
            ],
            [
                InlineKeyboardButton("🩺 Incidentes", callback_data="adm:incidents"),
                InlineKeyboardButton("🌐 Proxies", callback_data="adm:proxy"),
                InlineKeyboardButton("👥 Usuarios", callback_data="adm:users"),
            ],
            [
                InlineKeyboardButton("🩺 Salud (/salud)", callback_data="adm:health"),
                InlineKeyboardButton("💾 Backup JSON", callback_data="adm:backup"),
            ],
            [
                InlineKeyboardButton("📜 Historial", callback_data="adm:hist"),
                InlineKeyboardButton("♻️ Restaurar JSON", callback_data="adm:restore"),
            ],
            [
                InlineKeyboardButton("🌐 Playwright", callback_data="adm:pw_install"),
                InlineKeyboardButton("🧹 Purgar Temps", callback_data="adm:purge"),
            ],
            [
                InlineKeyboardButton("🔄 Actualizar GitHub", callback_data="adm:update"),
                InlineKeyboardButton("♻️ Reiniciar Bot", callback_data="adm:restart"),
            ],
            [
                InlineKeyboardButton("🔁 Refrescar", callback_data="adm:refresh"),
                InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
            ],
        ]
    )


def build_admin_limits_keyboard(
    *,
    ram_gb: float,
    cpu_threads: int,
    disk_gb: float,
    reserve_gb: float,
    extract_gb: float,
    max_jobs: int,
    max_user_jobs: int,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➖ 1GB RAM", callback_data="adm:lim_ram:-1"),
                InlineKeyboardButton(f"🧠 RAM: {ram_gb:g} GB", callback_data="adm:lim_prompt:ram"),
                InlineKeyboardButton("➕ 1GB RAM", callback_data="adm:lim_ram:+1"),
            ],
            [
                InlineKeyboardButton("➖ 1 CPU", callback_data="adm:lim_cpu:-1"),
                InlineKeyboardButton(f"⚙️ CPU: {cpu_threads}", callback_data="adm:lim_prompt:cpu"),
                InlineKeyboardButton("➕ 1 CPU", callback_data="adm:lim_cpu:+1"),
            ],
            [
                InlineKeyboardButton("➖ 5GB Disco", callback_data="adm:lim_disk:-5"),
                InlineKeyboardButton(f"💾 Disco: {disk_gb:g} GB", callback_data="adm:lim_prompt:disk"),
                InlineKeyboardButton("➕ 5GB Disco", callback_data="adm:lim_disk:+5"),
            ],
            [
                InlineKeyboardButton("➖ Cola", callback_data="adm:lim_jobs:-1"),
                InlineKeyboardButton(f"📦 Cola: {max_jobs}", callback_data="adm:lim_prompt:cola"),
                InlineKeyboardButton("➕ Cola", callback_data="adm:lim_jobs:+1"),
            ],
            [
                InlineKeyboardButton("➖ /Usr", callback_data="adm:lim_ujobs:-1"),
                InlineKeyboardButton(f"👤 Máx/Usr: {max_user_jobs}", callback_data="adm:lim_prompt:usuario"),
                InlineKeyboardButton("➕ /Usr", callback_data="adm:lim_ujobs:+1"),
            ],
            [
                InlineKeyboardButton(f"🛡️ Reserva: {reserve_gb:g} GB", callback_data="adm:lim_prompt:reserva"),
                InlineKeyboardButton(f"🗜️ Extrac: {extract_gb:g} GB", callback_data="adm:lim_prompt:extraccion"),
            ],
            [
                InlineKeyboardButton("✏️ Fijar todo por texto", callback_data="adm:lim_prompt:batch"),
                InlineKeyboardButton("🤖 Volver a Auto", callback_data="adm:lim_auto"),
            ],
            [
                InlineKeyboardButton("🔁 Refrescar", callback_data="adm:limits"),
                InlineKeyboardButton("🛠️ Centro Admin", callback_data="adm:refresh"),
                InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
            ],
        ]
    )


def build_restart_confirm_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("♻️ Confirmar y forzar reinicio", callback_data=f"adm:restart_confirm:{token}"),
            ],
            [
                InlineKeyboardButton("❌ Cancelar", callback_data=f"adm:restart_cancel:{token}"),
            ],
        ]
    )


def build_channels_keyboard(channels: list[WatchedChannelRecord]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for ch in channels[:12]:
        state_icon = "🟢" if ch.enabled else "⏸️"
        kind_icon = "📺" if getattr(ch, "watch_kind", "live") == "series" else "🔴"
        act_icon = "🎬" if ch.post_action == "compress" else "📤"
        ep_hint = f" ({ch.last_live_id})" if getattr(ch, "watch_kind", "live") == "series" and ch.last_live_id else ""
        name = f"{(ch.channel_name or ch.channel_url)[:18]}{ep_hint}"[:24]
        rows.append(
            [
                InlineKeyboardButton(f"{state_icon}{kind_icon} {name}", callback_data=f"ch:tog:{ch.id}"),
                InlineKeyboardButton(f"{act_icon} Acción", callback_data=f"ch:act:{ch.id}"),
                InlineKeyboardButton("🔎 Probar", callback_data=f"ch:chk:{ch.id}"),
                InlineKeyboardButton("🗑️", callback_data=f"ch:del:{ch.id}"),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("🔄 Comprobar Todos", callback_data="ch:check_all"),
            InlineKeyboardButton("🧹 Limpiar Historial", callback_data="ch:clear_hist"),
        ]
    )
    rows.append([InlineKeyboardButton("🏠 Menú", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def _is_telegram_button_url(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False
    low = u.lower()
    if "://localhost" in low or "://127.0.0.1" in low or "://0.0.0.0" in low:
        return False
    return True


def build_workspace_saved_keyboard(
    token: str,
    stream_url: str = "",
    download_url: str = "",
    is_video: bool = True,
    include_ls_btn: bool = True,
    include_pack_btn: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    url_row: list[InlineKeyboardButton] = []
    if _is_telegram_button_url(stream_url):
        url_row.append(
            InlineKeyboardButton(
                "🌐 Ver / Abrir" if is_video else "📥 Descargar",
                url=stream_url,
            )
        )
    if is_video and _is_telegram_button_url(download_url) and download_url != stream_url:
        url_row.append(InlineKeyboardButton("📥 Descargar", url=download_url))
    if url_row:
        rows.append(url_row)

    if include_pack_btn and token:
        rows.append(
            [InlineKeyboardButton("📦 Comprimir (ZIP / 7z / RAR)", callback_data=f"ls:tokpack:{token}")]
        )

    act_row: list[InlineKeyboardButton] = []
    if token:
        act_row.append(InlineKeyboardButton("🗑️ Borrar ahora", callback_data=f"ls:tokdel:{token}"))
    if include_ls_btn:
        act_row.append(InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:"))
    if act_row:
        rows.append(act_row)
    return InlineKeyboardMarkup(rows)


def build_chat_archive_keyboard(
    token: str,
    *,
    is_secondary_part: bool = False,
    stream_url: str = "",
    show_link_btn: bool = True,
) -> InlineKeyboardMarkup:
    """Teclado interactivo para archivos comprimidos (.zip/.rar/.7z/.tar) enviados al chat."""
    rows: list[list[InlineKeyboardButton]] = []
    if not is_secondary_part:
        rows.append(
            [InlineKeyboardButton("🗜️ Descomprimir en /ls", callback_data=f"chatarc:ext:{token}")]
        )
        rows.append(
            [
                InlineKeyboardButton("📤 Extraer y enviar", callback_data=f"chatarc:extsend:{token}"),
                InlineKeyboardButton("🔐 Con clave", callback_data=f"chatarc:extpwd:{token}"),
            ]
        )
    pack_row: list[InlineKeyboardButton] = [
        InlineKeyboardButton("📦 Reempaquetar", callback_data=f"ls:tokpack:{token}"),
    ]
    if show_link_btn and _is_telegram_button_url(stream_url):
        pack_row.append(InlineKeyboardButton("📥 Descargar", url=stream_url))
    rows.append(pack_row)
    rows.append(
        [
            InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:"),
            InlineKeyboardButton("🗑️ Borrar", callback_data=f"ls:tokdel:{token}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_channel_download_keyboard(
    *,
    download_url: str = "",
    stream_url: str = "",
    page_url: str = "",
    package_type: str = "",
    size_bytes: int = 0,
    is_video: bool = False,
) -> InlineKeyboardMarkup | None:
    """Teclado limpio para canales públicos (solo botones públicos de descarga/reproducción, sin /ls ni borrado)."""
    row: list[InlineKeyboardButton] = []
    sz_tag = f" · {human_size(size_bytes)}" if size_bytes > 0 else ""
    fmt_tag = (package_type or "").strip().upper()
    dl_target = download_url or (stream_url if not is_video else "")
    if is_video and _is_telegram_button_url(stream_url):
        row.append(InlineKeyboardButton("🌐 Ver Online", url=stream_url))
    elif not is_video and _is_telegram_button_url(page_url) and page_url != dl_target:
        row.append(InlineKeyboardButton("🌐 Ver enlace", url=page_url))
    if _is_telegram_button_url(dl_target):
        dl_lbl = f"📥 Descargar {fmt_tag}{sz_tag}".strip() if fmt_tag else f"📥 Descargar{sz_tag}"
        row.append(InlineKeyboardButton(dl_lbl[:52], url=dl_target))
    if not row:
        return None
    return InlineKeyboardMarkup([row])


def format_channel_release_card(
    *,
    caption: str = "",
    filename: str = "",
    size_bytes: int = 0,
    download_url: str = "",
    stream_url: str = "",
    page_url: str = "",
    package_type: str = "",
    is_video: bool = False,
    has_button: bool = False,
) -> str:
    """Tarjeta limpia de lanzamiento para /canal (sin texto interno de /ls ni retención)."""
    lines: list[str] = []
    clean_cap = (caption or "").strip()
    if clean_cap:
        lines.append(clean_cap)
    elif filename:
        lines.append(f"📦 **{safe_code_words(filename, 110)}**")
        if size_bytes > 0:
            lines.append(f"• **Peso:** `{human_size(size_bytes)}`")

    dl_target = download_url or stream_url
    if not has_button and dl_target:
        fmt_lbl = (package_type or "archivo").strip().upper() if package_type else "archivo"
        sz_txt = f" ({human_size(size_bytes)})" if size_bytes > 0 else ""
        if is_video and stream_url and download_url and download_url != stream_url:
            lines.append(f"🌐 [Ver Online]({stream_url}) · 📥 [Descargar ({human_size(size_bytes)})]({download_url})")
        elif page_url and dl_target != page_url:
            lines.append(f"🌐 [Ver enlace]({page_url}) · 📥 [Descargar {fmt_lbl}{sz_txt}]({dl_target})")
        else:
            lines.append(f"📥 [Descargar {fmt_lbl}{sz_txt}]({dl_target})")
    return "\n".join(lines)[:4000]


def format_workspace_saved_card(
    filename: str,
    size_bytes: int,
    stream_url: str = "",
    download_url: str = "",
    ttl_hours: float = 48.0,
    port: int = 8080,
    is_video: bool = True,
    title_prefix: str = "💾 **Guardado en Servidor (`/ls`)**",
) -> str:
    hrs = max(1, int(round(ttl_hours)))
    lines = [
        title_prefix,
        f"`{DIVIDER}`",
        f"├ **Archivo:** `{safe_code_words(filename, 110)}`",
        f"├ **Tamaño:** `{human_size(size_bytes)}`",
        f"├ **Retención:** `{hrs} horas` *(o borra al instante con 🗑️)*",
    ]
    if stream_url:
        if is_video:
            lines.append(f"├ 🌐 **Ver / Stream:** {stream_url}")
            if download_url and download_url != stream_url:
                lines.append(f"├ 📥 **Descarga directa:** {download_url}")
        else:
            dl_target = download_url or stream_url
            lines.append(f"├ 📥 **Enlace directo:** {dl_target}")
        lines.append("└ Abre el enlace al instante o gestionalo desde `/ls`.")
    else:
        lines.append(
            f"├ ⚠️ **Enlace HTTP sin URL pública:** el servidor escucha en puerto `{port}`, "
            "pero aún falta fijar su dirección pública."
        )
        lines.append("└ El dueño puede activar enlaces al vuelo con `/seturl https://IP_O_DOMINIO:PUERTO`.")
    return "\n".join(lines)


def format_disk_usage_bar(used_bytes: int, total_bytes: int, width: int = 10) -> str:
    """Devuelve barra visual compacta del espacio usado vs total en disco."""
    tot = max(1, int(total_bytes or 0))
    used = max(0, min(int(used_bytes or 0), tot))
    ratio = used / tot
    filled = max(0, min(width, int(round(ratio * width))))
    bar = "█" * filled + "░" * (width - filled)
    return f"[{bar}] {ratio * 100:.0f}%"


def compute_bot_disk_snapshot(
    config: Any,
    workspace_dir: Any = None,
    *,
    workspace_bytes: int | None = None,
) -> dict[str, Any]:
    """Calcula uso, límite y libre efectivos del disco respetando max_disk_gb en modo manual.

    Evita doble conteo si work_dir y workspace_dir/links_dir coinciden o uno contiene al otro.
    """
    import shutil
    from pathlib import Path
    from core.resource_monitor import fast_dir_bytes

    ws_path = Path(workspace_dir or getattr(config, "workspace_dir", None) or getattr(config, "links_dir", ".")).resolve()
    du = shutil.disk_usage(ws_path)
    phys_total = max(1, int(du.total))
    phys_used = max(0, int(du.used))
    phys_free = max(0, int(du.free))

    disk_mode = str(getattr(config, "disk_limit_mode", "auto") or "auto").strip().lower()
    max_disk_gb = float(getattr(config, "max_disk_gb", 0.0) or 0.0)
    reserve_bytes = max(0, int(float(getattr(config, "disk_reserve_gb", 0.0) or 0.0) * (1024**3)))

    if disk_mode == "manual" and max_disk_gb > 0:
        budget_total = max(1, int(max_disk_gb * (1024**3)))
        candidate_dirs: list[Path] = []
        for raw_d in (
            getattr(config, "work_dir", None),
            getattr(config, "links_dir", None),
            ws_path,
        ):
            if not raw_d:
                continue
            try:
                resolved = Path(raw_d).resolve()
            except OSError:
                continue
            if resolved not in candidate_dirs:
                candidate_dirs.append(resolved)

        # Conservar solo las raíces independientes para evitar doble conteo de subcarpetas.
        top_dirs: list[Path] = []
        for cand in sorted(candidate_dirs, key=lambda p: len(p.parts)):
            if any(cand == parent or parent in cand.parents for parent in top_dirs):
                continue
            top_dirs.append(cand)

        used_bot = 0
        for dpath in top_dirs:
            if dpath == ws_path and workspace_bytes is not None:
                used_bot += max(0, int(workspace_bytes))
            else:
                used_bot += max(0, int(fast_dir_bytes(dpath)))

        phys_avail = max(0, phys_free - reserve_bytes)
        budget_avail = max(0, budget_total - used_bot - reserve_bytes)
        eff_free = min(phys_avail, budget_avail)
        return {
            "is_manual": True,
            "used_bytes": used_bot,
            "total_bytes": budget_total,
            "free_bytes": eff_free,
            "physical_free_bytes": phys_free,
            "physical_total_bytes": phys_total,
            "reserve_bytes": reserve_bytes,
            "capped_by_host": phys_avail < budget_avail,
        }

    return {
        "is_manual": False,
        "used_bytes": phys_used,
        "total_bytes": phys_total,
        "free_bytes": phys_free,
        "physical_free_bytes": phys_free,
        "physical_total_bytes": phys_total,
        "reserve_bytes": reserve_bytes,
        "capped_by_host": False,
    }


def build_ls_keyboard(
    entries: list[WorkspaceEntry],
    rel_path: str,
    *,
    show_link_btn: bool = True,
    capture_mode: bool = False,
    select_mode: bool = False,
    selected_rels: set[str] | None = None,
    page: int = 0,
    page_size: int = 10,
    active_filter: str = "all",
    sort_by: str = "name",
    search_query: str = "",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    sel_set = selected_rels or set()
    total_items = len(entries)
    eff_size = max(1, int(page_size or 10))
    total_pages = max(1, (total_items + eff_size - 1) // eff_size)
    cur_page = max(0, min(int(page or 0), total_pages - 1))
    start_idx = cur_page * eff_size
    end_idx = min(total_items, start_idx + eff_size)

    cap_lbl = "📥 Cap: ON" if capture_mode else "📥 Cap: OFF"
    if select_mode:
        rows.append(
            [
                InlineKeyboardButton("✅ Todos", callback_data="ls:selall"),
                InlineKeyboardButton("✖️ Ninguno", callback_data="ls:selnone"),
                InlineKeyboardButton("↩️ Salir", callback_data="ls:selmode:0"),
            ]
        )
    else:
        search_btn = (
            InlineKeyboardButton("✖️ Quitar búsq.", callback_data="ls:clrsearch")
            if (search_query or "").strip()
            else InlineKeyboardButton("🔎 Buscar", callback_data="ls:search")
        )
        top_row = [InlineKeyboardButton(cap_lbl, callback_data="ls:capmode"), search_btn]
        if total_items > 0:
            top_row.append(InlineKeyboardButton("☑️ Selecc.", callback_data="ls:selmode:1"))
        rows.append(top_row)

        flt = (active_filter or "all").strip().lower()
        def _flt_btn(key: str, label: str) -> InlineKeyboardButton:
            return InlineKeyboardButton(f"•{label}" if flt == key else label, callback_data=f"ls:flt:{key}")

        rows.append(
            [
                _flt_btn("all", "Todo"),
                _flt_btn("video", "🎬Vid"),
                _flt_btn("archive", "🗜️Arc"),
                _flt_btn("dir", "📁Dir"),
                _flt_btn("other", "📄Otro"),
            ]
        )
        sort_map = {"name": "Nombre", "size": "Tamaño ↓", "date": "Fecha ↓"}
        sort_lbl = sort_map.get((sort_by or "name").strip().lower(), "Nombre")
        nav_top = [InlineKeyboardButton(f"⇅ {sort_lbl}", callback_data="ls:sort")]
        if rel_path:
            parent = str(rel_path).rsplit("/", 1)[0] if "/" in rel_path else ""
            nav_top.append(InlineKeyboardButton("⬆️ Subir", callback_data="ls:parent"))
            if "/" in str(rel_path):
                nav_top.append(InlineKeyboardButton("⌂ Raíz", callback_data="ls:open:"))
        rows.append(nav_top)

    for idx in range(start_idx, end_idx):
        entry = entries[idx]
        num = idx + 1
        icon = (
            "📁"
            if entry.is_dir
            else ("🗜️" if entry.is_archive else ("🎬" if entry.is_video else "📄"))
        )
        pin_mark = "📌" if getattr(entry, "is_pinned", False) else ""
        if select_mode:
            checked = entry.rel_path in sel_set
            mark = "☑" if checked else "☐"
            sz_lbl = "" if entry.is_dir else f" · {human_size(entry.size)}"
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{mark} {num}. {pin_mark}{icon} {entry.name[:24]}{sz_lbl}",
                        callback_data=f"ls:sel:{idx}",
                    )
                ]
            )
            continue

        label_main = f"{num}. {pin_mark}{icon} {entry.name[:22]}"
        if entry.is_dir:
            rows.append(
                [
                    InlineKeyboardButton(label_main, callback_data=f"ls:openidx:{idx}"),
                    InlineKeyboardButton("⚙️", callback_data=f"ls:item:{idx}"),
                    InlineKeyboardButton("🗑️", callback_data=f"ls:del:{idx}"),
                ]
            )
        elif entry.is_archive:
            row = [
                InlineKeyboardButton(label_main, callback_data=f"ls:item:{idx}"),
                InlineKeyboardButton("📂", callback_data=f"ls:extract:{idx}"),
            ]
            if show_link_btn:
                row.append(InlineKeyboardButton("🔗", callback_data=f"ls:link:{idx}"))
            row.append(InlineKeyboardButton("🗑️", callback_data=f"ls:del:{idx}"))
            rows.append(row)
        elif entry.is_video:
            row = [
                InlineKeyboardButton(label_main, callback_data=f"ls:item:{idx}"),
                InlineKeyboardButton("📤", callback_data=f"ls:send:{idx}"),
                InlineKeyboardButton("🧹", callback_data=f"ls:remux:{idx}"),
                InlineKeyboardButton("🗑️", callback_data=f"ls:del:{idx}"),
            ]
            rows.append(row)
        else:
            row = [
                InlineKeyboardButton(label_main, callback_data=f"ls:item:{idx}"),
                InlineKeyboardButton("📤", callback_data=f"ls:send:{idx}"),
            ]
            if show_link_btn:
                row.append(InlineKeyboardButton("🔗", callback_data=f"ls:link:{idx}"))
            row.append(InlineKeyboardButton("🗑️", callback_data=f"ls:del:{idx}"))
            rows.append(row)

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if total_pages > 2 and cur_page > 0:
            nav_row.append(InlineKeyboardButton("⏮️", callback_data="ls:pgfirst"))
        if cur_page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"ls:page:{cur_page - 1}"))
        nav_row.append(InlineKeyboardButton(f"{cur_page + 1}/{total_pages}", callback_data="ls:noop"))
        if cur_page + 1 < total_pages:
            nav_row.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"ls:page:{cur_page + 1}"))
        if total_pages > 2 and cur_page + 1 < total_pages:
            nav_row.append(InlineKeyboardButton("⏭️", callback_data="ls:pglast"))
        rows.append(nav_row)

    if select_mode:
        sel_cnt = len(sel_set)
        if sel_cnt > 0:
            rows.append(
                [
                    InlineKeyboardButton(f"📤 Enviar ({sel_cnt})", callback_data="ls:bsend"),
                    InlineKeyboardButton(f"📂 Mover ({sel_cnt})", callback_data="ls:bmv"),
                ]
            )
            rows.append(
                [
                    InlineKeyboardButton(f"📦 Empaq. ({sel_cnt})", callback_data="ls:pack"),
                    InlineKeyboardButton(f"🗑️ Borrar ({sel_cnt})", callback_data="ls:bdel"),
                ]
            )
    else:
        rows.append(
            [
                InlineKeyboardButton("🔄 Refrescar", callback_data="ls:refresh"),
                InlineKeyboardButton("📁 Nueva carp.", callback_data="ls:mkdir"),
                InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
            ]
        )
    return InlineKeyboardMarkup(rows)


def build_ls_item_keyboard(
    idx: int,
    entry: WorkspaceEntry,
    *,
    show_link_btn: bool = True,
) -> InlineKeyboardMarkup:
    """Teclado de acciones rápidas para un elemento individual de /ls."""
    rows: list[list[InlineKeyboardButton]] = []
    if entry.is_dir:
        rows.append([InlineKeyboardButton("📁 Abrir carpeta", callback_data=f"ls:openidx:{idx}")])
    elif entry.is_video:
        rows.append(
            [
                InlineKeyboardButton("🎬 Comprimir", callback_data=f"ls:comp:{idx}"),
                InlineKeyboardButton("🧹 Remux", callback_data=f"ls:remux:{idx}"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton("ℹ️ MediaInfo", callback_data=f"ls:mediainfo:{idx}"),
                InlineKeyboardButton("📸 Capturas", callback_data=f"ls:ss:{idx}"),
            ]
        )
        send_row = [InlineKeyboardButton("📤 Enviar", callback_data=f"ls:send:{idx}")]
        if show_link_btn:
            send_row.append(InlineKeyboardButton("🔗 Link HTTP", callback_data=f"ls:link:{idx}"))
        rows.append(send_row)
    elif entry.is_archive:
        rows.append(
            [
                InlineKeyboardButton("📂 Extraer", callback_data=f"ls:extract:{idx}"),
                InlineKeyboardButton("📤 Enviar", callback_data=f"ls:send:{idx}"),
            ]
        )
        if show_link_btn:
            rows.append([InlineKeyboardButton("🔗 Link HTTP", callback_data=f"ls:link:{idx}")])
    else:
        send_row = [InlineKeyboardButton("📤 Enviar", callback_data=f"ls:send:{idx}")]
        if show_link_btn:
            send_row.append(InlineKeyboardButton("🔗 Link HTTP", callback_data=f"ls:link:{idx}"))
        rows.append(send_row)

    pin_lbl = "📍 Desfijar" if getattr(entry, "is_pinned", False) else "📌 Fijar (sin 48h)"
    rows.append(
        [
            InlineKeyboardButton("✏️ Renombrar", callback_data=f"ls:ren:{idx}"),
            InlineKeyboardButton("📂 Mover", callback_data=f"ls:mv:{idx}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(pin_lbl, callback_data=f"ls:pin:{idx}"),
            InlineKeyboardButton("📦 Encapsular", callback_data=f"ls:packdir:{idx}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("🗑️ Borrar", callback_data=f"ls:del:{idx}"),
            InlineKeyboardButton("⬅️ Volver a /ls", callback_data="ls:back"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_ls_move_keyboard(
    dest_dirs: list[str],
) -> InlineKeyboardMarkup:
    """Selector de carpeta destino para mover uno o varios elementos en /ls."""
    rows: list[list[InlineKeyboardButton]] = []
    for d_idx, d_rel in enumerate(dest_dirs[:24]):
        label = "⌂ / (Raíz)" if not d_rel else f"📁 /{d_rel[-36:]}"
        rows.append([InlineKeyboardButton(label, callback_data=f"ls:mvgo:{d_idx}")])
    rows.append(
        [
            InlineKeyboardButton("➕ Nueva carpeta destino", callback_data="ls:mvnew"),
            InlineKeyboardButton("⬅️ Cancelar", callback_data="ls:back"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_ls_batch_delete_confirm_keyboard(count: int) -> InlineKeyboardMarkup:
    """Confirmación explícita antes de borrar múltiples archivos en /ls."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"✅ Sí, borrar ({count})", callback_data="ls:bdelok"),
                InlineKeyboardButton("❌ Cancelar", callback_data="ls:back"),
            ]
        ]
    )


def build_ls_pack_config_keyboard(
    fmt: str,
    level: str,
    has_password: bool,
    split_mb: int = 0,
    *,
    back_to_ls: bool = False,
) -> InlineKeyboardMarkup:
    """Teclado interactivo para configurar formato (ZIP/7z/RAR), compresión, partes, nombre y clave."""
    norm_fmt = (fmt or "zip").strip().lower()
    if norm_fmt not in {"zip", "7z", "rar"}:
        norm_fmt = "zip"
    norm_lvl = level if level in {"store", "normal", "max"} else "store"
    cur_split = max(0, int(split_mb or 0))
    zip_lbl = "✅ ZIP" if norm_fmt == "zip" else "ZIP"
    z7_lbl = "✅ 7z" if norm_fmt == "7z" else "7z"
    rar_lbl = "✅ RAR" if norm_fmt == "rar" else "RAR"
    st_lbl = "✅ Rápido" if norm_lvl == "store" else "Rápido"
    nm_lbl = "✅ Normal" if norm_lvl == "normal" else "Normal"
    mx_lbl = "✅ Máximo" if norm_lvl == "max" else "Máximo"
    pwd_lbl = "🔐 Cambiar/quitar clave" if has_password else "🔓 Poner clave"

    preset_vals = {0, 100, 500, 1024, 1900, 3900}
    def _sp(mb: int, label: str) -> InlineKeyboardButton:
        txt = f"✅ {label}" if cur_split == mb else label
        return InlineKeyboardButton(txt, callback_data=f"ls:pksplit:{mb}")

    custom_lbl = f"✅ {cur_split} MB" if (cur_split > 0 and cur_split not in preset_vals) else "Otro MB"
    back_btn = (
        InlineKeyboardButton("📁 Ir a /ls", callback_data="ls:open:")
        if back_to_ls
        else InlineKeyboardButton("⬅️ Volver a selección", callback_data="ls:selmode:1")
    )

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(zip_lbl, callback_data="ls:pkfmt:zip"),
                InlineKeyboardButton(z7_lbl, callback_data="ls:pkfmt:7z"),
                InlineKeyboardButton(rar_lbl, callback_data="ls:pkfmt:rar"),
            ],
            [
                InlineKeyboardButton(st_lbl, callback_data="ls:pklvl:store"),
                InlineKeyboardButton(nm_lbl, callback_data="ls:pklvl:normal"),
                InlineKeyboardButton(mx_lbl, callback_data="ls:pklvl:max"),
            ],
            [
                _sp(0, "Sin dividir"),
                _sp(100, "100 MB"),
                _sp(500, "500 MB"),
                _sp(1024, "1 GB"),
            ],
            [
                _sp(1900, "1.9 GB"),
                _sp(3900, "3.9 GB"),
                InlineKeyboardButton(custom_lbl, callback_data="ls:pksplit:custom"),
            ],
            [
                InlineKeyboardButton("✏️ Renombrar", callback_data="ls:pkname"),
                InlineKeyboardButton(pwd_lbl, callback_data="ls:pkpwd"),
            ],
            [
                InlineKeyboardButton("🚀 Crear paquete", callback_data="ls:pkgo"),
            ],
            [back_btn],
        ]
    )


def build_ls_pack_done_keyboard(
    pack_tok: str,
    orig_count: int,
    orig_size_bytes: int,
    *,
    show_originals_actions: bool = True,
    show_link_btn: bool = True,
    part_count: int = 1,
) -> InlineKeyboardMarkup:
    """Botones post-empaque en /ls: mantener o borrar originales, enviar o generar enlace(s)."""
    rows: list[list[InlineKeyboardButton]] = []
    if show_originals_actions and orig_count > 0:
        freed_lbl = human_size(orig_size_bytes) if orig_size_bytes > 0 else f"{orig_count} ítem(s)"
        rows.append(
            [
                InlineKeyboardButton("✅ Mantener originales", callback_data=f"ls:pkkeep:{pack_tok}"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"🗑️ Borrar originales ({freed_lbl})",
                    callback_data=f"ls:pkdel:{pack_tok}",
                ),
            ]
        )
    parts_n = max(1, int(part_count or 1))
    send_lbl = f"📤 Enviar ({parts_n} partes)" if parts_n > 1 else "📤 Enviar paquete"
    link_lbl = f"🔗 Links ({parts_n})" if parts_n > 1 else "🔗 Link"
    act_row = [InlineKeyboardButton(send_lbl, callback_data=f"ls:pksend:{pack_tok}")]
    if show_link_btn:
        act_row.append(InlineKeyboardButton(link_lbl, callback_data=f"ls:pklink:{pack_tok}"))
    rows.append(act_row)
    rows.append([InlineKeyboardButton("📁 Ir a /ls", callback_data="ls:open:")])
    return InlineKeyboardMarkup(rows)



def build_compucali_search_keyboard(
    search_id: str,
    results: list[CompucaliSearchResult],
    active_filter: str = "all",
    page: int = 0,
    per_page: int = 6,
) -> InlineKeyboardMarkup:
    """Construye teclado interactivo para resultados de búsqueda en CompucaliTV."""
    filtered = (
        results
        if active_filter == "all"
        else [r for r in results if r.post_type == active_filter]
    )
    total = len(filtered)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = filtered[start : start + per_page]

    def _flt_lbl(code: str, lbl: str) -> str:
        return f"✅ {lbl}" if active_filter == code else lbl

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(_flt_lbl("all", "Todo"), callback_data=f"ccv:flt:{search_id}:all"),
            InlineKeyboardButton(_flt_lbl("movies", "Pelis"), callback_data=f"ccv:flt:{search_id}:movies"),
            InlineKeyboardButton(_flt_lbl("tvshows", "Series"), callback_data=f"ccv:flt:{search_id}:tvshows"),
            InlineKeyboardButton(_flt_lbl("animes", "Animes"), callback_data=f"ccv:flt:{search_id}:animes"),
        ]
    ]

    icon_map = {"movies": "🎬", "tvshows": "📺", "animes": "🌸"}
    for item in slice_items:
        icon = icon_map.get(item.post_type, "🎬")
        lbl = f"{icon} {item.title}"
        if item.year and item.year not in item.title:
            lbl = f"{lbl} ({item.year})"
        rows.append(
            [
                InlineKeyboardButton(
                    lbl[:52],
                    callback_data=f"ccv:pick:{search_id}:{item.post_id}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"ccv:pg:{search_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"ccv:noop:{search_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"ccv:pg:{search_id}:{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"ccv:cancel:{search_id}")])
    return InlineKeyboardMarkup(rows)


def build_animeyt_search_keyboard(
    search_id: str,
    results: list[Any],
    page: int = 0,
    per_page: int = 6,
    active_source: str = "all",
    show_source_filters: bool = False,
) -> InlineKeyboardMarkup:
    """Construye teclado interactivo para resultados de búsqueda de anime (AnimeYT + AnimeFLV)."""
    if active_source in {"animeyt", "animeflv"}:
        filtered = [r for r in results if getattr(r, "source_site", "animeyt") == active_source]
    else:
        filtered = list(results)
    total = len(filtered)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = filtered[start : start + per_page]

    def _flt(code: str, lbl: str) -> str:
        return f"✅ {lbl}" if active_source == code else lbl

    rows: list[list[InlineKeyboardButton]] = []
    if show_source_filters or any(getattr(r, "source_site", "animeyt") == "animeflv" for r in results):
        rows.append(
            [
                InlineKeyboardButton(_flt("all", "Todo"), callback_data=f"ayt:flt:{search_id}:all"),
                InlineKeyboardButton(_flt("animeyt", "🌸 AnimeYT"), callback_data=f"ayt:flt:{search_id}:animeyt"),
                InlineKeyboardButton(_flt("animeflv", "🍥 AnimeFLV"), callback_data=f"ayt:flt:{search_id}:animeflv"),
            ]
        )

    for item in slice_items:
        src = getattr(item, "source_site", "animeyt")
        badge = getattr(item, "site_badge", "") or ("🍥" if src == "animeflv" else "🌸")
        pick_id = getattr(item, "item_id", "") or getattr(item, "post_id", "")
        lbl = f"{badge} {item.title}"
        rows.append(
            [
                InlineKeyboardButton(
                    lbl[:52],
                    callback_data=f"ayt:pick:{search_id}:{pick_id}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"ayt:pg:{search_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"ayt:noop:{search_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"ayt:pg:{search_id}:{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"ayt:cancel:{search_id}")])
    return InlineKeyboardMarkup(rows)


def build_unified_search_keyboard(
    search_id: str,
    items: list[UnifiedSearchItem],
    active_source: str = "all",
    page: int = 0,
    per_page: int = 6,
) -> InlineKeyboardMarkup:
    """Construye teclado interactivo para el buscador unificado multi-sitio."""
    donghua_sites = {"seriesdonghua", "donghualife", "xiansear"}
    if active_source == "all":
        filtered = items
    elif active_source == "donghuas":
        filtered = [it for it in items if it.source_site in donghua_sites]
    else:
        filtered = [it for it in items if it.source_site == active_source]
    total = len(filtered)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = filtered[start : start + per_page]

    def _src_lbl(code: str, lbl: str) -> str:
        return f"✅ {lbl}" if active_source == code else lbl

    donghua_active = active_source == "donghuas" or active_source in donghua_sites
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(_src_lbl("all", "Todo"), callback_data=f"uni:flt:{search_id}:all"),
            InlineKeyboardButton(_src_lbl("compucalitv", "Compucali"), callback_data=f"uni:flt:{search_id}:compucalitv"),
            InlineKeyboardButton(_src_lbl("gatonplay", "🎬 Gatonplay"), callback_data=f"uni:flt:{search_id}:gatonplay"),
            InlineKeyboardButton(_src_lbl("animeyt", "AnimeYT"), callback_data=f"uni:flt:{search_id}:animeyt"),
        ],
        [
            InlineKeyboardButton(_src_lbl("mega_mkv", "Mega-MKV"), callback_data=f"uni:flt:{search_id}:mega_mkv"),
            InlineKeyboardButton(_src_lbl("animeflv", "AnimeFLV"), callback_data=f"uni:flt:{search_id}:animeflv"),
            InlineKeyboardButton(_src_lbl("submanhwa", "📖 SubManhwa"), callback_data=f"uni:flt:{search_id}:submanhwa"),
            InlineKeyboardButton(_src_lbl("olympus", "📚 Olympus"), callback_data=f"uni:flt:{search_id}:olympus"),
        ],
        [
            InlineKeyboardButton(
                _src_lbl("lacartoons", "📺 LACartoons"),
                callback_data=f"uni:flt:{search_id}:lacartoons",
            ),
            InlineKeyboardButton(
                f"{'✅ ' if donghua_active else ''}🐉 Donghuas",
                callback_data=f"uni:flt:{search_id}:donghuas",
            ),
        ],
    ]
    if donghua_active:
        rows.append(
            [
                InlineKeyboardButton(
                    _src_lbl("seriesdonghua", "SeriesDH"),
                    callback_data=f"uni:flt:{search_id}:seriesdonghua",
                ),
                InlineKeyboardButton(
                    _src_lbl("donghualife", "DonghuaLife"),
                    callback_data=f"uni:flt:{search_id}:donghualife",
                ),
                InlineKeyboardButton(
                    _src_lbl("xiansear", "Xiansear"),
                    callback_data=f"uni:flt:{search_id}:xiansear",
                ),
            ]
        )

    for item in slice_items:
        lbl = f"{item.site_badge} {item.title}"
        if item.year and item.year not in item.title:
            lbl = f"{lbl} ({item.year})"
        rows.append(
            [
                InlineKeyboardButton(
                    lbl[:52],
                    callback_data=f"uni:pick:{search_id}:{item.item_id}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"uni:pg:{search_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"uni:noop:{search_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"uni:pg:{search_id}:{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"uni:cancel:{search_id}")])
    return InlineKeyboardMarkup(rows)


def build_host_folder_keyboard(
    job_id: str,
    folder: HostFolder,
    *,
    page: int = 0,
    per_page: int = 8,
    selected_indices: set[int] | None = None,
    action_kind: str = "leech",
    split_parts_mb: int = 0,
    defer_upload: bool = False,
    has_videos: bool = False,
    save_to_server: bool = False,
) -> InlineKeyboardMarkup:
    """Teclado paginado con selección múltiple para carpetas de Mega y GoFile."""
    items = folder.items
    total = len(items)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = items[start : start + per_page]

    sel_set = {i for i in (selected_indices or set()) if 0 <= i < total}
    sel_count = len(sel_set)
    sel_bytes = sum(items[i].size for i in sel_set)
    is_comp = has_videos and action_kind == "compress"
    mode_lbl = "🎬 Comprimir" if is_comp else "⚡ Leech"
    batch_lbl = "📦 Esperar lote" if defer_upload else "⚡ Al instante"
    dest_lbl = "💾 Servidor (48h)" if save_to_server else "📦 Telegram"

    rows: list[list[InlineKeyboardButton]] = []
    if has_videos:
        rows.append(
            [
                InlineKeyboardButton(f"⚙️ Modo: {mode_lbl}", callback_data=f"fld:act:{job_id}"),
                InlineKeyboardButton(f"Entrega: {batch_lbl}", callback_data=f"fld:batch:{job_id}"),
            ]
        )
        ctrl_row = [InlineKeyboardButton(f"Destino: {dest_lbl}", callback_data=f"fld:dest:{job_id}")]
        if is_comp:
            parts_lbl = format_parts_mode_label(split_parts_mb)
            ctrl_row.insert(0, InlineKeyboardButton(f"🧩 Partes: {parts_lbl}", callback_data=f"fld:parts:{job_id}"))
        rows.append(ctrl_row)
    else:
        rows.append(
            [
                InlineKeyboardButton(f"Entrega: {batch_lbl}", callback_data=f"fld:batch:{job_id}"),
                InlineKeyboardButton(f"Destino: {dest_lbl}", callback_data=f"fld:dest:{job_id}"),
            ]
        )

    for offset, item in enumerate(slice_items):
        abs_idx = start + offset
        mark = "✅" if abs_idx in sel_set else "⬜"
        sz_txt = f" ({human_size(item.size)})" if item.size > 0 else ""
        disp = (item.rel_path or item.name or f"archivo_{abs_idx + 1}").strip()
        if len(disp) > 34:
            disp = f"…{disp[-33:]}"
        rows.append(
            [
                InlineKeyboardButton(
                    f"{mark} {disp}{sz_txt}",
                    callback_data=f"fld:tog:{job_id}:{abs_idx}:{page}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"fld:pg:{job_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"fld:noop:{job_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"fld:pg:{job_id}:{page + 1}"))
        rows.append(nav)

    sel_controls = [
        InlineKeyboardButton(
            f"☑️ Marcar todos ({total})",
            callback_data=f"fld:selall:{job_id}:{page}",
        )
    ]
    if sel_count > 0:
        sel_controls.append(
            InlineKeyboardButton("🧹 Limpiar", callback_data=f"fld:clear:{job_id}:{page}")
        )
    rows.append(sel_controls)

    if sel_count > 0:
        sel_sz = f" · {human_size(sel_bytes)}" if sel_bytes > 0 else ""
        rows.append(
            [
                InlineKeyboardButton(
                    f"🚀 Encolar elegidos ({sel_count}{sel_sz})",
                    callback_data=f"fld:selgo:{job_id}",
                )
            ]
        )

    tot_sz = f" · {human_size(folder.total_size)}" if folder.total_size > 0 else ""
    rows.append(
        [
            InlineKeyboardButton(
                f"📥 Encolar TODOS ({total}{tot_sz})",
                callback_data=f"fld:all:{job_id}",
            )
        ]
    )
    rows.append([InlineKeyboardButton("❌ Cancelar", callback_data=f"fld:cancel:{job_id}")])
    return InlineKeyboardMarkup(rows)


def format_compucali_ficha_caption(post: Any, extra_lines: list[str] | None = None) -> str:
    """Construye la ficha completa con foto, título, original, idioma, géneros y servidores."""
    title = safe_code(getattr(post, "title", "") or "Película / Serie", 90, "Película / Serie")
    orig_raw = str(getattr(post, "original_title", "") or "").strip()
    orig = safe_code(orig_raw, 80, "") if orig_raw else ""
    ptype = str(getattr(post, "post_type", "movies") or "movies")
    if ptype == "tvshows":
        type_badge = "📺 Serie"
    elif ptype == "animes":
        type_badge = "🌸 Anime"
    else:
        type_badge = "🎬 Película"
    year = safe_code(getattr(post, "year", "") or "", 12, "") if getattr(post, "year", "") else ""
    rating = safe_code(getattr(post, "rating", "") or "", 12, "") if getattr(post, "rating", "") else ""
    runtime = int(getattr(post, "runtime_min", 0) or getattr(post, "duration", 0) or 0)
    if runtime > 300 and getattr(post, "duration", 0) and not getattr(post, "runtime_min", 0):
        runtime = int(round(runtime / 60))
    genres = [safe_code(g, 24, "") for g in (getattr(post, "genres", []) or []) if str(g).strip()]
    langs = [safe_code(l, 24, "") for l in (getattr(post, "languages", []) or []) if str(l).strip()]
    servers = [safe_code(s, 24, "") for s in (getattr(post, "servers", []) or []) if str(s).strip()]
    overview = str(getattr(post, "overview", "") or "").replace("`", "'").strip()

    lines = [f"🎥 **{title}**" + (f" (`{year}`)" if year else "")]
    if orig and orig.lower() != title.lower():
        lines.append(f"🏷 **Título original:** `{orig}`")

    meta_parts = [type_badge]
    if rating:
        meta_parts.append(f"⭐ `{rating}`")
    if runtime > 0:
        meta_parts.append(f"⏱ `{runtime} min`")
    lines.append(" · ".join(meta_parts))

    if genres:
        lines.append(f"🎭 **Géneros:** `{', '.join(genres[:6])}`")
    if langs:
        lines.append(f"🗣 **Idioma(s):** `{', '.join(langs[:6])}`")
    if servers:
        lines.append(f"🔌 **Servidores:** `{', '.join(servers[:8])}`")
    for el in (extra_lines or []):
        if str(el or "").strip():
            lines.append(str(el).strip())

    if overview:
        used_len = sum(len(ln) + 1 for ln in lines) + 20
        avail = max(80, min(320, 1000 - used_len))
        syn = overview[:avail].rstrip() + ("..." if len(overview) > avail else "")
        lines.append(f"\n📖 **Sinopsis:**\n{syn}")

    txt = "\n".join(lines)
    if len(txt) > 1020:
        txt = txt[:1015] + "..."
    return txt


async def safe_send_photo_card(
    message: Any,
    photo_url: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Any:
    """Envía una foto con caption y teclado, cayendo a texto si falla o no hay cliente de fotos."""
    cap = (caption or "")[:1020]
    if photo_url and hasattr(message, "reply_photo"):
        try:
            return await message.reply_photo(
                photo=photo_url,
                caption=cap,
                reply_markup=reply_markup,
            )
        except BadRequest as exc:
            err_name = type(exc).__name__.lower()
            err_msg = str(exc).upper()
            if "entity" in err_name or "ENTITY_BOUNDS_INVALID" in err_msg or "PARSE" in err_msg or "TOO_LONG" in err_msg:
                with contextlib.suppress(Exception):
                    return await message.reply_photo(
                        photo=photo_url,
                        caption=strip_markdown(cap)[:1000],
                        parse_mode=ParseMode.DISABLED,
                        reply_markup=reply_markup,
                    )
        except Exception as photo_exc:
            logger.warning("reply_photo falló en panel, usando texto: %s", photo_exc)
    return await safe_reply_text(
        message,
        caption,
        reply_markup=reply_markup,
        disable_web_page_preview=False,
    )


async def safe_edit_panel(
    query_message: Any,
    caption_or_text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    photo_url: str | None = None,
) -> None:
    """Edita un panel interactivo manejando tanto mensajes con foto (edit_caption) como de texto (edit_text)."""
    has_photo = bool(getattr(query_message, "photo", None) or getattr(query_message, "caption", None))
    if has_photo and photo_url and hasattr(query_message, "edit_media"):
        try:
            from hydrogram.types import InputMediaPhoto

            await query_message.edit_media(
                InputMediaPhoto(media=photo_url, caption=(caption_or_text or "")[:1020]),
                reply_markup=reply_markup,
            )
            return
        except MessageNotModified:
            return
        except Exception as exc:
            import logging as _logging

            _logging.getLogger("hydrocompress.ui_helpers").warning(
                "No se pudo actualizar miniatura con edit_media; usando edit_caption: %s",
                exc,
            )

    if has_photo and hasattr(query_message, "edit_caption"):
        cap = (caption_or_text or "")[:1020]
        try:
            await query_message.edit_caption(
                caption=cap,
                reply_markup=reply_markup,
            )
            return
        except MessageNotModified:
            return
        except BadRequest as exc:
            err_name = type(exc).__name__.lower()
            err_msg = str(exc).upper()
            if "entity" in err_name or "ENTITY_BOUNDS_INVALID" in err_msg or "PARSE" in err_msg or "TOO_LONG" in err_msg:
                with contextlib.suppress(Exception):
                    await query_message.edit_caption(
                        caption=strip_markdown(cap)[:1000],
                        parse_mode=ParseMode.DISABLED,
                        reply_markup=reply_markup,
                    )
                    return
        except Exception as cap_exc:
            logger.warning("edit_caption falló en panel, intentando edit_text: %s", cap_exc)
    if hasattr(query_message, "edit_text"):
        with contextlib.suppress(Exception):
            await safe_edit_text(
                query_message,
                caption_or_text,
                reply_markup=reply_markup,
                disable_web_page_preview=False,
            )


def build_compucali_catalog_keyboard(
    catalog_id: str,
    items: list[Any],
    route_type: str,
    page: int = 0,
    per_page: int = 6,
    ranking_period: str = "week",
    active_site: str = "compucalitv",
) -> InlineKeyboardMarkup:
    """Teclado interactivo para /estrenos y /ranking."""
    total = len(items)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = items[start : start + per_page]

    def _btn_lbl(r: str, lbl: str) -> str:
        return f"✅ {lbl}" if route_type == r else lbl

    def _site_lbl(code: str, lbl: str) -> str:
        return f"✅ {lbl}" if active_site == code else lbl

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(_site_lbl("compucalitv", "🎬 CompucaliTV"), callback_data=f"est:src:{catalog_id}:compucalitv"),
            InlineKeyboardButton(_site_lbl("mega_mkv", "🎞️ Mega-MKV"), callback_data=f"est:src:{catalog_id}:mega_mkv"),
        ],
        [
            InlineKeyboardButton(_btn_lbl("movies", "Películas"), callback_data=f"est:cat:{catalog_id}:movies"),
            InlineKeyboardButton(_btn_lbl("tvshows", "Series"), callback_data=f"est:cat:{catalog_id}:tvshows"),
            InlineKeyboardButton(_btn_lbl("animes", "Animes"), callback_data=f"est:cat:{catalog_id}:animes"),
        ],
    ]
    if route_type == "ranking" and active_site != "mega_mkv":
        def _per_lbl(p: str, lbl: str) -> str:
            return f"✅ {lbl}" if ranking_period == p else lbl
        rows.append(
            [
                InlineKeyboardButton(_per_lbl("today", "Hoy"), callback_data=f"rnk:per:{catalog_id}:today"),
                InlineKeyboardButton(_per_lbl("week", "Semana"), callback_data=f"rnk:per:{catalog_id}:week"),
                InlineKeyboardButton(_per_lbl("month", "Mes"), callback_data=f"rnk:per:{catalog_id}:month"),
            ]
        )
    elif active_site != "mega_mkv":
        rows.append(
            [
                InlineKeyboardButton(_btn_lbl("ranking", "🏆 Ranking Top"), callback_data=f"rnk:per:{catalog_id}:{ranking_period}"),
            ]
        )

    icon_map = {"movies": "🎬", "tvshows": "📺", "animes": "🌸"}
    for offset, it in enumerate(slice_items):
        abs_idx = start + offset
        title = str(getattr(it, "title", "Título") or "Título")
        yr = str(getattr(it, "year", "") or "")
        ptype = str(getattr(it, "post_type", "movies") or "movies")
        icon = icon_map.get(ptype, "🎬")
        lbl = f"{icon} {title}" + (f" ({yr})" if yr and yr not in title else "")
        rows.append(
            [
                InlineKeyboardButton(
                    lbl[:52],
                    callback_data=f"est:pick:{catalog_id}:{abs_idx}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"est:pg:{catalog_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"est:noop:{catalog_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"est:pg:{catalog_id}:{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"est:cancel:{catalog_id}")])
    return InlineKeyboardMarkup(rows)


def _clean_apk_ver_display(version: object, title: object = "") -> str:
    try:
        from core.apk_stores import clean_apk_version

        return clean_apk_version(str(version or ""), str(title or ""))
    except Exception:
        return str(version or "").strip().lstrip("vV")


def format_apk_ficha_caption(
    details: Any,
    extra_lines: list[str] | None = None,
) -> str:
    """Construye la ficha completa de una app Android (Uptodown / APKPure)."""
    store = str(getattr(details, "store", "") or "").lower()
    store_badge = "🟢 Uptodown" if store == "uptodown" else ("🔵 APKPure" if store == "apkpure" else "🏪 APK Store")
    raw_title = str(getattr(details, "title", "") or "Aplicación Android")
    title = safe_code_words(raw_title, 84, fallback="Aplicación Android")
    pkg_id = safe_code(getattr(details, "package_id", "") or "", 72, fallback="")
    version = safe_code(_clean_apk_ver_display(getattr(details, "version", ""), raw_title), 40, fallback="")
    pkg_type = safe_code(getattr(details, "package_type", "") or "APK", 12, fallback="APK").upper()
    size_txt = str(getattr(details, "size_text", "") or "").strip()
    size_bytes = int(getattr(details, "size_bytes", 0) or 0)
    if not size_txt and size_bytes > 0:
        size_txt = human_size(size_bytes)
    developer = safe_code_words(getattr(details, "developer", "") or "", 56, fallback="")
    android_req = safe_code(getattr(details, "android_req", "") or "", 28, fallback="")
    rating = safe_code(getattr(details, "rating", "") or "", 12, fallback="")
    overview = " ".join(str(getattr(details, "overview", "") or "").replace("`", "'").split()).strip()

    lines: list[str] = [f"📱 **{title}**"]
    if pkg_id:
        lines.append(f"├ **Paquete:** `{pkg_id}`")
    ver_lbl = version or "Última disponible"
    lines.append(f"├ **Versión:** `{ver_lbl}` · **Formato:** `{pkg_type}`")
    if size_txt:
        lines.append(f"├ **Tamaño:** `{safe_code(size_txt, 32)}`")
    if developer:
        lines.append(f"├ **Desarrollador:** `{developer}`")
    meta_bits: list[str] = [store_badge]
    if android_req:
        meta_bits.append(f"🤖 {android_req}")
    if rating and rating != "0":
        meta_bits.append(f"⭐ {rating}")
    lines.append(f"└ **Tienda:** `{' · '.join(meta_bits)}`")

    if pkg_type == "XAPK":
        lines.append("ℹ️ _Paquete `.xapk` (bundle con splits/OBB). Se entrega intacto tal como viene de la tienda._")

    for el in (extra_lines or []):
        if str(el or "").strip():
            lines.append(str(el).strip())

    if overview:
        used_len = sum(len(ln) + 1 for ln in lines) + 20
        avail = max(80, min(320, 1005 - used_len))
        syn = safe_code_words(overview, avail, fallback="")
        if syn:
            lines.append(f"\n📖 **Descripción:**\n{syn}")

    txt = "\n".join(lines)
    if len(txt) > 1015:
        txt = txt[:1012].rstrip() + "..."
    return txt


def build_apk_search_keyboard(
    search_id: str,
    results: list[Any],
    active_store: str = "all",
    page: int = 0,
    per_page: int = 6,
) -> InlineKeyboardMarkup:
    """Teclado interactivo con filtro por tienda (Uptodown / APKPure) y paginación."""
    if active_store in {"uptodown", "apkpure"}:
        filtered = [r for r in results if getattr(r, "store", "") == active_store]
    else:
        filtered = list(results)
    total = len(filtered)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = filtered[start : start + per_page]

    def _flt(code: str, lbl: str) -> str:
        return f"✅ {lbl}" if active_store == code else lbl

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(_flt("all", "Todo"), callback_data=f"apk:flt:{search_id}:all"),
            InlineKeyboardButton(_flt("uptodown", "🟢 Uptodown"), callback_data=f"apk:flt:{search_id}:uptodown"),
            InlineKeyboardButton(_flt("apkpure", "🔵 APKPure"), callback_data=f"apk:flt:{search_id}:apkpure"),
        ]
    ]

    for item in slice_items:
        store = getattr(item, "store", "uptodown")
        badge = "🟢" if store == "uptodown" else "🔵"
        item_id = getattr(item, "item_id", "")
        title = str(getattr(item, "title", "App") or "App")
        pkg = str(getattr(item, "package_id", "") or "")
        lbl = f"{badge} {title}"
        if pkg and len(lbl) < 34:
            lbl = f"{lbl} ({pkg})"
        rows.append(
            [
                InlineKeyboardButton(
                    lbl[:52],
                    callback_data=f"apk:pick:{search_id}:{item_id}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"apk:pg:{search_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"apk:noop:{search_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"apk:pg:{search_id}:{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton("❌ Cerrar", callback_data=f"apk:cancel:{search_id}")])
    return InlineKeyboardMarkup(rows)


def build_apk_details_keyboard(
    ctx_id: str,
    details: Any,
    *,
    has_back_to_search: bool = False,
) -> InlineKeyboardMarkup:
    """Teclado de ficha APK: última versión, historial de versiones y guardar en /ls."""
    pkg_type = str(getattr(details, "package_type", "APK") or "APK").upper()
    ver = _clean_apk_ver_display(getattr(details, "version", ""), getattr(details, "title", ""))
    ver_tag = f" v{ver}" if ver else " (Última)"
    versions = list(getattr(details, "versions", []) or [])

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"📥 Descargar {pkg_type}{ver_tag}"[:52],
                callback_data=f"apk:dl:{ctx_id}",
            )
        ],
        [
            InlineKeyboardButton(
                "💾 Guardar en /ls (48h)",
                callback_data=f"apk:ls:{ctx_id}",
            )
        ],
    ]
    if versions:
        rows.append(
            [
                InlineKeyboardButton(
                    f"📚 Versiones anteriores ({len(versions)})",
                    callback_data=f"apk:vers:{ctx_id}:0",
                )
            ]
        )
    nav_row: list[InlineKeyboardButton] = []
    if has_back_to_search:
        nav_row.append(InlineKeyboardButton("🔙 Resultados", callback_data=f"apk:backsrc:{ctx_id}"))
    nav_row.append(InlineKeyboardButton("❌ Cerrar", callback_data=f"apk:close:{ctx_id}"))
    rows.append(nav_row)
    return InlineKeyboardMarkup(rows)


def build_apk_versions_keyboard(
    ctx_id: str,
    versions: list[Any],
    page: int = 0,
    per_page: int = 6,
    *,
    save_to_server: bool = False,
) -> InlineKeyboardMarkup:
    """Teclado paginado para elegir entre versiones anteriores de una app."""
    total = len(versions)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_vers = versions[start : start + per_page]

    dest_lbl = "💾 Guardar en /ls (48h)" if save_to_server else "📤 Enviar a Telegram / Canal"
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(f"Destino: {dest_lbl}", callback_data=f"apk:vdest:{ctx_id}:{page}")]
    ]
    for offset, opt in enumerate(slice_vers):
        abs_idx = start + offset
        ver = _clean_apk_ver_display(getattr(opt, "version", "")) or f"#{abs_idx + 1}"
        ptype = str(getattr(opt, "package_type", "APK") or "APK").upper()
        sz = str(getattr(opt, "size_text", "") or "").strip()
        dt = str(getattr(opt, "date_text", "") or "").strip()
        tail = sz or dt
        lbl = f"🏷 v{ver.lstrip('vV')} · {ptype}" + (f" · {tail}" if tail else "")
        rows.append(
            [
                InlineKeyboardButton(
                    lbl[:52],
                    callback_data=f"apk:vdl:{ctx_id}:{abs_idx}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"apk:vpg:{ctx_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"apk:vnoop:{ctx_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"apk:vpg:{ctx_id}:{page + 1}"))
        rows.append(nav)

    rows.append(
        [
            InlineKeyboardButton("🔙 Ficha", callback_data=f"apk:vficha:{ctx_id}"),
            InlineKeyboardButton("❌ Cerrar", callback_data=f"apk:close:{ctx_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def format_youtube_search_summary(
    query_text: str,
    results: list[Any],
    *,
    page: int = 0,
    per_page: int = 6,
    exclude_shorts: bool = True,
) -> str:
    """Formatea la lista paginada (6 por página) de resultados de YouTube sin recortar resultados en el pie de foto."""
    total = len(results)
    total_pages = max(1, (total + per_page - 1) // per_page)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * per_page
    page_items = results[start : start + per_page]
    shorts_lbl = "Ocultos" if exclude_shorts else "Incluidos"
    header = [
        "▶️ **Buscador de YouTube**",
        f"`{DIVIDER}`",
        f"├ **Consulta:** `{safe_code(query_text, 44)}`",
        f"├ **Shorts:** `{shorts_lbl}` · **Resultados:** `{total}` · **Pág:** `{safe_page + 1}/{total_pages}`",
        "└ **Elige un video para calidad o MP3:**",
    ]
    if not page_items:
        return "\n".join([*header, "⚠️ No hay videos disponibles en esta página."])

    def _render_entries(title_max: int, ch_max: int, include_views: bool) -> str:
        lines = list(header)
        for idx, item in enumerate(page_items, start=start + 1):
            title = safe_code_words(getattr(item, "title", "Video") or "Video", title_max, fallback="Video")
            dur = safe_code(getattr(item, "duration_text", "") or "N/D", 14, fallback="N/D")
            ch = safe_code(getattr(item, "channel", "") or "", ch_max, fallback="")
            views = safe_code(getattr(item, "views_text", "") or "", 14, fallback="") if include_views else ""
            meta_bits = [f"⏱️ {dur}"]
            if ch:
                meta_bits.append(f"👤 {ch}")
            if views:
                meta_bits.append(f"👁️ {views}")
            lines.append(f"`{idx}.` `{title}`\n   └ `{' · '.join(meta_bits)}`")
        return "\n".join(lines)

    for t_max, c_max, inc_v in ((46, 20, True), (40, 16, False), (32, 12, False)):
        candidate = _render_entries(t_max, c_max, inc_v)
        if len(candidate) <= 1010:
            return candidate
    return _render_entries(24, 10, False)[:1012]


def build_youtube_search_keyboard(
    search_id: str,
    results: list[Any],
    *,
    page: int = 0,
    per_page: int = 6,
    exclude_shorts: bool = True,
) -> InlineKeyboardMarkup:
    """Teclado interactivo de 6 resultados por página para /youtube."""
    total = len(results)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    slice_items = results[start : start + per_page]

    rows: list[list[InlineKeyboardButton]] = []
    for offset, item in enumerate(slice_items):
        abs_idx = start + offset
        dur = str(getattr(item, "duration_text", "") or "N/D").strip()
        title = str(getattr(item, "title", "Video") or "Video").strip()
        btn_lbl = f"{abs_idx + 1}. [{dur}] {title}"
        rows.append(
            [
                InlineKeyboardButton(
                    btn_lbl[:54],
                    callback_data=f"ytb:pick:{search_id}:{abs_idx}",
                )
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"ytb:pg:{search_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"ytb:noop:{search_id}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"ytb:pg:{search_id}:{page + 1}"))
        rows.append(nav)

    shorts_btn_lbl = "🩳 Shorts: Ocultos" if exclude_shorts else "🩳 Shorts: Incluidos"
    rows.append(
        [
            InlineKeyboardButton(shorts_btn_lbl, callback_data=f"ytb:shorts:{search_id}"),
            InlineKeyboardButton("❌ Cerrar", callback_data=f"ytb:cancel:{search_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


