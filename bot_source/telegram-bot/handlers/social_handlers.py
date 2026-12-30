"""Manejadores de Telegram para /social (TikTok sin marca, Instagram, X, Facebook, Pinterest, Reddit)."""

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
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Message

from core.archive_tools import unique_workspace_path
from core.music_tools import format_duration
from core.social_downloader import (
    MAX_GALLERY_ITEMS,
    SocialMediaResult,
    download_social_audio,
    download_social_gallery,
    download_social_video,
    identify_song_in_social_media,
    is_social_url,
    resolve_social_media,
)
from core.ui_helpers import safe_code, safe_edit_text, safe_reply_text

logger = logging.getLogger("hydrocompress.social_handlers")

pending_social_items: dict[str, dict[str, Any]] = {}
awaiting_social_url_users: set[int] = set()
_SOCIAL_CACHE_TTL = 900.0
_MAX_SOCIAL_CACHE = 80


def _cleanup_social_cache() -> None:
    now = time.time()
    for k, d in list(pending_social_items.items()):
        if now - float(d.get("ts") or 0) > _SOCIAL_CACHE_TTL:
            pending_social_items.pop(k, None)
    if len(pending_social_items) > _MAX_SOCIAL_CACHE:
        oldest = sorted(pending_social_items.items(), key=lambda kv: float(kv[1].get("ts") or 0))
        for k, _ in oldest[: len(pending_social_items) - _MAX_SOCIAL_CACHE]:
            pending_social_items.pop(k, None)


def _format_social_card(item: SocialMediaResult) -> str:
    lines = [
        f"{item.platform_icon} <b>{html.escape(item.platform_label)}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"├ <b>Título:</b> {html.escape((item.title or 'Publicación')[:140])}",
    ]
    if item.author:
        lines.append(f"├ <b>Autor:</b> <code>{html.escape(item.author[:60])}</code>")
    if item.duration_sec > 0:
        lines.append(f"├ <b>Duración:</b> <code>{format_duration(item.duration_sec)}</code>")
    if item.has_gallery:
        count = min(len(item.images), MAX_GALLERY_ITEMS)
        lines.append(f"└ <b>Contenido:</b> <code>Galería de {count} imagen(es)</code>")
    elif item.has_video:
        badge = "Video HD sin marca" if item.platform == "tiktok" and item.video_hd_url else (
            "Video sin marca" if item.platform == "tiktok" else "Video"
        )
        lines.append(f"└ <b>Contenido:</b> <code>{badge}</code>")
    else:
        lines.append("└ <b>Contenido:</b> <code>Solo audio</code>")
    lines.append("")
    lines.append("<i>Elige cómo quieres recibirlo o guardarlo:</i>")
    return "\n".join(lines)


def build_social_keyboard(tok: str, item: SocialMediaResult) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if item.has_video:
        vid_lbl = "🎬 Enviar video (sin marca)" if item.platform == "tiktok" else "🎬 Enviar video"
        rows.append([InlineKeyboardButton(vid_lbl, callback_data=f"soc:vid:{tok}")])
    if item.has_gallery:
        cnt = min(len(item.images), MAX_GALLERY_ITEMS)
        rows.append([InlineKeyboardButton(f"🖼️ Enviar galería ({cnt})", callback_data=f"soc:gal:{tok}")])
    if item.has_audio:
        rows.append(
            [
                InlineKeyboardButton("🎵 Audio MP3", callback_data=f"soc:aud:{tok}"),
                InlineKeyboardButton("💿 Audio FLAC", callback_data=f"soc:flac:{tok}"),
            ]
        )
    if item.has_video or item.has_audio:
        rows.append([InlineKeyboardButton("🎶 Buscar canción del video", callback_data=f"soc:id:{tok}")])
        save_mode = "svid" if item.has_video else "saud"
        rows.append([InlineKeyboardButton("💾 Guardar en /ls", callback_data=f"soc:{save_mode}:{tok}")])
    rows.append([InlineKeyboardButton("✖️ Cerrar", callback_data=f"soc:close:{tok}")])
    return InlineKeyboardMarkup(rows)


async def _present_social_url(app: Client, message: Message, url: str, config: Any, uid: int) -> None:
    wait = await safe_reply_text(message, "⏳ **Analizando enlace de red social...**")
    try:
        item = await resolve_social_media(url, config.bin_dir)
    except Exception as exc:
        logger.warning("Error resolviendo enlace social (%s): %s", url, exc)
        await safe_edit_text(wait, f"❌ `{safe_code(str(exc), 240)}`")
        return

    _cleanup_social_cache()
    tok = secrets.token_hex(4)
    pending_social_items[tok] = {"item": item, "uid": uid, "ts": time.time()}
    text = _format_social_card(item)
    kb = build_social_keyboard(tok, item)

    if item.thumbnail_url:
        try:
            with contextlib.suppress(Exception):
                await wait.delete()
            await app.send_photo(
                chat_id=message.chat.id,
                photo=item.thumbnail_url,
                caption=text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                reply_to_message_id=message.id,
            )
            return
        except Exception as exc:
            logger.warning("No se pudo enviar vista previa social con foto, editando texto: %s", exc)
    await safe_edit_text(wait, text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)


def register_social_handlers(
    app: Client,
    config: Any,
    db: Any,
    queue_mgr: Any = None,
    direct_store: Any = None,
) -> dict[str, Any]:
    """Registra /social y el acceso rápido para enlaces sociales."""

    async def _authorized(event: Message | CallbackQuery) -> bool:
        user = getattr(event, "from_user", None)
        if not user:
            return False
        if user.id == config.owner_id:
            return True
        if callable(getattr(db, "is_authorized", None)):
            return bool(await db.is_authorized(user.id))
        return True

    @app.on_message(filters.command(["social"]))
    async def cmd_social(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        uid = message.from_user.id
        parts = (message.text or "").split(None, 1)
        url = parts[1].strip() if len(parts) >= 2 else ""
        if not url and message.reply_to_message is not None and getattr(message.reply_to_message, "text", None):
            url = message.reply_to_message.text.strip()
        if not url or not url.startswith(("http://", "https://")):
            awaiting_social_url_users.add(uid)
            await safe_reply_text(
                message,
                "📱 <b>Descargas de Redes Sociales</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Envíame ahora el enlace que quieres descargar <i>(/cancel para salir)</i>:\n\n"
                "├ <code>/social &lt;enlace&gt;</code>\n"
                "└ <b>Compatible con:</b> TikTok <i>(sin marca)</i>, Instagram, X/Twitter, Facebook, Pinterest y Reddit.",
                parse_mode=ParseMode.HTML,
            )
            return
        awaiting_social_url_users.discard(uid)
        await _present_social_url(app, message, url, config, uid)

    @app.on_callback_query(filters.regex(r"^soc:"))
    async def cb_social(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            await query.answer()
            return
        action, tok = parts[1], parts[2]
        if action == "close":
            ctx_c = pending_social_items.get(tok)
            q_uid = getattr(query.from_user, "id", None)
            if ctx_c and ctx_c.get("uid") is not None and q_uid is not None:
                if int(ctx_c["uid"]) != int(q_uid) and int(q_uid) != int(config.owner_id):
                    await query.answer("No tienes permiso para cerrar esta sesión.", show_alert=True)
                    return
            pending_social_items.pop(tok, None)
            with contextlib.suppress(Exception):
                await query.message.delete()
            await query.answer()
            return

        ctx = pending_social_items.get(tok)
        if not ctx:
            await query.answer("Sesión expirada. Reenvía el enlace con /social.", show_alert=True)
            return
        q_uid = getattr(query.from_user, "id", None)
        if ctx.get("uid") is not None and q_uid is not None:
            if int(ctx["uid"]) != int(q_uid) and int(q_uid) != int(config.owner_id):
                await query.answer("No tienes permiso para usar esta sesión.", show_alert=True)
                return
        item: SocialMediaResult = ctx["item"]
        base_tmp = getattr(config, "temp_dir", None) or (Path(getattr(config, "data_dir", Path.cwd())) / "tmp")
        Path(base_tmp).mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix="socdl_", dir=str(base_tmp)))

        if action in {"vid", "svid"}:
            save_ls = action == "svid"
            await query.answer("Descargando video...")
            status = await safe_reply_text(
                query.message,
                f"⬇️ **Descargando {item.platform_label}...**",
            )
            try:
                vid_path = await download_social_video(item, tmp_dir, config.bin_dir)
                if save_ls:
                    dest = unique_workspace_path(config.workspace_dir, vid_path.name)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(vid_path), str(dest))
                    size_mb = dest.stat().st_size / (1024 * 1024)
                    await safe_edit_text(
                        status,
                        f"💾 **Guardado en `/ls`:** `{safe_code(dest.name, 90)}` (`{size_mb:.1f} MB`)",
                    )
                    return

                await safe_edit_text(status, "⬆️ **Subiendo video a Telegram...**")
                caption = f"{item.platform_icon} <b>{html.escape((item.title or item.platform_label)[:160])}</b>"
                if item.author:
                    caption += f"\n<code>{html.escape(item.author[:60])}</code>"
                await app.send_video(
                    chat_id=query.message.chat.id,
                    video=str(vid_path),
                    duration=int(item.duration_sec or 0),
                    caption=caption[:1000],
                    parse_mode=ParseMode.HTML,
                    supports_streaming=True,
                )
                with contextlib.suppress(Exception):
                    await status.delete()
            except Exception as exc:
                logger.warning("Error descargando video social (%s): %s", item.url, exc)
                await safe_edit_text(status, f"❌ `{safe_code(str(exc), 220)}`")
            finally:
                await asyncio.to_thread(shutil.rmtree, tmp_dir, True)
            return

        if action == "gal":
            await query.answer("Descargando galería...")
            status = await safe_reply_text(query.message, "🖼️ **Descargando imágenes del carrusel...**")
            try:
                img_paths = await download_social_gallery(item, tmp_dir)
                if not img_paths:
                    await safe_edit_text(status, "⚠️ No se pudieron descargar las imágenes de esta galería.")
                    return
                media_group = []
                for idx, p in enumerate(img_paths[:MAX_GALLERY_ITEMS]):
                    cap = (
                        f"{item.platform_icon} {html.escape((item.title or item.platform_label)[:160])}"
                        if idx == 0
                        else None
                    )
                    media_group.append(InputMediaPhoto(str(p), caption=cap, parse_mode=ParseMode.HTML if cap else None))
                await app.send_media_group(chat_id=query.message.chat.id, media=media_group)
                with contextlib.suppress(Exception):
                    await status.delete()
            except Exception as exc:
                logger.warning("Error descargando galería social (%s): %s", item.url, exc)
                await safe_edit_text(status, f"❌ `{safe_code(str(exc), 220)}`")
            finally:
                await asyncio.to_thread(shutil.rmtree, tmp_dir, True)
            return

        if action in {"aud", "flac", "saud"}:
            save_ls = action == "saud"
            fmt = "flac" if action == "flac" else "mp3"
            fmt_upper = fmt.upper()
            await query.answer(f"Extrayendo audio {fmt_upper}...")
            status = await safe_reply_text(query.message, f"🎵 **Extrayendo audio {fmt_upper}...**")
            try:
                audio_path = await download_social_audio(item, tmp_dir, config.bin_dir, fmt=fmt)
                if save_ls:
                    dest = unique_workspace_path(config.workspace_dir, audio_path.name)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(audio_path), str(dest))
                    size_mb = dest.stat().st_size / (1024 * 1024)
                    await safe_edit_text(
                        status,
                        f"💾 **Audio guardado en `/ls`:** `{safe_code(dest.name, 90)}` (`{size_mb:.1f} MB`)",
                    )
                    return

                await safe_edit_text(status, f"⬆️ **Subiendo audio {fmt_upper} a Telegram...**")
                await app.send_audio(
                    chat_id=query.message.chat.id,
                    audio=str(audio_path),
                    title=(item.title or "Audio social")[:64],
                    performer=(item.author or item.platform_label)[:64],
                    duration=int(item.duration_sec or 0),
                )
                with contextlib.suppress(Exception):
                    await status.delete()
            except Exception as exc:
                logger.warning("Error extrayendo audio social (%s): %s", item.url, exc)
                await safe_edit_text(status, f"❌ `{safe_code(str(exc), 220)}`")
            finally:
                await asyncio.to_thread(shutil.rmtree, tmp_dir, True)
            return

        if action == "id":
            await query.answer("Identificando canción...")
            status = await safe_reply_text(
                query.message,
                "🎶 <b>Buscando qué canción suena en el video...</b>",
                parse_mode=ParseMode.HTML,
            )
            try:
                found_song = await identify_song_in_social_media(item, config.bin_dir)
            except Exception as exc:
                logger.warning("Error identificando canción social (%s): %s", item.url, exc)
                await safe_edit_text(
                    status,
                    f"❌ No se pudo analizar la canción del video: <code>{html.escape(str(exc)[:220])}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            finally:
                await asyncio.to_thread(shutil.rmtree, tmp_dir, True)

            if not found_song or not found_song.get("title"):
                await safe_edit_text(
                    status,
                    "🤷‍♂️ <b>No se detectó una canción conocida en este video.</b>\n"
                    "Puede ser audio original o voz sin música. Igual puedes extraerlo con <b>Audio MP3</b> o <b>Audio FLAC</b>.",
                    parse_mode=ParseMode.HTML,
                )
                return

            song_title = found_song["title"]
            song_artist = found_song.get("artist", "")
            song_album = found_song.get("album", "")
            song_cover = found_song.get("cover_url", "")
            det_lbl = "metadatos del video" if found_song.get("source") == "metadata" else "reconocimiento de audio"
            song_query = f"{song_artist} {song_title}".strip()

            await safe_edit_text(
                status,
                f"✅ <b>Canción detectada</b> <i>({det_lbl})</i>:\n"
                f"🎵 <b>{html.escape(song_title)}</b>"
                + (f"\n🎤 {html.escape(song_artist)}" if song_artist else "")
                + "\n\n<i>Buscando opciones de descarga (MP3, M4A, Opus, FLAC y letra)...</i>",
                parse_mode=ParseMode.HTML,
            )
            try:
                from core.music_tools import search_music
                from handlers.music_handlers import (
                    _format_track_card,
                    _store_track,
                    build_music_track_keyboard,
                )

                tracks = await search_music(song_query, config.bin_dir, limit=5, data_dir=Path(config.data_dir))
            except Exception as exc:
                logger.warning("Error buscando canción detectada (%s): %s", song_query, exc)
                await safe_edit_text(
                    status,
                    f"✅ <b>Canción detectada:</b> {html.escape(song_query)}\n"
                    f"Usa <code>/musica {html.escape(song_query)}</code> para descargarla en MP3 o FLAC.",
                    parse_mode=ParseMode.HTML,
                )
                return

            if not tracks:
                await safe_edit_text(
                    status,
                    f"✅ <b>Canción detectada:</b> {html.escape(song_query)}\n"
                    f"⚠️ No encontré descarga directa; prueba con <code>/musica {html.escape(song_title)}</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return

            best = tracks[0]
            if song_cover:
                best.thumbnail_url = song_cover
            if song_album and not best.album:
                best.album = song_album
            tid = _store_track(best, query.from_user.id)
            card_text = (
                f"🔎 <i>Detectada por {det_lbl}</i>\n"
                + _format_track_card(best)
            )
            kb = build_music_track_keyboard(tid)
            if best.thumbnail_url:
                try:
                    with contextlib.suppress(Exception):
                        await status.delete()
                    await app.send_photo(
                        chat_id=query.message.chat.id,
                        photo=best.thumbnail_url,
                        caption=card_text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                    )
                    return
                except Exception as exc:
                    logger.warning("No se pudo enviar foto de resultado social, editando texto: %s", exc)
            await safe_edit_text(
                status,
                card_text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return

        await asyncio.to_thread(shutil.rmtree, tmp_dir, True)

    async def handle_social_url_shortcut(message: Message, url: str) -> bool:
        if not is_social_url(url) or message.from_user is None:
            return False
        await _present_social_url(app, message, url, config, message.from_user.id)
        return True

    return {"handle_social_url_shortcut": handle_social_url_shortcut}
