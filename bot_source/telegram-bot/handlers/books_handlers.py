"""Manejadores de Telegram para búsqueda, ficha, paginación y descarga legal de libros (/libros)."""

from __future__ import annotations

import html
import logging
import secrets
import time
from typing import Any

from hydrogram import Client, filters
from hydrogram.enums import ParseMode
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.books_search import (
    BookActionLink,
    BookItem,
    BookSearchMode,
    build_book_filename,
    fetch_book_details,
    parse_book_query,
    search_books,
    source_display_name,
    source_icon,
)
from core.database import make_canonical_item_key
from core.ffmpeg_engine import CompressionOptions
from core.queue_manager import CompressionJob
from handlers.callback_auth import authorize_callback_owner

logger = logging.getLogger("hydrocompress.books_handlers")

pending_books_searches: dict[str, dict[str, Any]] = {}
pending_books_details: dict[str, dict[str, Any]] = {}
awaiting_books_search_users: set[int] = set()
_BOOKS_CACHE_TTL = 900.0
_MAX_PENDING_SEARCHES = 60
_MAX_PENDING_DETAILS = 120
_PAGE_SIZE = 5

_MODE_LABELS: dict[BookSearchMode, str] = {
    "all": "General",
    "title": "Título",
    "author": "Autor",
    "subject": "Temática",
}


def _cleanup_books_caches() -> None:
    now = time.time()
    for k, d in list(pending_books_searches.items()):
        if now - d.get("ts", 0) > _BOOKS_CACHE_TTL:
            pending_books_searches.pop(k, None)
    for k, d in list(pending_books_details.items()):
        if now - d.get("ts", 0) > _BOOKS_CACHE_TTL:
            pending_books_details.pop(k, None)
    if len(pending_books_searches) > _MAX_PENDING_SEARCHES:
        oldest = sorted(pending_books_searches.items(), key=lambda kv: kv[1].get("ts", 0))
        for k, _ in oldest[: len(pending_books_searches) - _MAX_PENDING_SEARCHES]:
            pending_books_searches.pop(k, None)
    if len(pending_books_details) > _MAX_PENDING_DETAILS:
        oldest = sorted(pending_books_details.items(), key=lambda kv: kv[1].get("ts", 0))
        for k, _ in oldest[: len(pending_books_details) - _MAX_PENDING_DETAILS]:
            pending_books_details.pop(k, None)


def _filter_books(results: list[BookItem], active_filter: str) -> list[BookItem]:
    if active_filter == "free_dl":
        return [b for b in results if any(lk.direct_download for lk in b.links) or b.has_direct_ebook]
    return list(results)


def _format_books_search_summary(
    query: str,
    results: list[BookItem],
    *,
    mode: BookSearchMode = "all",
    page: int = 0,
    active_filter: str = "all",
) -> str:
    safe_q = html.escape(query or "")
    mode_lbl = _MODE_LABELS.get(mode, "General")
    lines = [
        "📚 <b>Buscador de Libros (Español · Fuentes Legales)</b>",
        f"🔎 Consulta: <code>{safe_q}</code> · Modo: <b>{html.escape(mode_lbl)}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    filtered = _filter_books(results, active_filter)
    if not filtered:
        lines.append("<i>No hay libros que coincidan con este filtro.</i>")
        return "\n".join(lines)

    total_pages = max(1, (len(filtered) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    safe_page = max(0, min(page, total_pages - 1))
    start_idx = safe_page * _PAGE_SIZE
    page_items = filtered[start_idx : start_idx + _PAGE_SIZE]

    for idx, book in enumerate(page_items, start=start_idx + 1):
        icon = source_icon(book.primary_source)
        authors_txt = ", ".join(book.authors[:2]) if book.authors else "Autor desconocido"
        yr_txt = f" ({html.escape(book.year)})" if book.year else ""
        srcs_txt = " · ".join(source_display_name(s) for s in book.sources[:2])
        has_dl = any(lk.direct_download for lk in book.links) or book.has_direct_ebook
        access_badge = "📥 EPUB/PDF" if has_dl else ("📖 Lectura gratis" if book.is_free else "🔗 Ficha")
        lines.append(
            f"<b>{idx}.</b> {icon} <b>{html.escape(book.title[:85])}</b>{yr_txt}\n"
            f"    ✍️ <i>{html.escape(authors_txt[:60])}</i> · {access_badge} · <code>{html.escape(srcs_txt)}</code>"
        )

    lines.append(f"\n📄 Página {safe_page + 1} de {total_pages} · {len(filtered)} resultados")
    return "\n".join(lines)


def build_books_search_keyboard(
    search_id: str,
    results: list[BookItem],
    *,
    mode: BookSearchMode = "all",
    page: int = 0,
    active_filter: str = "all",
) -> InlineKeyboardMarkup:
    indexed_filtered = [
        (global_idx, book)
        for global_idx, book in enumerate(results)
        if active_filter != "free_dl"
        or any(lk.direct_download for lk in book.links)
        or book.has_direct_ebook
    ]
    total_pages = max(1, (len(indexed_filtered) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    safe_page = max(0, min(page, total_pages - 1))
    start_idx = safe_page * _PAGE_SIZE
    page_items = indexed_filtered[start_idx : start_idx + _PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []

    mode_defs: tuple[tuple[BookSearchMode, str], ...] = (
        ("all", "🔎 General"),
        ("title", "📖 Título"),
        ("author", "✍️ Autor"),
        ("subject", "🏷️ Tema"),
    )
    rows.append([
        InlineKeyboardButton(
            f"✓ {lbl}" if mode == m_key else lbl,
            callback_data=f"books:mode:{search_id}:{m_key}",
        )
        for m_key, lbl in mode_defs
    ])

    has_free_dl = any(any(lk.direct_download for lk in b.links) or b.has_direct_ebook for b in results)
    if has_free_dl or active_filter != "all":
        rows.append([
            InlineKeyboardButton(
                "✓ Todos" if active_filter == "all" else "Todos",
                callback_data=f"books:flt:{search_id}:all",
            ),
            InlineKeyboardButton(
                "✓ 📥 Solo EPUB/PDF" if active_filter == "free_dl" else "📥 Solo EPUB/PDF",
                callback_data=f"books:flt:{search_id}:free_dl",
            ),
        ])

    for disp_pos, (global_idx, book) in enumerate(page_items, start=start_idx + 1):
        has_dl = any(lk.direct_download for lk in book.links) or book.has_direct_ebook
        badge = "📥" if has_dl else ("📖" if book.is_free else "🔗")
        short_t = book.title[:32] + ("…" if len(book.title) > 32 else "")
        rows.append([
            InlineKeyboardButton(
                f"{badge} {disp_pos}. {short_t}",
                callback_data=f"books:sel:{search_id}:{global_idx}",
            )
        ])

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"books:page:{search_id}:{safe_page - 1}"))
        nav_row.append(InlineKeyboardButton(f"📄 {safe_page + 1}/{total_pages}", callback_data=f"books:noop:{search_id}"))
        if safe_page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"books:page:{search_id}:{safe_page + 1}"))
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
            InlineKeyboardButton("❌ Cerrar", callback_data=f"books:close:{search_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def format_book_ficha_caption(book: BookItem) -> str:
    authors_str = ", ".join(book.authors[:3]) if book.authors else "Desconocido"
    sources_str = " · ".join(source_display_name(s) for s in book.sources) or source_display_name(book.primary_source)
    has_dl = any(lk.direct_download for lk in book.links)
    access_str = "Gratis (descarga directa legal)" if has_dl else ("Lectura gratuita online" if book.is_free else "Vista previa / Ficha externa")
    lang_lbl = "Español" if book.language == "es" else (book.language.upper() or "N/D")

    lines = [
        f"📚 <b>{html.escape(book.title)}</b>",
        f"✍️ <b>Autor:</b> {html.escape(authors_str)}",
        f"🌐 <b>Idioma:</b> {html.escape(lang_lbl)}" + (f" · 📅 <b>Año:</b> {html.escape(book.year)}" if book.year else ""),
        f"🏛️ <b>Fuentes:</b> {html.escape(sources_str)}",
        f"🆓 <b>Acceso:</b> {html.escape(access_str)}",
    ]
    if book.subjects:
        lines.append(f"🏷️ <b>Temas:</b> {html.escape(', '.join(book.subjects[:3]))}")

    if book.description:
        header_len = sum(len(x) + 1 for x in lines)
        avail = max(80, 960 - header_len)
        desc = book.description[:avail] + ("…" if len(book.description) > avail else "")
        lines.append(f"\n📝 <i>{html.escape(desc)}</i>")

    out = "\n".join(lines)
    if len(out) > 1000:
        out = out[:995] + "…"
    return out


def build_book_details_keyboard(
    details_id: str,
    book: BookItem,
    *,
    search_id: str = "",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    for idx, lk in enumerate(book.links):
        if not lk.direct_download:
            continue
        sz = f" · {lk.size_text}" if lk.size_text else ""
        rows.append([
            InlineKeyboardButton(
                f"📥 Descargar {lk.fmt or 'Archivo'} ({source_display_name(lk.source)}{sz})",
                callback_data=f"books:dl:{details_id}:{idx}",
            )
        ])

    ext_btns: list[InlineKeyboardButton] = []
    for lk in book.links:
        if not lk.url.startswith(("http://", "https://")) or len(lk.url) > 512:
            continue
        if lk.direct_download:
            lbl = f"🌐 {lk.fmt or 'Enlace'} ({source_display_name(lk.source)})"
        elif lk.kind == "read_online":
            lbl = f"📖 {lk.label[:28]}"
        else:
            lbl = f"🔗 {lk.label[:28]}"
        ext_btns.append(InlineKeyboardButton(lbl, url=lk.url))
        if len(ext_btns) == 2:
            rows.append(ext_btns)
            ext_btns = []
        if sum(1 for r in rows for _ in r) >= 8:
            break
    if ext_btns:
        rows.append(ext_btns)

    nav: list[InlineKeyboardButton] = []
    if search_id and search_id in pending_books_searches:
        nav.append(InlineKeyboardButton("⬅️ Resultados", callback_data=f"books:back:{search_id}"))
    nav.append(InlineKeyboardButton("🏠 Menú", callback_data="menu:home"))
    nav.append(InlineKeyboardButton("❌ Cerrar", callback_data=f"books:close:{details_id}"))
    rows.append(nav)
    return InlineKeyboardMarkup(rows)


def build_book_destination_keyboard(details_id: str, link_idx: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📥 Enviar a Telegram", callback_data=f"books:dest:{details_id}:{link_idx}:tg"),
            InlineKeyboardButton("💾 Servidor (/ls)", callback_data=f"books:dest:{details_id}:{link_idx}:ls"),
        ],
        [InlineKeyboardButton("⬅️ Volver a ficha", callback_data=f"books:nodec:{details_id}")],
    ])


async def _safe_answer_cb(query: CallbackQuery, text: str = "", *, show_alert: bool = False) -> None:
    try:
        await query.answer(text, show_alert=show_alert)
    except Exception as exc:
        logger.debug("No se pudo responder callback /libros: %s", exc)


async def _safe_edit_panel(
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    prefer_text_only: bool = False,
) -> Message:
    has_photo = bool(getattr(message, "photo", None) or getattr(message, "caption", None) is not None)
    if prefer_text_only and getattr(message, "photo", None) is not None and hasattr(message, "reply_text"):
        sent = await message.reply_text(
            text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        try:
            await message.delete()
        except Exception as exc:
            logger.debug("No se pudo eliminar ficha con portada al volver: %s", exc)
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
            logger.debug("edit_caption falló en /libros: %s", exc)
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
            logger.debug("edit_text falló en /libros: %s", exc)
    return message


def register_books_handlers(
    app: Client,
    config: Any | None = None,
    db: Any | None = None,
    queue_mgr: Any | None = None,
) -> None:
    """Registra /libros y todos sus callbacks interactivos."""

    async def _authorized(msg_or_cb: Message | CallbackQuery) -> bool:
        user = getattr(msg_or_cb, "from_user", None)
        if not user:
            return False
        if db is not None and config is not None:
            return bool(await db.is_authorized(user.id, config.owner_id))
        return True

    async def _load_user_opts(user_id: int) -> CompressionOptions:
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

    def _user_label(msg_or_cb: Message | CallbackQuery) -> str:
        u = getattr(msg_or_cb, "from_user", None)
        if not u:
            return "usuario"
        return f"@{u.username}" if getattr(u, "username", None) else (getattr(u, "first_name", None) or str(u.id))

    async def _open_book_ficha(
        anchor_msg: Message,
        user_id: int,
        book: BookItem,
        *,
        search_id: str = "",
        edit_msg: Message | None = None,
    ) -> None:
        enriched = book if book.details_loaded else await fetch_book_details(book)
        _cleanup_books_caches()
        details_id = f"bkd_{secrets.token_hex(4)}"
        pending_books_details[details_id] = {
            "ts": time.time(),
            "book": enriched,
            "search_id": search_id,
            "user_id": user_id,
        }

        caption = format_book_ficha_caption(enriched)
        kb = build_book_details_keyboard(details_id, enriched, search_id=search_id)

        if enriched.cover_url and hasattr(anchor_msg, "reply_photo"):
            try:
                await anchor_msg.reply_photo(
                    photo=enriched.cover_url,
                    caption=caption,
                    reply_markup=kb,
                    parse_mode=ParseMode.HTML,
                )
                if edit_msg is not None:
                    try:
                        await edit_msg.delete()
                    except Exception as del_exc:
                        logger.debug("No se pudo borrar mensaje previo al abrir portada de libro: %s", del_exc)
                return
            except Exception as photo_exc:
                logger.warning("reply_photo falló mostrando portada de libro (%s): %s", enriched.title[:40], photo_exc)

        if edit_msg is not None:
            await _safe_edit_panel(edit_msg, caption, reply_markup=kb)
        else:
            await anchor_msg.reply_text(
                caption,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

    async def _run_books_search(
        message: Message,
        raw_query: str,
        *,
        mode_override: BookSearchMode | None = None,
        edit_msg: Message | None = None,
    ) -> None:
        _cleanup_books_caches()
        parsed_mode, clean_q = parse_book_query(raw_query)
        eff_mode = mode_override or parsed_mode
        if len(clean_q) < 2:
            err_msg = "⚠️ Escribe al menos 2 caracteres para buscar libros (ej. <code>/libros Don Quijote</code>)."
            if edit_msg is not None:
                await _safe_edit_panel(edit_msg, err_msg)
            else:
                await message.reply_text(err_msg, parse_mode=ParseMode.HTML)
            return

        status_msg = edit_msg or await message.reply_text(
            f"📚 Buscando <code>{html.escape(clean_q)}</code> en español (Open Library, Google Books, Gutenberg e Internet Archive)...",
            parse_mode=ParseMode.HTML,
        )
        try:
            eff_mode, clean_q, results, errs = await search_books(
                clean_q,
                mode_override=eff_mode,
                only_spanish=True,
                limit=0,
            )
            if not results:
                if errs and len(errs) >= 4:
                    await _safe_edit_panel(
                        status_msg,
                        f"⚠️ Error consultando bibliotecas de libros: <code>{html.escape(' · '.join(errs[:2]))}</code>",
                    )
                else:
                    await _safe_edit_panel(
                        status_msg,
                        f"❌ No encontré libros en español para <code>{html.escape(clean_q)}</code>.\n"
                        "Prueba con otro título, <code>autor:Nombre</code> o <code>tema:Temática</code>.",
                    )
                return

            search_id = f"bks_{secrets.token_hex(4)}"
            uid = message.from_user.id if message.from_user else 0
            pending_books_searches[search_id] = {
                "ts": time.time(),
                "query": clean_q,
                "mode": eff_mode,
                "results": results,
                "page": 0,
                "filter": "all",
                "user_id": uid,
            }
            text = _format_books_search_summary(clean_q, results, mode=eff_mode, page=0, active_filter="all")
            kb = build_books_search_keyboard(search_id, results, mode=eff_mode, page=0, active_filter="all")
            await _safe_edit_panel(status_msg, text, reply_markup=kb)
        except Exception as exc:
            logger.exception("Error ejecutando /libros (%s): %s", clean_q[:40], exc)
            await _safe_edit_panel(
                status_msg,
                f"⚠️ Error al buscar libros: <code>{html.escape(str(exc)[:180])}</code>",
            )

    @app.on_message(filters.command(["libros", "libro"]))
    async def cmd_libros(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        uid = message.from_user.id if message.from_user else 0
        args = (message.text or "").split(maxsplit=1)
        if len(args) > 1 and args[1].strip():
            awaiting_books_search_users.discard(uid)
            await _run_books_search(message, args[1].strip())
            return

        awaiting_books_search_users.add(uid)
        await message.reply_text(
            "📚 <b>HYDROCOMPRESS · BUSCADOR DE LIBROS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🔎 <b>FUENTES DISPONIBLES</b>\n"
            "├ Open Library · Google Books\n"
            "└ Project Gutenberg · Internet Archive\n\n"
            "✍️ <b>CÓMO BUSCAR</b>\n"
            "├ <b>Título:</b> <code>Don Quijote</code> o <code>titulo:Cien años</code>\n"
            "├ <b>Autor:</b> <code>autor:Julio Verne</code>\n"
            "└ <b>Tema:</b> <code>tema:ciencia ficción</code>\n\n"
            "📩 Envía tu consulta o pulsa Cancelar para salir.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
                        InlineKeyboardButton("❌ Cancelar", callback_data="books:cancel_search"),
                    ]
                ]
            ),
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.text, group=-1)
    async def handle_books_text_input(_client: Client, message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        if uid not in awaiting_books_search_users:
            return
        text = (message.text or "").strip()
        if not text:
            return
        if text.startswith("/"):
            awaiting_books_search_users.discard(uid)
            if text.lower().split()[0] in {"/cancel", "/cancelar"}:
                await message.reply_text("❌ Búsqueda de libros cancelada.", parse_mode=ParseMode.HTML)
                try:
                    await message.stop_propagation()
                except Exception as exc:
                    logger.debug("stop_propagation falló tras /cancel en /libros: %s", exc)
            return

        if not await _authorized(message):
            awaiting_books_search_users.discard(uid)
            return
        awaiting_books_search_users.discard(uid)
        try:
            await message.stop_propagation()
        except Exception as exc:
            logger.debug("stop_propagation falló en entrada de texto /libros: %s", exc)
        await _run_books_search(message, text)

    @app.on_callback_query(filters.regex(r"^books:"))
    async def cb_books_actions(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await _safe_answer_cb(query, "Sin autorización.", show_alert=True)
            return

        _cleanup_books_caches()
        parts = (query.data or "").split(":")
        if len(parts) < 2:
            await _safe_answer_cb(query)
            return

        action = parts[1]
        uid = query.from_user.id if query.from_user else 0

        if action == "noop":
            await _safe_answer_cb(query)
            return

        if action == "cancel_search":
            awaiting_books_search_users.discard(uid)
            await _safe_edit_panel(
                query.message,
                "❌ Búsqueda de libros cancelada.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menú", callback_data="menu:home")]]),
            )
            await _safe_answer_cb(query)
            return

        if action == "close":
            if len(parts) < 3:
                await _safe_answer_cb(query, "Panel expirado.", show_alert=True)
                return
            token = parts[2]
            s_ctx = pending_books_searches.get(token)
            d_ctx = pending_books_details.get(token)
            bot_owner = getattr(config, "owner_id", None)
            if s_ctx is None and d_ctx is None:
                await _safe_answer_cb(query, "Panel expirado.", show_alert=True)
                return
            for ctx_obj in (s_ctx, d_ctx):
                if ctx_obj is not None and not await authorize_callback_owner(
                    query,
                    resource_owner_id=ctx_obj.get("user_id"),
                    bot_owner_id=bot_owner,
                    resource_exists=True,
                    unauthorized_message="No tienes permiso para cerrar este panel.",
                ):
                    return
            pending_books_searches.pop(token, None)
            pending_books_details.pop(token, None)
            try:
                await query.message.delete()
            except Exception as exc:
                logger.debug("No se pudo borrar panel /libros al cerrar: %s", exc)
            await _safe_answer_cb(query)
            return

        if action == "mode":
            if len(parts) < 4:
                await _safe_answer_cb(query, "Modo inválido", show_alert=True)
                return
            search_id, new_mode = parts[2], parts[3]
            if new_mode not in {"all", "title", "author", "subject"}:
                await _safe_answer_cb(query, "Modo no soportado", show_alert=True)
                return
            s_ctx = pending_books_searches.get(search_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(s_ctx),
                expired_message="Búsqueda expirada. Usa /libros de nuevo.",
                unauthorized_message="No tienes permiso para usar esta búsqueda.",
            ):
                return
            if s_ctx.get("mode") == new_mode:
                await _safe_answer_cb(query)
                return
            await _safe_answer_cb(query, f"Buscando por {_MODE_LABELS[new_mode]}...")
            clean_q = str(s_ctx.get("query") or "")
            eff_mode, _, results, errs = await search_books(
                clean_q,
                mode_override=new_mode,  # type: ignore[arg-type]
                only_spanish=True,
                limit=0,
            )
            if not results:
                await _safe_answer_cb(
                    query,
                    "Sin resultados para ese modo." if not errs else "Error consultando bibliotecas.",
                    show_alert=True,
                )
                return
            s_ctx["mode"] = eff_mode
            s_ctx["results"] = results
            s_ctx["page"] = 0
            cur_flt = str(s_ctx.get("filter") or "all")
            text = _format_books_search_summary(clean_q, results, mode=eff_mode, page=0, active_filter=cur_flt)
            kb = build_books_search_keyboard(search_id, results, mode=eff_mode, page=0, active_filter=cur_flt)
            await _safe_edit_panel(query.message, text, reply_markup=kb)
            return

        if action == "flt":
            if len(parts) < 4:
                await _safe_answer_cb(query, "Filtro inválido", show_alert=True)
                return
            search_id = parts[2]
            flt_val = parts[3] if parts[3] in {"all", "free_dl"} else "all"
            s_ctx = pending_books_searches.get(search_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(s_ctx),
                expired_message="Búsqueda expirada. Usa /libros de nuevo.",
                unauthorized_message="No tienes permiso para usar esta búsqueda.",
            ):
                return
            s_ctx["filter"] = flt_val
            s_ctx["page"] = 0
            cur_mode: BookSearchMode = s_ctx.get("mode") or "all"
            results = s_ctx["results"]
            text = _format_books_search_summary(s_ctx["query"], results, mode=cur_mode, page=0, active_filter=flt_val)
            kb = build_books_search_keyboard(search_id, results, mode=cur_mode, page=0, active_filter=flt_val)
            await _safe_edit_panel(query.message, text, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "page":
            if len(parts) < 4:
                await _safe_answer_cb(query, "Datos inválidos", show_alert=True)
                return
            search_id = parts[2]
            try:
                target_page = int(parts[3])
            except ValueError:
                await _safe_answer_cb(query, "Página inválida", show_alert=True)
                return
            s_ctx = pending_books_searches.get(search_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(s_ctx),
                expired_message="Búsqueda expirada. Usa /libros de nuevo.",
                unauthorized_message="No tienes permiso para usar esta búsqueda.",
            ):
                return
            s_ctx["page"] = target_page
            cur_mode = s_ctx.get("mode") or "all"
            cur_flt = str(s_ctx.get("filter") or "all")
            results = s_ctx["results"]
            text = _format_books_search_summary(s_ctx["query"], results, mode=cur_mode, page=target_page, active_filter=cur_flt)
            kb = build_books_search_keyboard(search_id, results, mode=cur_mode, page=target_page, active_filter=cur_flt)
            await _safe_edit_panel(query.message, text, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "back":
            if len(parts) < 3:
                await _safe_answer_cb(query)
                return
            search_id = parts[2]
            s_ctx = pending_books_searches.get(search_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(s_ctx),
                expired_message="Resultados expirados. Usa /libros de nuevo.",
                unauthorized_message="No tienes permiso para usar esta búsqueda.",
            ):
                return
            cur_mode = s_ctx.get("mode") or "all"
            cur_page = int(s_ctx.get("page") or 0)
            cur_flt = str(s_ctx.get("filter") or "all")
            results = s_ctx["results"]
            text = _format_books_search_summary(s_ctx["query"], results, mode=cur_mode, page=cur_page, active_filter=cur_flt)
            kb = build_books_search_keyboard(search_id, results, mode=cur_mode, page=cur_page, active_filter=cur_flt)
            await _safe_edit_panel(query.message, text, reply_markup=kb, prefer_text_only=True)
            await _safe_answer_cb(query)
            return

        if action == "sel":
            if len(parts) < 4:
                await _safe_answer_cb(query, "Datos inválidos", show_alert=True)
                return
            search_id = parts[2]
            try:
                idx = int(parts[3])
            except ValueError:
                await _safe_answer_cb(query, "Índice inválido", show_alert=True)
                return
            s_ctx = pending_books_searches.get(search_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(s_ctx),
                expired_message="Libro no encontrado o expirado. Usa /libros de nuevo.",
                unauthorized_message="No tienes permiso para usar esta búsqueda.",
            ):
                return
            if idx < 0 or idx >= len(s_ctx["results"]):
                await _safe_answer_cb(query, "Libro no encontrado o expirado. Usa /libros de nuevo.", show_alert=True)
                return

            book_item: BookItem = s_ctx["results"][idx]
            await _safe_answer_cb(query, f"Cargando ficha de {book_item.title[:26]}...")
            loading_msg = await query.message.reply_text(
                f"📚 Cargando ficha y enlaces legales de <b>{html.escape(book_item.title)}</b>...",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            try:
                await _open_book_ficha(
                    query.message,
                    uid,
                    book_item,
                    search_id=search_id,
                    edit_msg=loading_msg,
                )
            except Exception as exc:
                logger.exception("Error abriendo ficha de libro (%s): %s", book_item.title[:40], exc)
                await _safe_edit_panel(
                    loading_msg,
                    f"⚠️ Error cargando ficha del libro: <code>{html.escape(str(exc)[:180])}</code>",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver a resultados", callback_data=f"books:back:{search_id}")]]),
                )
            return

        if action == "nodec":
            if len(parts) < 3:
                await _safe_answer_cb(query)
                return
            details_id = parts[2]
            d_ctx = pending_books_details.get(details_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=d_ctx.get("user_id") if d_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(d_ctx),
                expired_message="Ficha expirada.",
                unauthorized_message="No tienes permiso para gestionar esta ficha.",
            ):
                return
            book = d_ctx["book"]
            caption = format_book_ficha_caption(book)
            kb = build_book_details_keyboard(details_id, book, search_id=d_ctx.get("search_id", ""))
            await _safe_edit_panel(query.message, caption, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "dl":
            if len(parts) < 4:
                await _safe_answer_cb(query, "Datos inválidos", show_alert=True)
                return
            details_id = parts[2]
            try:
                link_idx = int(parts[3])
            except ValueError:
                await _safe_answer_cb(query, "Opción inválida", show_alert=True)
                return
            d_ctx = pending_books_details.get(details_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=d_ctx.get("user_id") if d_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(d_ctx),
                expired_message="Opción de descarga expirada.",
                unauthorized_message="No tienes permiso para gestionar esta ficha.",
            ):
                return
            if link_idx < 0 or link_idx >= len(d_ctx["book"].links):
                await _safe_answer_cb(query, "Opción de descarga expirada.", show_alert=True)
                return
            book = d_ctx["book"]
            lk: BookActionLink = book.links[link_idx]
            if not lk.direct_download:
                await _safe_answer_cb(query, "Este enlace es solo para lectura en navegador.", show_alert=True)
                return
            kb = build_book_destination_keyboard(details_id, link_idx)
            sz_lbl = f" · {lk.size_text}" if lk.size_text else ""
            prompt_txt = (
                f"📚 <b>{html.escape(book.title)}</b>\n"
                f"📥 Formato: <b>{html.escape(lk.fmt or 'Libro')}</b> ({html.escape(source_display_name(lk.source))}{html.escape(sz_lbl)})\n\n"
                "¿Dónde deseas recibir o guardar este libro?"
            )
            await _safe_edit_panel(query.message, prompt_txt, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "dest":
            if len(parts) < 5:
                await _safe_answer_cb(query, "Datos inválidos", show_alert=True)
                return
            details_id = parts[2]
            try:
                link_idx = int(parts[3])
            except ValueError:
                await _safe_answer_cb(query, "Opción inválida", show_alert=True)
                return
            dest = parts[4]
            d_ctx = pending_books_details.get(details_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=d_ctx.get("user_id") if d_ctx else None,
                bot_owner_id=getattr(config, "owner_id", None),
                resource_exists=bool(d_ctx),
                expired_message="Sesión de descarga expirada.",
                unauthorized_message="No tienes permiso para gestionar esta descarga.",
            ):
                return
            if link_idx < 0 or link_idx >= len(d_ctx["book"].links):
                await _safe_answer_cb(query, "Sesión de descarga expirada.", show_alert=True)
                return
            if queue_mgr is None:
                await _safe_answer_cb(query, "La cola de descargas no está disponible.", show_alert=True)
                return

            book: BookItem = d_ctx["book"]
            lk: BookActionLink = book.links[link_idx]
            if not lk.direct_download:
                await _safe_answer_cb(query, "Enlace sin descarga directa.", show_alert=True)
                return

            save_to_server = dest == "ls"
            await _safe_answer_cb(query, "Guardando en Servidor (/ls)..." if save_to_server else "Enviando a Telegram...")
            try:
                ext = ".pdf" if (lk.kind == "download_pdf" or (lk.fmt or "").upper() == "PDF") else ".epub"
                fname = build_book_filename(book.title, book.authors, ext=ext)
                opts = await _load_user_opts(uid)
                job_id = secrets.token_hex(4)

                is_photo_card = bool(getattr(query.message, "photo", None) or getattr(query.message, "caption", None) is not None)
                dest_lbl = "💾 Servidor (/ls)" if save_to_server else "📥 Telegram"
                summary_txt = (
                    f"⏳ <b>Encolando libro...</b>\n\n"
                    f"📚 <b>{html.escape(book.title)}</b>\n"
                    f"📥 Formato: <b>{html.escape(lk.fmt or ext.lstrip('.').upper())}</b> ({html.escape(source_display_name(lk.source))})\n"
                    f"📂 Destino: <b>{dest_lbl}</b>"
                )
                if is_photo_card and hasattr(query.message, "reply_text"):
                    try:
                        await query.message.edit_reply_markup(None)
                    except Exception as mk_exc:
                        logger.debug("No se pudo limpiar teclado de ficha libro: %s", mk_exc)
                    status_target = await query.message.reply_text(
                        summary_txt,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                else:
                    status_target = await _safe_edit_panel(query.message, summary_txt)

                job = CompressionJob(
                    job_id=job_id,
                    user_id=uid,
                    user_label=_user_label(query),
                    chat_id=query.message.chat.id,
                    status_message=status_target,
                    filename=fname,
                    preserve_filename=True,
                    options=opts,
                    source_url=lk.url,
                    action_kind="leech",
                    expect_video=False,
                    save_to_server=save_to_server,
                    dedup_key=make_canonical_item_key(f"book:{book.book_id}:{lk.url}"),
                    poster_url=book.cover_url or "",
                    media_meta={
                        "title": book.title,
                        "category": "book",
                        "book_authors": ", ".join(book.authors),
                        "book_source": source_display_name(lk.source),
                        "book_language": "Español" if book.language == "es" else book.language.upper(),
                        "book_format": lk.fmt or ext.lstrip(".").upper(),
                        "overview": book.description[:400],
                    },
                    strict_resolution=False,
                )
                pos = await queue_mgr.enqueue(job)
                queued_txt = (
                    f"✅ <b>Libro añadido a la cola (#{pos})</b>\n\n"
                    f"📚 <b>{html.escape(book.title)}</b>\n"
                    f"📥 Formato: <b>{html.escape(lk.fmt or ext.lstrip('.').upper())}</b>\n"
                    f"📂 Destino: <b>{dest_lbl}</b>\n"
                    f"🆔 Trabajo: <code>{job_id}</code>"
                )
                await _safe_edit_panel(status_target, queued_txt)
            except Exception as exc:
                logger.exception("Error al encolar libro (%s): %s", book.title[:40], exc)
                await _safe_answer_cb(query, f"Error al encolar descarga: {str(exc)[:140]}", show_alert=True)
            return
