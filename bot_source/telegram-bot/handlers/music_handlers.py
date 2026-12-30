"""Manejadores de Telegram para /musica y /letra con carátula, metadatos y letras LRCLIB."""

from __future__ import annotations

import asyncio
import contextlib
import html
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

from core.archive_tools import unique_workspace_path
from core.music_tools import (
    AUDIO_FORMAT_LABELS,
    LyricsResult,
    MusicTrack,
    SUPPORTED_AUDIO_FORMATS,
    _safe_log_text,
    clean_track_title_and_artist,
    download_and_tag_audio,
    fetch_lrclib_lyrics,
    format_duration,
    is_music_platform_url,
    search_music,
)
from core.ui_helpers import safe_code, safe_edit_text, safe_reply_text

logger = logging.getLogger("hydrocompress.music_handlers")

pending_music_searches: dict[str, dict[str, Any]] = {}
pending_music_tracks: dict[str, dict[str, Any]] = {}
pending_lyrics_cache: dict[str, dict[str, Any]] = {}
awaiting_music_search_users: set[int] = set()
awaiting_lyrics_query_users: set[int] = set()

_MUSIC_CACHE_TTL = 900.0
_MAX_SEARCHES = 60
_MAX_TRACKS = 120
_MAX_LYRICS = 80
_PAGE_SIZE = 5


def _cleanup_music_caches() -> None:
    now = time.time()
    for store, limit in (
        (pending_music_searches, _MAX_SEARCHES),
        (pending_music_tracks, _MAX_TRACKS),
        (pending_lyrics_cache, _MAX_LYRICS),
    ):
        for k, d in list(store.items()):
            if now - float(d.get("ts") or 0) > _MUSIC_CACHE_TTL:
                store.pop(k, None)
        if len(store) > limit:
            oldest = sorted(store.items(), key=lambda kv: float(kv[1].get("ts") or 0))
            for k, _ in oldest[: len(store) - limit]:
                store.pop(k, None)


def _format_search_text(query: str, tracks: list[MusicTrack], page: int) -> str:
    total_pages = max(1, (len(tracks) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * _PAGE_SIZE
    lines = [
        "🎵 <b>Buscador de Música</b>",
        f"🔎 Consulta: <code>{html.escape(query[:80])}</code>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for idx, tr in enumerate(tracks[start : start + _PAGE_SIZE], start=start + 1):
        artist_part = f" — {html.escape(tr.artist[:38])}" if tr.artist else ""
        lines.append(
            f"<b>{idx}.</b> {html.escape(tr.title[:55])}{artist_part}\n"
            f"   └ ⏱️ <code>{tr.duration_text}</code>"
        )
    lines.append("")
    lines.append(f"<i>Página {safe_page + 1}/{total_pages} · Elige una canción:</i>")
    return "\n".join(lines)


def build_music_search_keyboard(sid: str, tracks: list[MusicTrack], page: int = 0) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(tracks) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * _PAGE_SIZE
    rows: list[list[InlineKeyboardButton]] = []
    for offset, tr in enumerate(tracks[start : start + _PAGE_SIZE]):
        real_idx = start + offset
        label = f"{real_idx + 1}. {tr.display_title}"[:48]
        rows.append([InlineKeyboardButton(label, callback_data=f"mus:sel:{sid}:{real_idx}")])
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav.append(InlineKeyboardButton("⬅️ Ant", callback_data=f"mus:pg:{sid}:{safe_page - 1}"))
        nav.append(InlineKeyboardButton(f"{safe_page + 1}/{total_pages}", callback_data=f"mus:noop:{sid}"))
        if safe_page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Sig ➡️", callback_data=f"mus:pg:{sid}:{safe_page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton("✖️ Cerrar", callback_data=f"mus:close:{sid}")])
    return InlineKeyboardMarkup(rows)


def _format_track_card(track: MusicTrack) -> str:
    src_lbl = {"spotify": "Spotify → Audio HD", "soundcloud": "SoundCloud", "youtube": "YouTube Audio"}.get(
        track.source, track.source.title()
    )
    lines = [
        "🎶 <b>Canción Seleccionada</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"├ <b>Título:</b> {html.escape(track.title[:100])}",
        f"├ <b>Artista:</b> {html.escape((track.artist or 'Desconocido')[:80])}",
    ]
    if track.album:
        lines.append(f"├ <b>Álbum:</b> {html.escape(track.album[:80])}")
    lines.append(f"├ <b>Duración:</b> <code>{track.duration_text}</code>")
    lines.append(f"└ <b>Fuente:</b> <code>{html.escape(src_lbl)}</code>")
    lines.append("")
    lines.append("<i>Elige formato (se incrusta carátula y etiquetas) o consulta la letra:</i>")
    return "\n".join(lines)


def build_music_track_keyboard(tid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎵 MP3 320k", callback_data=f"mus:dl:{tid}:mp3"),
                InlineKeyboardButton("🎧 M4A", callback_data=f"mus:dl:{tid}:m4a"),
            ],
            [
                InlineKeyboardButton("🔊 Opus", callback_data=f"mus:dl:{tid}:opus"),
                InlineKeyboardButton("💿 FLAC", callback_data=f"mus:dl:{tid}:flac"),
            ],
            [
                InlineKeyboardButton("📝 Ver letra", callback_data=f"mus:lyr:{tid}"),
            ],
            [
                InlineKeyboardButton("💾 Guardar MP3 /ls", callback_data=f"mus:save:{tid}:mp3"),
                InlineKeyboardButton("💾 Guardar FLAC /ls", callback_data=f"mus:save:{tid}:flac"),
            ],
            [
                InlineKeyboardButton("✖️ Cerrar", callback_data=f"mus:tclose:{tid}"),
            ],
        ]
    )


def _format_lyrics_text(lyr: LyricsResult) -> str:
    header_parts = [
        f"📝 <b>{html.escape(lyr.track_name or 'Letra')}</b>",
    ]
    if lyr.artist_name:
        header_parts.append(f"🎤 {html.escape(lyr.artist_name)}")
    if lyr.duration_sec > 0:
        header_parts.append(f"⏱️ <code>{format_duration(lyr.duration_sec)}</code>")
    header_parts.append("━━━━━━━━━━━━━━━━━━━━")
    if lyr.instrumental and not lyr.plain_lyrics:
        header_parts.append("<i>Esta canción es instrumental (sin letra).</i>")
        return "\n".join(header_parts)
    body = (lyr.plain_lyrics or "").strip()
    max_body = 3400
    if len(body) > max_body:
        body = body[:max_body].rstrip() + "\n\n<i>(... letra recortada por límite de mensaje)</i>"
    header_parts.append(html.escape(body))
    if lyr.synced_lyrics:
        header_parts.append("")
        header_parts.append("<i>⏱️ También disponible en archivo sincronizado .lrc</i>")
    return "\n".join(header_parts)


def build_lyrics_keyboard(lid: str, has_synced: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_synced:
        rows.append([InlineKeyboardButton("⏱️ Enviar archivo .lrc", callback_data=f"lyr:lrc:{lid}")])
    rows.append([InlineKeyboardButton("✖️ Cerrar", callback_data=f"lyr:close:{lid}")])
    return InlineKeyboardMarkup(rows)


def _store_track(track: MusicTrack, uid: int) -> str:
    _cleanup_music_caches()
    tid = secrets.token_hex(4)
    pending_music_tracks[tid] = {"track": track, "uid": uid, "ts": time.time()}
    return tid


def _store_lyrics(lyr: LyricsResult, uid: int) -> str:
    _cleanup_music_caches()
    lid = secrets.token_hex(4)
    pending_lyrics_cache[lid] = {"lyrics": lyr, "uid": uid, "ts": time.time()}
    return lid


async def _send_lrc_document(client: Client, chat_id: int, lyr: LyricsResult, reply_to: int | None = None) -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="lrc_"))
    try:
        base = f"{lyr.artist_name} - {lyr.track_name}".strip(" -") or "letra"
        safe_base = "".join(ch if ch.isalnum() or ch in " _-." else "_" for ch in base)[:90].strip() or "letra"
        lrc_path = tmp_dir / f"{safe_base}.lrc"
        lrc_path.write_text(lyr.synced_lyrics, encoding="utf-8")
        await client.send_document(
            chat_id=chat_id,
            document=str(lrc_path),
            caption=f"⏱️ Letra sincronizada (.lrc) · {lyr.track_name}"[:1000],
            reply_to_message_id=reply_to,
        )
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp_dir, True)


async def _present_music_query(
    app: Client,
    message: Message,
    query: str,
    config: Any,
    uid: int,
) -> None:
    wait = await safe_reply_text(message, f"🎵 **Buscando música:** `{safe_code(query, 80)}`...")
    try:
        tracks = await search_music(query, config.bin_dir, limit=20, data_dir=Path(config.data_dir))
    except Exception as exc:
        logger.warning("Error en búsqueda de música (%s): %s", query, exc)
        await safe_edit_text(wait, f"❌ **No se pudo buscar música:** `{safe_code(str(exc), 220)}`")
        return

    if not tracks:
        await safe_edit_text(wait, "⚠️ No encontré canciones para esa búsqueda. Prueba con artista + título.")
        return

    if len(tracks) == 1:
        tr = tracks[0]
        tid = _store_track(tr, uid)
        with contextlib.suppress(Exception):
            await wait.delete()
        text = _format_track_card(tr)
        kb = build_music_track_keyboard(tid)
        if tr.thumbnail_url:
            try:
                await app.send_photo(
                    chat_id=message.chat.id,
                    photo=tr.thumbnail_url,
                    caption=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                    reply_to_message_id=message.id,
                )
                return
            except Exception as exc:
                logger.warning("No se pudo enviar carátula de música, usando respuesta de texto: %s", exc)
        await safe_reply_text(message, text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    _cleanup_music_caches()
    sid = secrets.token_hex(4)
    pending_music_searches[sid] = {
        "query": query,
        "tracks": tracks,
        "page": 0,
        "uid": uid,
        "ts": time.time(),
    }
    await safe_edit_text(
        wait,
        _format_search_text(query, tracks, 0),
        parse_mode=ParseMode.HTML,
        reply_markup=build_music_search_keyboard(sid, tracks, 0),
        disable_web_page_preview=True,
    )


async def _handle_track_lyrics(client: Client, chat_id: int, track: MusicTrack, uid: int, reply_to: int | None = None) -> None:
    wait = await client.send_message(
        chat_id=chat_id,
        text=f"📝 Buscando letra de <b>{html.escape(track.title[:80])}</b>...",
        parse_mode=ParseMode.HTML,
        reply_to_message_id=reply_to,
    )
    lyr = await fetch_lrclib_lyrics(
        track.title,
        track.artist,
        duration_sec=track.duration_sec,
        album=track.album,
    )
    if lyr is None:
        await safe_edit_text(
            wait,
            "⚠️ No se encontró letra para esta canción en LRCLIB. Prueba con `/letra artista - canción`.",
        )
        return
    lid = _store_lyrics(lyr, uid)
    await safe_edit_text(
        wait,
        _format_lyrics_text(lyr),
        parse_mode=ParseMode.HTML,
        reply_markup=build_lyrics_keyboard(lid, bool(lyr.synced_lyrics)),
        disable_web_page_preview=True,
    )


async def _present_lyrics_query(
    message: Message,
    title: str,
    artist: str = "",
    duration_sec: int = 0,
    uid: int = 0,
) -> None:
    wait = await safe_reply_text(
        message,
        f"📝 Buscando letra de <b>{html.escape(title[:80])}</b>...",
        parse_mode=ParseMode.HTML,
    )
    lyr = await fetch_lrclib_lyrics(title, artist, duration_sec=duration_sec)
    if lyr is None:
        await safe_edit_text(
            wait,
            "⚠️ No encontré la letra en LRCLIB. Intenta especificar <code>artista - canción</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    lid = _store_lyrics(lyr, uid)
    await safe_edit_text(
        wait,
        _format_lyrics_text(lyr),
        parse_mode=ParseMode.HTML,
        reply_markup=build_lyrics_keyboard(lid, bool(lyr.synced_lyrics)),
        disable_web_page_preview=True,
    )


def register_music_handlers(
    app: Client,
    config: Any,
    db: Any,
    queue_mgr: Any = None,
    direct_store: Any = None,
) -> dict[str, Any]:
    """Registra /musica y /letra en el cliente Hydrogram."""

    async def _authorized(event: Message | CallbackQuery) -> bool:
        user = getattr(event, "from_user", None)
        if not user:
            return False
        if user.id == config.owner_id:
            return True
        if callable(getattr(db, "is_authorized", None)):
            return bool(await db.is_authorized(user.id))
        return True

    @app.on_message(filters.command(["musica", "music"]))
    async def cmd_musica(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        uid = message.from_user.id
        parts = (message.text or "").split(None, 1)
        query = parts[1].strip() if len(parts) >= 2 else ""
        if not query:
            awaiting_music_search_users.add(uid)
            awaiting_lyrics_query_users.discard(uid)
            await safe_reply_text(
                message,
                "🎵 <b>Buscador de Música</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Envíame ahora el nombre de la canción, artista o un enlace de <b>Spotify</b>, <b>SoundCloud</b> o <b>YouTube Music</b>.\n\n"
                "├ <code>/musica artista - canción</code>\n"
                "├ <code>/musica &lt;enlace&gt;</code>\n"
                "└ <code>/letra artista - canción</code> <i>(o responde a un audio · /cancel para salir)</i>",
                parse_mode=ParseMode.HTML,
            )
            return
        awaiting_music_search_users.discard(uid)
        await _present_music_query(app, message, query, config, uid)

    @app.on_message(filters.command(["letra", "lyrics"]))
    async def cmd_letra(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        uid = message.from_user.id
        parts = (message.text or "").split(None, 1)
        query = parts[1].strip() if len(parts) >= 2 else ""
        title = ""
        artist = ""
        dur = 0

        if not query and message.reply_to_message is not None:
            rep = message.reply_to_message
            aud = getattr(rep, "audio", None)
            if aud is not None:
                title, artist = clean_track_title_and_artist(
                    getattr(aud, "title", "") or getattr(aud, "file_name", "") or "",
                    getattr(aud, "performer", "") or "",
                )
                dur = int(getattr(aud, "duration", 0) or 0)
            elif getattr(rep, "text", None):
                query = rep.text.strip()

        if query and not title:
            title, artist = clean_track_title_and_artist(query, "")

        if not title:
            awaiting_lyrics_query_users.add(uid)
            awaiting_music_search_users.discard(uid)
            await safe_reply_text(
                message,
                "📝 <b>Buscador de Letras</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Envíame ahora <code>artista - canción</code> o responde a un archivo de audio con <code>/letra</code> <i>(/cancel para salir)</i>.",
                parse_mode=ParseMode.HTML,
            )
            return
        awaiting_lyrics_query_users.discard(uid)
        await _present_lyrics_query(message, title, artist, duration_sec=dur, uid=uid)

    @app.on_callback_query(filters.regex(r"^mus:"))
    async def cb_music(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            await query.answer()
            return
        action = parts[1]
        token = parts[2]

        if action == "noop":
            await query.answer()
            return
        def _owns_ctx(entry: dict[str, Any] | None) -> bool:
            if not entry:
                return True
            e_uid = entry.get("uid")
            q_uid = getattr(query.from_user, "id", None)
            if e_uid is None or q_uid is None:
                return True
            return int(e_uid) == int(q_uid) or int(q_uid) == int(config.owner_id)

        if action == "close":
            ctx_c = pending_music_searches.get(token)
            if ctx_c and not _owns_ctx(ctx_c):
                await query.answer("No tienes permiso para cerrar esta búsqueda.", show_alert=True)
                return
            pending_music_searches.pop(token, None)
            with contextlib.suppress(Exception):
                await query.message.delete()
            await query.answer()
            return
        if action == "tclose":
            tctx_c = pending_music_tracks.get(token)
            if tctx_c and not _owns_ctx(tctx_c):
                await query.answer("No tienes permiso para cerrar esta tarjeta.", show_alert=True)
                return
            pending_music_tracks.pop(token, None)
            with contextlib.suppress(Exception):
                await query.message.delete()
            await query.answer()
            return

        if action == "pg" and len(parts) >= 4 and parts[3].isdigit():
            ctx = pending_music_searches.get(token)
            if not ctx:
                await query.answer("Búsqueda expirada. Usa /musica de nuevo.", show_alert=True)
                return
            if not _owns_ctx(ctx):
                await query.answer("No tienes permiso para usar esta búsqueda.", show_alert=True)
                return
            page = int(parts[3])
            ctx["page"] = page
            await safe_edit_text(
                query.message,
                _format_search_text(ctx["query"], ctx["tracks"], page),
                parse_mode=ParseMode.HTML,
                reply_markup=build_music_search_keyboard(token, ctx["tracks"], page),
                disable_web_page_preview=True,
            )
            await query.answer()
            return

        if action == "sel" and len(parts) >= 4 and parts[3].isdigit():
            ctx = pending_music_searches.get(token)
            if not ctx:
                await query.answer("Búsqueda expirada. Usa /musica de nuevo.", show_alert=True)
                return
            if not _owns_ctx(ctx):
                await query.answer("No tienes permiso para usar esta búsqueda.", show_alert=True)
                return
            idx = int(parts[3])
            tracks: list[MusicTrack] = ctx["tracks"]
            if idx < 0 or idx >= len(tracks):
                await query.answer("Canción no válida.", show_alert=True)
                return
            tr = tracks[idx]
            tid = _store_track(tr, query.from_user.id)
            text = _format_track_card(tr)
            kb = build_music_track_keyboard(tid)
            if tr.thumbnail_url:
                try:
                    await app.send_photo(
                        chat_id=query.message.chat.id,
                        photo=tr.thumbnail_url,
                        caption=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                    )
                    await query.answer()
                    return
                except Exception as exc:
                    logger.warning("No se pudo enviar carátula de música desde callback, usando texto: %s", exc)
            await safe_reply_text(query.message, text, parse_mode=ParseMode.HTML, reply_markup=kb)
            await query.answer()
            return

        tctx = pending_music_tracks.get(token)
        if not tctx:
            await query.answer("Sesión de canción expirada. Vuelve a buscar con /musica.", show_alert=True)
            return
        if not _owns_ctx(tctx):
            await query.answer("No tienes permiso para usar esta canción.", show_alert=True)
            return
        track: MusicTrack = tctx["track"]

        if action == "lyr":
            await query.answer("Buscando letra...")
            await _handle_track_lyrics(app, query.message.chat.id, track, query.from_user.id)
            return

        if action in {"dl", "save"}:
            fmt = parts[3].lower() if len(parts) >= 4 else "mp3"
            if fmt not in SUPPORTED_AUDIO_FORMATS:
                fmt = "mp3"
            save_to_ls = action == "save"
            fmt_lbl = AUDIO_FORMAT_LABELS.get(fmt, fmt.upper())
            await query.answer(f"Preparando {fmt_lbl}...")
            status = await safe_reply_text(
                query.message,
                f"⬇️ **Descargando y etiquetando:** `{safe_code(track.display_title, 70)}`\n"
                f"└ Formato: **`{fmt_lbl}`** con carátula y metadatos...",
            )
            base_tmp = getattr(config, "temp_dir", None) or (Path(config.data_dir) / "tmp")
            Path(base_tmp).mkdir(parents=True, exist_ok=True)
            tmp_dir = Path(tempfile.mkdtemp(prefix="musdl_", dir=str(base_tmp)))
            try:
                audio_path, thumb_path, dur_sec = await download_and_tag_audio(
                    track,
                    tmp_dir,
                    config.bin_dir,
                    fmt=fmt,
                    data_dir=Path(config.data_dir),
                )
                if save_to_ls:
                    dest_path = unique_workspace_path(config.workspace_dir, audio_path.name)
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(audio_path), str(dest_path))
                    size_mb = dest_path.stat().st_size / (1024 * 1024)
                    await safe_edit_text(
                        status,
                        f"💾 **Guardado en `/ls`:** `{safe_code(dest_path.name, 90)}`\n"
                        f"└ Formato: `{fmt_lbl}` · Tamaño: `{size_mb:.1f} MB`",
                    )
                    return

                await safe_edit_text(status, f"⬆️ **Subiendo `{fmt_lbl}` a Telegram...**")
                post_kb = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📝 Ver letra", callback_data=f"mus:lyr:{token}")]]
                )
                await app.send_audio(
                    chat_id=query.message.chat.id,
                    audio=str(audio_path),
                    title=track.title[:64],
                    performer=(track.artist or "Desconocido")[:64],
                    duration=dur_sec,
                    thumb=str(thumb_path) if thumb_path and thumb_path.is_file() else None,
                    caption=f"🎵 <b>{html.escape(track.title[:90])}</b>"
                    + (f"\n🎤 {html.escape(track.artist[:70])}" if track.artist else "")
                    + f"\n<code>{fmt_lbl}</code>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=post_kb,
                )
                with contextlib.suppress(Exception):
                    await status.delete()
            except Exception as exc:
                logger.warning("Error descargando música (%s): %s", _safe_log_text(track.url, 180), exc)
                await safe_edit_text(
                    status,
                    f"❌ **Error preparando audio:** `{safe_code(str(exc), 220)}`",
                )
            finally:
                await asyncio.to_thread(shutil.rmtree, tmp_dir, True)
            return

    @app.on_callback_query(filters.regex(r"^lyr:"))
    async def cb_lyrics(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            await query.answer()
            return
        action, lid = parts[1], parts[2]
        if action == "close":
            lctx_c = pending_lyrics_cache.get(lid)
            q_uid = getattr(query.from_user, "id", None)
            if lctx_c and lctx_c.get("uid") is not None and q_uid is not None:
                if int(lctx_c["uid"]) != int(q_uid) and int(q_uid) != int(config.owner_id):
                    await query.answer("No tienes permiso para cerrar esta letra.", show_alert=True)
                    return
            pending_lyrics_cache.pop(lid, None)
            with contextlib.suppress(Exception):
                await query.message.delete()
            await query.answer()
            return
        if action == "lrc":
            lctx = pending_lyrics_cache.get(lid)
            if not lctx:
                await query.answer("Letra expirada. Usa /letra de nuevo.", show_alert=True)
                return
            q_uid = getattr(query.from_user, "id", None)
            if lctx.get("uid") is not None and q_uid is not None:
                if int(lctx["uid"]) != int(q_uid) and int(q_uid) != int(config.owner_id):
                    await query.answer("No tienes permiso para descargar esta letra.", show_alert=True)
                    return
            lyr: LyricsResult = lctx["lyrics"]
            if not lyr.synced_lyrics:
                await query.answer("No hay versión sincronizada .lrc para esta canción.", show_alert=True)
                return
            await query.answer("Enviando .lrc...")
            await _send_lrc_document(app, query.message.chat.id, lyr)
            return

    async def handle_music_url_shortcut(message: Message, url: str) -> bool:
        if not is_music_platform_url(url) or message.from_user is None:
            return False
        await _present_music_query(app, message, url, config, message.from_user.id)
        return True

    return {"handle_music_url_shortcut": handle_music_url_shortcut}
