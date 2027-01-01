"""Manejadores de Telegram para búsqueda, selector de capítulos y descarga CBZ/ZIP desde SubManhwa (/manga)."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
from pathlib import Path
import secrets
import tempfile
import time
from typing import Any

from hydrogram import Client, filters
from hydrogram.enums import ParseMode
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.database import make_canonical_item_key
from core.ffmpeg_engine import CompressionOptions
from core.queue_manager import CompressionJob
from handlers.callback_auth import authorize_callback_owner
from core.olympus_manga import (
    fetch_olympus_chapter_images,
    fetch_olympus_manga,
    is_olympus_chapter_url,
    is_olympus_url,
    search_olympus,
)
from core.submanhwa import (
    SubmanhwaChapter,
    SubmanhwaManga,
    SubmanhwaSearchResult,
    build_cbz_filename,
    build_manga_zip_filename,
    download_submanhwa_poster,
    fetch_submanhwa_chapter_images,
    fetch_submanhwa_manga,
    format_chapter_num_tag,
    is_submanhwa_chapter_url,
    parse_manga_chapter_selection,
    search_submanhwa,
)

logger = logging.getLogger("hydrocompress.manga_handlers")

pending_manga_searches: dict[str, dict[str, Any]] = {}
pending_manga_details: dict[str, dict[str, Any]] = {}
awaiting_manga_search_users: set[int] = set()
awaiting_manga_range_users: dict[int, tuple[str, int]] = {}  # user_id -> (details_id, page)

_MANGA_CACHE_TTL = 900.0
_MAX_PENDING_SEARCHES = 60
_MAX_PENDING_DETAILS = 120
_SEARCH_PAGE_SIZE = 6
_CHAPTER_PAGE_SIZE = 12

_MANGA_SERVICES: dict[str, Any] = {
    "config": None,
    "db": None,
    "queue_mgr": None,
}


def _cleanup_manga_caches() -> None:
    now = time.time()
    for k, d in list(pending_manga_searches.items()):
        if now - d.get("ts", 0) > _MANGA_CACHE_TTL:
            pending_manga_searches.pop(k, None)
    for k, d in list(pending_manga_details.items()):
        if now - d.get("ts", 0) > _MANGA_CACHE_TTL:
            pending_manga_details.pop(k, None)
    if len(pending_manga_searches) > _MAX_PENDING_SEARCHES:
        oldest = sorted(pending_manga_searches.items(), key=lambda kv: kv[1].get("ts", 0))
        for k, _ in oldest[: len(pending_manga_searches) - _MAX_PENDING_SEARCHES]:
            pending_manga_searches.pop(k, None)
    if len(pending_manga_details) > _MAX_PENDING_DETAILS:
        oldest = sorted(pending_manga_details.items(), key=lambda kv: kv[1].get("ts", 0))
        for k, _ in oldest[: len(pending_manga_details) - _MAX_PENDING_DETAILS]:
            pending_manga_details.pop(k, None)


def _format_manga_search_summary(
    query: str,
    results: list[SubmanhwaSearchResult],
    *,
    page: int = 0,
) -> str:
    safe_q = html.escape(query or "")
    total = len(results)
    total_pages = max(1, (total + _SEARCH_PAGE_SIZE - 1) // _SEARCH_PAGE_SIZE)
    safe_page = max(0, min(page, total_pages - 1))
    start_idx = safe_page * _SEARCH_PAGE_SIZE
    page_items = results[start_idx : start_idx + _SEARCH_PAGE_SIZE]
    lines = [
        "📖 <b>HYDROCOMPRESS · BUSCADOR DE MANGA</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        "🔎 <b>CONSULTA Y RESULTADOS</b>",
        f"├ Término: <code>{safe_q}</code>",
        f"└ Obras encontradas: <code>{total}</code>",
        "",
        "📚 <b>OBRAS DISPONIBLES</b>",
    ]
    if not page_items:
        lines.append("└ <i>No se encontraron obras para esta búsqueda.</i>")
    for idx, item in enumerate(page_items, start=start_idx + 1):
        is_oly = getattr(item, "source_site", "submanhwa") == "olympus"
        badge = "📚" if is_oly else "📖"
        src_name = "Olympus" if is_oly else "SubManhwa"
        meta_bits: list[str] = [src_name]
        if item.latest_chapter:
            meta_bits.append(item.latest_chapter)
        if item.status:
            meta_bits.append(item.status)
        if item.rating and item.rating != "0":
            meta_bits.append(f"⭐ {item.rating}")
        meta_s = f"\n    <i>{html.escape(' · '.join(meta_bits))}</i>" if meta_bits else ""
        lines.append(f"• <b>{idx}. {badge} {html.escape(item.title[:80])}</b>{meta_s}")
    lines.append(f"\n📄 <i>Página {safe_page + 1}/{total_pages}. Selecciona una obra para abrir su ficha.</i>")
    return "\n".join(lines)[:3900]

def build_manga_search_keyboard(
    search_id: str,
    results: list[SubmanhwaSearchResult],
    *,
    page: int = 0,
) -> InlineKeyboardMarkup:
    total = len(results)
    total_pages = max(1, (total + _SEARCH_PAGE_SIZE - 1) // _SEARCH_PAGE_SIZE)
    safe_page = max(0, min(page, total_pages - 1))
    start_idx = safe_page * _SEARCH_PAGE_SIZE
    page_items = results[start_idx : start_idx + _SEARCH_PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    for idx, item in enumerate(page_items, start=start_idx):
        is_oly = getattr(item, "source_site", "submanhwa") == "olympus"
        badge = "📚" if is_oly else "📖"
        short_t = item.title[:34] + ("…" if len(item.title) > 34 else "")
        rows.append([
            InlineKeyboardButton(
                f"{badge} {idx + 1}. {short_t}",
                callback_data=f"manga:sel:{search_id}:{idx}",
            )
        ])

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"manga:page:{search_id}:{safe_page - 1}"))
        nav_row.append(InlineKeyboardButton(f"📄 {safe_page + 1}/{total_pages}", callback_data=f"manga:noop:{search_id}"))
        if safe_page + 1 < total_pages:
            nav_row.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"manga:page:{search_id}:{safe_page + 1}"))
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
            InlineKeyboardButton("❌ Cerrar", callback_data=f"manga:close_s:{search_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _chapter_short_label(ch: SubmanhwaChapter) -> str:
    if ch.chapter_num is not None:
        if abs(ch.chapter_num - round(ch.chapter_num)) < 1e-6:
            return f"Cap. {int(round(ch.chapter_num))}"
        num_s = f"{ch.chapter_num:.4f}".rstrip("0").rstrip(".")
        return f"Cap. {num_s}"
    clean = " ".join((ch.label or "").split()).strip()
    return clean[:16] if clean else f"Cap. {ch.index}"


def format_manga_ficha_caption(
    manga: SubmanhwaManga,
    *,
    save_to_server: bool = False,
    direct_chapter: SubmanhwaChapter | None = None,
) -> str:
    dest_lbl = "💾 Servidor (/ls · 48h)" if save_to_server else "📥 Telegram"
    src_name = "Olympus Scanlation" if getattr(manga, "source_site", "") == "olympus" else "SubManhwa"
    lines = [
        f"📖 <b>HYDROCOMPRESS · {html.escape(manga.title)}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        "📚 <b>CATÁLOGO</b>",
        f"├ Fuente: {src_name}",
        f"├ Capítulos: <code>{len(manga.chapters)}</code>",
        f"└ Destino: {dest_lbl}",
    ]
    if manga.status or manga.author or manga.genres:
        lines.append("\n🧾 <b>INFORMACIÓN</b>")
        if manga.status:
            lines.append(f"├ Estado: {html.escape(manga.status)}")
        if manga.author:
            lines.append(f"├ Autor: {html.escape(manga.author[:60])}")
        if manga.genres:
            lines.append(f"└ Géneros: {html.escape(', '.join(manga.genres[:5]))}")
    if direct_chapter is not None:
        lines.extend(["", "🔖 <b>CAPÍTULO ENLAZADO</b>", f"<code>{html.escape(direct_chapter.label[:56])}</code>"])
    if manga.overview:
        ov = manga.overview[:340] + ("…" if len(manga.overview) > 340 else "")
        lines.extend(["", "📝 <b>SINOPSIS</b>", f"<i>{html.escape(ov)}</i>"])
    lines.extend(["", "👇 <b>Elige un capítulo en .CBZ o descarga todos en .ZIP.</b>"])
    return "\n".join(lines)[:1020]


def format_manga_chapters_caption(
    manga: SubmanhwaManga,
    *,
    page: int = 0,
    select_mode: bool = False,
    selected_indices: set[int] | None = None,
    save_to_server: bool = False,
) -> str:
    total = len(manga.chapters)
    total_pages = max(1, (total + _CHAPTER_PAGE_SIZE - 1) // _CHAPTER_PAGE_SIZE)
    safe_page = max(0, min(page, total_pages - 1))
    sel = selected_indices or set()
    dest_lbl = "💾 Servidor (/ls)" if save_to_server else "📥 Telegram"
    mode_lbl = "🟢 MULTI-SELECCIÓN ACTIVA" if select_mode else "🔵 SELECCIÓN INDIVIDUAL"

    lines = [
        f"📑 <b>HYDROCOMPRESS · {html.escape(manga.title)}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        "📚 <b>LISTADO DE CAPÍTULOS</b>",
        f"├ Total: <code>{total}</code>",
        f"├ Página: <code>{safe_page + 1}/{total_pages}</code>",
        f"├ Destino: {dest_lbl}",
        f"└ Seleccionados: <code>{len(sel)}</code>",
        "",
        "⚙️ <b>MODO DE DESCARGA</b>",
        f"└ {mode_lbl}",
        "👇 <i>Pulsa un capítulo para descargarlo en .CBZ; también puedes usar selección múltiple.</i>",
    ]
    return "\n".join(lines)[:1020]


def build_manga_home_keyboard(
    details_id: str,
    manga: SubmanhwaManga,
    *,
    save_to_server: bool = False,
    search_id: str = "",
    direct_chapter_idx: int | None = None,
) -> InlineKeyboardMarkup:
    total = len(manga.chapters)
    rows: list[list[InlineKeyboardButton]] = []
    if direct_chapter_idx is not None and 0 <= direct_chapter_idx < total:
        short_lbl = _chapter_short_label(manga.chapters[direct_chapter_idx])
        rows.append(
            [
                InlineKeyboardButton(
                    f"📥 Descargar {short_lbl} (.cbz)",
                    callback_data=f"manga:ep:{details_id}:{direct_chapter_idx}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                f"📚 Ver Capítulos ({total})",
                callback_data=f"manga:ch:{details_id}:0",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                f"📦 Descargar TODOS ({total} en ZIP)",
                callback_data=f"manga:allzip:{details_id}",
            ),
            InlineKeyboardButton(
                "⌨️ Rango Texto",
                callback_data=f"manga:txt:{details_id}:0",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                "💾 Destino: Servidor (/ls)" if save_to_server else "📥 Destino: Telegram",
                callback_data=f"manga:dest:{details_id}:home:0",
            )
        ]
    )
    nav_row: list[InlineKeyboardButton] = []
    if search_id:
        nav_row.append(
            InlineKeyboardButton("⬅️ Resultados", callback_data=f"manga:back_s:{search_id}")
        )
    nav_row.append(InlineKeyboardButton("🏠 Menú", callback_data="menu:home"))
    nav_row.append(InlineKeyboardButton("❌ Cerrar", callback_data=f"manga:close:{details_id}"))
    rows.append(nav_row)
    return InlineKeyboardMarkup(rows)


def build_manga_chapters_keyboard(
    details_id: str,
    manga: SubmanhwaManga,
    *,
    page: int = 0,
    select_mode: bool = False,
    selected_indices: set[int] | None = None,
    save_to_server: bool = False,
) -> InlineKeyboardMarkup:
    chapters = manga.chapters
    total = len(chapters)
    total_pages = max(1, (total + _CHAPTER_PAGE_SIZE - 1) // _CHAPTER_PAGE_SIZE)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * _CHAPTER_PAGE_SIZE
    slice_chaps = chapters[start : start + _CHAPTER_PAGE_SIZE]
    sel = selected_indices or set()

    rows: list[list[InlineKeyboardButton]] = []
    cur_row: list[InlineKeyboardButton] = []
    for offset, ch in enumerate(slice_chaps):
        abs_idx = start + offset
        short_lbl = _chapter_short_label(ch)
        prefix = "✅ " if abs_idx in sel else ("⬜ " if select_mode else "")
        cur_row.append(
            InlineKeyboardButton(
                f"{prefix}{short_lbl}",
                callback_data=f"manga:ep:{details_id}:{abs_idx}",
            )
        )
        if len(cur_row) == 3:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"manga:ch:{details_id}:{safe_page - 1}"))
        nav_row.append(InlineKeyboardButton(f"📄 {safe_page + 1}/{total_pages}", callback_data=f"manga:noop:{details_id}"))
        if safe_page + 1 < total_pages:
            nav_row.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"manga:ch:{details_id}:{safe_page + 1}"))
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(
            "☑️ Varios: ON" if select_mode else "☑️ Elegir Varios",
            callback_data=f"manga:msel:{details_id}:{safe_page}",
        ),
        InlineKeyboardButton(
            "⌨️ Rango Texto",
            callback_data=f"manga:txt:{details_id}:{safe_page}",
        ),
    ])

    if select_mode or sel:
        rows.append([
            InlineKeyboardButton("✅ Marcar Todos", callback_data=f"manga:selall:{details_id}:{safe_page}"),
            InlineKeyboardButton("🧹 Limpiar", callback_data=f"manga:clear:{details_id}:{safe_page}"),
        ])

    if sel:
        if len(sel) == 1:
            rows.append([
                InlineKeyboardButton(
                    "📥 Descargar 1 CBZ elegido",
                    callback_data=f"manga:gozip:{details_id}",
                )
            ])
        else:
            rows.append([
                InlineKeyboardButton(
                    f"📦 Bajar {len(sel)} en 1 ZIP (.cbz)",
                    callback_data=f"manga:gozip:{details_id}",
                ),
                InlineKeyboardButton(
                    f"📚 {len(sel)} CBZ sueltos",
                    callback_data=f"manga:gosep:{details_id}",
                ),
            ])
    else:
        rows.append([
            InlineKeyboardButton(
                f"📦 Descargar TODOS ({total} en ZIP)",
                callback_data=f"manga:allzip:{details_id}",
            )
        ])

    dest_txt = "📂 💾 Servidor (/ls)" if save_to_server else "📂 📥 Telegram"
    rows.append([
        InlineKeyboardButton(dest_txt, callback_data=f"manga:dest:{details_id}:ch:{safe_page}"),
        InlineKeyboardButton("⬅️ Ficha", callback_data=f"manga:home:{details_id}"),
        InlineKeyboardButton("❌ Cerrar", callback_data=f"manga:close:{details_id}"),
    ])
    return InlineKeyboardMarkup(rows)


async def _safe_answer_cb(query: CallbackQuery, text: str = "", show_alert: bool = False) -> None:
    try:
        await query.answer(text, show_alert=show_alert)
    except Exception as exc:
        logger.debug("answer callback manga falló: %s", exc)


async def _safe_edit_panel(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    prefer_text_only: bool = False,
) -> Message:
    has_photo = bool(getattr(message, "photo", None) or getattr(message, "caption", None) is not None)
    if prefer_text_only and has_photo and hasattr(message, "reply_text"):
        sent = await message.reply_text(
            text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        try:
            await message.delete()
        except Exception as exc:
            logger.debug("No se pudo eliminar ficha con portada en manga: %s", exc)
        return sent
    if has_photo and hasattr(message, "edit_caption"):
        try:
            await message.edit_caption(
                caption=text[:1020],
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
            return message
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return message
            logger.debug("edit_caption falló en manga: %s", exc)
    if hasattr(message, "edit_text"):
        try:
            await message.edit_text(
                text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return message
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return message
            logger.debug("edit_text falló en manga: %s", exc)
    return message


async def _load_opts_for_user(db: Any | None, user_id: int) -> CompressionOptions:
    if db is None:
        return CompressionOptions(send_as_document=True)
    u = await db.get_user(user_id)
    saved = await db.get_default_options(user_id)
    return CompressionOptions.from_saved_dict(
        saved,
        watermark_text=u.watermark_text if u else "",
        watermark_pos=u.watermark_pos if u else "br",
        send_as_document=True,
    )


def _format_selection_label(chapters: list[SubmanhwaChapter], *, is_all: bool = False) -> str:
    if is_all:
        return f"Completo ({len(chapters)} caps)"
    if len(chapters) == 1:
        return _chapter_short_label(chapters[0])
    first_t = format_chapter_num_tag(chapters[0].chapter_num, chapters[0].index)
    last_t = format_chapter_num_tag(chapters[-1].chapter_num, chapters[-1].index)
    return f"Caps {first_t}-{last_t} ({len(chapters)})"


async def _enqueue_manga_pack_job(
    *,
    anchor_msg: Message,
    user_id: int,
    user_label: str,
    chat_id: int,
    manga: SubmanhwaManga,
    chapters: list[SubmanhwaChapter],
    save_to_server: bool,
    pack_as_zip: bool,
    is_all: bool = False,
    db: Any | None = None,
    queue_mgr: Any | None = None,
) -> list[int]:
    if queue_mgr is None:
        raise RuntimeError("La cola de descargas no está disponible.")
    opts = await _load_opts_for_user(db, user_id)
    opts.send_as_document = True

    batches: list[tuple[list[SubmanhwaChapter], str, str]] = []
    if len(chapters) == 1 or not pack_as_zip:
        for ch in chapters:
            fname = build_cbz_filename(manga.title, ch.label, ch.chapter_num, ch.index)
            lbl = _chapter_short_label(ch)
            batches.append(([ch], fname, lbl))
    else:
        sel_lbl = _format_selection_label(chapters, is_all=is_all)
        fname = build_manga_zip_filename(manga.title, sel_lbl)
        batches.append((chapters, fname, sel_lbl))

    is_photo = bool(getattr(anchor_msg, "photo", None) or getattr(anchor_msg, "caption", None) is not None)
    if is_photo:
        try:
            await anchor_msg.edit_reply_markup(None)
        except Exception as mk_exc:
            logger.debug("No se pudo limpiar teclado de ficha manga: %s", mk_exc)

    positions: list[int] = []
    batch_id = secrets.token_hex(4) if len(batches) > 1 else ""
    dest_lbl = "💾 Servidor (/ls)" if save_to_server else "📥 Telegram"

    for idx_b, (ch_group, fname, sel_lbl) in enumerate(batches, start=1):
        job_id = secrets.token_hex(4)
        fmt_txt = f"ZIP ({len(ch_group)} .cbz)" if len(ch_group) > 1 else "CBZ"
        status_txt = (
            f"⏳ <b>Encolando manga...</b>\n\n"
            f"📖 <b>{html.escape(manga.title)}</b>\n"
            f"🔖 <b>Capítulos:</b> <code>{html.escape(sel_lbl)}</code>\n"
            f"📦 <b>Formato:</b> <b>{fmt_txt}</b> · 📂 <b>Destino:</b> {dest_lbl}"
        )
        if idx_b == 1 and not is_photo:
            status_msg = await _safe_edit_panel(anchor_msg, status_txt)
        else:
            status_msg = await anchor_msg.reply_text(
                status_txt,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

        ch_dicts = [
            {
                "index": ch.index,
                "label": ch.label,
                "url": ch.url,
                "chapter_num": ch.chapter_num,
                "title": ch.title,
                "release_date": ch.release_date,
            }
            for ch in ch_group
        ]
        src_site = getattr(manga, "source_site", "") or ("olympus" if is_olympus_url(manga.url) else "submanhwa")
        dedup_raw = f"{src_site}:{manga.url}:{sel_lbl}:{'zip' if len(ch_group) > 1 else 'cbz'}"
        job = CompressionJob(
            job_id=job_id,
            user_id=user_id,
            user_label=user_label,
            chat_id=chat_id,
            status_message=status_msg,
            filename=fname,
            preserve_filename=True,
            options=opts,
            source_url=ch_group[0].url if len(ch_group) == 1 else manga.url,
            action_kind="leech",
            expect_video=False,
            save_to_server=save_to_server,
            batch_id=batch_id,
            batch_index=idx_b,
            dedup_key=make_canonical_item_key(dedup_raw),
            poster_url=manga.poster_url or "",
            media_meta={
                "title": manga.title,
                "category": "manga",
                "source_site": src_site,
                "manga_url": manga.url,
                "manga_selection_label": sel_lbl,
                "manga_chapters": ch_dicts,
            },
            strict_resolution=False,
        )
        pos = await queue_mgr.enqueue(job)
        positions.append(pos)
        await _safe_edit_panel(
            status_msg,
            f"✅ <b>Manga añadido a la cola (#{pos})</b>\n\n"
            f"📖 <b>{html.escape(manga.title)}</b>\n"
            f"🔖 <b>Capítulos:</b> <code>{html.escape(sel_lbl)}</code>\n"
            f"📦 <b>Formato:</b> <b>{fmt_txt}</b> · 📂 <b>Destino:</b> {dest_lbl}\n"
            f"🆔 Trabajo: <code>{job_id}</code>",
        )
    return positions


async def open_submanhwa_url(
    anchor_msg: Message,
    user_id: int,
    user_label: str,
    chat_id: int,
    url: str,
    *,
    wait_msg: Message | None = None,
    search_id: str = "",
) -> bool:
    """Abre la ficha de una obra o capítulo de SubManhwa u Olympus con selector CBZ/ZIP."""
    _cleanup_manga_caches()
    is_oly = is_olympus_url(url)
    source_label = "Olympus Scanlation" if is_oly else "SubManhwa"
    status_msg = wait_msg or await anchor_msg.reply_text(
        f"📖 <b>Cargando ficha y capítulos de {source_label}...</b>",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )

    direct_ch_url = url if (is_olympus_chapter_url(url) if is_oly else is_submanhwa_chapter_url(url)) else ""
    try:
        manga = await (fetch_olympus_manga(url) if is_oly else fetch_submanhwa_manga(url))
    except Exception as exc:
        if direct_ch_url:
            try:
                ch_info = await (fetch_olympus_chapter_images(direct_ch_url) if is_oly else fetch_submanhwa_chapter_images(direct_ch_url))
                manga = SubmanhwaManga(
                    title=ch_info.manga_title,
                    url=ch_info.manga_url or direct_ch_url,
                    source_site="olympus" if is_oly else "submanhwa",
                    chapters=[
                        SubmanhwaChapter(
                            index=1,
                            label=ch_info.chapter_label,
                            url=direct_ch_url,
                            chapter_num=ch_info.chapter_num,
                            title=ch_info.chapter_label,
                        )
                    ],
                )
            except Exception as inner_exc:
                await _safe_edit_panel(
                    status_msg,
                    f"⚠️ No se pudo abrir el enlace de {source_label}: <code>{html.escape(str(inner_exc)[:180])}</code>",
                )
                return False
        else:
            await _safe_edit_panel(
                status_msg,
                f"⚠️ Error cargando obra de {source_label}: <code>{html.escape(str(exc)[:180])}</code>",
            )
            return False

    if not manga.chapters and direct_ch_url:
        try:
            ch_info = await (fetch_olympus_chapter_images(direct_ch_url) if is_oly else fetch_submanhwa_chapter_images(direct_ch_url))
            manga.chapters = [
                SubmanhwaChapter(
                    index=1,
                    label=ch_info.chapter_label,
                    url=direct_ch_url,
                    chapter_num=ch_info.chapter_num,
                    title=ch_info.chapter_label,
                )
            ]
        except Exception as ch_exc:
            logger.debug("Fallback lectura de capítulo directo falló (%s): %s", direct_ch_url[:60], ch_exc)

    if not manga.chapters:
        await _safe_edit_panel(
            status_msg,
            f"📖 <b>{html.escape(manga.title)}</b>\n"
            "⚠️ No se encontraron capítulos publicados en esta ficha.",
        )
        return True

    direct_idx: int | None = None
    if direct_ch_url:
        norm_direct = direct_ch_url.rstrip("/").lower()
        for idx, ch in enumerate(manga.chapters):
            if ch.url.rstrip("/").lower() == norm_direct:
                direct_idx = idx
                break

    details_id = f"mgd_{secrets.token_hex(4)}"
    pending_manga_details[details_id] = {
        "ts": time.time(),
        "user_id": user_id,
        "user_label": user_label,
        "chat_id": chat_id,
        "manga": manga,
        "search_id": search_id,
        "page": 0,
        "select_mode": False,
        "selected": set(),
        "save_to_server": False,
        "direct_chapter_idx": direct_idx,
        "panel_message": status_msg,
    }

    direct_ch_obj = manga.chapters[direct_idx] if direct_idx is not None else None
    caption = format_manga_ficha_caption(manga, save_to_server=False, direct_chapter=direct_ch_obj)
    kb = build_manga_home_keyboard(
        details_id,
        manga,
        save_to_server=False,
        search_id=search_id,
        direct_chapter_idx=direct_idx,
    )

    if manga.poster_url and hasattr(anchor_msg, "reply_photo"):
        tmp_poster_dir = Path(tempfile.mkdtemp(prefix="submanhwa_cov_"))
        poster_file: Path | None = None
        try:
            poster_file = await download_submanhwa_poster(manga.poster_url, tmp_poster_dir / "cover.jpg")
            photo_target: Any = str(poster_file) if (poster_file is not None and poster_file.is_file()) else manga.poster_url
            sent_photo = await anchor_msg.reply_photo(
                photo=photo_target,
                caption=caption,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            pending_manga_details[details_id]["panel_message"] = sent_photo
            try:
                await status_msg.delete()
            except Exception as del_exc:
                logger.debug("No se pudo borrar mensaje de espera al abrir manga: %s", del_exc)
            return True
        except Exception as photo_exc:
            logger.debug("reply_photo falló en SubManhwa (%s): %s", manga.title[:40], photo_exc)
        finally:
            if poster_file is not None:
                with contextlib.suppress(OSError):
                    poster_file.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                tmp_poster_dir.rmdir()

    edited = await _safe_edit_panel(status_msg, caption, reply_markup=kb)
    pending_manga_details[details_id]["panel_message"] = edited
    return True


def register_manga_handlers(
    app: Client,
    config: Any | None = None,
    db: Any | None = None,
    queue_mgr: Any | None = None,
) -> None:
    """Registra /manga y todos los flujos de SubManhwa (.cbz y .zip)."""
    _MANGA_SERVICES["config"] = config
    _MANGA_SERVICES["db"] = db
    _MANGA_SERVICES["queue_mgr"] = queue_mgr

    async def _authorized(msg_or_cb: Message | CallbackQuery) -> bool:
        user = getattr(msg_or_cb, "from_user", None)
        if not user:
            return False
        if db is not None and config is not None:
            return bool(await db.is_authorized(user.id, config.owner_id))
        return True

    def _user_label(msg_or_cb: Message | CallbackQuery) -> str:
        u = getattr(msg_or_cb, "from_user", None)
        if not u:
            return "usuario"
        return f"@{u.username}" if getattr(u, "username", None) else (getattr(u, "first_name", None) or str(u.id))

    async def _run_manga_search(message: Message, raw_query: str) -> None:
        _cleanup_manga_caches()
        clean_q = " ".join((raw_query or "").split()).strip()
        if len(clean_q) < 2:
            await message.reply_text(
                "⚠️ Escribe al menos 2 caracteres para buscar manga/manhwa (ej. <code>/manga Solo Leveling</code>).",
                parse_mode=ParseMode.HTML,
            )
            return

        status_msg = await message.reply_text(
            f"📖 Buscando <code>{html.escape(clean_q)}</code> en SubManhwa y Olympus...",
            parse_mode=ParseMode.HTML,
        )
        smh_res, oly_res = await asyncio.gather(
            search_submanhwa(clean_q, limit=0),
            search_olympus(clean_q, limit=0),
            return_exceptions=True,
        )
        smh_list: list[SubmanhwaSearchResult] = smh_res if isinstance(smh_res, list) else []
        oly_list: list[SubmanhwaSearchResult] = oly_res if isinstance(oly_res, list) else []
        if isinstance(smh_res, Exception):
            logger.warning("Búsqueda /manga en SubManhwa falló (%s): %s", clean_q, smh_res)
        if isinstance(oly_res, Exception):
            logger.warning("Búsqueda /manga en Olympus falló (%s): %s", clean_q, oly_res)

        if isinstance(smh_res, Exception) and isinstance(oly_res, Exception):
            await _safe_edit_panel(
                status_msg,
                f"⚠️ Error buscando manga: <code>{html.escape(str(oly_res)[:180])}</code>",
            )
            return

        results: list[SubmanhwaSearchResult] = []
        max_len = max(len(oly_list), len(smh_list))
        for i in range(max_len):
            if i < len(oly_list):
                results.append(oly_list[i])
            if i < len(smh_list):
                results.append(smh_list[i])

        if not results:
            await _safe_edit_panel(
                status_msg,
                f"❌ No encontré obras para <code>{html.escape(clean_q)}</code> en SubManhwa ni Olympus.\n"
                "Prueba con otra palabra clave o pega directamente el enlace de la serie.",
            )
            return

        search_id = f"mgs_{secrets.token_hex(4)}"
        uid = message.from_user.id if message.from_user else 0
        pending_manga_searches[search_id] = {
            "ts": time.time(),
            "query": clean_q,
            "results": results,
            "page": 0,
            "user_id": uid,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
        }
        txt = _format_manga_search_summary(clean_q, results, page=0)
        kb = build_manga_search_keyboard(search_id, results, page=0)
        await _safe_edit_panel(status_msg, txt, reply_markup=kb)

    @app.on_message(filters.command(["manga", "manhwa", "submanhwa", "olympus"]))
    async def cmd_manga(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        uid = message.from_user.id if message.from_user else 0
        awaiting_manga_range_users.pop(uid, None)
        args = (message.text or "").split(maxsplit=1)
        if len(args) > 1 and args[1].strip():
            awaiting_manga_search_users.discard(uid)
            arg = args[1].strip()
            if arg.startswith(("http://", "https://")):
                await open_submanhwa_url(
                    message,
                    uid,
                    _user_label(message),
                    message.chat.id,
                    arg,
                )
                return
            await _run_manga_search(message, arg)
            return

        awaiting_manga_search_users.add(uid)
        await message.reply_text(
            "📖 <b>HYDROCOMPRESS · BUSCADOR DE MANGA</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🌐 <b>FUENTES</b>\n"
            "├ SubManhwa\n"
            "└ Olympus Biblioteca\n\n"
            "🔎 <b>QUÉ PUEDES ENVIAR</b>\n"
            "├ Nombre del manga o manhwa\n"
            "└ Enlace de <code>submanhwa.com</code> u <code>olympusbiblioteca.com</code>\n\n"
            "📦 <b>FORMATOS</b>\n"
            "├ Capítulos individuales: <code>.cbz</code>\n"
            "└ Descarga conjunta: <code>.zip</code>\n\n"
            "📩 Envía tu consulta o pulsa Cancelar para salir.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
                        InlineKeyboardButton("❌ Cancelar", callback_data="manga:cancel_search"),
                    ]
                ]
            ),
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.text, group=-1)
    async def handle_manga_text_input(_client: Client, message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        in_search = uid in awaiting_manga_search_users
        in_range = uid in awaiting_manga_range_users
        if not in_search and not in_range:
            return

        text = (message.text or "").strip()
        if not text:
            return

        if text.startswith("/"):
            awaiting_manga_search_users.discard(uid)
            awaiting_manga_range_users.pop(uid, None)
            if text.lower().split()[0] in {"/cancel", "/cancelar"}:
                await message.reply_text("❌ Operación de manga cancelada.", parse_mode=ParseMode.HTML)
                try:
                    await message.stop_propagation()
                except Exception as exc:
                    logger.debug("stop_propagation falló tras /cancel en /manga: %s", exc)
            return

        # Si el usuario pegó una URL, limpiamos estados de espera y dejamos que user_handlers procese la URL
        if text.startswith(("http://", "https://")) or "http://" in text or "https://" in text:
            awaiting_manga_search_users.discard(uid)
            awaiting_manga_range_users.pop(uid, None)
            return

        if not await _authorized(message):
            awaiting_manga_search_users.discard(uid)
            awaiting_manga_range_users.pop(uid, None)
            return

        try:
            await message.stop_propagation()
        except Exception as exc:
            logger.debug("stop_propagation falló en entrada de texto /manga: %s", exc)

        if in_range:
            details_id, cur_page = awaiting_manga_range_users[uid]
            if text.lower() in {"cancel", "cancelar", "salir"}:
                awaiting_manga_range_users.pop(uid, None)
                await message.reply_text("❌ Selección de capítulos cancelada.", parse_mode=ParseMode.HTML)
                return

            d_ctx = pending_manga_details.get(details_id)
            if not d_ctx:
                awaiting_manga_range_users.pop(uid, None)
                await message.reply_text("⚠️ La ficha del manga expiró. Vuelve a abrirla.", parse_mode=ParseMode.HTML)
                return

            manga: SubmanhwaManga = d_ctx["manga"]
            matched, invalid = parse_manga_chapter_selection(text, manga.chapters)
            if not matched:
                await message.reply_text(
                    "⚠️ No encontré capítulos válidos con ese rango.\n"
                    "Ejemplos: <code>1-10</code> · <code>1, 3, 5.5</code> · <code>ultimos 5</code> · <code>todos</code> (o <code>cancelar</code>).",
                    parse_mode=ParseMode.HTML,
                )
                return

            awaiting_manga_range_users.pop(uid, None)
            d_ctx["selected"] = set(matched)
            d_ctx["select_mode"] = True
            target_page = matched[0] // _CHAPTER_PAGE_SIZE
            d_ctx["page"] = target_page
            save_srv = bool(d_ctx.get("save_to_server"))
            cap_txt = format_manga_chapters_caption(
                manga,
                page=target_page,
                select_mode=True,
                selected_indices=d_ctx["selected"],
                save_to_server=save_srv,
            )
            cap_kb = build_manga_chapters_keyboard(
                details_id,
                manga,
                page=target_page,
                select_mode=True,
                selected_indices=d_ctx["selected"],
                save_to_server=save_srv,
            )
            old_panel = d_ctx.get("panel_message")
            if old_panel is not None:
                await _safe_edit_panel(old_panel, cap_txt, reply_markup=cap_kb)
            new_panel = await message.reply_text(
                cap_txt,
                reply_markup=cap_kb,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            d_ctx["panel_message"] = new_panel
            if invalid:
                inv_s = html.escape(", ".join(invalid[:8]))
                await message.reply_text(
                    f"✅ Marcados <b>{len(matched)}</b> capítulos. No encontrados: <code>{inv_s}</code>.",
                    parse_mode=ParseMode.HTML,
                )
            return

        awaiting_manga_search_users.discard(uid)
        await _run_manga_search(message, text)

    @app.on_callback_query(filters.regex(r"^manga:"))
    async def cb_manga_actions(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await _safe_answer_cb(query, "Sin autorización.", show_alert=True)
            return

        _cleanup_manga_caches()
        parts = (query.data or "").split(":")
        if len(parts) < 2:
            await _safe_answer_cb(query)
            return

        action = parts[1]
        uid = query.from_user.id if query.from_user else 0

        if action == "cancel_search":
            awaiting_manga_search_users.discard(uid)
            await _safe_edit_panel(
                query.message,
                "❌ Búsqueda de manga cancelada.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menú", callback_data="menu:home")]]),
            )
            await _safe_answer_cb(query)
            return

        if action == "noop":
            await _safe_answer_cb(query)
            return

        if action == "close_s":
            if len(parts) < 3:
                await _safe_answer_cb(query, "Búsqueda expirada. Usa /manga de nuevo.", show_alert=True)
                return
            search_id = parts[2]
            s_ctx = pending_manga_searches.get(search_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(s_ctx),
                expired_message="Búsqueda expirada. Usa /manga de nuevo.",
                unauthorized_message="No tienes permiso para cerrar esta búsqueda.",
            ):
                return
            pending_manga_searches.pop(search_id, None)
            await _safe_edit_panel(query.message, "❌ Búsqueda de manga cerrada.")
            await _safe_answer_cb(query)
            return

        if action == "page":
            if len(parts) < 4 or not parts[3].isdigit():
                await _safe_answer_cb(query, "Datos inválidos", show_alert=True)
                return
            search_id = parts[2]
            pg = int(parts[3])
            s_ctx = pending_manga_searches.get(search_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(s_ctx),
                expired_message="Búsqueda expirada. Usa /manga de nuevo.",
                unauthorized_message="No tienes permiso para usar esta búsqueda.",
            ):
                return
            s_ctx["page"] = pg
            txt = _format_manga_search_summary(s_ctx["query"], s_ctx["results"], page=pg)
            kb = build_manga_search_keyboard(search_id, s_ctx["results"], page=pg)
            await _safe_edit_panel(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "sel":
            if len(parts) < 4 or not parts[3].isdigit():
                await _safe_answer_cb(query, "Datos inválidos", show_alert=True)
                return
            search_id = parts[2]
            idx = int(parts[3])
            s_ctx = pending_manga_searches.get(search_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(s_ctx),
                expired_message="Obra expirada. Usa /manga de nuevo.",
                unauthorized_message="No tienes permiso para usar esta búsqueda.",
            ):
                return
            if idx < 0 or idx >= len(s_ctx["results"]):
                await _safe_answer_cb(query, "Obra expirada. Usa /manga de nuevo.", show_alert=True)
                return
            chosen: SubmanhwaSearchResult = s_ctx["results"][idx]
            await _safe_answer_cb(query, f"Abriendo {chosen.title[:28]}...")
            await open_submanhwa_url(
                query.message,
                uid,
                _user_label(query),
                query.message.chat.id,
                chosen.url,
                wait_msg=None,
                search_id=search_id,
            )
            return

        if len(parts) < 3:
            await _safe_answer_cb(query)
            return

        details_id = parts[2]
        d_ctx = pending_manga_details.get(details_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=d_ctx.get("user_id") if d_ctx else None,
            bot_owner_id=getattr(config, "owner_id", None),
            resource_exists=bool(d_ctx),
            expired_message="Ficha expirada. Busca o pega el enlace de nuevo.",
            unauthorized_message="No tienes permiso para gestionar esta ficha.",
        ):
            return

        manga: SubmanhwaManga = d_ctx["manga"]

        if action == "close":
            pending_manga_details.pop(details_id, None)
            awaiting_manga_range_users.pop(uid, None)
            try:
                await query.message.delete()
            except Exception as exc:
                logger.warning("No se pudo eliminar panel manga al cerrar: %s", exc)
                await _safe_edit_panel(query.message, "❌ Panel de manga cerrado.")
            await _safe_answer_cb(query)
            return

        if action == "back_s":
            search_id = str(d_ctx.get("search_id") or "")
            s_ctx = pending_manga_searches.get(search_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(s_ctx),
                expired_message="Resultados expirados. Usa /manga de nuevo.",
                unauthorized_message="No tienes permiso para usar esta búsqueda.",
            ):
                return
            pg = int(s_ctx.get("page") or 0)
            txt = _format_manga_search_summary(s_ctx["query"], s_ctx["results"], page=pg)
            kb = build_manga_search_keyboard(search_id, s_ctx["results"], page=pg)
            await _safe_edit_panel(query.message, txt, reply_markup=kb, prefer_text_only=True)
            await _safe_answer_cb(query)
            return

        if action == "home":
            save_srv = bool(d_ctx.get("save_to_server"))
            direct_idx = d_ctx.get("direct_chapter_idx")
            direct_ch = manga.chapters[direct_idx] if isinstance(direct_idx, int) and 0 <= direct_idx < len(manga.chapters) else None
            txt = format_manga_ficha_caption(manga, save_to_server=save_srv, direct_chapter=direct_ch)
            kb = build_manga_home_keyboard(
                details_id,
                manga,
                save_to_server=save_srv,
                search_id=str(d_ctx.get("search_id") or ""),
                direct_chapter_idx=direct_idx if isinstance(direct_idx, int) else None,
            )
            d_ctx["panel_message"] = await _safe_edit_panel(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "ch":
            pg = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else int(d_ctx.get("page") or 0)
            d_ctx["page"] = pg
            txt = format_manga_chapters_caption(
                manga,
                page=pg,
                select_mode=bool(d_ctx.get("select_mode")),
                selected_indices=d_ctx.get("selected"),
                save_to_server=bool(d_ctx.get("save_to_server")),
            )
            kb = build_manga_chapters_keyboard(
                details_id,
                manga,
                page=pg,
                select_mode=bool(d_ctx.get("select_mode")),
                selected_indices=d_ctx.get("selected"),
                save_to_server=bool(d_ctx.get("save_to_server")),
            )
            d_ctx["panel_message"] = await _safe_edit_panel(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "dest":
            new_dest = not bool(d_ctx.get("save_to_server"))
            d_ctx["save_to_server"] = new_dest
            view_mode = parts[3] if len(parts) > 3 else "home"
            pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else int(d_ctx.get("page") or 0)
            if view_mode == "ch":
                txt = format_manga_chapters_caption(
                    manga,
                    page=pg,
                    select_mode=bool(d_ctx.get("select_mode")),
                    selected_indices=d_ctx.get("selected"),
                    save_to_server=new_dest,
                )
                kb = build_manga_chapters_keyboard(
                    details_id,
                    manga,
                    page=pg,
                    select_mode=bool(d_ctx.get("select_mode")),
                    selected_indices=d_ctx.get("selected"),
                    save_to_server=new_dest,
                )
            else:
                direct_idx = d_ctx.get("direct_chapter_idx")
                direct_ch = manga.chapters[direct_idx] if isinstance(direct_idx, int) and 0 <= direct_idx < len(manga.chapters) else None
                txt = format_manga_ficha_caption(manga, save_to_server=new_dest, direct_chapter=direct_ch)
                kb = build_manga_home_keyboard(
                    details_id,
                    manga,
                    save_to_server=new_dest,
                    search_id=str(d_ctx.get("search_id") or ""),
                    direct_chapter_idx=direct_idx if isinstance(direct_idx, int) else None,
                )
            d_ctx["panel_message"] = await _safe_edit_panel(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(
                query,
                "Destino: Guardar en Servidor (/ls)" if new_dest else "Destino: Enviar a Telegram",
            )
            return

        if action == "msel":
            pg = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else int(d_ctx.get("page") or 0)
            new_msel = not bool(d_ctx.get("select_mode"))
            d_ctx["select_mode"] = new_msel
            d_ctx["page"] = pg
            txt = format_manga_chapters_caption(
                manga,
                page=pg,
                select_mode=new_msel,
                selected_indices=d_ctx.get("selected"),
                save_to_server=bool(d_ctx.get("save_to_server")),
            )
            kb = build_manga_chapters_keyboard(
                details_id,
                manga,
                page=pg,
                select_mode=new_msel,
                selected_indices=d_ctx.get("selected"),
                save_to_server=bool(d_ctx.get("save_to_server")),
            )
            d_ctx["panel_message"] = await _safe_edit_panel(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(
                query,
                "Selección múltiple ACTIVADA" if new_msel else "Selección múltiple DESACTIVADA",
            )
            return

        if action == "txt":
            pg = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else int(d_ctx.get("page") or 0)
            awaiting_manga_range_users[uid] = (details_id, pg)
            await query.message.reply_text(
                f"⌨️ <b>Selección de Capítulos por Texto</b>\n"
                f"📖 <b>{html.escape(manga.title)}</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Escribe los capítulos o rangos que quieres descargar:\n"
                "• Ejemplos: <code>1-10</code> · <code>5, 8, 12.5</code> · <code>ultimos 5</code> · <code>todos</code>\n"
                "• Escribe <code>cancelar</code> para salir sin cambios.",
                parse_mode=ParseMode.HTML,
            )
            await _safe_answer_cb(query, "Escribe el capítulo o rango en el chat.")
            return

        if action == "selall":
            pg = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else int(d_ctx.get("page") or 0)
            d_ctx["selected"] = set(range(len(manga.chapters)))
            d_ctx["select_mode"] = True
            txt = format_manga_chapters_caption(
                manga,
                page=pg,
                select_mode=True,
                selected_indices=d_ctx["selected"],
                save_to_server=bool(d_ctx.get("save_to_server")),
            )
            kb = build_manga_chapters_keyboard(
                details_id,
                manga,
                page=pg,
                select_mode=True,
                selected_indices=d_ctx["selected"],
                save_to_server=bool(d_ctx.get("save_to_server")),
            )
            d_ctx["panel_message"] = await _safe_edit_panel(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(query, f"Marcados {len(manga.chapters)} capítulos.")
            return

        if action == "clear":
            pg = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else int(d_ctx.get("page") or 0)
            d_ctx["selected"] = set()
            txt = format_manga_chapters_caption(
                manga,
                page=pg,
                select_mode=bool(d_ctx.get("select_mode")),
                selected_indices=d_ctx["selected"],
                save_to_server=bool(d_ctx.get("save_to_server")),
            )
            kb = build_manga_chapters_keyboard(
                details_id,
                manga,
                page=pg,
                select_mode=bool(d_ctx.get("select_mode")),
                selected_indices=d_ctx["selected"],
                save_to_server=bool(d_ctx.get("save_to_server")),
            )
            d_ctx["panel_message"] = await _safe_edit_panel(query.message, txt, reply_markup=kb)
            await _safe_answer_cb(query, "Selección limpiada.")
            return

        if action == "ep" and len(parts) > 3 and parts[3].isdigit():
            abs_idx = int(parts[3])
            if abs_idx < 0 or abs_idx >= len(manga.chapters):
                await _safe_answer_cb(query, "Capítulo no encontrado.", show_alert=True)
                return
            if d_ctx.get("select_mode"):
                sel_set: set[int] = d_ctx.setdefault("selected", set())
                if abs_idx in sel_set:
                    sel_set.discard(abs_idx)
                else:
                    sel_set.add(abs_idx)
                pg = int(d_ctx.get("page") or 0)
                txt = format_manga_chapters_caption(
                    manga,
                    page=pg,
                    select_mode=True,
                    selected_indices=sel_set,
                    save_to_server=bool(d_ctx.get("save_to_server")),
                )
                kb = build_manga_chapters_keyboard(
                    details_id,
                    manga,
                    page=pg,
                    select_mode=True,
                    selected_indices=sel_set,
                    save_to_server=bool(d_ctx.get("save_to_server")),
                )
                d_ctx["panel_message"] = await _safe_edit_panel(query.message, txt, reply_markup=kb)
                await _safe_answer_cb(query)
                return

            ch_obj = manga.chapters[abs_idx]
            pending_manga_details.pop(details_id, None)
            awaiting_manga_range_users.pop(uid, None)
            await _safe_answer_cb(query, f"Encolando {_chapter_short_label(ch_obj)} (.cbz)...")
            await _enqueue_manga_pack_job(
                anchor_msg=query.message,
                user_id=uid,
                user_label=_user_label(query),
                chat_id=query.message.chat.id,
                manga=manga,
                chapters=[ch_obj],
                save_to_server=bool(d_ctx.get("save_to_server")),
                pack_as_zip=False,
                db=db,
                queue_mgr=queue_mgr,
            )
            return

        if action in {"allzip", "gozip", "gosep"}:
            if action == "allzip":
                chosen_chaps = list(manga.chapters)
                is_all = True
                pack_zip = len(chosen_chaps) > 1
            else:
                sel_indices = sorted(
                    i for i in (d_ctx.get("selected") or set()) if 0 <= i < len(manga.chapters)
                )
                if not sel_indices:
                    await _safe_answer_cb(query, "Marca al menos un capítulo primero.", show_alert=True)
                    return
                chosen_chaps = [manga.chapters[i] for i in sel_indices]
                is_all = len(chosen_chaps) == len(manga.chapters)
                pack_zip = action == "gozip" and len(chosen_chaps) > 1

            pending_manga_details.pop(details_id, None)
            awaiting_manga_range_users.pop(uid, None)
            await _safe_answer_cb(
                query,
                f"Encolando {len(chosen_chaps)} cap(s)..." if pack_zip else f"Encolando {len(chosen_chaps)} CBZ...",
            )
            await _enqueue_manga_pack_job(
                anchor_msg=query.message,
                user_id=uid,
                user_label=_user_label(query),
                chat_id=query.message.chat.id,
                manga=manga,
                chapters=chosen_chaps,
                save_to_server=bool(d_ctx.get("save_to_server")),
                pack_as_zip=pack_zip,
                is_all=is_all,
                db=db,
                queue_mgr=queue_mgr,
            )
            return
