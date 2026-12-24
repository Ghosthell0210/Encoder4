"""Manejadores de Telegram para búsqueda y descarga de juegos de PC desde Gamezfull (/pcgames)."""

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

from core.ankergames import (
    AnkerDownloadOption,
    AnkerPost,
    AnkerSearchResult,
    build_ankergames_filename,
    fetch_ankergames_post,
    is_ankergames_url,
    search_ankergames,
)
from core.database import make_canonical_item_key
from core.dodi_repacks import (
    DodiDownloadOption,
    DodiPost,
    DodiSearchResult,
    build_dodi_filename,
    fetch_dodi_post,
    is_dodi_url,
    search_dodi_repacks,
)
from core.error_dossier import describe_user_error_sentence
from core.ffmpeg_engine import CompressionOptions
from core.gamezfull import (
    GamezfullDownloadOption,
    GamezfullPost,
    GamezfullSearchResult,
    build_gamezfull_filename,
    fetch_gamezfull_post,
    is_gamezfull_url,
    search_gamezfull,
)
from core.blizzboygames import (
    BlizzBoyDownloadOption,
    BlizzBoyPost,
    BlizzBoySearchResult,
    build_blizzboygames_filename,
    fetch_blizzboygames_post,
    is_blizzboygames_url,
    is_blizzpaste_url,
    resolve_blizzpaste_links,
    search_blizzboygames,
)
from core.pivigames import (
    PiviDownloadOption,
    PiviPost,
    PiviSearchResult,
    build_pivigames_filename,
    fetch_pivigames_post,
    is_pastevi_url,
    is_pivigames_url,
    resolve_pastevi_links,
    search_pivigames,
)
from core.queue_manager import CompressionJob

logger = logging.getLogger("hydrocompress.pcgames_handlers")

pending_pcgames_searches: dict[str, dict[str, Any]] = {}
pending_pcgames_details: dict[str, dict[str, Any]] = {}
awaiting_pcgames_search_users: set[int] = set()
_PCGAMES_CACHE_TTL = 900.0


def _cleanup_pcgames_caches() -> None:
    now = time.time()
    for k, d in list(pending_pcgames_searches.items()):
        if now - d.get("ts", 0) > _PCGAMES_CACHE_TTL:
            pending_pcgames_searches.pop(k, None)
    for k, d in list(pending_pcgames_details.items()):
        if now - d.get("ts", 0) > _PCGAMES_CACHE_TTL:
            pending_pcgames_details.pop(k, None)


def _item_source(item: Any) -> str:
    src = str(getattr(item, "source_site", "") or "").lower().strip()
    if src:
        return src
    raw_u = str(getattr(item, "url", "") or "")
    if is_dodi_url(raw_u):
        return "dodi"
    if is_pivigames_url(raw_u):
        return "pivigames"
    if is_blizzboygames_url(raw_u):
        return "blizzboygames"
    if is_ankergames_url(raw_u):
        return "ankergames"
    return "gamezfull"


_SOURCE_META: dict[str, tuple[str, str]] = {
    "gamezfull": ("🎮", "Gamezfull"),
    "dodi": ("💿", "DODI Repacks"),
    "pivigames": ("🟣", "PiviGames"),
    "blizzboygames": ("🔵", "BlizzBoyGames"),
    "ankergames": ("⚓", "AnkerGames"),
}


def _source_badge(src: str) -> str:
    icon, lbl = _SOURCE_META.get(src, ("🎮", "Gamezfull"))
    short_lbl = "DODI" if src == "dodi" else ("BlizzBoy" if src == "blizzboygames" else lbl)
    return f"{icon} {short_lbl}"


def _source_display_name(src: str) -> str:
    return _SOURCE_META.get(src, ("🎮", "Gamezfull"))[1]


def _interleave_pc_results(
    gz_items: list[GamezfullSearchResult],
    dodi_items: list[DodiSearchResult],
    pivi_items: list[PiviSearchResult] | None = None,
    anker_items: list[AnkerSearchResult] | None = None,
    blizz_items: list[BlizzBoySearchResult] | None = None,
    *,
    limit: int = 0,
) -> list[Any]:
    max_results = int(limit or 0)
    buckets = [b for b in (gz_items, dodi_items, pivi_items or [], blizz_items or [], anker_items or []) if b]
    if not buckets:
        return []
    out: list[Any] = []
    seen: set[str] = set()
    max_len = max(len(b) for b in buckets)
    for i in range(max_len):
        for bucket in buckets:
            if i >= len(bucket):
                continue
            item = bucket[i]
            nu = item.url.rstrip("/").lower()
            if nu in seen:
                continue
            seen.add(nu)
            out.append(item)
            if max_results > 0 and len(out) >= max_results:
                return out
    return out


def _format_pcgames_search_summary(
    query: str,
    results: list[Any],
    page: int = 0,
    active_filter: str = "all",
) -> str:
    safe_q = html.escape(query or "")
    lines = [
        "🎮 <b>Catálogo Juegos PC (Gamezfull + DODI + PiviGames + BlizzBoy + AnkerGames*)</b>",
        f"🔎 Búsqueda: <code>{safe_q}</code>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    filtered = [
        item for item in results if active_filter == "all" or _item_source(item) == active_filter
    ]
    if not filtered:
        lines.append("<i>No se encontraron juegos para esta búsqueda o filtro.</i>")
        return "\n".join(lines)

    page_size = 5
    total_pages = max(1, (len(filtered) + page_size - 1) // page_size)
    safe_page = max(0, min(page, total_pages - 1))
    start_idx = safe_page * page_size
    page_items = filtered[start_idx : start_idx + page_size]

    for idx, item in enumerate(page_items, start=start_idx + 1):
        src = _item_source(item)
        src_badge = _source_badge(src)
        rel = f" [{html.escape(item.release_tag)}]" if item.release_tag and src == "gamezfull" else ""
        sz = f" · 📦 <b>{html.escape(item.size_text)}</b>" if item.size_text else ""
        safe_url = html.escape(item.url, quote=True)
        safe_title = html.escape(item.title)
        lines.append(f'<b>{idx}.</b> [{src_badge}] <a href="{safe_url}">{safe_title}</a>{rel}{sz}')

    lines.append(f"\n📄 Página {safe_page + 1} de {total_pages} · {len(filtered)} resultados")
    return "\n".join(lines)


def build_pcgames_search_keyboard(
    search_id: str,
    results: list[Any],
    page: int = 0,
    active_filter: str = "all",
) -> InlineKeyboardMarkup:
    indexed_filtered = [
        (global_idx, item)
        for global_idx, item in enumerate(results)
        if active_filter == "all" or _item_source(item) == active_filter
    ]
    page_size = 5
    total_pages = max(1, (len(indexed_filtered) + page_size - 1) // page_size)
    safe_page = max(0, min(page, total_pages - 1))
    start_idx = safe_page * page_size
    page_items = indexed_filtered[start_idx : start_idx + page_size]

    rows: list[list[InlineKeyboardButton]] = []
    sources_present = {_item_source(it) for it in results}
    if len(sources_present) > 1 or active_filter != "all":
        flt_defs = [
            ("all", "Todos"),
            ("gamezfull", "🎮 Gamezfull"),
            ("dodi", "💿 DODI"),
            ("pivigames", "🟣 Pivi"),
            ("blizzboygames", "🔵 BlizzBoy"),
            ("ankergames", "⚓ Anker"),
        ]
        flt_btns = [
            InlineKeyboardButton(
                f"✓ {lbl}" if active_filter == f_key else lbl,
                callback_data=f"pcgames:flt:{search_id}:{f_key}",
            )
            for f_key, lbl in flt_defs
            if f_key == "all" or f_key in sources_present
        ]
        for i in range(0, len(flt_btns), 3):
            rows.append(flt_btns[i : i + 3])

    for disp_pos, (global_idx, item) in enumerate(page_items, start=start_idx + 1):
        src = _item_source(item)
        icon = _SOURCE_META.get(src, ("🕹️", "Gamezfull"))[0]
        if src == "gamezfull":
            icon = "🕹️"
        short_title = item.title[:34] + ("…" if len(item.title) > 34 else "")
        rows.append([InlineKeyboardButton(f"{icon} {disp_pos}. {short_title}", callback_data=f"pcgames:sel:{search_id}:{global_idx}")])

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Ant.", callback_data=f"pcgames:page:{search_id}:{safe_page - 1}"))
        nav_row.append(InlineKeyboardButton(f"📄 {safe_page + 1}/{total_pages}", callback_data=f"pcgames:noop:{search_id}"))
        if safe_page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("Sig. ➡️", callback_data=f"pcgames:page:{search_id}:{safe_page + 1}"))
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
            InlineKeyboardButton("❌ Cerrar", callback_data=f"pcgames:close:{search_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def format_pcgames_ficha_caption(details: GamezfullPost | DodiPost | PiviPost | BlizzBoyPost | AnkerPost) -> str:
    src = _item_source(details)
    icon, src_lbl = _SOURCE_META.get(src, ("🎮", "Gamezfull"))
    lines = [
        f"{icon} <b>{html.escape(details.title)}</b>",
        f"🌐 <b>Fuente:</b> {src_lbl}",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    if details.release_tag:
        lines.append(f"🏷️ <b>Release:</b> {html.escape(details.release_tag)}")
    if details.size_text:
        lines.append(f"📦 <b>Tamaño:</b> {html.escape(details.size_text)}")
    if details.platform:
        lines.append(f"💻 <b>Plataforma:</b> {html.escape(details.platform)}")
    if details.genres:
        lines.append(f"🎯 <b>Géneros:</b> {html.escape(', '.join(details.genres[:3]))}")
    if details.languages:
        lines.append(f"🗣️ <b>Idiomas:</b> {html.escape(', '.join(details.languages[:4]))}")
    if details.requirements:
        req = details.requirements[:130] + ("…" if len(details.requirements) > 130 else "")
        lines.append(f"⚙️ <b>Requisitos:</b> {html.escape(req)}")
    if details.passwords:
        pw_str = ", ".join(f"<code>{html.escape(p)}</code>" for p in details.passwords[:2])
        lines.append(f"🔑 <b>Contraseña RAR:</b> {pw_str}")
    if details.overview:
        ov = details.overview[:190] + ("…" if len(details.overview) > 190 else "")
        lines.append(f"\n📖 <i>{html.escape(ov)}</i>")

    lines.append(f"\n📥 <b>Opciones de descarga disponibles ({len(details.downloads)}):</b>")
    out = "\n".join(lines)
    if len(out) > 1000:
        out = out[:995] + "…"
    return out


def build_pcgames_details_keyboard(
    details_id: str,
    downloads: list[GamezfullDownloadOption] | list[DodiDownloadOption] | list[PiviDownloadOption] | list[BlizzBoyDownloadOption] | list[AnkerDownloadOption],
    search_id: str = "",
    fallback_size: str = "",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, opt in enumerate(downloads[:10]):
        sz = opt.size_text or fallback_size or "PC"
        rows.append([InlineKeyboardButton(f"📥 {opt.label} ({sz})", callback_data=f"pcgames:dl:{details_id}:{idx}")])

    nav: list[InlineKeyboardButton] = []
    if search_id and search_id in pending_pcgames_searches:
        nav.append(InlineKeyboardButton("⬅️ Resultados", callback_data=f"pcgames:back:{search_id}"))
    nav.append(InlineKeyboardButton("🏠 Menú", callback_data="menu:home"))
    nav.append(InlineKeyboardButton("❌ Cerrar", callback_data=f"pcgames:close:{details_id}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


def build_pcgames_destination_keyboard(details_id: str, opt_idx: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📥 Enviar a Telegram", callback_data=f"pcgames:dest:{details_id}:{opt_idx}:tg"),
            InlineKeyboardButton("💾 Servidor (/ls)", callback_data=f"pcgames:dest:{details_id}:{opt_idx}:ls"),
        ],
        [InlineKeyboardButton("⬅️ Volver a opciones", callback_data=f"pcgames:nodec:{details_id}")],
    ])


async def _safe_answer_cb(query: CallbackQuery, text: str = "", *, show_alert: bool = False) -> None:
    with contextlib.suppress(Exception):
        await query.answer(text, show_alert=show_alert)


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
        with contextlib.suppress(Exception):
            await message.delete()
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
    return message


def register_pcgames_handlers(
    app: Client,
    config: Any | None = None,
    db: Any | None = None,
    queue_mgr: Any | None = None,
) -> None:
    """Registra /pcgames y todos sus callbacks interactivos."""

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

    async def _open_ficha_for_url(
        anchor_msg: Message,
        user_id: int,
        url: str,
        *,
        search_id: str = "",
        edit_msg: Message | None = None,
    ) -> None:
        if is_dodi_url(url):
            site_lbl = "DODI Repacks"
            details = await fetch_dodi_post(url)
        elif is_pivigames_url(url):
            site_lbl = "PiviGames"
            details = await fetch_pivigames_post(url)
        elif is_blizzboygames_url(url):
            site_lbl = "BlizzBoyGames"
            details = await fetch_blizzboygames_post(url)
        elif is_ankergames_url(url):
            site_lbl = "AnkerGames"
            bin_d = getattr(config, "bin_dir", None) if config is not None else None
            details = await fetch_ankergames_post(url, bin_dir=bin_d)
        else:
            site_lbl = "Gamezfull"
            details = await fetch_gamezfull_post(url)
        if not details or not details.downloads:
            err_txt = f"❌ No se encontraron enlaces de descarga válidos para este juego en {site_lbl}."
            if edit_msg is not None:
                await _safe_edit_panel(edit_msg, err_txt)
            else:
                await anchor_msg.reply_text(err_txt, parse_mode=ParseMode.HTML)
            return

        details_id = f"pgd_{secrets.token_hex(4)}"
        pending_pcgames_details[details_id] = {
            "ts": time.time(),
            "details": details,
            "search_id": search_id,
            "user_id": user_id,
        }

        caption = format_pcgames_ficha_caption(details)
        kb = build_pcgames_details_keyboard(
            details_id,
            details.downloads,
            search_id=search_id,
            fallback_size=details.size_text,
        )

        if details.poster_url and hasattr(anchor_msg, "reply_photo"):
            try:
                await anchor_msg.reply_photo(
                    photo=details.poster_url,
                    caption=caption,
                    reply_markup=kb,
                    parse_mode=ParseMode.HTML,
                )
                if edit_msg is not None:
                    with contextlib.suppress(Exception):
                        await edit_msg.delete()
                return
            except Exception as photo_exc:
                logger.warning("reply_photo falló al mostrar ficha PC Games (%s): %s", url[:60], photo_exc)

        if edit_msg is not None:
            await _safe_edit_panel(edit_msg, caption, reply_markup=kb)
        else:
            await anchor_msg.reply_text(caption, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    async def _run_pcgames_search(message: Message, query: str) -> None:
        _cleanup_pcgames_caches()
        clean_q = " ".join((query or "").split()).strip()
        if (
            is_gamezfull_url(clean_q)
            or is_dodi_url(clean_q)
            or is_pivigames_url(clean_q)
            or is_blizzboygames_url(clean_q)
            or is_ankergames_url(clean_q)
        ):
            if is_dodi_url(clean_q):
                site_lbl = "DODI Repacks"
            elif is_pivigames_url(clean_q):
                site_lbl = "PiviGames"
            elif is_blizzboygames_url(clean_q):
                site_lbl = "BlizzBoyGames"
            elif is_ankergames_url(clean_q):
                site_lbl = "AnkerGames"
            else:
                site_lbl = "Gamezfull"
            status_msg = await message.reply_text(
                f"🎮 <b>Cargando ficha del juego en {site_lbl}...</b>",
                parse_mode=ParseMode.HTML,
            )
            try:
                uid = message.from_user.id if message.from_user else 0
                await _open_ficha_for_url(message, uid, clean_q, edit_msg=status_msg)
            except Exception as exc:
                logger.exception("Error cargando URL %s: %s", site_lbl, exc)
                uid_err = message.from_user.id if message.from_user else 0
                is_owner = bool(config and getattr(config, "owner_id", 0) and uid_err == config.owner_id)
                friendly = describe_user_error_sentence(str(exc), exc_type=type(exc).__name__)
                detail_line = f"\nDetalle: <code>{html.escape(str(exc)[:180])}</code>" if is_owner else ""
                await _safe_edit_panel(
                    status_msg,
                    f"⚠️ No se pudo abrir la ficha de {site_lbl}.\n{html.escape(friendly)}{detail_line}",
                )
            return

        if len(clean_q) < 2:
            await message.reply_text("⚠️ Escribe al menos 2 caracteres para buscar.", parse_mode=ParseMode.HTML)
            return

        status_msg = await message.reply_text(
            f"🔍 Buscando <code>{html.escape(clean_q)}</code> en Gamezfull, DODI, PiviGames, BlizzBoyGames y AnkerGames...",
            parse_mode=ParseMode.HTML,
        )
        try:
            bin_d = getattr(config, "bin_dir", None) if config is not None else None
            gz_raw, dodi_raw, pivi_raw, blizz_raw, anker_raw = await asyncio.gather(
                asyncio.wait_for(search_gamezfull(clean_q, limit=0), timeout=18.0),
                asyncio.wait_for(search_dodi_repacks(clean_q, limit=0), timeout=18.0),
                asyncio.wait_for(search_pivigames(clean_q, limit=15), timeout=18.0),
                asyncio.wait_for(search_blizzboygames(clean_q, limit=12), timeout=18.0),
                asyncio.wait_for(search_ankergames(clean_q, limit=8, bin_dir=bin_d), timeout=26.0),
                return_exceptions=True,
            )
            gz_items: list[GamezfullSearchResult] = []
            dodi_items: list[DodiSearchResult] = []
            pivi_items: list[PiviSearchResult] = []
            blizz_items: list[BlizzBoySearchResult] = []
            anker_items: list[AnkerSearchResult] = []
            errs: list[str] = []
            for lbl, raw, target in (
                ("Gamezfull", gz_raw, gz_items),
                ("DODI", dodi_raw, dodi_items),
                ("PiviGames", pivi_raw, pivi_items),
                ("BlizzBoyGames", blizz_raw, blizz_items),
                ("AnkerGames", anker_raw, anker_items),
            ):
                if isinstance(raw, BaseException):
                    err_detail = f"{type(raw).__name__}: {raw}" if str(raw).strip() else type(raw).__name__
                    logger.warning("Búsqueda %s falló (%s): %s", lbl, clean_q[:40], err_detail)
                    errs.append(f"{lbl}: {err_detail[:80]}")
                else:
                    target.extend(list(raw or []))

            results = _interleave_pc_results(gz_items, dodi_items, pivi_items, anker_items, blizz_items, limit=0)
            if not results:
                if errs and len(errs) >= 3:
                    uid_err = message.from_user.id if message.from_user else 0
                    is_owner = bool(config and getattr(config, "owner_id", 0) and uid_err == config.owner_id)
                    friendly = describe_user_error_sentence(" · ".join(errs))
                    detail_line = f"\n<code>{html.escape(' · '.join(errs))}</code>" if is_owner else ""
                    await _safe_edit_panel(
                        status_msg,
                        f"⚠️ Error buscando juegos PC.\n{html.escape(friendly)}{detail_line}",
                    )
                else:
                    await _safe_edit_panel(
                        status_msg,
                        f"❌ No se encontraron juegos de PC para <code>{html.escape(clean_q)}</code> en los catálogos disponibles.",
                    )
                return

            search_id = f"pgs_{secrets.token_hex(4)}"
            uid = message.from_user.id if message.from_user else 0
            pending_pcgames_searches[search_id] = {
                "ts": time.time(),
                "query": clean_q,
                "results": results,
                "page": 0,
                "filter": "all",
                "user_id": uid,
            }

            text = _format_pcgames_search_summary(clean_q, results, page=0, active_filter="all")
            kb = build_pcgames_search_keyboard(search_id, results, page=0, active_filter="all")
            await _safe_edit_panel(status_msg, text, reply_markup=kb)
        except Exception as exc:
            logger.exception("Error en búsqueda PC Games: %s", exc)
            friendly = describe_user_error_sentence(str(exc), exc_type=type(exc).__name__)
            await _safe_edit_panel(
                status_msg,
                f"⚠️ Error al buscar juegos de PC.\n{html.escape(friendly)}",
            )

    @app.on_message(filters.command(["pcgames", "dodi"]))
    async def cmd_pcgames(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        uid = message.from_user.id if message.from_user else 0
        args = (message.text or "").split(maxsplit=1)
        if len(args) > 1 and args[1].strip():
            awaiting_pcgames_search_users.discard(uid)
            await _run_pcgames_search(message, args[1].strip())
            return

        awaiting_pcgames_search_users.add(uid)
        await message.reply_text(
            "🎮 <b>Buscador de Juegos PC (Gamezfull + DODI + PiviGames + BlizzBoy + AnkerGames*)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Envía ahora el nombre del juego que deseas buscar (ej. <i>GTA V, Cyberpunk 2077, Resident Evil</i>) "
            "o pega un enlace directo de Gamezfull, DODI, PiviGames, BlizzBoyGames o AnkerGames.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
                        InlineKeyboardButton("❌ Cancelar", callback_data="pcgames:cancel_search"),
                    ]
                ]
            ),
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.text, group=-1)
    async def handle_pcgames_text_input(_client: Client, message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        if uid not in awaiting_pcgames_search_users:
            return
        text = (message.text or "").strip()
        if not text:
            return
        if text.startswith("/"):
            awaiting_pcgames_search_users.discard(uid)
            if text.lower().split()[0] in {"/cancel", "/cancelar"}:
                await message.reply_text("❌ Búsqueda de juegos PC cancelada.", parse_mode=ParseMode.HTML)
                with contextlib.suppress(Exception):
                    await message.stop_propagation()
            return

        if not await _authorized(message):
            awaiting_pcgames_search_users.discard(uid)
            return
        awaiting_pcgames_search_users.discard(uid)
        with contextlib.suppress(Exception):
            await message.stop_propagation()
        await _run_pcgames_search(message, text)

    @app.on_callback_query(filters.regex(r"^pcgames:"))
    async def cb_pcgames_actions(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await _safe_answer_cb(query, "Sin autorización.", show_alert=True)
            return

        _cleanup_pcgames_caches()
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
            awaiting_pcgames_search_users.discard(uid)
            await _safe_edit_panel(
                query.message,
                "❌ Búsqueda cancelada.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menú", callback_data="menu:home")]]),
            )
            await _safe_answer_cb(query)
            return

        if action == "close":
            with contextlib.suppress(Exception):
                await query.message.delete()
            await _safe_answer_cb(query)
            return

        if action == "flt":
            if len(parts) < 4:
                await _safe_answer_cb(query, "Filtro inválido", show_alert=True)
                return
            search_id = parts[2]
            flt_val = parts[3] if parts[3] in {"all", "gamezfull", "dodi", "pivigames", "blizzboygames", "ankergames"} else "all"
            s_ctx = pending_pcgames_searches.get(search_id)
            if not s_ctx:
                await _safe_answer_cb(query, "Búsqueda expirada. Usa /pcgames de nuevo.", show_alert=True)
                return
            s_ctx["filter"] = flt_val
            s_ctx["page"] = 0
            results = s_ctx["results"]
            text = _format_pcgames_search_summary(s_ctx["query"], results, page=0, active_filter=flt_val)
            kb = build_pcgames_search_keyboard(search_id, results, page=0, active_filter=flt_val)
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
            s_ctx = pending_pcgames_searches.get(search_id)
            if not s_ctx:
                await _safe_answer_cb(query, "Búsqueda expirada. Usa /pcgames de nuevo.", show_alert=True)
                return
            s_ctx["page"] = target_page
            cur_flt = str(s_ctx.get("filter") or "all")
            results = s_ctx["results"]
            text = _format_pcgames_search_summary(s_ctx["query"], results, page=target_page, active_filter=cur_flt)
            kb = build_pcgames_search_keyboard(search_id, results, page=target_page, active_filter=cur_flt)
            await _safe_edit_panel(query.message, text, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "back":
            if len(parts) < 3:
                await _safe_answer_cb(query)
                return
            search_id = parts[2]
            s_ctx = pending_pcgames_searches.get(search_id)
            if not s_ctx:
                await _safe_answer_cb(query, "Resultados expirados. Usa /pcgames de nuevo.", show_alert=True)
                return
            results = s_ctx["results"]
            cur_page = int(s_ctx.get("page") or 0)
            cur_flt = str(s_ctx.get("filter") or "all")
            text = _format_pcgames_search_summary(s_ctx["query"], results, page=cur_page, active_filter=cur_flt)
            kb = build_pcgames_search_keyboard(search_id, results, page=cur_page, active_filter=cur_flt)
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
            s_ctx = pending_pcgames_searches.get(search_id)
            if not s_ctx or idx < 0 or idx >= len(s_ctx["results"]):
                await _safe_answer_cb(query, "Juego no encontrado o expirado. Usa /pcgames de nuevo.", show_alert=True)
                return

            item = s_ctx["results"][idx]
            await _safe_answer_cb(query, f"Cargando ficha de {item.title[:28]}...")
            loading_msg = await query.message.reply_text(
                f"🔍 Cargando ficha de <b>{html.escape(item.title)}</b> y sus enlaces...",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            try:
                await _open_ficha_for_url(
                    query.message,
                    uid,
                    item.url,
                    search_id=search_id,
                    edit_msg=loading_msg,
                )
            except Exception as exc:
                item_src = _source_display_name(_item_source(item))
                logger.exception("Error al obtener ficha PC Games (%s): %s", item_src, exc)
                friendly = describe_user_error_sentence(str(exc), exc_type=type(exc).__name__)
                is_owner = bool(config and getattr(config, "owner_id", 0) and uid == config.owner_id)
                detail_line = f"\n<code>{html.escape(str(exc)[:180])}</code>" if is_owner else ""
                await _safe_edit_panel(
                    loading_msg,
                    f"⚠️ No se pudo obtener la ficha de {item_src}.\n{html.escape(friendly)}{detail_line}",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver a resultados", callback_data=f"pcgames:back:{search_id}")]]),
                )
            return

        if action == "nodec":
            if len(parts) < 3:
                await _safe_answer_cb(query)
                return
            details_id = parts[2]
            d_ctx = pending_pcgames_details.get(details_id)
            if not d_ctx:
                await _safe_answer_cb(query, "Ficha expirada.", show_alert=True)
                return
            details = d_ctx["details"]
            caption = format_pcgames_ficha_caption(details)
            kb = build_pcgames_details_keyboard(
                details_id,
                details.downloads,
                search_id=d_ctx.get("search_id", ""),
                fallback_size=details.size_text,
            )
            await _safe_edit_panel(query.message, caption, reply_markup=kb)
            await _safe_answer_cb(query)
            return

        if action == "dl":
            if len(parts) < 4:
                await _safe_answer_cb(query, "Datos inválidos", show_alert=True)
                return
            details_id = parts[2]
            try:
                opt_idx = int(parts[3])
            except ValueError:
                await _safe_answer_cb(query, "Opción inválida", show_alert=True)
                return
            d_ctx = pending_pcgames_details.get(details_id)
            if not d_ctx or opt_idx < 0 or opt_idx >= len(d_ctx["details"].downloads):
                await _safe_answer_cb(query, "Opción de descarga expirada.", show_alert=True)
                return

            details: GamezfullPost = d_ctx["details"]
            opt = details.downloads[opt_idx]
            sz_lbl = opt.size_text or details.size_text or "PC"
            part_lbl = "Torrent" if opt.kind == "torrent" else (f"{opt.part_count} partes" if opt.part_count > 1 else "1 Link")
            kb = build_pcgames_destination_keyboard(details_id, opt_idx)
            prompt_txt = (
                f"🎮 <b>{html.escape(details.title)}</b>\n"
                f"📥 Opción: <b>{html.escape(opt.label)}</b> ({html.escape(part_lbl)} · {html.escape(sz_lbl)})\n\n"
                "¿Dónde deseas recibir o guardar este juego?"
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
                opt_idx = int(parts[3])
            except ValueError:
                await _safe_answer_cb(query, "Opción inválida", show_alert=True)
                return
            dest = parts[4]
            d_ctx = pending_pcgames_details.get(details_id)
            if not d_ctx or opt_idx < 0 or opt_idx >= len(d_ctx["details"].downloads):
                await _safe_answer_cb(query, "Sesión de descarga expirada.", show_alert=True)
                return

            if queue_mgr is None:
                await _safe_answer_cb(query, "La cola de descargas no está disponible.", show_alert=True)
                return

            details = d_ctx["details"]
            opt = details.downloads[opt_idx]
            save_to_server = dest == "ls"
            await _safe_answer_cb(query, "Guardando en Servidor (/ls)..." if save_to_server else "Enviando a Telegram...")

            try:
                src_site = _item_source(details)
                if src_site == "dodi":
                    fname_fn = build_dodi_filename
                elif src_site == "pivigames":
                    fname_fn = build_pivigames_filename
                elif src_site == "blizzboygames":
                    fname_fn = build_blizzboygames_filename
                elif src_site == "ankergames":
                    fname_fn = build_ankergames_filename
                else:
                    fname_fn = build_gamezfull_filename
                fname = fname_fn(
                    details.title,
                    release_tag=opt.release_tag or details.release_tag,
                    ext=".rar",
                )
                opts = await _load_user_opts(uid)
                job_id = secrets.token_hex(4)

                is_photo_card = bool(getattr(query.message, "photo", None) or getattr(query.message, "caption", None) is not None)
                dest_lbl = "💾 Servidor (/ls)" if save_to_server else "📥 Telegram"
                pw_lbl = ", ".join(f"<code>{html.escape(p)}</code>" for p in details.passwords[:2])

                status_target: Message | None = None
                target_source_url = details.url
                target_pref_url = opt.option_id
                target_pref_label = opt.label
                target_pref_provider = opt.provider

                if src_site in {"pivigames", "blizzboygames", "ankergames"} and opt.urls:
                    raw_target = opt.urls[0]
                    is_paste_res = getattr(opt, "needs_browser_resolve", False) and (
                        is_pastevi_url(raw_target) or is_blizzpaste_url(raw_target)
                    )
                    if is_paste_res:
                        paste_is_blizz = is_blizzpaste_url(raw_target)
                        paste_host_lbl = "blizzpaste.com" if paste_is_blizz else "pastevi.com"
                        resolver_fn = resolve_blizzpaste_links if paste_is_blizz else resolve_pastevi_links
                        resolving_txt = (
                            f"🧩 <b>Resolviendo enlace protegido de {paste_host_lbl}...</b>\n\n"
                            f"🎮 <b>{html.escape(details.title)}</b>\n"
                            f"⏳ Esto puede tardar unos segundos mientras se verifica la protección anti-bot."
                        )
                        if is_photo_card and hasattr(query.message, "reply_text"):
                            with contextlib.suppress(Exception):
                                await query.message.edit_reply_markup(None)
                            status_target = await query.message.reply_text(
                                resolving_txt,
                                parse_mode=ParseMode.HTML,
                                disable_web_page_preview=True,
                            )
                        else:
                            status_target = await _safe_edit_panel(query.message, resolving_txt)

                        bin_d = getattr(config, "bin_dir", None) if config is not None else None
                        resolved_urls, resolve_err = await resolver_fn(raw_target, bin_dir=bin_d)
                        if not resolved_urls:
                            clean_err = (resolve_err or "").strip()
                            if clean_err:
                                friendly = clean_err
                            else:
                                friendly = describe_user_error_sentence("cloudflare turnstile")
                            safe_paste = html.escape(raw_target, quote=True)
                            pw_hint = f"\n🔑 Contraseña RAR: {pw_lbl}" if pw_lbl else ""
                            manual_tip = (
                                "\nPasa la verificación en tu navegador y envía aquí el enlace final o Pastebin con <code>/leech</code>."
                                if paste_is_blizz
                                else ""
                            )
                            fail_txt = (
                                f"⚠️ <b>No se pudo abrir {paste_host_lbl} automáticamente</b>\n"
                                f"{html.escape(friendly)}\n\n"
                                f"🔗 Enlace manual: <a href=\"{safe_paste}\">Abrir {paste_host_lbl}</a>{pw_hint}{manual_tip}"
                            )
                            await _safe_edit_panel(
                                status_target,
                                fail_txt,
                                reply_markup=InlineKeyboardMarkup(
                                    [[InlineKeyboardButton("⬅️ Volver a opciones", callback_data=f"pcgames:nodec:{details_id}")]]
                                ),
                            )
                            return
                        if len(resolved_urls) > 1:
                            # Añadir opciones resueltas a la ficha para que el usuario elija servidor
                            existing_urls = {u for o in details.downloads for u in (o.urls or [])}
                            opt_cls = BlizzBoyDownloadOption if paste_is_blizz else PiviDownloadOption
                            opt_pref = "bbgr" if paste_is_blizz else "pivr"
                            added = 0
                            for r_idx, r_url in enumerate(resolved_urls[:8], start=1):
                                if r_url in existing_urls:
                                    continue
                                r_host = (r_url.split("/")[2] if "://" in r_url else "host").replace("www.", "")
                                details.downloads.append(
                                    opt_cls(
                                        option_id=f"{opt_pref}_{secrets.token_hex(3)}",
                                        provider=r_host.split(".")[0],
                                        label=f"{r_host} #{r_idx}",
                                        kind="single",
                                        urls=[r_url],
                                        part_count=1,
                                        size_text=opt.size_text or details.size_text,
                                        release_tag=details.release_tag,
                                        needs_browser_resolve=False,
                                    )
                                )
                                added += 1
                            if added > 0:
                                await _safe_edit_panel(
                                    status_target,
                                    f"✅ <b>Se resolvieron {len(resolved_urls)} enlaces de {paste_host_lbl}.</b>\nElige un servidor:",
                                    reply_markup=build_pcgames_details_keyboard(
                                        details_id,
                                        details.downloads,
                                        search_id=d_ctx.get("search_id", ""),
                                        fallback_size=details.size_text,
                                    ),
                                )
                                return
                        target_source_url = resolved_urls[0]
                        target_pref_url = resolved_urls[0]
                        target_pref_label = opt.label.replace(" (resolver)", "")
                        target_pref_provider = "auto"
                    else:
                        target_source_url = raw_target
                        target_pref_url = raw_target
                        target_pref_provider = "auto"

                summary_txt = (
                    f"⏳ <b>Encolando descarga...</b>\n\n"
                    f"🎮 <b>{html.escape(details.title)}</b>\n"
                    f"📥 Opción: <b>{html.escape(target_pref_label)}</b>\n"
                    f"📂 Destino: <b>{dest_lbl}</b>"
                )
                if pw_lbl:
                    summary_txt += f"\n🔑 Contraseñas RAR: {pw_lbl}"

                if status_target is not None:
                    status_target = await _safe_edit_panel(status_target, summary_txt)
                elif is_photo_card and hasattr(query.message, "reply_text"):
                    with contextlib.suppress(Exception):
                        await query.message.edit_reply_markup(None)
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
                    source_url=target_source_url,
                    action_kind="leech",
                    expect_video=False,
                    save_to_server=save_to_server,
                    dedup_key=make_canonical_item_key(f"{details.url}#{target_pref_url}"),
                    poster_url=details.poster_url or "",
                    media_meta={
                        "title": details.title,
                        "source_site": src_site,
                        "category": "game",
                        "game_size": opt.size_text or details.size_text or "",
                        "game_release": opt.release_tag or details.release_tag or "",
                        "game_platform": details.platform or "PC",
                        "game_languages": ", ".join(details.languages or []),
                        "passwords": list(details.passwords or []),
                    },
                    preferred_source_url=target_pref_url,
                    preferred_source_label=target_pref_label,
                    preferred_provider=target_pref_provider,
                    strict_resolution=False,
                )
                pos = await queue_mgr.enqueue(job)
                queued_txt = (
                    f"✅ <b>Juego añadido a la cola (#{pos})</b>\n\n"
                    f"🎮 <b>{html.escape(details.title)}</b>\n"
                    f"📥 Opción: <b>{html.escape(target_pref_label)}</b>\n"
                    f"📂 Destino: <b>{dest_lbl}</b>\n"
                    f"🆔 Trabajo: <code>{job_id}</code>"
                )
                if pw_lbl:
                    queued_txt += f"\n🔑 Contraseñas RAR: {pw_lbl}"
                await _safe_edit_panel(status_target, queued_txt)
            except Exception as exc:
                logger.exception("Error al encolar juego PC: %s", exc)
                friendly = describe_user_error_sentence(str(exc), exc_type=type(exc).__name__)
                await _safe_answer_cb(query, friendly[:180], show_alert=True)
            return
