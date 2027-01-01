"""Handlers principales para usuarios autorizados: videos, URLs, torrents, /ls, /canales y opciones."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlparse

from hydrogram import Client, filters
from hydrogram.enums import ChatType, ParseMode
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
try:
    from hydrogram.types import InlineQuery, InlineQueryResultArticle, InputTextMessageContent
except ImportError:
    InlineQuery = Any  # type: ignore
    InlineQueryResultArticle = None  # type: ignore
    InputTextMessageContent = None  # type: ignore

from config import BotConfig
from handlers.callback_auth import authorize_callback_owner
from core.archive_tools import (
    WorkspaceEntry,
    collect_candidate_archive_passwords,
    create_workspace_archive,
    create_workspace_archive_parts,
    create_workspace_folder,
    delete_workspace_entries,
    extract_archive,
    filter_workspace_entries,
    format_archive_preview_name,
    format_archive_split_label,
    get_workspace_usage_bytes,
    is_archive_file,
    is_secondary_multipart_member,
    list_workspace_dir,
    list_workspace_dirs_recursive,
    measure_workspace_items,
    move_workspace_entry,
    pin_workspace_path,
    probe_archive_status,
    register_workspace_ttl,
    remove_workspace_ttl,
    rename_workspace_entry,
    resolve_workspace_path,
    sanitize_archive_stem,
    unique_workspace_path,
    unpin_workspace_path,
)
from core.low_disk_extract import (
    LowDiskExtractError,
    LowDiskExtractProgress,
    extract_rar_volumes_low_disk,
    format_low_disk_confirm_text,
    format_low_disk_error_report,
    inspect_multipart_archive,
    plan_extraction_space,
)
try:
    from core.compucalitv import (
        CompucaliSearchResult,
        fetch_compucalitv_estrenos,
        fetch_compucalitv_post,
        fetch_compucalitv_ranking,
        is_compucalitv_series_url,
        is_compucalitv_url,
        list_compucalitv_server_candidates,
        parse_compucalitv_catalog_route,
        parse_compucalitv_url,
        search_compucalitv,
    )
except ImportError:
    CompucaliSearchResult = Any  # type: ignore
    fetch_compucalitv_post = None  # type: ignore
    fetch_compucalitv_estrenos = None  # type: ignore
    fetch_compucalitv_ranking = None  # type: ignore
    list_compucalitv_server_candidates = None  # type: ignore
    search_compucalitv = None  # type: ignore
    def is_compucalitv_url(url: str) -> bool:  # type: ignore
        return False
    def is_compucalitv_series_url(url: str) -> bool:  # type: ignore
        return False
    def parse_compucalitv_url(url: str) -> tuple[str, str]:  # type: ignore
        return "", ""
    def parse_compucalitv_catalog_route(url: str) -> str | None:  # type: ignore
        return None

try:
    from core.mega_mkv import (
        build_mega_mkv_series_catalog,
        fetch_mega_mkv_estrenos,
        fetch_mega_mkv_post,
        is_mega_mkv_series_url,
        is_mega_mkv_url,
        list_mega_mkv_server_candidates,
        parse_mega_mkv_catalog_route,
        parse_mega_mkv_episode_param,
    )
except ImportError:
    build_mega_mkv_series_catalog = None  # type: ignore
    fetch_mega_mkv_estrenos = None  # type: ignore
    fetch_mega_mkv_post = None  # type: ignore
    list_mega_mkv_server_candidates = None  # type: ignore
    def is_mega_mkv_url(url: str) -> bool:  # type: ignore
        return False
    def is_mega_mkv_series_url(url: str) -> bool:  # type: ignore
        return False
    def parse_mega_mkv_catalog_route(url: str) -> str | None:  # type: ignore
        return None
    def parse_mega_mkv_episode_param(url: str) -> tuple[int, int] | None:  # type: ignore
        return None

try:
    from core.animeyt import (
        AnimeYTSearchResult,
        build_animeyt_series_catalog,
        fetch_animeyt_post,
        is_animeyt_url,
        parse_animeyt_url,
        search_animeyt,
    )
except ImportError:
    AnimeYTSearchResult = Any  # type: ignore
    build_animeyt_series_catalog = None  # type: ignore
    fetch_animeyt_post = None  # type: ignore
    search_animeyt = None  # type: ignore
    def is_animeyt_url(url: str) -> bool:  # type: ignore
        return False
    def parse_animeyt_url(url: str) -> tuple[str, str]:  # type: ignore
        return "", ""

try:
    from core.animeflv import (
        AnimeFLVSearchResult,
        build_animeflv_series_catalog,
        fetch_animeflv_post,
        is_animeflv_url,
        parse_animeflv_url,
        search_animeflv,
    )
except ImportError:
    AnimeFLVSearchResult = Any  # type: ignore
    build_animeflv_series_catalog = None  # type: ignore
    fetch_animeflv_post = None  # type: ignore
    search_animeflv = None  # type: ignore
    def is_animeflv_url(url: str) -> bool:  # type: ignore
        return False
    def parse_animeflv_url(url: str) -> tuple[str, str]:  # type: ignore
        return "", ""

try:
    from core.gatonplayseries import (
        GatonplayShortenerError,
        GatonplayVipRequiredError,
        fetch_gatonplay_post,
        format_gatonplay_manual_hint,
        is_gatonplay_free_paste_url,
        is_gatonplay_paste_url,
        is_gatonplay_url,
        list_gatonplay_server_candidates,
        search_gatonplay,
    )
except ImportError:
    class GatonplayVipRequiredError(RuntimeError):  # type: ignore
        pass
    class GatonplayShortenerError(RuntimeError):  # type: ignore
        pass
    fetch_gatonplay_post = None  # type: ignore
    format_gatonplay_manual_hint = None  # type: ignore
    list_gatonplay_server_candidates = None  # type: ignore
    search_gatonplay = None  # type: ignore
    def is_gatonplay_url(url: str) -> bool:  # type: ignore
        return False
    def is_gatonplay_free_paste_url(url: str) -> bool:  # type: ignore
        return False
    def is_gatonplay_paste_url(url: str) -> bool:  # type: ignore
        return False

try:
    from core.submanhwa import is_submanhwa_url
    from core.olympus_manga import is_olympus_url
    from handlers.manga_handlers import open_submanhwa_url
except ImportError:
    open_submanhwa_url = None  # type: ignore
    def is_submanhwa_url(url: str) -> bool:  # type: ignore
        return False
    def is_olympus_url(url: str) -> bool:  # type: ignore
        return False

try:
    from core.apk_stores import (
        ApkAppDetails,
        ApkSearchResult,
        build_apk_filename,
        clean_apk_version,
        fetch_apk_app_details,
        is_apk_store_url,
        is_official_store_icon_url,
        search_apk_stores,
    )
    from core.apk_stores import _is_generic_ui_icon_url, _is_mismatched_chrome_icon
except ImportError:
    ApkAppDetails = Any  # type: ignore
    ApkSearchResult = Any  # type: ignore
    fetch_apk_app_details = None  # type: ignore
    search_apk_stores = None  # type: ignore
    def is_apk_store_url(url: str) -> bool:  # type: ignore
        return False
    def is_official_store_icon_url(url: str) -> bool:  # type: ignore
        low = (url or "").lower()
        return "play-lh.googleusercontent.com" in low or "mzstatic.com" in low
    def _is_generic_ui_icon_url(url: str) -> bool:  # type: ignore
        return not bool(url)
    def _is_mismatched_chrome_icon(url: str, alt: str = "", app_title: str = "", package_id: str = "") -> bool:  # type: ignore
        return False
    def clean_apk_version(version: str, title: str = "") -> str:  # type: ignore
        return str(version or "").strip()
    def build_apk_filename(title: str, **kwargs: Any) -> str:  # type: ignore
        return f"{title or 'app'}.apk"

from core.database import Database, make_canonical_item_key
from core.error_classify import HostLinkError
from core.ffmpeg_engine import CompressionOptions
from core.host_extractors import (
    HostFolder,
    HostFolderItem,
    expand_host_folder,
    identify_file_host,
)
from core.live_monitor import is_series_watch_url
from core.media_probe import format_mediainfo_report, probe_media
from core.media_tools import generate_hd_frames, generate_screenshot_grid
from core.queue_manager import ActionKind, CompressionJob, QueueManager
from core.remux_planner import (
    RemuxPlan,
    apply_spanish_only_preset,
    build_default_remux_plan,
    build_remux_keyboard,
    check_remux_compatibility,
    format_remux_summary,
)
from core.resource_monitor import quick_owner_telemetry
from core.series_extractor import (
    SeriesCatalog,
    SeriesEpisode,
    extract_series_catalog,
    is_likely_series_url,
    parse_series_episode_selection,
)
from core.net_guard import TORRENT_DISABLED_MSG, is_magnet_link, is_torrent_url
from core.ui_helpers import (
    DIVIDER,
    PART_SIZE_CYCLE,
    SERIES_RESOLUTION_CYCLE,
    build_channels_keyboard,
    build_animeyt_search_keyboard,
    build_apk_details_keyboard,
    build_apk_search_keyboard,
    build_apk_versions_keyboard,
    build_chat_archive_keyboard,
    build_compucali_catalog_keyboard,
    build_compucali_search_keyboard,
    build_compress_options_keyboard,
    build_help_keyboard,
    build_host_folder_keyboard,
    build_ls_batch_delete_confirm_keyboard,
    build_ls_item_keyboard,
    build_ls_keyboard,
    build_ls_move_keyboard,
    build_ls_pack_config_keyboard,
    build_ls_pack_done_keyboard,
    build_main_menu_keyboard,
    build_search_prompt_keyboard,
    build_series_episodes_keyboard,
    build_series_seasons_keyboard,
    build_server_select_keyboard,
    build_sniffer_chapters_keyboard,
    build_unified_search_keyboard,
    build_url_quality_keyboard,
    build_user_settings_keyboard,
    build_workspace_saved_keyboard,
    build_youtube_search_keyboard,
    format_apk_ficha_caption,
    format_compucali_ficha_caption,
    compute_bot_disk_snapshot,
    format_disk_usage_bar,
    format_help_card,
    format_home_card,
    format_parts_mode_label,
    format_series_res_label,
    format_server_provider_label,
    format_user_settings_card,
    format_workspace_saved_card,
    format_youtube_search_summary,
    human_duration,
    human_size,
    safe_code,
    safe_edit_panel,
    safe_edit_text,
    safe_reply_text,
    safe_send_photo_card,
)
from core.archive_tools import DEFAULT_WORKSPACE_TTL_HOURS, is_video_file, load_workspace_ttl
from core.unified_search import UnifiedSearchItem, search_unified
from core.uploader import UrlProbeResult, download_from_url, is_non_video_file, probe_url_info
from core.user_session import UserSessionManager
from core.web_sniffer import DetectedChapter, parse_episode_range, sniff_web_media
try:
    from core.youtube_search import (
        YouTubeSearchResult,
        build_youtube_watch_url,
        search_youtube,
        validate_youtube_video_id,
    )
except ImportError:
    YouTubeSearchResult = Any  # type: ignore
    search_youtube = None  # type: ignore
    def validate_youtube_video_id(video_id: str) -> str:  # type: ignore
        return ""
    def build_youtube_watch_url(video_id: str) -> str:  # type: ignore
        return f"https://www.youtube.com/watch?v={video_id}"

if TYPE_CHECKING:
    from core.live_monitor import LiveChannelMonitor

logger = logging.getLogger("hydrocompress.user_handlers")

URL_REGEX = re.compile(r"https?://(?:(?!https?://)[^\s<>\"'])+", re.IGNORECASE)
MAGNET_IN_TEXT_RE = re.compile(r"magnet:\?xt=urn:[^\s<>\"']+", re.IGNORECASE)


def register_user_handlers(
    app: Client,
    config: BotConfig,
    db: Database,
    queue_mgr: QueueManager,
    user_session: UserSessionManager,
    live_monitor: LiveChannelMonitor | None = None,
    direct_store: Any | None = None,
) -> None:
    """Registra comandos de usuario, callbacks interactivos y recepción de multimedia/enlaces."""

    pending_compress: dict[str, dict[str, Any]] = {}
    pending_remux: dict[str, dict[str, Any]] = {}
    pending_urls: dict[str, dict[str, Any]] = {}
    pending_folders: dict[str, dict[str, Any]] = {}
    pending_series: dict[str, dict[str, Any]] = {}
    pending_searches: dict[str, dict[str, Any]] = {}
    pending_catalogs: dict[str, dict[str, Any]] = {}
    pending_unified_searches: dict[str, dict[str, Any]] = {}
    awaiting_search_users: set[int] = set()
    pending_anime_searches: dict[str, dict[str, Any]] = {}
    awaiting_anime_search_users: set[int] = set()
    awaiting_gaton_search_users: set[int] = set()
    pending_apk_searches: dict[str, dict[str, Any]] = {}
    pending_apk_details: dict[str, dict[str, Any]] = {}
    awaiting_apk_search_users: set[int] = set()
    pending_youtube_searches: dict[str, dict[str, Any]] = {}
    awaiting_youtube_search_users: set[int] = set()
    awaiting_series_selection: dict[int, tuple[str, int, int]] = {}
    pending_ls_state: dict[int, tuple[str, list[WorkspaceEntry]]] = {}
    # Reutiliza el uso global del Workspace al navegar por /ls; evita un os.walk completo por cada carpeta.
    ls_usage_cache: dict[str, Any] = {"checked_at": 0.0, "bytes": 0, "files": 0}
    ls_usage_lock = asyncio.Lock()

    async def _get_ls_workspace_usage() -> tuple[int, int]:
        now = time.monotonic()
        if now - float(ls_usage_cache["checked_at"]) < 15.0:
            return int(ls_usage_cache["bytes"]), int(ls_usage_cache["files"])

        # Evita que varias aperturas simultáneas de /ls repitan el mismo recorrido.
        async with ls_usage_lock:
            # Otra petición pudo actualizar la caché mientras esperábamos el lock.
            now = time.monotonic()
            if now - float(ls_usage_cache["checked_at"]) < 15.0:
                return int(ls_usage_cache["bytes"]), int(ls_usage_cache["files"])

            # No bloquear el event loop mientras se inspecciona el Workspace completo.
            usage = await asyncio.to_thread(get_workspace_usage_bytes, config.workspace_dir)
            ls_usage_cache["bytes"], ls_usage_cache["files"] = usage
            ls_usage_cache["checked_at"] = time.monotonic()
            return usage
    pending_ls_select: dict[int, dict[str, Any]] = {}
    pending_ls_pack_results: dict[str, dict[str, Any]] = {}
    pending_ls_extract: dict[str, dict[str, Any]] = {}
    active_ls_extract_cancels: dict[str, asyncio.Event] = {}
    awaiting_ls_pack_name: set[int] = set()
    awaiting_ls_pack_pwd: set[int] = set()
    awaiting_ls_pack_split: set[int] = set()
    awaiting_ls_extract_pwd: dict[int, str] = {}
    awaiting_ls_search: set[int] = set()
    awaiting_ls_rename: dict[int, str] = {}
    awaiting_ls_mkdir: dict[int, str] = {}
    awaiting_ls_move_mkdir: dict[int, dict[str, Any]] = {}
    ls_capture_cache: dict[int, bool] = {}
    bot_username_cache: dict[str, str] = {"val": ""}

    async def _resolve_bot_username(client_obj: Any) -> str:
        cached = bot_username_cache["val"]
        if cached:
            return cached
        me_obj = getattr(client_obj, "me", None)
        uname = str(getattr(me_obj, "username", "") or "").strip().lstrip("@")
        if not uname and callable(getattr(client_obj, "get_me", None)):
            try:
                me_obj = await client_obj.get_me()
                uname = str(getattr(me_obj, "username", "") or "").strip().lstrip("@")
            except Exception as exc:
                logger.warning("No se pudo obtener username del bot para enlaces inline: %s", exc)
        if uname:
            bot_username_cache["val"] = uname
        return uname

    async def _authorized(msg_or_cb: Message | CallbackQuery | InlineQuery) -> bool:
        user = msg_or_cb.from_user
        if not user:
            return False
        return await db.is_authorized(user.id, config.owner_id)

    async def _load_user_opts(user_id: int) -> CompressionOptions:
        u = await db.get_user(user_id)
        saved = await db.get_default_options(user_id)
        return CompressionOptions.from_saved_dict(
            saved,
            watermark_text=u.watermark_text if u else "",
            watermark_pos=u.watermark_pos if u else "br",
            send_as_document=u.send_as_document if u else False,
        )

    def _user_label(msg: Message) -> str:
        u = msg.from_user
        if not u:
            return "usuario"
        return f"@{u.username}" if u.username else (u.first_name or str(u.id))

    def _clear_user_awaiting_inputs(uid: int) -> bool:
        had_state = (
            uid in awaiting_search_users
            or uid in awaiting_anime_search_users
            or uid in awaiting_gaton_search_users
            or uid in awaiting_apk_search_users
            or uid in awaiting_youtube_search_users
            or (uid in awaiting_series_selection)
        )
        awaiting_search_users.discard(uid)
        awaiting_anime_search_users.discard(uid)
        awaiting_gaton_search_users.discard(uid)
        awaiting_apk_search_users.discard(uid)
        awaiting_youtube_search_users.discard(uid)
        awaiting_series_selection.pop(uid, None)
        if (
            uid in awaiting_ls_pack_name
            or uid in awaiting_ls_pack_pwd
            or uid in awaiting_ls_pack_split
            or uid in awaiting_ls_extract_pwd
            or uid in awaiting_ls_search
            or uid in awaiting_ls_rename
            or uid in awaiting_ls_mkdir
            or uid in awaiting_ls_move_mkdir
        ):
            had_state = True
        awaiting_ls_pack_name.discard(uid)
        awaiting_ls_pack_pwd.discard(uid)
        awaiting_ls_pack_split.discard(uid)
        awaiting_ls_extract_pwd.pop(uid, None)
        awaiting_ls_search.discard(uid)
        awaiting_ls_rename.pop(uid, None)
        awaiting_ls_mkdir.pop(uid, None)
        awaiting_ls_move_mkdir.pop(uid, None)
        try:
            from handlers.books_handlers import awaiting_books_search_users

            if uid in awaiting_books_search_users:
                had_state = True
            awaiting_books_search_users.discard(uid)
        except Exception as exc:
            logger.debug("No se pudo limpiar estado awaiting_books: %s", exc)
        try:
            from handlers.music_handlers import awaiting_lyrics_query_users, awaiting_music_search_users

            if uid in awaiting_music_search_users or uid in awaiting_lyrics_query_users:
                had_state = True
            awaiting_music_search_users.discard(uid)
            awaiting_lyrics_query_users.discard(uid)
        except Exception as exc:
            logger.debug("No se pudo limpiar estado awaiting_music: %s", exc)
        try:
            from handlers.social_handlers import awaiting_social_url_users

            if uid in awaiting_social_url_users:
                had_state = True
            awaiting_social_url_users.discard(uid)
        except Exception as exc:
            logger.debug("No se pudo limpiar estado awaiting_social: %s", exc)
        try:
            from handlers.manga_handlers import awaiting_manga_range_users, awaiting_manga_search_users

            if uid in awaiting_manga_search_users or uid in awaiting_manga_range_users:
                had_state = True
            awaiting_manga_search_users.discard(uid)
            awaiting_manga_range_users.pop(uid, None)
        except Exception as exc:
            logger.debug("No se pudo limpiar estado awaiting_manga: %s", exc)
        try:
            from handlers.pcgames_handlers import awaiting_pcgames_search_users

            if uid in awaiting_pcgames_search_users:
                had_state = True
            awaiting_pcgames_search_users.discard(uid)
        except Exception as exc:
            logger.debug("No se pudo limpiar estado awaiting_pcgames: %s", exc)
        return had_state

    async def _build_home_panel(uid: int) -> tuple[str, InlineKeyboardMarkup]:
        u_rec = await db.get_user(uid)
        is_owner = uid == config.owner_id
        auto_on = bool(u_rec and u_rec.auto_mode)
        active_jobs, pending_jobs = queue_mgr.get_queue_snapshot()
        default_cid = int(getattr(config, "default_output_channel_id", 0) or 0)
        if hasattr(db, "get_effective_output_channel"):
            out_cid, out_title = await db.get_effective_output_channel(
                uid, default_channel_id=default_cid
            )
        else:
            out_cid, out_title = await db.get_output_channel(uid)
        canal_lbl = (out_title or str(out_cid)) if out_cid else "Este chat"
        txt = format_home_card(
            is_owner,
            auto_mode=auto_on,
            active_count=len(active_jobs),
            pending_count=len(pending_jobs),
            concurrency_limit=queue_mgr.concurrency_limit,
            canal_label=canal_lbl,
            session_label=user_session.status_label(),
        )
        kb = build_main_menu_keyboard(is_owner=is_owner, auto_mode=auto_on)
        return txt, kb

    async def _build_settings_panel(uid: int) -> tuple[str, InlineKeyboardMarkup]:
        u_rec = await db.get_user(uid)
        auto_on = bool(u_rec and u_rec.auto_mode)
        send_as_doc = bool(u_rec and getattr(u_rec, "send_as_document", False))
        has_thumb = bool(u_rec and getattr(u_rec, "custom_thumb_file_id", None))
        wm_txt = str(getattr(u_rec, "watermark_text", "") or "") if u_rec else ""
        wm_pos = str(getattr(u_rec, "watermark_pos", "br") or "br") if u_rec else "br"
        raw_user_cid = getattr(u_rec, "output_channel_id", None) if u_rec else None
        has_personal_channel = raw_user_cid is not None and int(raw_user_cid) != 0
        default_cid = int(getattr(config, "default_output_channel_id", 0) or 0)
        if hasattr(db, "get_effective_output_channel"):
            out_cid, out_title = await db.get_effective_output_channel(
                uid, default_channel_id=default_cid
            )
        else:
            out_cid, out_title = await db.get_output_channel(uid)
        canal_lbl = (out_title or str(out_cid)) if out_cid else "Este chat"
        watched = await db.list_watched_channels(user_id=uid)
        ls_cap_on = await _get_ls_capture_mode(uid)
        if hasattr(queue_mgr, "get_global_user_cap"):
            global_cap = int(queue_mgr.get_global_user_cap())
        else:
            global_cap = max(1, min(12, int(getattr(config, "max_user_concurrent_jobs", 1) or 1)))
        has_custom_cap = bool(
            hasattr(queue_mgr, "get_user_max_cap_override")
            and queue_mgr.get_user_max_cap_override(uid) is not None
        )
        user_ceiling = int(queue_mgr.get_user_effective_ceiling(uid)) if hasattr(queue_mgr, "get_user_effective_ceiling") else global_cap
        eff_conc = int(queue_mgr.get_user_effective_concurrency(uid)) if hasattr(queue_mgr, "get_user_effective_concurrency") else user_ceiling
        if hasattr(queue_mgr, "get_user_job_counts"):
            active_jobs, pending_jobs = queue_mgr.get_user_job_counts(uid)
        else:
            act_all, pend_all = queue_mgr.get_queue_snapshot()
            active_jobs = sum(1 for j in act_all if j.user_id == uid)
            pending_jobs = sum(1 for j in pend_all if j.user_id == uid)
        txt = format_user_settings_card(
            auto_mode=auto_on,
            canal_label=canal_lbl,
            has_thumb=has_thumb,
            watermark_text=wm_txt,
            watermark_pos=wm_pos,
            watched_count=len(watched),
            eff_conc=eff_conc,
            user_ceiling=user_ceiling,
            global_user_cap=global_cap,
            has_custom_cap=has_custom_cap,
            active_jobs=active_jobs,
            pending_jobs=pending_jobs,
            send_as_document=send_as_doc,
            ls_capture_mode=ls_cap_on,
            has_personal_channel=has_personal_channel,
        )
        kb = build_user_settings_keyboard(
            auto_mode=auto_on,
            has_thumb=has_thumb,
            has_watermark=bool(wm_txt),
            eff_conc=eff_conc,
            user_ceiling=user_ceiling,
            send_as_document=send_as_doc,
            ls_capture_mode=ls_cap_on,
            has_personal_channel=has_personal_channel,
            watermark_pos=wm_pos,
        )
        return txt, kb

    async def _build_stats_text() -> str:
        st = await db.get_stats()
        saved_pct = (st.total_saved_bytes / st.total_input_bytes * 100.0) if st.total_input_bytes > 0 else 0.0
        return "\n".join(
            [
                "📊 **HYDROCOMPRESS · ESTADÍSTICAS GLOBALES**",
                f"`{DIVIDER}`",
                "🧾 **ACTIVIDAD**",
                f"├ Trabajos completados: `{st.total_jobs}`",
                f"└ Entregas mediante enlace (>2 GB): `{st.total_link_deliveries}`",
                "",
                "💾 **VOLUMEN PROCESADO**",
                f"├ Tamaño original: `{human_size(st.total_input_bytes)}`",
                f"├ Tamaño final: `{human_size(st.total_output_bytes)}`",
                f"└ Espacio ahorrado: `{human_size(st.total_saved_bytes)}` · `{saved_pct:.1f}%`",
                "",
                "ℹ️ _Estadísticas acumuladas del bot._",
            ]
        )

    def _build_queue_text() -> str:
        active, pending = queue_mgr.get_queue_snapshot()
        lines = [
            "📋 **HYDROCOMPRESS · ESTADO DE LA COLA**",
            f"`{DIVIDER}`",
            f"📊 **RESUMEN**",
            f"├ En ejecución: `{len(active)}/{queue_mgr.concurrency_limit}`",
            f"└ En espera: `{len(pending)}`",
        ]
        if active:
            lines.extend(["", "⚙️ **TRABAJOS EN EJECUCIÓN**"])
            for idx, job in enumerate(active, start=1):
                lines.append(
                    f"{idx}. `{safe_code(job.job_id, 16)}` · `{safe_code(job.filename, 42)}`"
                    f"\n   └ Estado: `{safe_code(job.stage or 'Procesando', 42)}`"
                )
        if pending:
            lines.extend(["", "⏳ **TRABAJOS EN ESPERA**"])
            for idx, job in enumerate(pending, start=1):
                lines.append(
                    f"{idx}. `{safe_code(job.job_id, 16)}` · `{safe_code(job.filename, 42)}`"
                )
        if not active and not pending:
            lines.extend(["", "🟢 **COLA LIBRE**", "No hay trabajos activos ni pendientes."])
        lines.extend(["", "💡 _Usa /cancel para cancelar tus propios trabajos._"])
        return "\n".join(lines)

    @app.on_message(filters.command("start"))
    async def cmd_start(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            await message.reply_text("🔒 Bot privado. Pide acceso al administrador con tu ID (`/id`).")
            return
        user = message.from_user
        assert user is not None
        await db.ensure_user_profile(user.id, user.username or "")
        start_parts = (message.text or "").split(maxsplit=1)
        start_payload = start_parts[1].strip() if len(start_parts) > 1 else ""
        if start_payload.startswith("yt_"):
            vid = validate_youtube_video_id(start_payload[3:])
            if vid:
                opts_yt = await _load_user_opts(user.id)
                await _analyze_and_present_url(
                    message,
                    build_youtube_watch_url(vid),
                    user.id,
                    _user_label(message),
                    message.chat.id,
                    opts_yt,
                    hint_meta={
                        "source_site": "youtube",
                        "poster_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                    },
                )
                return
        txt, kb = await _build_home_panel(user.id)
        await safe_reply_text(message, txt, reply_markup=kb)

    @app.on_message(filters.command("help"))
    async def cmd_help(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        is_owner = message.from_user.id == config.owner_id
        parts = (message.text or "").strip().split(maxsplit=1)
        raw_cat = parts[1].strip().lower() if len(parts) > 1 else "main"
        cat_map = {
            "paginas": "sites",
            "páginas": "sites",
            "sitios": "sites",
            "servers": "sites",
            "servidores": "sites",
            "sites": "sites",
            "search": "search",
            "buscadores": "search",
            "files": "files",
            "archivos": "files",
            "settings": "settings",
            "ajustes": "settings",
            "admin": "admin" if is_owner else "main",
            "main": "main",
        }
        cat = cat_map.get(raw_cat, "main")
        await safe_reply_text(
            message,
            format_help_card(cat, is_owner=is_owner),
            reply_markup=build_help_keyboard(cat, is_owner=is_owner),
        )

    @app.on_message(filters.command("id"))
    async def cmd_id(_client: Client, message: Message) -> None:
        uid = message.from_user.id if message.from_user else 0
        await message.reply_text(f"🆔 Tu ID de Telegram es: `{uid}`\n💬 Chat ID: `{message.chat.id}`")

    def _format_catalog_caption(ctx: dict[str, Any], per_page: int = 6) -> str:
        route_type = str(ctx.get("route_type") or "estrenos")
        period = str(ctx.get("period") or "week")
        active_site = str(ctx.get("site") or "compucalitv")
        site_name = "Mega-MKV" if active_site == "mega_mkv" else "CompucaliTV"
        items = list(ctx.get("items") or [])
        page = int(ctx.get("page") or 0)
        cat_labels = {
            "estrenos": "Estrenos Recientes",
            "all": "Estrenos Recientes",
            "movies": "Películas",
            "tvshows": "Series",
            "animes": "Animes",
            "ranking": "Ranking y Tendencias",
        }
        period_labels = {"today": "Hoy", "week": "Semana", "month": "Mes"}
        if route_type == "ranking" and active_site != "mega_mkv":
            header = f"🏆 **Ranking {site_name} ({period_labels.get(period, 'Semana')})**"
        else:
            header = f"🔥 **{site_name} · {cat_labels.get(route_type, 'Estrenos')}**"
        total = len(items)
        total_pages = max(1, (total + per_page - 1) // per_page)
        safe_pg = max(0, min(page, total_pages - 1))
        start = safe_pg * per_page
        slice_items = items[start : start + per_page]
        lines = [header, f"`{DIVIDER}`"]
        if not slice_items:
            lines.append("⚠️ No se encontraron títulos disponibles en esta categoría.")
        else:
            icon_map = {"movies": "🎬", "tvshows": "📺", "animes": "🌸"}
            for idx, it in enumerate(slice_items, start=start + 1):
                icon = icon_map.get(str(getattr(it, "post_type", "movies") or "movies"), "🎬")
                yr = f" ({it.year})" if getattr(it, "year", "") else ""
                rt = f" ⭐{it.rating}" if getattr(it, "rating", "") and str(it.rating) != "0" else ""
                lines.append(f"`{idx}.` {icon} `{safe_code(getattr(it, 'title', 'Título'), 46)}`{yr}{rt}")
            lines.append("\n👇 **Elige un título para ver su ficha completa, idioma y descarga:**")
        return "\n".join(lines)

    async def _present_compucali_catalog(
        target_msg: Message,
        user_id: int,
        user_label: str,
        chat_id: int,
        route_type: str = "estrenos",
        period: str = "week",
        wait_msg: Message | None = None,
        site: str = "compucalitv",
    ) -> None:
        active_site = "mega_mkv" if str(site or "").lower() == "mega_mkv" else "compucalitv"
        if active_site == "mega_mkv" and fetch_mega_mkv_estrenos is None:
            await safe_reply_text(target_msg, "⚠️ El módulo de Mega-MKV no está disponible.")
            return
        if active_site == "compucalitv" and (fetch_compucalitv_estrenos is None or fetch_compucalitv_ranking is None):
            await safe_reply_text(target_msg, "⚠️ El módulo de CompucaliTV no está disponible.")
            return
        if len(pending_catalogs) > 80:
            for old_k in list(pending_catalogs.keys())[:20]:
                pending_catalogs.pop(old_k, None)
        norm_route = "ranking" if (route_type in {"ranking", "top"} and active_site != "mega_mkv") else (
            route_type if route_type in {"movies", "tvshows", "animes"} else "estrenos"
        )
        items: list[Any] = []
        with contextlib.suppress(Exception):
            if active_site == "mega_mkv" and fetch_mega_mkv_estrenos is not None:
                cat_arg = norm_route if norm_route in {"movies", "tvshows", "animes"} else "all"
                items = await fetch_mega_mkv_estrenos(category=cat_arg, page=1)
            elif norm_route == "ranking":
                items = await fetch_compucalitv_ranking(period=period)
            else:
                cat_arg = norm_route if norm_route in {"movies", "tvshows", "animes"} else "all"
                items = await fetch_compucalitv_estrenos(category=cat_arg, page=1)
        catalog_id = secrets.token_hex(4)
        pending_catalogs[catalog_id] = {
            "user_id": user_id,
            "user_label": user_label,
            "chat_id": chat_id,
            "site": active_site,
            "route_type": norm_route,
            "period": period,
            "items": items or [],
            "page": 0,
        }
        caption = _format_catalog_caption(pending_catalogs[catalog_id])
        kb = build_compucali_catalog_keyboard(
            catalog_id,
            items or [],
            norm_route,
            page=0,
            ranking_period=period,
            active_site=active_site,
        )
        poster_url = str(getattr(items[0], "poster_url", "") or "") if items else ""
        if wait_msg is not None:
            if (
                poster_url
                and hasattr(target_msg, "reply_photo")
                and not (getattr(wait_msg, "photo", None) or getattr(wait_msg, "caption", None))
            ):
                await safe_send_photo_card(target_msg, poster_url, caption, reply_markup=kb)
                with contextlib.suppress(Exception):
                    await wait_msg.delete()
            else:
                await safe_edit_panel(wait_msg, caption, reply_markup=kb)
        else:
            await safe_send_photo_card(target_msg, poster_url, caption, reply_markup=kb)

    @app.on_message(filters.command(["estrenos", "novedades"]))
    async def cmd_estrenos(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        raw_arg = parts[1].strip().lower() if len(parts) > 1 else ""
        tokens = raw_arg.split()
        site = "compucalitv"
        filtered_toks: list[str] = []
        for tok in tokens:
            if tok in {"mega", "megamkv", "mega-mkv", "mkv"}:
                site = "mega_mkv"
            else:
                filtered_toks.append(tok)
        cat_tok = " ".join(filtered_toks).strip()
        route = "estrenos"
        if cat_tok in {"pelis", "peliculas", "películas", "movies", "cine"}:
            route = "movies"
        elif cat_tok in {"series", "tv", "tvshows"}:
            route = "tvshows"
        elif cat_tok in {"animes", "anime"}:
            route = "animes"
        site_title = "Mega-MKV" if site == "mega_mkv" else "CompucaliTV"
        wait = await safe_reply_text(message, f"🔥 **Cargando estrenos de {site_title}...**")
        await _present_compucali_catalog(
            message,
            message.from_user.id,
            _user_label(message),
            message.chat.id,
            route_type=route,
            wait_msg=wait,
            site=site,
        )

    @app.on_message(filters.command(["ranking", "top"]))
    async def cmd_ranking(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        raw_arg = parts[1].strip().lower() if len(parts) > 1 else ""
        period = "week"
        if raw_arg in {"hoy", "today", "dia", "día"}:
            period = "today"
        elif raw_arg in {"mes", "month"}:
            period = "month"
        wait = await safe_reply_text(message, "🏆 **Cargando ranking de CompucaliTV...**")
        await _present_compucali_catalog(
            message,
            message.from_user.id,
            _user_label(message),
            message.chat.id,
            route_type="ranking",
            period=period,
            wait_msg=wait,
        )

    @app.on_message(filters.command("stats"))
    async def cmd_stats(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        await safe_reply_text(
            message,
            await _build_stats_text(),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menú", callback_data="menu:home")]]),
        )

    @app.on_message(filters.command("queue"))
    async def cmd_queue(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        await safe_reply_text(
            message,
            _build_queue_text(),
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("🔄 Refrescar", callback_data="menu:queue"),
                        InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
                    ]
                ]
            ),
        )

    @app.on_message(filters.command(["cancel", "cancelar"]))
    async def cmd_cancel(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        had_pending_input = _clear_user_awaiting_inputs(message.from_user.id)
        cnt = await queue_mgr.cancel_user_jobs(message.from_user.id)
        if cnt > 0:
            await message.reply_text(f"🛑 Se han cancelado `{cnt}` de tus trabajos activos o en cola.")
        elif had_pending_input:
            await message.reply_text("❌ Operación cancelada.")
        else:
            await message.reply_text("ℹ️ No tienes ningún trabajo activo o en cola para cancelar.")

    @app.on_message(filters.command("auto"))
    async def cmd_auto(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        u = await db.get_user(message.from_user.id)
        new_val = not (u.auto_mode if u else False)
        await db.set_auto_mode(message.from_user.id, new_val)
        await message.reply_text(
            f"⚡ **Modo Lotes:** `{'ACTIVADO' if new_val else 'DESACTIVADO'}`\n"
            + (
                "Los próximos videos que envíes se encolarán automáticamente con tu preset guardado."
                if new_val
                else "Volveré a mostrarte el menú de opciones antes de cada compresión."
            )
        )

    @app.on_message(filters.command(["ajustes", "misajustes", "config"]))
    async def cmd_ajustes(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        txt, kb = await _build_settings_panel(message.from_user.id)
        await safe_reply_text(message, txt, reply_markup=kb)

    @app.on_message(filters.command("setthumb"))
    async def cmd_setthumb(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        rep = message.reply_to_message
        if not rep or not rep.photo:
            await message.reply_text("Responde con `/setthumb` a una **foto** para usarla como miniatura.")
            return
        await db.set_custom_thumb(message.from_user.id, rep.photo.file_id)
        await message.reply_text("✅ Miniatura personalizada guardada para tus próximos videos.")

    @app.on_message(filters.command("delthumb"))
    async def cmd_delthumb(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        await db.set_custom_thumb(message.from_user.id, None)
        await message.reply_text("🗑️ Miniatura personalizada eliminada (se extraerá automáticamente del video).")

    @app.on_message(filters.command("setwatermark"))
    async def cmd_setwatermark(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        raw = (message.text or "").split(maxsplit=1)
        if len(raw) < 2 or not raw[1].strip():
            await message.reply_text("Uso: `/setwatermark @TuCanal` o `/setwatermark tl @TuCanal` (`tl|tr|bl|br`).")
            return
        body = raw[1].strip()
        parts = body.split(maxsplit=1)
        pos = None
        txt = body
        if len(parts) == 2 and parts[0].lower() in {"tl", "tr", "bl", "br"}:
            pos = parts[0].lower()
            txt = parts[1].strip()
        await db.set_watermark(message.from_user.id, txt, pos=pos)
        await safe_reply_text(message, f"✅ Marca de agua guardada: `{safe_code(txt, 48)}`")

    @app.on_message(filters.command("delwatermark"))
    async def cmd_delwatermark(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        await db.set_watermark(message.from_user.id, "")
        await message.reply_text("🗑️ Marca de agua eliminada.")

    @app.on_message(filters.command("canal"))
    async def cmd_canal(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        in_group = getattr(message.chat, "type", None) in {ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL}

        if len(parts) < 2:
            if in_group:
                arg = "aqui"
            else:
                default_cid = int(getattr(config, "default_output_channel_id", 0) or 0)
                if hasattr(db, "get_effective_output_channel"):
                    cid, ctitle = await db.get_effective_output_channel(
                        message.from_user.id, default_channel_id=default_cid
                    )
                else:
                    cid, ctitle = await db.get_output_channel(message.from_user.id)
                if cid:
                    await safe_reply_text(
                        message,
                        f"📡 Canal/Grupo de salida actual: `{safe_code(ctitle, 48)}` (`{cid}`).\n"
                        "Usa `/canal off` para volver a recibirlos en este chat.",
                    )
                else:
                    await message.reply_text(
                        "Uso:\n"
                        "• Dentro del grupo: envía `/canal` o `/canal aqui`\n"
                        "• Por ID: `/canal -1001234567890` o `/canal @nombre_canal` (el bot debe ser miembro/admin)"
                    )
                return
        else:
            arg = parts[1].strip()

        if arg.lower() in {"off", "0", "none", "quitar"}:
            await db.set_output_channel(message.from_user.id, None)
            await message.reply_text("🔌 Canal de salida desactivado; los resultados llegarán a este chat.")
            return

        try:
            chat = None
            if arg.lower() in {"aqui", "aquí", "here", "este"}:
                if not in_group:
                    await message.reply_text("⚠️ Usa `/canal aqui` dentro del grupo donde quieres recibir los archivos.")
                    return
                chat = await app.get_chat(message.chat.id)
            else:
                # Extraer ID desde enlace tipo https://t.me/c/1234567890/15
                m_link = re.search(r"(?:https?://)?t\.me/c/(\d+)", arg, re.IGNORECASE)
                if m_link:
                    chat = await app.get_chat(int(f"-100{m_link.group(1)}"))
                elif arg.isdigit():
                    # Un entero positivo suele confundir un grupo/canal con ID de usuario o bot (USER_IS_BOT)
                    for cand_id in (int(f"-100{arg}"), -int(arg), int(arg)):
                        try:
                            chat = await app.get_chat(cand_id)
                            break
                        except Exception:
                            continue
                    if chat is None:
                        raise RuntimeError("No se encontró ningún grupo/canal accesible con ese ID numérico.")
                else:
                    target: int | str = int(arg) if arg.lstrip("-").isdigit() else arg
                    chat = await app.get_chat(target)

            ctype = getattr(chat, "type", None)
            is_bot_peer = bool(getattr(chat, "is_bot", False)) or ctype == ChatType.BOT
            if is_bot_peer:
                await safe_reply_text(
                    message,
                    "⚠️ Ese ID o `@usuario` corresponde a otro **bot** (`USER_IS_BOT`). "
                    "Telegram no permite que un bot envíe archivos a otro bot.\n\n"
                    "Para usar tu grupo o canal, envía `/canal aqui` **dentro del grupo** o usa su ID negativo `-100...`.",
                )
                return

            if ctype == ChatType.PRIVATE and chat.id != message.from_user.id:
                await safe_reply_text(
                    message,
                    "⚠️ Solo puedes configurar tu propio chat privado, un **grupo** o un **canal** (no otros usuarios).",
                )
                return

            title = getattr(chat, "title", None) or getattr(chat, "username", None) or str(chat.id)
            await db.set_output_channel(message.from_user.id, chat.id, title)
            await safe_reply_text(
                message,
                f"✅ Resultados configurados para enviarse a **{safe_code(title, 64)}** (`{chat.id}`).",
            )
        except Exception as exc:
            await safe_reply_text(
                message,
                f"⚠️ No pude configurar ese destino (verifica que el bot esté dentro del grupo/canal y tenga permiso de envío): `{safe_code(exc, 160)}`",
            )

    @app.on_message(filters.command("canales"))
    async def cmd_canales(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split()[1:]
        if parts and parts[0].startswith(("http://", "https://")):
            url = parts[0].strip()
            post_action = "compress" if any(p.lower() in {"comp", "compress", "comprimir"} for p in parts[1:]) else "raw"
            max_h = None
            for p in parts[1:]:
                clean = p.lower().rstrip("p")
                if clean.isdigit() and int(clean) in {360, 480, 720, 1080, 1440, 2160}:
                    max_h = int(clean)
            watch_kind = "series" if is_series_watch_url(url) else "live"
            rec = await db.add_watched_channel(
                user_id=message.from_user.id,
                chat_id=message.chat.id,
                channel_url=url,
                post_action=post_action,
                max_height=max_h,
                watch_kind=watch_kind,
            )
            init_note = ""
            if watch_kind == "series" and live_monitor is not None:
                with contextlib.suppress(Exception):
                    _, init_msg = await live_monitor.check_channel_now(rec.id)
                    init_note = f"\n{init_msg}"
            kind_lbl = "📺 **Serie añadida a vigilancia de estrenos:**" if watch_kind == "series" else "📡 **Canal añadido a vigilancia en vivo:**"
            await safe_reply_text(
                message,
                f"{kind_lbl} `{safe_code(rec.channel_url, 120)}`\n"
                f"• **Acción al detectar:** `{'Comprimir' if rec.post_action == 'compress' else 'Leech (tal cual)'}`{init_note}",
                disable_web_page_preview=True,
            )

        channels = await db.list_watched_channels(user_id=message.from_user.id)
        if not channels:
            await message.reply_text(
                "📡 **Canales y Series Seguidos (/canales · /seguir)**\n"
                f"`{DIVIDER}`\n"
                "No sigues ningún canal o serie todavía.\n"
                "• En vivo: `/canales https://twitch.tv/usuario [compress] [720p]`\n"
                "• Series/Anime: `/seguir https://... [compress] [720p]`"
            )
            return

        await safe_reply_text(
            message,
            f"📡 **Canales y Series Seguidos ({len(channels)})**\n`{DIVIDER}`\n"
            "🔴 En vivo · 📺 Serie/Anime — Toca para pausar/activar, cambiar acción o comprobar ahora:",
            reply_markup=build_channels_keyboard(channels),
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command("seguir"))
    async def cmd_seguir(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split()[1:]
        if not parts or not parts[0].startswith(("http://", "https://")):
            channels = await db.list_watched_channels(user_id=message.from_user.id, watch_kind="series")
            if not channels:
                await message.reply_text(
                    "📺 **Seguimiento Automático de Series y Anime (/seguir)**\n"
                    f"`{DIVIDER}`\n"
                    "Envía el enlace de la página de capítulos y te enviaré automáticamente cada estreno nuevo.\n\n"
                    "Uso: `/seguir <url_serie> [compress] [720p]`"
                )
                return
            await safe_reply_text(
                message,
                f"📺 **Series y Animes Seguidos ({len(channels)})**\n`{DIVIDER}`\n"
                "Usa `/seguir <url> [compress] [720p]` para añadir otra o toca abajo para gestionar:",
                reply_markup=build_channels_keyboard(channels),
                disable_web_page_preview=True,
            )
            return

        url = parts[0].strip()
        post_action = "compress" if any(p.lower() in {"comp", "compress", "comprimir"} for p in parts[1:]) else "raw"
        max_h = None
        for p in parts[1:]:
            clean = p.lower().rstrip("p")
            if clean.isdigit() and int(clean) in {360, 480, 720, 1080, 1440, 2160}:
                max_h = int(clean)

        rec = await db.add_watched_channel(
            user_id=message.from_user.id,
            chat_id=message.chat.id,
            channel_url=url,
            post_action=post_action,
            max_height=max_h,
            watch_kind="series",
        )
        init_note = ""
        if live_monitor is not None:
            with contextlib.suppress(Exception):
                _, init_msg = await live_monitor.check_channel_now(rec.id)
                init_note = f"\n{init_msg}"
        await safe_reply_text(
            message,
            f"🔔 **Serie añadida a estrenos automáticos**\n"
            f"`{DIVIDER}`\n"
            f"├ **URL:** `{safe_code(rec.channel_url, 110)}`\n"
            f"└ **Acción:** `{'🎬 Comprimir' if rec.post_action == 'compress' else '⚡ Leech'}`"
            + (f" · `{rec.max_height}p`" if rec.max_height else "")
            + init_note,
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command("mediainfo"))
    async def cmd_mediainfo(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        rep = message.reply_to_message
        media = rep and (rep.video or rep.document or rep.audio or rep.animation)
        if not rep or not media:
            await message.reply_text("Responde con `/mediainfo` a un video o archivo multimedia.")
            return
        wait = await message.reply_text("🔍 **Descargando muestra para analizar MediaInfo...**")
        tmp_dir = config.work_dir / f"mi_{secrets.token_hex(3)}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            fname = getattr(media, "file_name", None) or "media.mp4"
            dl = await app.download_media(rep, file_name=str(tmp_dir / fname))
            info = await probe_media(Path(dl))
            await safe_edit_text(wait, format_mediainfo_report(info, filename=fname))
        except Exception as exc:
            await safe_edit_text(wait, f"❌ Error inspeccionando MediaInfo: `{safe_code(exc, 200)}`")
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp_dir, True)

    async def _open_remux_panel(
        *,
        status_msg: Message,
        job_id: str,
        user_id: int,
        user_label: str,
        chat_id: int,
        filename: str,
        expected_size: int,
        options: CompressionOptions,
        source_message: Message | None = None,
        local_input_path: Path | None = None,
        save_to_server: bool = False,
    ) -> None:
        owns_temp_dir = False
        temp_dir: Path | None = None
        target_path: Path | None = local_input_path if (local_input_path is not None and local_input_path.is_file()) else None
        if target_path is None:
            if source_message is None:
                await safe_edit_text(status_msg, "❌ No se encontró el archivo de origen para inspeccionar.")
                return
            safe_fname = Path(filename or "video.mkv").name or "video.mkv"
            temp_dir = config.work_dir / f"job_{job_id}"
            temp_dir.mkdir(parents=True, exist_ok=True)
            owns_temp_dir = True
            await safe_edit_text(
                status_msg,
                f"🔍 **Descargando `{safe_code(safe_fname, 44)}` para inspeccionar pistas...**",
            )
            dl_dest = temp_dir / safe_fname
            try:
                dl_res = await app.download_media(source_message, file_name=str(dl_dest))
                if not dl_res:
                    raise RuntimeError("Telegram no devolvió ningún archivo.")
                target_path = Path(dl_res)
            except Exception as dl_exc:
                logger.warning("Descarga para /remux falló (%s): %s", safe_fname, dl_exc)
                await asyncio.to_thread(shutil.rmtree, temp_dir, True)
                await safe_edit_text(
                    status_msg,
                    f"❌ No se pudo descargar el archivo para inspeccionar pistas: `{safe_code(dl_exc, 180)}`",
                )
                return

        try:
            info = await probe_media(target_path)
            if not info.video_streams and not info.audio_streams:
                raise RuntimeError("No se detectaron pistas de video ni audio.")
        except Exception as pr_exc:
            logger.warning("ffprobe para /remux falló (%s): %s", target_path.name, pr_exc)
            if owns_temp_dir and temp_dir is not None:
                await asyncio.to_thread(shutil.rmtree, temp_dir, True)
            await safe_edit_text(
                status_msg,
                f"❌ No se pudieron inspeccionar las pistas del archivo: `{safe_code(pr_exc, 180)}`",
            )
            return

        plan = build_default_remux_plan(info)
        # Limitar entradas antiguas en memoria para evitar crecimiento indefinido
        while len(pending_remux) >= 60:
            old_k = next(iter(pending_remux))
            old_ctx = pending_remux.pop(old_k, None)
            if old_ctx and old_ctx.get("owns_temp_dir") and old_ctx.get("temp_dir"):
                await asyncio.to_thread(shutil.rmtree, old_ctx["temp_dir"], True)

        pending_remux[job_id] = {
            "user_id": user_id,
            "user_label": user_label,
            "chat_id": chat_id,
            "source_message": source_message,
            "local_input_path": target_path,
            "owns_temp_dir": owns_temp_dir,
            "temp_dir": temp_dir,
            "filename": filename or target_path.name,
            "expected_size": int(expected_size or info.file_size or 0),
            "options": options,
            "info": info,
            "plan": plan,
            "save_to_server": bool(save_to_server),
        }
        await safe_edit_text(
            status_msg,
            format_remux_summary(info, plan, filename or target_path.name, save_to_server=save_to_server),
            reply_markup=build_remux_keyboard(job_id, info, plan, save_to_server=save_to_server),
        )

    @app.on_message(filters.command("remux"))
    async def cmd_remux(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        rep = message.reply_to_message
        media = rep and (rep.video or rep.document or rep.animation)
        if not rep or not media:
            await message.reply_text(
                "Responde con `/remux` a un video o archivo multimedia para limpiar pistas y cambiar el contenedor sin recodificar."
            )
            return
        fname = getattr(media, "file_name", None) or "video.mkv"
        fsize = int(getattr(media, "file_size", 0) or 0)
        opts_dict = await db.get_default_options(message.from_user.id)
        opts = CompressionOptions.from_dict(opts_dict)
        wait = await message.reply_text("🔍 **Analizando pistas del video...**")
        await _open_remux_panel(
            status_msg=wait,
            job_id=secrets.token_hex(4),
            user_id=message.from_user.id,
            user_label=_user_label(message),
            chat_id=message.chat.id,
            filename=fname,
            expected_size=fsize,
            options=opts,
            source_message=rep,
            save_to_server=False,
        )

    @app.on_message(filters.command("ss"))
    async def cmd_ss(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        rep = message.reply_to_message
        media = rep and (rep.video or rep.document or rep.animation)
        if not rep or not media:
            await message.reply_text("Responde con `/ss` (o `/ss hd`) a un video.")
            return
        hd_mode = "hd" in (message.text or "").lower().split()[1:]
        wait = await message.reply_text("📸 **Generando capturas del video...**")
        tmp_dir = config.work_dir / f"ss_{secrets.token_hex(3)}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            fname = getattr(media, "file_name", None) or "video.mp4"
            dl = Path(await app.download_media(rep, file_name=str(tmp_dir / fname)))
            info = await probe_media(dl)
            if hd_mode:
                frames = await generate_hd_frames(dl, tmp_dir / "hd", info.duration, count=4)
                for i, fr in enumerate(frames, start=1):
                    await message.reply_photo(str(fr), caption=f"🖼️ Captura HD `{i}/{len(frames)}`")
            else:
                grid = await generate_screenshot_grid(dl, tmp_dir / "grid_3x3.jpg", info.duration)
                await message.reply_photo(str(grid), caption=f"🖼️ Cuadrícula 3×3 · `{safe_code(fname, 48)}`")
            await wait.delete()
        except Exception as exc:
            await safe_edit_text(wait, f"❌ Error generando capturas: `{safe_code(exc, 200)}`")
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp_dir, True)

    async def _get_ls_capture_mode(user_id: int) -> bool:
        if user_id in ls_capture_cache:
            return ls_capture_cache[user_id]
        enabled = False
        if hasattr(db, "get_setting"):
            try:
                raw_val = await db.get_setting(f"ls_capture_mode:{user_id}", "0")
                enabled = str(raw_val or "0").strip().lower() in {"1", "true", "on", "si", "sí"}
            except Exception as exc:
                logger.warning("No se pudo leer ls_capture_mode para %s: %s", user_id, exc)
        ls_capture_cache[user_id] = enabled
        return enabled

    async def _set_ls_capture_mode(user_id: int, enabled: bool) -> None:
        ls_capture_cache[user_id] = bool(enabled)
        if hasattr(db, "set_setting"):
            try:
                await db.set_setting(f"ls_capture_mode:{user_id}", "1" if enabled else "0")
            except Exception as exc:
                logger.warning("No se pudo guardar ls_capture_mode para %s: %s", user_id, exc)

    def _get_ls_sel_ctx(user_id: int, rel_path: str = "") -> dict[str, Any]:
        ctx = pending_ls_select.get(user_id)
        if ctx is None:
            ctx = {
                "rel_path": rel_path,
                "page": 0,
                "select_mode": False,
                "selected": set(),
                "fmt": "zip",
                "level": "store",
                "split_mb": 0,
                "name": "",
                "password": "",
                "back_to_ls": False,
                "filter": "all",
                "sort": "name",
                "search": "",
                "move_rels": [],
                "move_dirs": [],
                "page_size": 10,
            }
            pending_ls_select[user_id] = ctx
        return ctx

    def _default_pack_name(rel_path: str, selected_rels: set[str]) -> str:
        if len(selected_rels) == 1:
            only = next(iter(selected_rels))
            return sanitize_archive_stem(Path(only).name, fallback=f"lote_{time.strftime('%Y%m%d_%H%M')}")
        if rel_path:
            return sanitize_archive_stem(Path(rel_path).name, fallback=f"lote_{time.strftime('%Y%m%d_%H%M')}")
        return f"lote_{time.strftime('%Y%m%d_%H%M')}"

    async def _show_ls_pack_config(chat_target: Message, user_id: int, edit: bool = True) -> None:
        ctx = _get_ls_sel_ctx(user_id)
        sel_rels = set(ctx.get("selected") or set())
        if not sel_rels:
            await _show_ls(chat_target, user_id, rel_path=str(ctx.get("rel_path") or ""), edit=edit)
            return
        total_b, total_f = measure_workspace_items(config.workspace_dir, sorted(sel_rels))
        raw_fmt = str(ctx.get("fmt") or "zip").strip().lower()
        fmt = raw_fmt if raw_fmt in {"zip", "7z", "rar"} else "zip"
        ctx["fmt"] = fmt
        lvl = str(ctx.get("level") or "store")
        lvl_lbl = {"store": "Rápido (sin compresión)", "normal": "Normal", "max": "Máximo"}.get(lvl, lvl)
        split_mb = max(0, int(ctx.get("split_mb") or 0))
        split_lbl = format_archive_split_label(split_mb)
        if split_mb > 0 and total_b > 0:
            est_parts = max(1, (total_b + (split_mb * 1024 * 1024) - 1) // (split_mb * 1024 * 1024))
            split_lbl += f" (~{est_parts} parte(s))"
        name_stem = sanitize_archive_stem(
            str(ctx.get("name") or _default_pack_name(str(ctx.get("rel_path") or ""), sel_rels))
        )
        ctx["name"] = name_stem
        preview_name = format_archive_preview_name(name_stem, fmt, split_mb)
        pwd_lbl = "Sí (oculta)" if ctx.get("password") else "Sin clave"
        rar_note = "\n⚠️ *RAR usa el binario oficial de RARLab en `bin/` (Linux x64).*" if fmt == "rar" else ""
        text = (
            f"📦 **Empaquetar archivos (`{fmt.upper()}`)**\n"
            f"`{DIVIDER}`\n"
            f"├ **Seleccionados:** `{len(sel_rels)}` elemento(s) (`{total_f}` archivo(s))\n"
            f"├ **Peso aprox.:** `{human_size(total_b)}`\n"
            f"├ **Archivo salida:** `{safe_code(preview_name, 72)}`\n"
            f"├ **Formato:** `{fmt.upper()}` · **Nivel:** `{lvl_lbl}`\n"
            f"├ **División:** `{split_lbl}`\n"
            f"└ **Contraseña:** `{pwd_lbl}`{rar_note}"
        )
        kb = build_ls_pack_config_keyboard(
            fmt,
            lvl,
            bool(ctx.get("password")),
            split_mb=split_mb,
            back_to_ls=bool(ctx.get("back_to_ls")),
        )
        if edit:
            with contextlib.suppress(Exception):
                await safe_edit_text(chat_target, text, reply_markup=kb)
        else:
            await safe_reply_text(chat_target, text, reply_markup=kb)

    def _register_extract_ctx(user_id: int, archive_path: Path, *, send_after: bool = False) -> str:
        if len(pending_ls_extract) > 80:
            for old_k in list(pending_ls_extract.keys())[:20]:
                pending_ls_extract.pop(old_k, None)
        tok = secrets.token_hex(4)
        ws_res = config.workspace_dir.resolve()
        rel_p = archive_path.resolve().relative_to(ws_res).as_posix()
        pending_ls_extract[tok] = {
            "owner_id": user_id,
            "rel_path": rel_p,
            "archive_name": archive_path.name,
            "send_after": bool(send_after),
        }
        return tok

    async def _execute_extract_flow(
        chat_target: Message,
        user_id: int,
        archive_path: Path,
        *,
        password: str | None = None,
        send_after: bool = False,
        edit: bool = True,
        tok: str | None = None,
        confirmed_low_disk: bool = False,
    ) -> None:
        ext_tok = tok or _register_extract_ctx(user_id, archive_path, send_after=send_after)
        auto_unlocked = False
        if password is None:
            probe = await probe_archive_status(archive_path, config.bin_dir)
            if probe.status == "needs_password":
                cand_pws = collect_candidate_archive_passwords(archive_path)
                if cand_pws:
                    probe_wait = f"🔑 **Archivo protegido (`{safe_code(archive_path.name, 40)}`), probando claves conocidas...**"
                    if edit:
                        await safe_edit_text(chat_target, probe_wait)
                    else:
                        chat_target = await safe_reply_text(chat_target, probe_wait)
                        edit = True
                    for cand_pw in cand_pws:
                        cand_probe = await probe_archive_status(
                            archive_path,
                            config.bin_dir,
                            password=cand_pw,
                            timeout_sec=15.0,
                        )
                        if cand_probe.status == "ok":
                            password = cand_pw
                            auto_unlocked = True
                            break
                        if cand_probe.status in {"missing_volume", "corrupt", "html"}:
                            probe = cand_probe
                            break
            if password is None and probe.status == "needs_password":
                awaiting_ls_extract_pwd[user_id] = ext_tok
                msg_pwd = (
                    f"🔐 **Este archivo requiere contraseña**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Archivo:** `{safe_code(archive_path.name, 68)}`\n"
                    f"└ Envía la **contraseña** ahora (borraré tu mensaje por seguridad) o escribe `cancelar`."
                )
                kb_pwd = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:")]]
                )
                if edit:
                    await safe_edit_text(chat_target, msg_pwd, reply_markup=kb_pwd)
                else:
                    await safe_reply_text(chat_target, msg_pwd, reply_markup=kb_pwd)
                return
            if probe.status == "missing_volume":
                err_txt = f"⚠️ **Falta una parte del archivo multiparte**\n`{safe_code(probe.detail, 220)}`"
                if edit:
                    await safe_edit_text(chat_target, err_txt)
                else:
                    await safe_reply_text(chat_target, err_txt)
                return
            if probe.status in {"corrupt", "html"}:
                err_txt = f"❌ **No se puede descomprimir `{safe_code(archive_path.name, 48)}`**\n`{safe_code(probe.detail, 220)}`"
                if edit:
                    await safe_edit_text(chat_target, err_txt)
                else:
                    await safe_reply_text(chat_target, err_txt)
                return

        dest = unique_workspace_path(archive_path.parent, sanitize_archive_stem(archive_path.stem, fallback="extraido"))
        ld_info = await inspect_multipart_archive(archive_path, config.bin_dir, password=password)
        if ld_info.headers_encrypted and not ld_info.size_known and password is None:
            awaiting_ls_extract_pwd[user_id] = ext_tok
            msg_pwd = (
                f"🔐 **Cabeceras cifradas — se requiere contraseña**\n"
                f"`{DIVIDER}`\n"
                f"├ **Archivo:** `{safe_code(archive_path.name, 68)}`\n"
                f"└ Envía la **contraseña** ahora para calcular el tamaño descomprimido o escribe `cancelar`."
            )
            kb_pwd = InlineKeyboardMarkup([[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:")]])
            if edit:
                await safe_edit_text(chat_target, msg_pwd, reply_markup=kb_pwd)
            else:
                await safe_reply_text(chat_target, msg_pwd, reply_markup=kb_pwd)
            return

        free_now = int(shutil.disk_usage(archive_path.parent).free)
        ld_plan = plan_extraction_space(ld_info, free_now)
        if ld_plan.mode == "missing_parts":
            err_txt = f"⚠️ **Faltan partes del archivo**\n`{safe_code(ld_plan.message, 260)}`"
            if edit:
                await safe_edit_text(chat_target, err_txt)
            else:
                await safe_reply_text(chat_target, err_txt)
            return
        if ld_plan.mode == "insufficient":
            err_txt = f"💽 **Espacio insuficiente para extraer**\n`{safe_code(ld_plan.message, 280)}`"
            if edit:
                await safe_edit_text(
                    chat_target,
                    err_txt,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:")]]),
                )
            else:
                await safe_reply_text(
                    chat_target,
                    err_txt,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:")]]),
                )
            return
        if ld_plan.mode == "low_disk_rar" and not confirmed_low_disk:
            if ext_tok in pending_ls_extract:
                pending_ls_extract[ext_tok]["ld_password"] = password
                pending_ls_extract[ext_tok]["send_after"] = bool(send_after)
            kb_ld = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ Confirmar y extraer (borrando partes)", callback_data=f"chatarc:ldok:{ext_tok}"),
                    ],
                    [
                        InlineKeyboardButton("❌ Cancelar", callback_data=f"chatarc:ldcancel:{ext_tok}"),
                    ],
                ]
            )
            confirm_txt = format_low_disk_confirm_text(ld_info, ld_plan)
            if edit:
                await safe_edit_text(chat_target, confirm_txt, reply_markup=kb_ld)
            else:
                await safe_reply_text(chat_target, confirm_txt, reply_markup=kb_ld)
            return

        if ld_plan.mode == "low_disk_rar" and confirmed_low_disk:
            cancel_ev = asyncio.Event()
            active_ls_extract_cancels[ext_tok] = cancel_ev
            cancel_kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Cancelar extracción", callback_data=f"chatarc:ldstop:{ext_tok}")]]
            )
            start_txt = (
                f"🗜️ **Extrayendo RAR con poco disco...**\n"
                f"├ **Archivo:** `{safe_code(ld_info.archive_path.name, 56)}` ({len(ld_info.parts)} partes)\n"
                f"└ Preparando `unrar x -vp`..."
            )
            if edit:
                await safe_edit_text(chat_target, start_txt, reply_markup=cancel_kb)
            else:
                chat_target = await safe_reply_text(chat_target, start_txt, reply_markup=cancel_kb)

            async def _on_ld_progress(prog: LowDiskExtractProgress) -> None:
                prog_txt = (
                    f"🗜️ **Extrayendo RAR con poco disco ({prog.percent}%)**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Parte actual:** `{prog.current_part_index}/{prog.total_parts}` (`{safe_code(prog.current_part_name, 42)}`)\n"
                    f"├ **Partes eliminadas:** `{len(prog.deleted_parts)}`\n"
                    f"├ **Extraído:** `{human_size(prog.extracted_bytes)}`\n"
                    f"└ **Disco libre:** `{human_size(prog.free_bytes)}`"
                )
                await safe_edit_text(chat_target, prog_txt, reply_markup=cancel_kb)

            try:
                ld_res = await extract_rar_volumes_low_disk(
                    ld_info,
                    dest,
                    config.bin_dir,
                    password=password,
                    cancel_event=cancel_ev,
                    on_progress=_on_ld_progress,
                )
                extracted = ld_res.extracted_files
            except LowDiskExtractError as ld_exc:
                err_body = format_low_disk_error_report(ld_exc)
                await safe_edit_text(
                    chat_target,
                    f"⚠️ **Extracción con poco disco detenida**\n`{safe_code(err_body, 600)}`",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:")]]),
                )
                return
            finally:
                active_ls_extract_cancels.pop(ext_tok, None)
        else:
            wait_txt = f"🗜️ **Descomprimiendo `{safe_code(archive_path.name, 48)}`...**"
            if edit:
                await safe_edit_text(chat_target, wait_txt)
            else:
                chat_target = await safe_reply_text(chat_target, wait_txt)
            try:
                extracted = await extract_archive(
                    archive_path,
                    dest,
                    config.bin_dir,
                    password=password,
                    max_extract_gb=config.max_extract_gb,
                )
            except Exception as exc:
                err_msg = str(exc)
                low_e = err_msg.lower()
                if "contraseña" in low_e or "password" in low_e:
                    awaiting_ls_extract_pwd[user_id] = ext_tok
                    msg_retry = (
                        f"🔐 **Contraseña requerida o incorrecta**\n"
                        f"`{DIVIDER}`\n"
                        f"├ **Archivo:** `{safe_code(archive_path.name, 68)}`\n"
                        f"└ Envía la contraseña correcta (borraré tu mensaje) o escribe `cancelar`."
                    )
                    await safe_edit_text(
                        chat_target,
                        msg_retry,
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:")]]),
                    )
                    return
                await safe_edit_text(
                    chat_target,
                    f"❌ **Error descomprimiendo `{safe_code(archive_path.name, 48)}`:**\n`{safe_code(err_msg, 240)}`",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:")]]),
                )
                return

        awaiting_ls_extract_pwd.pop(user_id, None)
        total_ext_bytes = 0
        for p in extracted:
            with contextlib.suppress(OSError):
                total_ext_bytes += p.stat().st_size
            register_workspace_ttl(config.workspace_dir, config.data_dir, p)
        if dest.is_dir():
            register_workspace_ttl(config.workspace_dir, config.data_dir, dest)

        queued_cnt = 0
        skip_reason = ""
        if send_after:
            max_tg_bytes = int(getattr(config, "max_telegram_upload_bytes", 0) or (2000 * 1024 * 1024))
            if not extracted:
                skip_reason = "El archivo no contenía ficheros."
            elif len(extracted) > 15:
                skip_reason = f"Se extrajeron {len(extracted)} archivos (>15); quedan en `/ls` para que elijas o los empaquetes."
            else:
                opts = await _load_user_opts(user_id)
                for p in extracted:
                    p_sz = p.stat().st_size if p.is_file() else 0
                    if p_sz <= 0 or p_sz > max_tg_bytes:
                        skip_reason = "Uno o más archivos superan el límite de envío de Telegram; quedan guardados en `/ls`."
                        continue
                    job_id = secrets.token_hex(4)
                    st_msg = await safe_reply_text(chat_target, f"⏳ Encolando `{safe_code(p.name, 40)}`...")
                    await queue_mgr.enqueue(
                        CompressionJob(
                            job_id=job_id,
                            user_id=user_id,
                            user_label=str(user_id),
                            chat_id=chat_target.chat.id,
                            status_message=st_msg,
                            filename=p.name,
                            options=opts,
                            local_input_path=p,
                            expected_size=p_sz,
                            action_kind="leech",
                        )
                    )
                    queued_cnt += 1

        extra_line = ""
        if auto_unlocked:
            extra_line += "\n├ **Desbloqueo automático:** `Sí`"
        if send_after:
            if queued_cnt > 0:
                extra_line += f"\n├ **Envío a Telegram:** `{queued_cnt}` archivo(s) en cola"
            if skip_reason:
                extra_line += f"\n├ **Nota:** {skip_reason}"
        dest_rel = dest.resolve().relative_to(config.workspace_dir.resolve()).as_posix()
        open_dest_cb = f"ls:open:{dest_rel}"
        if len(open_dest_cb.encode("utf-8")) > 64:
            open_dest_cb = "ls:open:"
        await safe_edit_text(
            chat_target,
            f"✅ **Archivo descomprimido en `/ls`**\n"
            f"`{DIVIDER}`\n"
            f"├ **Carpeta:** `{safe_code(dest.name, 64)}`\n"
            f"├ **Extraídos:** `{len(extracted)}` archivo(s) (`{human_size(total_ext_bytes)}`){extra_line}\n"
            f"└ Usa `/ls` para explorarlos, comprimirlos o enviarlos.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("📂 Abrir carpeta", callback_data=open_dest_cb),
                        InlineKeyboardButton("📁 Ir a /ls", callback_data="ls:open:"),
                    ]
                ]
            ),
        )

    async def _show_ls(
        chat_target: Message,
        user_id: int,
        rel_path: str = "",
        edit: bool = False,
        *,
        reset_page: bool = False,
        status_banner: str = "",
    ) -> None:
        all_entries = list_workspace_dir(config.workspace_dir, rel_path, data_dir=config.data_dir)
        ctx = _get_ls_sel_ctx(user_id, rel_path)
        if ctx.get("rel_path") != rel_path:
            ctx["rel_path"] = rel_path
            ctx["page"] = 0
            ctx["selected"] = set()
            ctx["search"] = ""
            ctx["move_rels"] = []
            ctx["move_dirs"] = []
        elif reset_page:
            ctx["page"] = 0

        active_filter = str(ctx.get("filter") or "all")
        sort_by = str(ctx.get("sort") or "name")
        search_q = str(ctx.get("search") or "").strip()
        entries = filter_workspace_entries(
            all_entries,
            active_filter,
            search_query=search_q,
            sort_by=sort_by,
        )
        pending_ls_state[user_id] = (rel_path, entries)

        valid_rels = {e.rel_path for e in all_entries}
        ctx["selected"] = {r for r in (ctx.get("selected") or set()) if r in valid_rels}
        capture_on = await _get_ls_capture_mode(user_id)
        select_mode = bool(ctx.get("select_mode"))
        selected_rels: set[str] = ctx["selected"]
        eff_size = max(1, int(ctx.get("page_size") or 10))
        total_pages = max(1, (len(entries) + eff_size - 1) // eff_size)
        cur_page = max(0, min(int(ctx.get("page") or 0), total_pages - 1))
        ctx["page"] = cur_page

        total_dir_bytes = sum(int(e.size or 0) for e in all_entries if not e.is_dir)
        ws_total_bytes, ws_total_files = await _get_ls_workspace_usage()
        pinned_cnt = sum(1 for e in all_entries if getattr(e, "is_pinned", False))
        disk_line = ""
        try:
            snap = compute_bot_disk_snapshot(
                config,
                config.workspace_dir,
                workspace_bytes=ws_total_bytes,
            )
            bar = format_disk_usage_bar(int(snap["used_bytes"]), int(snap["total_bytes"]), width=10)
            if snap["is_manual"]:
                cap_note = " (tope host)" if snap["capped_by_host"] else ""
                disk_line = (
                    f"├ **Disco (límite bot):** `{bar}` · "
                    f"Usado: `{human_size(snap['used_bytes'])} / {human_size(snap['total_bytes'])}` · "
                    f"Libre: `{human_size(snap['free_bytes'])}{cap_note}`\n"
                )
            else:
                disk_line = f"├ **Disco:** `{bar}` · Libre: `{human_size(snap['free_bytes'])}`\n"
        except OSError as exc:
            logger.warning("No se pudo consultar espacio libre en disco para /ls: %s", exc)

        loc = f"/{rel_path}" if rel_path else "/"
        cap_txt = "🟢 ACTIVADA · todo se guarda aquí" if capture_on else "⚪ DESACTIVADA · solo no-videos"
        flt_labels = {"all": "Todo", "video": "Videos", "archive": "Archivos", "dir": "Carpetas", "other": "Otros"}
        sort_labels = {"name": "Nombre ↑", "size": "Tamaño ↓", "date": "Fecha ↓"}

        extra_sel = ""
        if select_mode:
            sel_b, sel_f = measure_workspace_items(config.workspace_dir, sorted(selected_rels))
            extra_sel = (
                "\n\n🟦 **SELECCIÓN ACTIVA**\n"
                f"├ Marcados: `{len(selected_rels)}` elemento(s)\n"
                f"└ Contenido: `{sel_f}` archivo(s) · `{human_size(sel_b)}`"
            )

        start_idx = cur_page * eff_size
        end_idx = min(len(entries), start_idx + eff_size)
        list_lines: list[str] = []
        for idx in range(start_idx, end_idx):
            e = entries[idx]
            icon = "📁" if e.is_dir else ("🗜️" if e.is_archive else ("🎬" if e.is_video else "📄"))
            pin_s = "📌 " if getattr(e, "is_pinned", False) else ""
            if e.is_dir:
                detail_s = "Carpeta"
            else:
                rem_sec = int(getattr(e, "ttl_remaining_sec", 0) or 0)
                ttl_s = f" · ⏳ {max(1, (rem_sec + 3599) // 3600)}h" if (rem_sec > 0 and not e.is_pinned) else ""
                detail_s = f"{human_size(e.size)}{ttl_s}"
            list_lines.append(f"`{idx + 1:02d}` {pin_s}{icon} **{safe_code(e.name, 42)}**\n    `{detail_s}`")

        if not entries:
            if search_q or active_filter != "all":
                list_block = "\n\n🔎 **Sin resultados**\n_No hay coincidencias con el filtro o la búsqueda actual._"
            else:
                list_block = "\n\n📂 **Esta carpeta está vacía**\n_Los archivos y subcarpetas aparecerán aquí cuando estén disponibles._"
        else:
            list_block = "\n\n📂 **CONTENIDO**\n" + "\n".join(list_lines)

        banner_block = f"{status_banner}\n`{DIVIDER}`\n" if status_banner else ""
        storage_block = (
            f"💾 **ALMACENAMIENTO DEL WORKSPACE**\n"
            f"├ Total: `{human_size(ws_total_bytes)}` · `{ws_total_files}` archivo(s)\n"
            f"└ En esta carpeta: `{human_size(total_dir_bytes)}`"
        )
        if disk_line:
            storage_block += "\n" + disk_line.rstrip("\n").replace("├ **Disco (límite bot):**", "📊 **Disco del bot:**").replace("├ **Disco:**", "📊 **Disco:**")
        meta_bits = [
            f"Vista: `{flt_labels.get(active_filter, active_filter)}`",
            f"Orden: `{sort_labels.get(sort_by, sort_by)}`",
        ]
        if search_q:
            meta_bits.append(f"Búsqueda: `{safe_code(search_q, 24)}`")
        text = (
            f"{banner_block}"
            f"📁 **WORKSPACE EXPLORER**  ·  `/ls`\n"
            f"`{DIVIDER}`\n"
            f"📍 **UBICACIÓN ACTUAL**\n"
            f"`{safe_code(loc, 100)}`\n"
            f"├ Elementos visibles: `{len(entries)}` / `{len(all_entries)}`\n"
            f"└ Fijados en esta carpeta: `{pinned_cnt}`\n\n"
            f"{storage_block}\n\n"
            f"⚙️ **PREFERENCIAS**\n"
            f"├ {' · '.join(meta_bits)}\n"
            f"├ Captura: `{cap_txt}`\n"
            f"└ Auto-borrado: `48 horas` · 📌 protege los fijados"
            f"{extra_sel}"
            f"{list_block}"
        )
        kb = build_ls_keyboard(
            entries,
            rel_path,
            capture_mode=capture_on,
            select_mode=select_mode,
            selected_rels=selected_rels,
            page=cur_page,
            page_size=eff_size,
            active_filter=active_filter,
            sort_by=sort_by,
            search_query=search_q,
        )
        if edit:
            try:
                await safe_edit_text(chat_target, text, reply_markup=kb)
            except Exception as exc:
                logger.warning("No se pudo editar vista de /ls: %s", exc)
        else:
            await safe_reply_text(chat_target, text, reply_markup=kb)

    @app.on_message(filters.command("ls"))
    async def cmd_ls(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        rel = parts[1].strip() if len(parts) > 1 else ""
        try:
            await _show_ls(message, message.from_user.id, rel_path=rel, edit=False, reset_page=True)
        except PermissionError as exc:
            await safe_reply_text(message, f"⛔ {safe_code(exc, 180)}")

    @app.on_message(filters.command("lsmodo"))
    async def cmd_lsmodo(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        uid = message.from_user.id
        parts = (message.text or "").split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in {"on", "1", "si", "sí", "activar", "todo"}:
            new_state = True
        elif arg in {"off", "0", "no", "desactivar", "salir"}:
            new_state = False
        else:
            new_state = not (await _get_ls_capture_mode(uid))
        await _set_ls_capture_mode(uid, new_state)
        if new_state:
            await safe_reply_text(
                message,
                "📥 **Modo Captura `/ls` ACTIVADO**\n"
                f"`{DIVIDER}`\n"
                "Todo lo que envíes ahora (incluidos **videos**, animaciones y `.zip/.rar/.7z` sin auto-extraer) "
                "se guardará directo en `/ls`.\n"
                "Usa `/lsmodo` otra vez o el botón en `/ls` para volver al modo normal.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:"), InlineKeyboardButton("⏹ Desactivar", callback_data="ls:capmode")]]
                ),
            )
        else:
            await safe_reply_text(
                message,
                "📤 **Modo Captura `/ls` DESACTIVADO**\n"
                "Vuelves al comportamiento normal: documentos no-video se guardan en `/ls` y los videos abren el menú de compresión.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:")]]
                ),
            )

    @app.on_message(filters.command(["pack", "zip", "rar", "7z"]))
    async def cmd_pack(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        uid = message.from_user.id
        parts = (message.text or "").split(maxsplit=1)
        cmd_word = (parts[0].lstrip("/").split("@")[0]).lower() if parts else "pack"
        arg = parts[1].strip() if len(parts) > 1 else ""
        pref_fmt = cmd_word if cmd_word in {"zip", "7z", "rar"} else "zip"

        target_file: Path | None = None
        if arg:
            try:
                cand = resolve_workspace_path(config.workspace_dir, arg)
                if cand.exists():
                    target_file = cand
            except PermissionError as exc:
                await safe_reply_text(message, f"⛔ {safe_code(exc, 180)}")
                return

        if target_file is None and message.reply_to_message:
            rep = message.reply_to_message
            rep_media = rep.document or rep.video or rep.animation
            if rep_media:
                rfname = getattr(rep_media, "file_name", None) or "archivo.bin"
                wait = await safe_reply_text(message, f"📥 **Preparando `{safe_code(rfname, 42)}` para empaquetar...**")
                dest_file = unique_workspace_path(config.workspace_dir, rfname)
                dl_res = await app.download_media(rep, file_name=str(dest_file))
                if not dl_res or not dest_file.exists():
                    await safe_edit_text(wait, f"❌ No se pudo descargar `{safe_code(rfname, 42)}` desde Telegram.")
                    return
                register_workspace_ttl(config.workspace_dir, config.data_dir, dest_file)
                rel_f = dest_file.resolve().relative_to(config.workspace_dir.resolve()).as_posix()
                ctx_sel = _get_ls_sel_ctx(uid, str(Path(rel_f).parent) if "/" in rel_f else "")
                ctx_sel["select_mode"] = True
                ctx_sel["selected"] = {rel_f}
                ctx_sel["fmt"] = pref_fmt
                ctx_sel["name"] = sanitize_archive_stem(dest_file.name)
                ctx_sel["back_to_ls"] = True
                await _show_ls_pack_config(wait, uid, edit=True)
                return

        if target_file is None:
            await safe_reply_text(
                message,
                "📦 **Uso:**\n"
                "├ Responde a un archivo/video enviado al chat con `/pack` (o `/rar`, `/7z`, `/zip`)\n"
                "└ O indica una ruta de `/ls`: `/pack <ruta_en_ls>`",
            )
            return

        ws_res = config.workspace_dir.resolve()
        if target_file.resolve() == ws_res:
            await safe_reply_text(message, "⚠️ Indica una carpeta o archivo específico dentro de `/ls`.")
            return
        rel_t = target_file.resolve().relative_to(ws_res).as_posix()
        parent_rel = Path(rel_t).parent.as_posix()
        ctx_sel = _get_ls_sel_ctx(uid, "" if parent_rel == "." else parent_rel)
        ctx_sel["rel_path"] = "" if parent_rel == "." else parent_rel
        ctx_sel["select_mode"] = True
        ctx_sel["selected"] = {rel_t}
        ctx_sel["fmt"] = pref_fmt
        ctx_sel["name"] = sanitize_archive_stem(target_file.name)
        ctx_sel["back_to_ls"] = True
        await _show_ls_pack_config(message, uid, edit=False)

    @app.on_message(filters.command(["unzip", "extract"]))
    async def cmd_extract(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        uid = message.from_user.id
        parts = (message.text or "").split(maxsplit=2)
        arg = parts[1].strip() if len(parts) > 1 else ""
        password = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None

        rep = message.reply_to_message
        rep_doc = rep.document if rep else None
        if rep_doc and not arg.startswith(("http://", "https://")):
            existing_ws = False
            if arg:
                with contextlib.suppress(PermissionError):
                    existing_ws = resolve_workspace_path(config.workspace_dir, arg).is_file()
            if not existing_ws:
                # Si responde a un documento y pasó un texto que no es ruta en /ls, tomarlo como contraseña
                if arg and password is None:
                    password = arg
                rfname = getattr(rep_doc, "file_name", None) or "archivo.zip"
                wait = await safe_reply_text(message, f"📥 **Descargando `{safe_code(rfname, 42)}` en `/ls`...**")
                dest_arc = unique_workspace_path(config.workspace_dir, rfname)
                dl_res = await app.download_media(rep, file_name=str(dest_arc))
                if not dl_res or not dest_arc.exists():
                    await safe_edit_text(wait, f"❌ No se pudo descargar `{safe_code(rfname, 42)}` desde Telegram.")
                    return
                register_workspace_ttl(config.workspace_dir, config.data_dir, dest_arc)
                await _execute_extract_flow(wait, uid, dest_arc, password=password, edit=True)
                return

        if not arg:
            await message.reply_text(
                "Uso: `/unzip <ruta_en_ls | url_zip_rar_7z> [contraseña]`\n"
                "También puedes responder a un `.zip`, `.rar` o `.7z` en el chat con `/unzip [contraseña]`.\n"
                f"*(Límite de extracción configurado: `{config.max_extract_gb:.1f} GB`)*"
            )
            return
        wait = await message.reply_text("🗜️ **Preparando extracción...**")
        tmp_dl = config.work_dir / f"ext_{secrets.token_hex(3)}"
        try:
            if arg.startswith(("http://", "https://")):
                cancel_ev = asyncio.Event()
                dl_path = await download_from_url(arg, tmp_dl, config.bin_dir, cancel_ev)
                archive_path = unique_workspace_path(config.workspace_dir, dl_path.name)
                shutil.move(str(dl_path), str(archive_path))
                register_workspace_ttl(config.workspace_dir, config.data_dir, archive_path)
            else:
                archive_path = resolve_workspace_path(config.workspace_dir, arg)
            if not archive_path.is_file():
                await safe_edit_text(wait, "⚠️ Archivo no encontrado en `/ls`.")
                return
            await _execute_extract_flow(wait, uid, archive_path, password=password, edit=True)
        except Exception as exc:
            await safe_edit_text(wait, f"❌ Error extrayendo archivo: `{safe_code(exc, 240)}`")
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp_dl, True)

    @app.on_message(filters.command("leech"))
    async def cmd_leech(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text("Uso: `/leech <url>`")
            return
        url = parts[1].strip()
        if is_magnet_link(url) or is_torrent_url(url):
            await message.reply_text(f"🚫 {TORRENT_DISABLED_MSG}")
            return
        opts = await _load_user_opts(message.from_user.id)
        host = identify_file_host(url)
        if host in {"mega", "gofile"}:
            try:
                folder = await expand_host_folder(url, config.bin_dir)
            except HostLinkError as exc:
                await safe_reply_text(message, f"⚠️ {safe_code(exc, 240)}")
                return
            except Exception:
                folder = None
            if folder and len(folder.items) > 1:
                wait_fld = await message.reply_text("📂 **Carpeta detectada; cargando selección...**")
                await _present_host_folder(
                    wait_fld,
                    message.from_user.id,
                    _user_label(message),
                    message.chat.id,
                    opts,
                    url,
                    folder,
                )
                return
            if folder and len(folder.items) == 1:
                only = folder.items[0]
                url = only.url
                url_fname = only.name
                is_doc_url = is_non_video_file(only.name, only.url)
                preserve = True
            else:
                is_doc_url = is_non_video_file("", url)
                url_fname = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]).strip() if is_doc_url else ""
                preserve = False
        else:
            is_doc_url = is_non_video_file("", url)
            url_fname = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]).strip() if is_doc_url else ""
            preserve = False
        apk_poster = ""
        apk_meta: dict[str, Any] = {}
        if is_apk_store_url(url) and fetch_apk_app_details is not None:
            is_doc_url = True
            preserve = True
            with contextlib.suppress(Exception):
                apk_det = await fetch_apk_app_details(url)
                if apk_det is not None:
                    url_fname = build_apk_filename(
                        apk_det.title,
                        version=apk_det.version,
                        package_id=apk_det.package_id,
                        package_type=apk_det.package_type,
                    )
                    apk_poster = apk_det.icon_url or ""
                    apk_meta = {
                        "title": apk_det.title or url_fname,
                        "rating": apk_det.rating or "",
                        "overview": apk_det.overview or "",
                        "source_site": apk_det.store or "",
                        "apk_package": apk_det.package_id or "",
                        "apk_version": apk_det.version or "",
                        "apk_format": apk_det.package_type or "APK",
                        "apk_store": apk_det.store or "",
                        "apk_developer": apk_det.developer or "",
                        "apk_android_req": apk_det.android_req or "",
                        "apk_size_text": apk_det.size_text or "",
                    }
        if is_doc_url:
            opts.send_as_document = True
        job_id = secrets.token_hex(4)
        status_msg = await message.reply_text(f"⏳ **Encolando Leech (`{job_id}`)...**")
        job = CompressionJob(
            job_id=job_id,
            user_id=message.from_user.id,
            user_label=_user_label(message),
            chat_id=message.chat.id,
            status_message=status_msg,
            filename=url_fname or "descarga_leech.mp4",
            preserve_filename=preserve,
            options=opts,
            source_url=url,
            action_kind="leech",
            dedup_key=make_canonical_item_key(url),
            poster_url=apk_poster,
            media_meta=apk_meta,
        )
        pos = await queue_mgr.enqueue(job)
        await status_msg.edit_text(f"📥 **Leech en cola (`#{pos}`)** · Trabajo `{job_id}`")

    async def _present_video_menu(message: Message, media: Any, fname: str, fsize: int) -> None:
        assert message.from_user is not None
        opts = await _load_user_opts(message.from_user.id)
        u = await db.get_user(message.from_user.id)

        if u and u.auto_mode:
            job_id = secrets.token_hex(4)
            st_msg = await safe_reply_text(message, f"⚡ **Modo Lotes:** encolando `{safe_code(fname, 40)}`...")
            job = CompressionJob(
                job_id=job_id,
                user_id=message.from_user.id,
                user_label=_user_label(message),
                chat_id=message.chat.id,
                status_message=st_msg,
                filename=fname,
                options=opts,
                source_message=message,
                expected_size=fsize,
                action_kind="compress",
            )
            pos = await queue_mgr.enqueue(job)
            await safe_edit_text(
                st_msg,
                f"⚡ **Encolado en Modo Lotes (`#{pos}`)**\n• `{safe_code(fname, 44)}` (`{human_size(fsize)}`)\n• Preset: `{opts.summary_tag()}`",
            )
            return

        job_id = secrets.token_hex(4)
        pending_compress[job_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "source_message": message,
            "local_input_path": None,
            "filename": fname,
            "expected_size": fsize,
            "options": opts,
            "save_to_server": False,
        }
        await safe_reply_text(
            message,
            f"🎛️ **Opciones de Compresión**\n"
            f"`{DIVIDER}`\n"
            f"├ **Archivo:** `{safe_code(fname, 48)}`\n"
            f"├ **Tamaño:** `{human_size(fsize)}`\n"
            f"└ **Config:** `{opts.summary_tag()}`",
            reply_markup=build_compress_options_keyboard(job_id, opts, save_to_server=False),
        )

    @app.on_message(filters.video | filters.document | filters.animation)
    async def on_media_message(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        media = message.video or message.document or message.animation
        if not media:
            return
        fname = getattr(media, "file_name", None) or "video.mp4"
        fsize = int(getattr(media, "file_size", 0) or 0)

        if message.document and fname.lower().endswith(".torrent"):
            await message.reply_text(f"🚫 {TORRENT_DISABLED_MSG}")
            return

        uid_media = message.from_user.id if message.from_user is not None else 0
        capture_all_on = bool(uid_media and await _get_ls_capture_mode(uid_media))

        if capture_all_on:
            assert message.from_user is not None
            wait = await safe_reply_text(message, f"📥 **Capturando en `/ls`...** (`{safe_code(fname, 40)}`)")
            dest_file = unique_workspace_path(config.workspace_dir, fname)
            dl_res = await app.download_media(message, file_name=str(dest_file))
            if not dl_res or not dest_file.exists():
                await safe_edit_text(wait, f"❌ No se pudo descargar `{safe_code(fname, 40)}` desde Telegram.")
                return
            register_workspace_ttl(config.workspace_dir, config.data_dir, dest_file)
            saved_sz = dest_file.stat().st_size or fsize
            await safe_edit_text(
                wait,
                f"📥 **Guardado en `/ls` (Modo Captura ON)**\n"
                f"├ **Archivo:** `{safe_code(dest_file.name, 56)}`\n"
                f"└ **Tamaño:** `{human_size(saved_sz)}`",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("📁 Ver /ls", callback_data="ls:open:"),
                            InlineKeyboardButton("☑️ Encapsular", callback_data="ls:selmode:1"),
                        ],
                        [
                            InlineKeyboardButton("⏹ Desactivar captura", callback_data="ls:capmode"),
                        ],
                    ]
                ),
            )
            return

        if message.document and is_archive_file(Path(fname)):
            assert message.from_user is not None
            wait = await safe_reply_text(message, f"🗜️ **Guardando paquete `{safe_code(fname, 40)}` en `/ls`...**")
            dest_arc = unique_workspace_path(config.workspace_dir, fname)
            dl_res = await app.download_media(message, file_name=str(dest_arc))
            if not dl_res or not dest_arc.exists():
                await safe_edit_text(wait, f"❌ No se pudo descargar `{safe_code(fname, 40)}` desde Telegram.")
                return
            expires_at = register_workspace_ttl(config.workspace_dir, config.data_dir, dest_arc)
            ws_tok, st_u = "", ""
            if direct_store is not None and hasattr(direct_store, "register_workspace_file"):
                try:
                    if not direct_store.get_effective_base_url():
                        await direct_store.auto_detect_public_url()
                    rel_f = dest_arc.resolve().relative_to(config.workspace_dir.resolve()).as_posix()
                    ws_tok, st_u, _dl_u, _ = direct_store.register_workspace_file(
                        rel_f,
                        owner_id=message.from_user.id,
                        expires_at=expires_at,
                    )
                except Exception as dl_exc:
                    logger.warning("No se pudo registrar enlace directo para %s: %s", dest_arc.name, dl_exc)
            ext_tok = _register_extract_ctx(message.from_user.id, dest_arc, send_after=False)
            if not ws_tok:
                # Si direct_store no está activo, usar un token temporal para borrar/reempaquetar vía chatarc o /ls
                ws_tok = ext_tok
            is_sec = is_secondary_multipart_member(dest_arc)
            saved_sz = dest_arc.stat().st_size or fsize
            if is_sec:
                card = (
                    f"🧩 **Parte secundaria guardada en `/ls`**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Archivo:** `{safe_code(dest_arc.name, 64)}`\n"
                    f"├ **Tamaño:** `{human_size(saved_sz)}`\n"
                    f"└ Envía también la **parte 1** (`.part1.rar`, `.001`, etc.) y extrae desde `/ls`."
                )
            else:
                card = (
                    f"🗜️ **Archivo comprimido guardado en `/ls`**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Archivo:** `{safe_code(dest_arc.name, 64)}`\n"
                    f"├ **Tamaño:** `{human_size(saved_sz)}`\n"
                    f"└ **Elige qué hacer:** extraer (con o sin clave), enviar o reempaquetar."
                )
            kb_arc = build_chat_archive_keyboard(
                ext_tok,
                is_secondary_part=is_sec,
                stream_url=st_u,
                show_link_btn=bool(st_u),
            )
            # Reemplazar tokpack/tokdel por el token real de workspace si direct_store registró uno distinto
            if ws_tok != ext_tok:
                for row in kb_arc.inline_keyboard:
                    for btn in row:
                        cb_d = getattr(btn, "callback_data", None) or ""
                        if cb_d == f"ls:tokpack:{ext_tok}":
                            btn.callback_data = f"ls:tokpack:{ws_tok}"
                        elif cb_d == f"ls:tokdel:{ext_tok}":
                            btn.callback_data = f"ls:tokdel:{ws_tok}"
            await safe_edit_text(wait, card, reply_markup=kb_arc)
            return

        if message.document and not is_video_file(Path(fname)):
            assert message.from_user is not None
            wait = await safe_reply_text(message, f"💾 **Guardando documento en `/ls`...** (`{safe_code(fname, 40)}`)")
            dest_file = unique_workspace_path(config.workspace_dir, fname)
            dl_res = await app.download_media(message, file_name=str(dest_file))
            if not dl_res or not dest_file.exists():
                await safe_edit_text(wait, f"❌ No se pudo descargar `{safe_code(fname, 40)}` desde Telegram.")
                return
            expires_at = register_workspace_ttl(config.workspace_dir, config.data_dir, dest_file)
            ws_tok, st_u, dl_u = "", "", ""
            srv_p = int(getattr(config, "direct_link_port", 8080) or 8080)
            if direct_store is not None and hasattr(direct_store, "register_workspace_file"):
                try:
                    if not direct_store.get_effective_base_url():
                        await direct_store.auto_detect_public_url()
                    rel_f = dest_file.resolve().relative_to(config.workspace_dir.resolve()).as_posix()
                    ws_tok, st_u, dl_u, _ = direct_store.register_workspace_file(
                        rel_f,
                        owner_id=message.from_user.id,
                        expires_at=expires_at,
                    )
                    srv_p = int(direct_store.status_summary().get("port") or srv_p)
                except Exception as dl_exc:
                    logger.warning("No se pudo registrar enlace directo para %s: %s", dest_file.name, dl_exc)
            pack_tok = ws_tok or _register_extract_ctx(message.from_user.id, dest_file, send_after=False)
            saved_msg = format_workspace_saved_card(
                filename=dest_file.name,
                size_bytes=fsize or dest_file.stat().st_size,
                stream_url=st_u,
                download_url=dl_u,
                ttl_hours=DEFAULT_WORKSPACE_TTL_HOURS,
                port=srv_p,
                is_video=False,
            )
            saved_kb = build_workspace_saved_keyboard(
                pack_tok,
                st_u,
                dl_u,
                is_video=False,
                include_pack_btn=True,
            )
            await safe_edit_text(wait, saved_msg, reply_markup=saved_kb)
            return

        await _present_video_menu(message, media, fname, fsize)

    def _series_home_payload(s_job_id: str, ctx: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
        catalog: SeriesCatalog = ctx["catalog"]
        cur_height = int(ctx.get("max_height") or 0)
        cur_action: ActionKind = "compress" if ctx.get("action_kind") == "compress" else "leech"
        defer_upload = bool(ctx.get("defer_upload"))
        save_to_server = bool(ctx.get("save_to_server"))
        season_summary = ", ".join(
            f"T{s.season_number} ({len(s.episodes)})" for s in catalog.seasons[:8]
        )
        if len(catalog.seasons) > 8:
            season_summary += f" (+{len(catalog.seasons) - 8} más)"
        res_lbl = format_series_res_label(cur_height)
        batch_line = (
            "📦 Esperar lote completo → Subir en orden"
            if defer_upload
            else "⚡ Subir cada capítulo al instante"
        )
        dest_line = "💾 Guardar en Servidor (/ls · 48h)" if save_to_server else "📦 Enviar a Telegram"
        year_val = str(ctx.get("year") or getattr(catalog, "year", "") or "").strip()
        rating_val = str(ctx.get("rating") or getattr(catalog, "rating", "") or "").strip()
        meta_bits: list[str] = []
        if year_val:
            meta_bits.append(year_val)
        if rating_val and rating_val != "0":
            meta_bits.append(f"⭐ {rating_val}")
        meta_line = f"├ **Ficha:** `{' · '.join(meta_bits)}`\n" if meta_bits else ""

        genres_list = [safe_code(g, 20, "") for g in (ctx.get("genres") or []) if str(g).strip()]
        langs_list = [safe_code(l, 20, "") for l in (ctx.get("languages") or []) if str(l).strip()]
        servers_list = [safe_code(s, 20, "") for s in (ctx.get("servers") or []) if str(s).strip()]
        genres_line = f"├ **Géneros:** `{', '.join(genres_list[:5])}`\n" if genres_list else ""
        langs_line = f"├ **Idioma(s):** `{', '.join(langs_list[:5])}`\n" if langs_list else ""
        servers_line = f"├ **Servidores:** `{', '.join(servers_list[:6])}`\n" if servers_list else ""

        q_notes = list(getattr(catalog, "quality_notes", None) or [])
        avail_res = list(getattr(catalog, "available_resolutions", None) or [])
        avail_txt = ", ".join(q_notes[:4]) if q_notes else ", ".join(avail_res[:4])
        avail_line = f"├ **Calidades:** `{safe_code(avail_txt, 68)}`\n" if avail_txt else ""

        sample_b = int(getattr(catalog, "sample_episode_bytes", 0) or 0)
        total_b = int(getattr(catalog, "estimated_total_bytes", 0) or 0)
        if sample_b > 0:
            tot_part = f" · ~{human_size(total_b)} total" if total_b > 0 else ""
            weight_line = f"├ **Peso aprox.:** `~{human_size(sample_b)}/cap{tot_part}`\n"
        else:
            weight_line = ""

        ov_raw = str(ctx.get("overview") or getattr(catalog, "overview", "") or "").replace("`", "'").strip()
        ov_line = f"├ **Sinopsis:** _{ov_raw[:150]}{'...' if len(ov_raw) > 150 else ''}_\n" if ov_raw else ""

        source_site = str(ctx.get("source_site") or "").lower()
        show_srv = source_site in {"compucalitv", "mega_mkv"}
        pref_prov = str(ctx.get("preferred_provider") or "")
        prov_line = (
            f"├ **Servidor preferido:** `{format_server_provider_label(pref_prov)}`\n"
            if show_srv
            else ""
        )

        txt = (
            "📺 **HYDROCOMPRESS · FICHA DE SERIE**\n"
            f"`{DIVIDER}`\n"
            "🎬 **INFORMACIÓN DE LA SERIE**\n"
            f"├ Título: `{safe_code(catalog.series_title, 56, fallback='Serie')}`\n"
            f"{meta_line}{genres_line}{langs_line}{servers_line}"
            f"├ Temporadas: `{len(catalog.seasons)}` (`{safe_code(season_summary, 72)}`)\n"
            f"├ Capítulos: `{catalog.total_episodes}`\n"
            f"{avail_line}{weight_line}{prov_line}"
            "\n⚙️ **CONFIGURACIÓN DE DESCARGA**\n"
            f"├ Resolución: `{res_lbl}`\n"
            f"├ Entrega: `{batch_line}`\n"
            f"└ Destino: `{dest_line}`\n"
            f"{ov_line}"
            "\n💡 _Ajusta las opciones o selecciona una temporada._"
        )
        kb = build_series_seasons_keyboard(
            s_job_id,
            catalog,
            max_height=cur_height,
            action_kind=cur_action,
            defer_upload=defer_upload,
            save_to_server=save_to_server,
            preferred_provider=pref_prov,
            show_provider_toggle=show_srv,
        )
        return txt, kb

    def _series_season_payload(
        s_job_id: str,
        ctx: dict[str, Any],
        season_num: int,
        page: int = 0,
    ) -> tuple[str, InlineKeyboardMarkup] | None:
        catalog: SeriesCatalog = ctx["catalog"]
        season = next((s for s in catalog.seasons if s.season_number == season_num), None)
        if not season:
            return None
        cur_height = int(ctx.get("max_height") or 0)
        cur_action: ActionKind = "compress" if ctx.get("action_kind") == "compress" else "leech"
        defer_upload = bool(ctx.get("defer_upload"))
        save_to_server = bool(ctx.get("save_to_server"))
        select_mode = bool(ctx.get("select_mode"))
        selected_map: dict[int, set[int]] = ctx.setdefault("selected_by_season", {})
        sel_indices = {i for i in selected_map.get(season_num, set()) if 0 <= i < len(season.episodes)}
        selected_map[season_num] = sel_indices
        res_lbl = format_series_res_label(cur_height)
        mode_lbl = "Comprimir" if cur_action == "compress" else "Leech (Sin recodificar)"
        batch_lbl = "Esperar lote → Subir en orden" if defer_upload else "Subir al instante"
        dest_lbl = "Servidor (/ls · 48h)" if save_to_server else "Telegram"
        source_site = str(ctx.get("source_site") or "").lower()
        show_srv = source_site in {"compucalitv", "mega_mkv"}
        pref_prov = str(ctx.get("preferred_provider") or "")
        prov_line = (
            f"├ **Servidor:** `{format_server_provider_label(pref_prov)}`\n"
            if show_srv
            else ""
        )
        sel_summary = ""
        if sel_indices:
            tags = ", ".join(season.episodes[i].episode_label for i in sorted(sel_indices)[:12])
            if len(sel_indices) > 12:
                tags += f" (+{len(sel_indices) - 12})"
            sel_summary = f"├ **Elegidos ({len(sel_indices)}):** `{tags}`\n"
        fmt_sample = season.episodes[0].formatted_filename("mp4") if season.episodes else "Serie.mp4"
        txt = (
            "📺 **HYDROCOMPRESS · CAPÍTULOS DE TEMPORADA**\n"
            f"`{DIVIDER}`\n"
            f"🎞️ **TEMPORADA {season.season_number}**\n"
            f"├ Serie: `{safe_code(catalog.series_title, 48, fallback='Serie')}`\n"
            f"├ Capítulos disponibles: `{len(season.episodes)}`\n"
            f"{sel_summary}"
            "\n⚙️ **CONFIGURACIÓN**\n"
            f"├ Resolución: `{res_lbl}`\n"
            f"├ Modo: `{mode_lbl}`\n"
            f"{prov_line}"
            f"├ Entrega: `{batch_lbl}`\n"
            f"├ Destino: `{dest_lbl}`\n"
            f"└ Formato: `{safe_code(fmt_sample, 54)}`"
        )
        kb = build_series_episodes_keyboard(
            s_job_id,
            season,
            page=page,
            max_height=cur_height,
            action_kind=cur_action,
            select_mode=select_mode,
            selected_indices=sel_indices,
            defer_upload=defer_upload,
            save_to_server=save_to_server,
            preferred_provider=pref_prov,
            show_provider_toggle=show_srv,
        )
        return txt, kb

    async def _enqueue_series_episodes(
        summary_msg: Message,
        ctx: dict[str, Any],
        episodes: list[SeriesEpisode],
        *,
        title_label: str,
    ) -> list[int]:
        catalog: SeriesCatalog = ctx["catalog"]
        cur_height = int(ctx.get("max_height") or 0)
        cur_action: ActionKind = "compress" if ctx.get("action_kind") == "compress" else "leech"
        save_to_server = bool(ctx.get("save_to_server"))
        defer_upload = bool(ctx.get("defer_upload")) and len(episodes) > 1 and not save_to_server
        max_h_arg = cur_height if cur_height > 0 else None
        res_tag = f" · `{cur_height}p`" if max_h_arg else ""
        mode_lbl = "Comprimir" if cur_action == "compress" else "Leech"

        batch_id = f"b_{secrets.token_hex(4)}" if defer_upload else ""
        if batch_id:
            queue_mgr.register_batch(
                batch_id,
                user_id=ctx["user_id"],
                chat_id=ctx["chat_id"],
                title=catalog.series_title,
                total_count=len(episodes),
                summary_message=summary_msg,
            )

        queued_positions: list[int] = []
        poster_url = str(ctx.get("poster_url") or "")
        overview = str(ctx.get("overview") or "")
        year = str(ctx.get("year") or "")
        rating = str(ctx.get("rating") or "")
        source_site = str(ctx.get("source_site") or "")
        pref_provider = str(ctx.get("preferred_provider") or "")
        for idx, ep in enumerate(episodes):
            sub_id = secrets.token_hex(4)
            target_name = ep.formatted_filename("mp4")
            ep_meta = {
                "title": catalog.series_title,
                "season": int(ep.season or 1),
                "episode": int(ep.episode or 0),
                "year": year,
                "rating": rating,
                "overview": overview,
                "source_site": source_site,
            }
            pos = await queue_mgr.enqueue(
                CompressionJob(
                    job_id=sub_id,
                    user_id=ctx["user_id"],
                    user_label=ctx["user_label"],
                    chat_id=ctx["chat_id"],
                    status_message=None,
                    filename=target_name,
                    preserve_filename=True,
                    options=ctx["options"],
                    source_url=ep.url,
                    download_max_height=max_h_arg,
                    download_headers=dict(catalog.headers),
                    download_cookies=list(catalog.cookies),
                    action_kind=cur_action,
                    save_to_server=save_to_server,
                    preferred_provider=pref_provider,
                    dedup_key=make_canonical_item_key(ep.url),
                    batch_id=batch_id,
                    batch_index=idx,
                    poster_url=poster_url,
                    media_meta=ep_meta,
                )
            )
            queued_positions.append(pos)

        first_name = episodes[0].formatted_filename("mp4")
        last_name = episodes[-1].formatted_filename("mp4")
        dest_note = " · 💾 Servidor (/ls · 48h)" if save_to_server else ""
        if batch_id:
            await safe_edit_panel(
                summary_msg,
                f"📦 **{title_label} en Lote Ordenado ({mode_lbl})**\n"
                f"`{DIVIDER}`\n"
                f"├ **Serie:** `{safe_code(catalog.series_title, 48, fallback='Serie')}`\n"
                f"├ **Capítulos en lote:** `{len(queued_positions)}`{res_tag}\n"
                f"├ **Primero:** `{safe_code(first_name, 52)}`\n"
                f"└ **Último:** `{safe_code(last_name, 52)}`\n\n"
                "⏳ Descargando todos los capítulos primero; al terminar se subirán en orden.",
            )
        else:
            await safe_edit_panel(
                summary_msg,
                f"📥 **{title_label} Encolados ({mode_lbl}{dest_note})**\n"
                f"`{DIVIDER}`\n"
                f"├ **Serie:** `{safe_code(catalog.series_title, 48, fallback='Serie')}`\n"
                f"├ **Capítulos en cola:** `{len(queued_positions)}`{res_tag}\n"
                f"├ **Desde:** `{safe_code(first_name, 52)}`\n"
                f"└ **Hasta:** `{safe_code(last_name, 52)}`\n\n"
                + (
                    "💾 Los capítulos se guardarán en `/ls` durante 48 horas al finalizar."
                    if save_to_server
                    else "⏳ Iré publicando el progreso conforme inicie cada capítulo."
                ),
            )
        return queued_positions

    async def _present_series_catalog(
        wait_msg: Message,
        user_id: int,
        user_label: str,
        chat_id: int,
        opts: CompressionOptions,
        catalog: SeriesCatalog,
        source_url: str = "",
        *,
        poster_url: str = "",
        overview: str = "",
        year: str = "",
        rating: str = "",
        source_site: str = "",
        genres: list[str] | None = None,
        languages: list[str] | None = None,
        servers: list[str] | None = None,
        anchor_msg: Message | None = None,
    ) -> None:
        s_job_id = secrets.token_hex(4)
        pending_series[s_job_id] = {
            "user_id": user_id,
            "user_label": user_label,
            "chat_id": chat_id,
            "source_url": source_url or catalog.series_url,
            "panel_message": wait_msg,
            "options": opts,
            "catalog": catalog,
            "max_height": 0,
            "action_kind": "leech",
            "select_mode": False,
            "selected_by_season": {},
            "defer_upload": False,
            "save_to_server": False,
            "preferred_provider": "",
            "poster_url": poster_url,
            "overview": overview,
            "year": year,
            "rating": rating,
            "source_site": source_site,
            "genres": list(genres or []),
            "languages": list(languages or []),
            "servers": list(servers or []),
        }
        txt, kb = _series_home_payload(s_job_id, pending_series[s_job_id])
        photo_anchor = anchor_msg or wait_msg
        if poster_url and hasattr(photo_anchor, "reply_photo"):
            photo_msg = await safe_send_photo_card(
                photo_anchor,
                poster_url,
                txt,
                reply_markup=kb,
            )
            pending_series[s_job_id]["panel_message"] = photo_msg
            if photo_msg is not wait_msg:
                with contextlib.suppress(Exception):
                    await wait_msg.delete()
        else:
            await safe_edit_panel(
                wait_msg,
                txt,
                reply_markup=kb,
            )

    def _folder_has_videos(folder: HostFolder) -> bool:
        return any(not is_non_video_file(it.name, it.url) for it in folder.items)

    def _folder_payload(f_job_id: str, ctx: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
        folder: HostFolder = ctx["folder"]
        page = int(ctx.get("page") or 0)
        selected: set[int] = ctx.setdefault("selected", set())
        selected = {i for i in selected if 0 <= i < len(folder.items)}
        ctx["selected"] = selected
        has_videos = bool(ctx.get("has_videos"))
        cur_action = "compress" if (has_videos and ctx.get("action_kind") == "compress") else "leech"
        defer_upload = bool(ctx.get("defer_upload"))
        save_to_server = bool(ctx.get("save_to_server"))
        split_mb = int(getattr(ctx["options"], "split_parts_mb", 0) or 0)
        host_lbl = folder.host.upper()
        sel_bytes = sum(folder.items[i].size for i in selected)
        sel_line = (
            f"├ **Elegidos:** `{len(selected)}` (`{human_size(sel_bytes)}`)\n"
            if selected
            else ""
        )
        skip_line = (
            f"├ **Omitidos/Anidados:** `{folder.skipped}`\n"
            if folder.skipped > 0
            else ""
        )
        mode_lbl = "Comprimir videos (otros en Leech)" if cur_action == "compress" else "Leech directo"
        batch_lbl = "Esperar lote → En orden" if defer_upload else "Subir cada archivo al instante"
        dest_lbl = "Guardar en Servidor (/ls · 48h)" if save_to_server else "Enviar a Telegram"
        parts_line = (
            f"├ **Partes al vuelo:** `{format_parts_mode_label(split_mb)}`\n"
            if (has_videos and cur_action == "compress")
            else ""
        )
        txt = (
            f"📂 **HYDROCOMPRESS · CARPETA {host_lbl}**\n"
            f"`{DIVIDER}`\n"
            "🗂️ **CONTENIDO DETECTADO**\n"
            f"├ Carpeta: `{safe_code(folder.title, 48, fallback='Carpeta')}`\n"
            f"├ Archivos: `{len(folder.items)}`\n"
            f"└ Tamaño total: `{human_size(folder.total_size)}`\n"
            f"{skip_line}{sel_line}"
            "\n⚙️ **CONFIGURACIÓN DE PROCESAMIENTO**\n"
            f"├ Modo: `{mode_lbl}`\n"
            f"{parts_line}"
            f"├ Entrega: `{batch_lbl}`\n"
            f"└ Destino: `{dest_lbl}`\n"
            "\n💡 _Selecciona archivos concretos o encola la carpeta completa._"
        )
        kb = build_host_folder_keyboard(
            f_job_id,
            folder,
            page=page,
            selected_indices=selected,
            action_kind=cur_action,
            split_parts_mb=split_mb,
            defer_upload=defer_upload,
            has_videos=has_videos,
            save_to_server=save_to_server,
        )
        return txt, kb

    async def _present_host_folder(
        wait_msg: Message,
        user_id: int,
        user_label: str,
        chat_id: int,
        opts: CompressionOptions,
        source_url: str,
        folder: HostFolder,
    ) -> None:
        if len(pending_folders) > 80:
            for old_k in list(pending_folders.keys())[:20]:
                pending_folders.pop(old_k, None)
        f_job_id = secrets.token_hex(4)
        pending_folders[f_job_id] = {
            "user_id": user_id,
            "user_label": user_label,
            "chat_id": chat_id,
            "url": source_url,
            "folder": folder,
            "options": opts,
            "page": 0,
            "selected": set(),
            "action_kind": "leech",
            "defer_upload": False,
            "save_to_server": False,
            "has_videos": _folder_has_videos(folder),
        }
        txt, kb = _folder_payload(f_job_id, pending_folders[f_job_id])
        await safe_edit_panel(
            wait_msg,
            txt,
            reply_markup=kb,
        )

    async def _enqueue_folder_items(
        summary_msg: Message,
        ctx: dict[str, Any],
        items: list[HostFolderItem],
    ) -> list[int]:
        folder: HostFolder = ctx["folder"]
        has_videos = bool(ctx.get("has_videos"))
        want_compress = has_videos and ctx.get("action_kind") == "compress"
        save_to_server = bool(ctx.get("save_to_server"))
        defer_upload = bool(ctx.get("defer_upload")) and len(items) > 1 and not save_to_server
        base_opts: CompressionOptions = ctx["options"]

        batch_id = f"b_{secrets.token_hex(4)}" if defer_upload else ""
        if batch_id:
            queue_mgr.register_batch(
                batch_id,
                user_id=ctx["user_id"],
                chat_id=ctx["chat_id"],
                title=folder.title or folder.host.upper(),
                total_count=len(items),
                summary_message=summary_msg,
            )

        positions: list[int] = []
        for idx, item in enumerate(items):
            sub_id = secrets.token_hex(4)
            is_doc = is_non_video_file(item.name, item.url)
            item_action: ActionKind = "compress" if (want_compress and not is_doc) else "leech"
            item_opts = CompressionOptions.from_saved_dict(
                base_opts.to_dict(),
                watermark_text=base_opts.watermark_text,
                watermark_pos=base_opts.watermark_pos,
                send_as_document=True if is_doc else base_opts.send_as_document,
            )
            clean_name = "".join(
                c if c.isalnum() or c in " -_.()[]" else "_" for c in (item.name or f"archivo_{idx + 1}")
            ).strip(" .") or f"archivo_{idx + 1}"
            pos = await queue_mgr.enqueue(
                CompressionJob(
                    job_id=sub_id,
                    user_id=ctx["user_id"],
                    user_label=ctx["user_label"],
                    chat_id=ctx["chat_id"],
                    status_message=None,
                    filename=clean_name[:120],
                    preserve_filename=True,
                    options=item_opts,
                    source_url=item.url,
                    expected_size=max(0, int(item.size or 0)),
                    action_kind=item_action,
                    save_to_server=save_to_server,
                    expect_video=not is_doc,
                    dedup_key=make_canonical_item_key(item.url),
                    batch_id=batch_id,
                    batch_index=idx,
                )
            )
            positions.append(pos)

        total_sz = sum(max(0, int(i.size or 0)) for i in items)
        mode_lbl = "Comprimir + Leech" if want_compress else "Leech"
        if save_to_server:
            mode_lbl += " · 💾 /ls (48h)"
        first_nm = items[0].name if items else "archivo"
        last_nm = items[-1].name if items else "archivo"
        if batch_id:
            await safe_edit_text(
                summary_msg,
                f"📦 **Carpeta {folder.host.upper()} en Lote Ordenado ({mode_lbl})**\n"
                f"`{DIVIDER}`\n"
                f"├ **Carpeta:** `{safe_code(folder.title, 48, fallback='Carpeta')}`\n"
                f"├ **Archivos en lote:** `{len(positions)}` (`{human_size(total_sz)}`)\n"
                f"├ **Primero:** `{safe_code(first_nm, 52)}`\n"
                f"└ **Último:** `{safe_code(last_nm, 52)}`\n\n"
                "⏳ Descargando todos los archivos primero; al terminar se entregarán en orden.",
                disable_web_page_preview=True,
            )
        else:
            await safe_edit_text(
                summary_msg,
                f"📥 **Carpeta {folder.host.upper()} Encolada ({mode_lbl})**\n"
                f"`{DIVIDER}`\n"
                f"├ **Carpeta:** `{safe_code(folder.title, 48, fallback='Carpeta')}`\n"
                f"├ **Archivos en cola:** `{len(positions)}` (`{human_size(total_sz)}`)\n"
                f"├ **Primero:** `{safe_code(first_nm, 52)}`\n"
                f"└ **Último:** `{safe_code(last_nm, 52)}`\n\n"
                "⏳ Iré publicando el progreso conforme inicie cada archivo.",
                disable_web_page_preview=True,
            )
        return positions

    async def _analyze_and_present_url(
        anchor_msg: Message,
        url: str,
        user_id: int,
        user_label: str,
        chat_id: int,
        opts: CompressionOptions,
        wait_msg: Message | None = None,
        hint_meta: dict[str, Any] | None = None,
    ) -> None:
        meta_hint = dict(hint_meta or {})
        catalog_route = parse_compucalitv_catalog_route(url) if is_compucalitv_url(url) else None
        mmkv_catalog_route = (
            parse_mega_mkv_catalog_route(url)
            if not catalog_route and is_mega_mkv_url(url)
            else None
        )
        if catalog_route or mmkv_catalog_route:
            cat_site = "mega_mkv" if mmkv_catalog_route else "compucalitv"
            cat_title = "Mega-MKV" if mmkv_catalog_route else "CompucaliTV"
            if wait_msg is None:
                wait_cat = await anchor_msg.reply_text(f"🔥 **Cargando catálogo de {cat_title}...**")
            else:
                wait_cat = wait_msg
                await safe_edit_panel(wait_cat, f"🔥 **Cargando catálogo de {cat_title}...**")
            await _present_compucali_catalog(
                anchor_msg,
                user_id,
                user_label,
                chat_id,
                route_type=mmkv_catalog_route or catalog_route or "estrenos",
                wait_msg=wait_cat,
                site=cat_site,
            )
            return

        if (is_submanhwa_url(url) or is_olympus_url(url)) and open_submanhwa_url is not None:
            site_lbl = "Olympus" if is_olympus_url(url) else "SubManhwa"
            wait_manga = wait_msg or await anchor_msg.reply_text(f"📖 **Cargando manga desde {site_lbl}...**")
            await open_submanhwa_url(
                anchor_msg,
                user_id,
                user_label,
                chat_id,
                url,
                wait_msg=wait_manga,
            )
            return

        likely_series = (
            (is_likely_series_url(url) or is_compucalitv_series_url(url) or is_mega_mkv_series_url(url))
            and not is_torrent_url(url)
            and not is_animeyt_url(url)
            and not is_animeflv_url(url)
            and not is_gatonplay_url(url)
            and not is_submanhwa_url(url)
            and not is_olympus_url(url)
            and not is_non_video_file("", url)
        )
        if wait_msg is None:
            wait = await anchor_msg.reply_text(
                "🔎 **Analizando serie, temporadas y capítulos...**"
                if likely_series
                else "🔎 **Analizando enlace...**"
            )
        else:
            wait = wait_msg
            await safe_edit_panel(
                wait,
                "🔎 **Analizando serie, temporadas y capítulos...**"
                if likely_series
                else "🔎 **Analizando enlace...**",
            )

        ccv_post = None
        if is_compucalitv_url(url) and fetch_compucalitv_post is not None:
            pt_ccv, _ = parse_compucalitv_url(url)
            if pt_ccv not in {"movies", "episodes"}:
                with contextlib.suppress(Exception):
                    ccv_post = await fetch_compucalitv_post(url)
                if ccv_post is not None:
                    if not meta_hint.get("poster_url") and getattr(ccv_post, "poster_url", ""):
                        meta_hint["poster_url"] = ccv_post.poster_url
                    if not meta_hint.get("overview") and getattr(ccv_post, "overview", ""):
                        meta_hint["overview"] = ccv_post.overview
                    if not meta_hint.get("year") and getattr(ccv_post, "year", ""):
                        meta_hint["year"] = ccv_post.year
                    if not meta_hint.get("rating") and getattr(ccv_post, "rating", ""):
                        meta_hint["rating"] = ccv_post.rating
                    if not meta_hint.get("original_title") and getattr(ccv_post, "original_title", ""):
                        meta_hint["original_title"] = ccv_post.original_title
                    if not meta_hint.get("genres") and getattr(ccv_post, "genres", None):
                        meta_hint["genres"] = list(ccv_post.genres)
                    if not meta_hint.get("languages") and getattr(ccv_post, "languages", None):
                        meta_hint["languages"] = list(ccv_post.languages)
                    if not meta_hint.get("servers") and getattr(ccv_post, "servers", None):
                        meta_hint["servers"] = list(ccv_post.servers)
                    meta_hint.setdefault("source_site", "compucalitv")

        if is_mega_mkv_url(url) and fetch_mega_mkv_post is not None and not parse_mega_mkv_episode_param(url):
            with contextlib.suppress(Exception):
                mmkv_post = await fetch_mega_mkv_post(url)
                if mmkv_post is not None:
                    if not meta_hint.get("poster_url") and getattr(mmkv_post, "poster_url", ""):
                        meta_hint["poster_url"] = mmkv_post.poster_url
                    if not meta_hint.get("overview") and getattr(mmkv_post, "overview", ""):
                        meta_hint["overview"] = mmkv_post.overview
                    if not meta_hint.get("year") and getattr(mmkv_post, "year", ""):
                        meta_hint["year"] = mmkv_post.year
                    if not meta_hint.get("original_title") and getattr(mmkv_post, "original_title", ""):
                        meta_hint["original_title"] = mmkv_post.original_title
                    if not meta_hint.get("genres") and getattr(mmkv_post, "genres", None):
                        meta_hint["genres"] = list(mmkv_post.genres)
                    if not meta_hint.get("languages") and getattr(mmkv_post, "languages", None):
                        meta_hint["languages"] = list(mmkv_post.languages)
                    if not meta_hint.get("servers") and getattr(mmkv_post, "servers", None):
                        meta_hint["servers"] = list(mmkv_post.servers)
                    meta_hint.setdefault("source_site", "mega_mkv")

                    if mmkv_post.episodes and build_mega_mkv_series_catalog is not None:
                        mmkv_catalog = build_mega_mkv_series_catalog(mmkv_post)
                        if mmkv_catalog and mmkv_catalog.seasons:
                            await _present_series_catalog(
                                wait,
                                user_id,
                                user_label,
                                chat_id,
                                opts,
                                mmkv_catalog,
                                source_url=mmkv_post.url or url,
                                poster_url=str(meta_hint.get("poster_url") or ""),
                                overview=str(meta_hint.get("overview") or ""),
                                year=str(meta_hint.get("year") or ""),
                                rating=str(meta_hint.get("rating") or ""),
                                source_site="mega_mkv",
                                genres=list(meta_hint.get("genres") or []),
                                languages=list(meta_hint.get("languages") or []),
                                servers=list(meta_hint.get("servers") or []),
                                anchor_msg=anchor_msg,
                            )
                            return

                    if (
                        getattr(mmkv_post, "turnstile_only", False)
                        or getattr(mmkv_post, "vip_only", False)
                        or getattr(mmkv_post, "shortener_only", False)
                    ) and not mmkv_post.downloads:
                        await safe_edit_panel(
                            wait,
                            f"🛡️ **Enlace protegido en Mega-MKV**\n"
                            f"`{DIVIDER}`\n"
                            f"├ **Título:** `{safe_code(mmkv_post.title, 56, fallback='Mega-MKV')}`\n"
                            f"└ {mmkv_post.protected_notice}",
                        )
                        return

                    if mmkv_post.post_type in {"tvshows", "animes"} and not mmkv_post.downloads and not mmkv_post.player_sources:
                        await safe_edit_panel(
                            wait,
                            f"📺 **Serie sin capítulos ni enlaces resueltos en Mega-MKV**\n"
                            f"`{DIVIDER}`\n"
                            f"├ **Título:** `{safe_code(mmkv_post.title, 56, fallback='Serie')}`\n"
                            f"└ Mega-MKV aún no tiene episodios directos publicados en esta ficha.",
                        )
                        return

        if likely_series:
            with contextlib.suppress(Exception):
                catalog = await extract_series_catalog(url, bin_dir=config.bin_dir)
                if catalog and catalog.seasons:
                    await _present_series_catalog(
                        wait,
                        user_id,
                        user_label,
                        chat_id,
                        opts,
                        catalog,
                        source_url=url,
                        poster_url=str(meta_hint.get("poster_url") or getattr(catalog, "poster_url", "") or ""),
                        overview=str(meta_hint.get("overview") or getattr(catalog, "overview", "") or ""),
                        year=str(meta_hint.get("year") or getattr(catalog, "year", "") or ""),
                        rating=str(meta_hint.get("rating") or getattr(catalog, "rating", "") or ""),
                        source_site=str(
                            meta_hint.get("source_site")
                            or (
                                "mega_mkv"
                                if is_mega_mkv_url(url)
                                else (
                                    "compucalitv"
                                    if is_compucalitv_url(url)
                                    else ("lacartoons" if "lacartoons.com" in url.lower() else "")
                                )
                            )
                        ),
                        genres=list(meta_hint.get("genres") or getattr(catalog, "genres", None) or []),
                        languages=list(meta_hint.get("languages") or getattr(catalog, "languages", None) or []),
                        servers=list(meta_hint.get("servers") or getattr(catalog, "servers", None) or []),
                        anchor_msg=anchor_msg,
                    )
                    return

        if is_compucalitv_url(url) and fetch_compucalitv_post is not None:
            pt_ccv, _ = parse_compucalitv_url(url)
            if pt_ccv not in {"movies", "episodes"}:
                if ccv_post is None:
                    with contextlib.suppress(Exception):
                        ccv_post = await fetch_compucalitv_post(url)
                if ccv_post is None:
                    await safe_edit_panel(
                        wait,
                        "⚠️ **No se pudo obtener la ficha desde CompucaliTV.**\n"
                        "La entrada puede no existir o el sitio devolvió un error temporal.",
                    )
                    return

                if ccv_post.episodes:
                    with contextlib.suppress(Exception):
                        ccv_catalog = await extract_series_catalog(ccv_post.url, bin_dir=config.bin_dir)
                        if ccv_catalog and ccv_catalog.seasons:
                            await _present_series_catalog(
                                wait,
                                user_id,
                                user_label,
                                chat_id,
                                opts,
                                ccv_catalog,
                                source_url=url,
                                poster_url=str(meta_hint.get("poster_url") or ""),
                                overview=str(meta_hint.get("overview") or ""),
                                year=str(meta_hint.get("year") or ""),
                                rating=str(meta_hint.get("rating") or ""),
                                source_site="compucalitv",
                                genres=list(meta_hint.get("genres") or []),
                                languages=list(meta_hint.get("languages") or []),
                                servers=list(meta_hint.get("servers") or []),
                                anchor_msg=anchor_msg,
                            )
                            return

                if (
                    ccv_post.post_type in {"tvshows", "animes"}
                    and not ccv_post.downloads
                    and not ccv_post.player_sources
                ):
                    meta_bits: list[str] = []
                    if meta_hint.get("year"):
                        meta_bits.append(str(meta_hint["year"]))
                    if meta_hint.get("rating") and str(meta_hint["rating"]) != "0":
                        meta_bits.append(f"⭐ {meta_hint['rating']}")
                    meta_line = f"├ **Ficha:** `{' · '.join(meta_bits)}`\n" if meta_bits else ""
                    await safe_edit_panel(
                        wait,
                        f"📺 **Serie sin capítulos ni enlaces en CompucaliTV**\n"
                        f"`{DIVIDER}`\n"
                        f"├ **Título:** `{safe_code(ccv_post.title, 56, fallback='Serie')}`\n"
                        f"{meta_line}"
                        f"├ **Estado:** `CompucaliTV aún no tiene episodios ni enlaces indexados para esta serie.`\n"
                        f"└ Prueba buscarla en **AnimeYT** (`/anime`) o inténtalo más tarde.",
                    )
                    return

        if is_animeyt_url(url) and fetch_animeyt_post is not None:
            with contextlib.suppress(Exception):
                ayt_post = await fetch_animeyt_post(url, follow_single_movie=True)
                if ayt_post is not None:
                    if not meta_hint.get("poster_url") and getattr(ayt_post, "poster_url", ""):
                        meta_hint["poster_url"] = ayt_post.poster_url
                    if not meta_hint.get("overview") and getattr(ayt_post, "overview", ""):
                        meta_hint["overview"] = ayt_post.overview
                    if not meta_hint.get("year") and getattr(ayt_post, "year", ""):
                        meta_hint["year"] = ayt_post.year
                    if not meta_hint.get("languages") and getattr(ayt_post, "audio_options", None):
                        meta_hint["languages"] = [lbl for _, lbl in ayt_post.audio_options if lbl]
                    meta_hint.setdefault("source_site", "animeyt")
                if (
                    ayt_post is not None
                    and ayt_post.episodes
                    and not ayt_post.player_sources
                    and not ayt_post.downloads
                    and build_animeyt_series_catalog is not None
                ):
                    ayt_catalog = build_animeyt_series_catalog(ayt_post)
                    if ayt_catalog and ayt_catalog.seasons:
                        await _present_series_catalog(
                            wait,
                            user_id,
                            user_label,
                            chat_id,
                            opts,
                            ayt_catalog,
                            source_url=url,
                            poster_url=str(meta_hint.get("poster_url") or ""),
                            overview=str(meta_hint.get("overview") or ""),
                            year=str(meta_hint.get("year") or ""),
                            rating=str(meta_hint.get("rating") or ""),
                            source_site="animeyt",
                            languages=list(meta_hint.get("languages") or []),
                            anchor_msg=anchor_msg,
                        )
                        return

                if (
                    ayt_post is not None
                    and ayt_post.post_type == "tv"
                    and not ayt_post.episodes
                    and not ayt_post.player_sources
                    and not ayt_post.downloads
                ):
                    await safe_edit_panel(
                        wait,
                        f"📺 **Serie sin capítulos ni enlaces en AnimeYT**\n"
                        f"`{DIVIDER}`\n"
                        f"├ **Título:** `{safe_code(ayt_post.title, 56, fallback='Anime')}`\n"
                        f"├ **Estado:** `AnimeYT aún no tiene episodios ni reproductores publicados para esta ficha.`\n"
                        f"└ Prueba buscarla en **CompucaliTV** (`/buscar`) o inténtalo más tarde.",
                    )
                    return

        if is_animeflv_url(url) and fetch_animeflv_post is not None:
            with contextlib.suppress(Exception):
                afv_post = await fetch_animeflv_post(url)
                if afv_post is not None:
                    if not meta_hint.get("poster_url") and getattr(afv_post, "poster_url", ""):
                        meta_hint["poster_url"] = afv_post.poster_url
                    if not meta_hint.get("overview") and getattr(afv_post, "overview", ""):
                        meta_hint["overview"] = afv_post.overview
                    if not meta_hint.get("year") and getattr(afv_post, "year", ""):
                        meta_hint["year"] = afv_post.year
                    if not meta_hint.get("rating") and getattr(afv_post, "rating", ""):
                        meta_hint["rating"] = afv_post.rating
                    if not meta_hint.get("genres") and getattr(afv_post, "genres", None):
                        meta_hint["genres"] = list(afv_post.genres)
                    if not meta_hint.get("languages") and getattr(afv_post, "audio_options", None):
                        meta_hint["languages"] = [lbl for _, lbl in afv_post.audio_options if lbl]
                    if not meta_hint.get("parent_series_url") and getattr(afv_post, "parent_series_url", ""):
                        meta_hint["parent_series_url"] = afv_post.parent_series_url
                    meta_hint.setdefault("source_site", "animeflv")
                if (
                    afv_post is not None
                    and afv_post.episodes
                    and not afv_post.player_sources
                    and not afv_post.downloads
                    and build_animeflv_series_catalog is not None
                ):
                    afv_catalog = build_animeflv_series_catalog(afv_post)
                    if afv_catalog and afv_catalog.seasons:
                        await _present_series_catalog(
                            wait,
                            user_id,
                            user_label,
                            chat_id,
                            opts,
                            afv_catalog,
                            source_url=url,
                            poster_url=str(meta_hint.get("poster_url") or ""),
                            overview=str(meta_hint.get("overview") or ""),
                            year=str(meta_hint.get("year") or ""),
                            rating=str(meta_hint.get("rating") or ""),
                            source_site="animeflv",
                            genres=list(meta_hint.get("genres") or []),
                            languages=list(meta_hint.get("languages") or []),
                            anchor_msg=anchor_msg,
                        )
                        return

                if (
                    afv_post is not None
                    and afv_post.post_type == "anime"
                    and not afv_post.episodes
                    and not afv_post.player_sources
                    and not afv_post.downloads
                ):
                    await safe_edit_panel(
                        wait,
                        f"📺 **Anime sin capítulos ni enlaces en AnimeFLV**\n"
                        f"`{DIVIDER}`\n"
                        f"├ **Título:** `{safe_code(afv_post.title, 56, fallback='Anime')}`\n"
                        f"├ **Estado:** `AnimeFLV aún no tiene episodios publicados para esta ficha.`\n"
                        f"└ Prueba buscarla en **AnimeYT** (`/anime`) o inténtalo más tarde.",
                    )
                    return

        if is_gatonplay_paste_url(url):
            await safe_edit_panel(
                wait,
                f"🔒 **Enlace VIP de Gatonplayseries**\n"
                f"`{DIVIDER}`\n"
                f"├ **Motivo:** `pastes.gatonplayseries.com requiere cuenta VIP.`\n"
                f"└ **Qué hacer:** Abre el botón de **Enlaces Públicos** de la ficha y pega aquí el enlace final de MediaFire/Mega.",
            )
            return

        if is_gatonplay_url(url) and fetch_gatonplay_post is not None:
            try:
                gp_post = await fetch_gatonplay_post(url)
            except GatonplayVipRequiredError as exc:
                await safe_edit_panel(wait, f"🔒 {safe_code(exc, 240)}")
                return
            except Exception as exc:
                logger.warning("Prelectura Gatonplayseries falló (%s): %s", url.split("?", 1)[0][:60], exc)
                gp_post = None
            if gp_post is not None:
                if not meta_hint.get("poster_url") and getattr(gp_post, "poster_url", ""):
                    meta_hint["poster_url"] = gp_post.poster_url
                if not meta_hint.get("overview") and getattr(gp_post, "overview", ""):
                    meta_hint["overview"] = gp_post.overview
                if not meta_hint.get("year") and getattr(gp_post, "year", ""):
                    meta_hint["year"] = gp_post.year
                if not meta_hint.get("rating") and getattr(gp_post, "rating", ""):
                    meta_hint["rating"] = gp_post.rating
                if not meta_hint.get("genres") and getattr(gp_post, "genres", None):
                    meta_hint["genres"] = list(gp_post.genres)
                if not meta_hint.get("languages") and getattr(gp_post, "languages", None):
                    meta_hint["languages"] = list(gp_post.languages)
                if not meta_hint.get("servers") and getattr(gp_post, "servers", None):
                    meta_hint["servers"] = list(gp_post.servers)
                meta_hint.setdefault("source_site", "gatonplay")
                if (
                    not gp_post.direct_host_urls
                    and not (getattr(gp_post, "free_paste_urls", None) or [])
                    and not gp_post.public_shortener_urls
                    and gp_post.vip_paste_urls
                ):
                    vip_lines = [
                        f"🔒 **Solo enlace VIP en Gatonplayseries**",
                        f"`{DIVIDER}`",
                        f"├ **Título:** `{safe_code(gp_post.title, 72, fallback='Título')}`",
                    ]
                    if gp_post.size_text:
                        vip_lines.append(f"├ **Peso:** `{safe_code(gp_post.size_text, 24)}`")
                    if gp_post.password:
                        vip_lines.append(f"├ **Contraseña RAR:** `{safe_code(gp_post.password, 80)}`")
                    vip_lines.append("├ **Estado:** `Esta ficha solo tiene enlace en pastes.gatonplayseries.com (requiere cuenta VIP).`")
                    vip_lines.append("└ **Qué hacer:** Ábrelo en tu navegador y pega aquí el enlace de `pastepel.gatonplayseries.com` o MediaFire/Mega.")
                    vip_kb = InlineKeyboardMarkup(
                        [[InlineKeyboardButton("🔓 Abrir paste VIP", url=gp_post.vip_paste_urls[0])]]
                    )
                    await safe_edit_panel(wait, "\n".join(vip_lines), reply_markup=vip_kb)
                    return

        if is_apk_store_url(url) and fetch_apk_app_details is not None:
            shown_apk = await _show_apk_details(
                anchor_msg,
                user_id,
                user_label,
                chat_id,
                url,
                wait_msg=wait,
            )
            if shown_apk:
                return

        try:
            probe: UrlProbeResult = await probe_url_info(url, config.bin_dir)
        except (HostLinkError, GatonplayVipRequiredError, GatonplayShortenerError) as exc:
            await safe_edit_panel(wait, f"⚠️ {safe_code(exc, 240)}")
            return
        except ValueError as exc:
            await safe_edit_panel(wait, f"⚠️ Enlace inválido: `{safe_code(exc, 200)}`")
            return
        except Exception as exc:
            # YouTube puede bloquear la extracción de formatos aunque el enlace sea válido.
            # No dejes el mensaje de análisis colgado: conserva una ficha mínima y honesta.
            host = (urlparse(url).hostname or "").lower().removeprefix("www.")
            if host not in {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "youtube-nocookie.com"}:
                logger.exception("Falló el análisis del enlace %s", url[:180])
                await safe_edit_panel(
                    wait,
                    f"⚠️ **No se pudo analizar el enlace**\n`{DIVIDER}`\n{safe_code(exc, 220)}",
                )
                return
            video_id = str((parse_qs(urlparse(url).query).get("v") or [""])[0])
            if not video_id:
                video_id = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
            video_id = video_id[:32]
            logger.warning(
                "YouTube metadata fallback: video_id=%s error=%s",
                video_id or "desconocido",
                safe_code(exc, 220),
            )
            probe = UrlProbeResult(
                url=url,
                title=f"YouTube · {video_id}" if video_id else "Vídeo de YouTube",
                filename=f"YouTube_{video_id or 'video'}",
                extractor_key="youtube",
                media_id=video_id,
                poster_url=f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg" if video_id else "",
            )

        if getattr(probe, "folder", None) is not None and probe.folder.items:
            await _present_host_folder(
                wait,
                user_id,
                user_label,
                chat_id,
                opts,
                url,
                probe.folder,
            )
            return

        chapters: list[DetectedChapter] = []
        headers: dict[str, str] = dict(probe.headers)
        cookies: list[dict[str, Any]] = list(probe.cookies)
        chosen_url = probe.url
        is_non_video = bool(
            probe.is_non_video or is_non_video_file(probe.filename or probe.title, chosen_url or url)
        )

        if (
            not probe.is_direct_file
            and not is_non_video
            and not probe.qualities
            and not probe.rescued_by_playwright
            and not is_torrent_url(url)
        ):
            if (
                not likely_series
                and not (is_animeyt_url(url) and parse_animeyt_url(url)[0] in {"anime", "episodio", "capitulo"})
                and not (is_animeflv_url(url) and parse_animeflv_url(url)[0] == "ver")
                and not is_gatonplay_url(url)
            ):
                with contextlib.suppress(Exception):
                    catalog = await extract_series_catalog(url, bin_dir=config.bin_dir)
                    if catalog and catalog.total_episodes > 1:
                        await _present_series_catalog(
                            wait,
                            user_id,
                            user_label,
                            chat_id,
                            opts,
                            catalog,
                            source_url=url,
                            anchor_msg=anchor_msg,
                        )
                        return

            with contextlib.suppress(Exception):
                sniff = await sniff_web_media(url, bin_dir=config.bin_dir)
                headers = sniff.headers or headers
                cookies = sniff.cookies or cookies
                chapters = sniff.chapters
                if sniff.media_urls:
                    chosen_url = sniff.media_urls[0]
                    re_probe = await probe_url_info(chosen_url, config.bin_dir)
                    if re_probe.qualities or re_probe.is_direct_file or re_probe.duration > 0:
                        re_probe.title = sniff.title or re_probe.title or probe.title
                        probe = re_probe
                    else:
                        probe.url = chosen_url
                        probe.title = sniff.title or probe.title
                    headers = headers or dict(probe.headers)
                    cookies = cookies or list(probe.cookies)
                    is_non_video = bool(
                        probe.is_non_video or is_non_video_file(probe.filename or probe.title, chosen_url or url)
                    )

        job_id = secrets.token_hex(4)
        audio_tracks = list(getattr(probe, "audio_tracks", []) or [])
        default_audio_lang = audio_tracks[0].lang_code if len(audio_tracks) > 1 else ""
        resolved_fname = probe.filename or probe.title or "video_url"
        poster_val = str(getattr(probe, "poster_url", "") or meta_hint.get("poster_url") or "")
        overview_val = str(getattr(probe, "overview", "") or meta_hint.get("overview") or "")
        year_val = str(getattr(probe, "year", "") or meta_hint.get("year") or "")
        rating_val = str(getattr(probe, "rating", "") or meta_hint.get("rating") or "")
        orig_title_val = str(getattr(probe, "original_title", "") or meta_hint.get("original_title") or "")
        genres_val = list(getattr(probe, "genres", None) or meta_hint.get("genres") or [])
        langs_val = list(getattr(probe, "languages", None) or meta_hint.get("languages") or [])
        servers_val = list(getattr(probe, "servers", None) or meta_hint.get("servers") or [])

        resolved_ccv_post = getattr(probe, "ccv_post", None) or ccv_post
        resolved_srv_cands = list(getattr(probe, "server_candidates", None) or [])
        if not resolved_srv_cands and resolved_ccv_post is not None:
            if is_mega_mkv_url(url) and list_mega_mkv_server_candidates is not None:
                with contextlib.suppress(Exception):
                    resolved_srv_cands = list_mega_mkv_server_candidates(resolved_ccv_post)
            elif is_gatonplay_url(url) and list_gatonplay_server_candidates is not None:
                with contextlib.suppress(Exception):
                    resolved_srv_cands = list_gatonplay_server_candidates(resolved_ccv_post)
            elif list_compucalitv_server_candidates is not None:
                with contextlib.suppress(Exception):
                    resolved_srv_cands = list_compucalitv_server_candidates(resolved_ccv_post)

        parent_series_url = str(
            (getattr(resolved_ccv_post, "series_url", "") if resolved_ccv_post else "")
            or meta_hint.get("parent_series_url")
            or (getattr(probe, "extra_meta", None) or {}).get("parent_series_url")
            or ""
        ).strip()
        pending_urls[job_id] = {
            "user_id": user_id,
            "user_label": user_label,
            "chat_id": chat_id,
            "url": chosen_url,
            "page_url": url,
            "title": probe.title or resolved_fname,
            "filename": resolved_fname,
            "is_non_video": is_non_video,
            "is_direct_file": bool(probe.is_direct_file),
            "extractor_key": probe.extractor_key,
            "duration": probe.duration,
            "is_live": probe.is_live,
            "headers": headers,
            "cookies": cookies,
            "chapters": chapters,
            "audio_tracks": audio_tracks,
            "audio_lang": default_audio_lang,
            "qualities": list(probe.qualities),
            "ccv_post": resolved_ccv_post,
            "parent_series_url": parent_series_url,
            "server_candidates": resolved_srv_cands,
            "options": opts,
            "save_to_server": False,
            "dedup_key": make_canonical_item_key(url, probe.media_id, probe.extractor_key),
            "poster_url": poster_val,
            "overview": overview_val,
            "year": year_val,
            "rating": rating_val,
            "original_title": orig_title_val,
            "genres": genres_val,
            "languages": langs_val,
            "servers": servers_val,
            "source_site": str(meta_hint.get("source_site") or probe.extractor_key or ""),
            "extra_meta": dict(getattr(probe, "extra_meta", None) or {}),
        }

        if is_non_video:
            pending_urls.pop(job_id, None)
            save_to_server = True
            akind: ActionKind = "leech"
            raw_name = str(probe.filename or probe.title or "archivo")
            norm_raw_name = raw_name.replace(": ", " - ").replace(":", " -")
            safe_title = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in norm_raw_name).strip(" .") or "archivo"
            job_opts = CompressionOptions.from_saved_dict(
                opts.to_dict(),
                send_as_document=True,
            )
            job_filename = safe_title[:120]
            job_source_url = chosen_url
            if probe.extractor_key == "gofile" and "/d/" in str(url or "").lower():
                job_source_url = str(url)
            status_target = await safe_edit_text(
                wait,
                f"⏳ **Archivo no-video detectado. Descargando y guardando en `/ls`...**\n`{DIVIDER}`\n├ **Archivo:** `{safe_code(job_filename, 52)}`",
            )
            job = CompressionJob(
                job_id=job_id,
                user_id=user_id,
                user_label=user_label,
                chat_id=chat_id,
                status_message=status_target,
                filename=job_filename,
                preserve_filename=True,
                options=job_opts,
                source_url=job_source_url,
                download_headers=headers,
                download_cookies=cookies,
                action_kind=akind,
                save_to_server=save_to_server,
                dedup_key=make_canonical_item_key(url, probe.media_id, probe.extractor_key),
                poster_url=poster_val,
                media_meta={
                    "title": str(probe.title or safe_title),
                    "audio_lang": "",
                    "source_site": str(probe.extractor_key or ""),
                    **dict(probe.extra_meta or {}),
                },
            )
            pos = await queue_mgr.enqueue(job)
            await safe_edit_text(
                status_target,
                f"⏳ **Encolado en `/ls` (`#{pos}`)** · `{safe_code(job_filename, 48)}` · 💾 Servidor (48h)",
            )
            return

        dur_txt = human_duration(probe.duration) if probe.duration > 0 else ("EN DIRECTO 🔴" if probe.is_live else "N/D")
        size_txt = f" · `{human_size(probe.direct_size)}`" if probe.direct_size > 0 else ""
        audio_line = (
            f"├ **Pistas de audio:** `{', '.join(t.label for t in audio_tracks[:6])}`\n"
            if len(audio_tracks) > 1
            else ""
        )
        kb = build_url_quality_keyboard(
            job_id,
            probe.qualities,
            has_chapters=bool(chapters),
            audio_tracks=audio_tracks,
            selected_audio_lang=default_audio_lang,
            split_parts_mb=getattr(opts, "split_parts_mb", 0),
            save_to_server=False,
            show_save_option=True,
            has_parent_series=bool(parent_series_url),
        )
        show_ficha = (
            is_compucalitv_url(url)
            or is_mega_mkv_url(url)
            or is_gatonplay_url(url)
            or is_animeyt_url(url)
            or is_animeflv_url(url)
            or bool(genres_val or langs_val or servers_val or (poster_val and overview_val))
        )
        if show_ficha:
            url_l = url.lower()
            pt_ficha = (
                "episodes"
                if (parse_mega_mkv_episode_param(url) or "/episodio" in url_l or "/ver-episode" in url_l or "/episode/" in url_l)
                else (
                    getattr(resolved_ccv_post, "post_type", "")
                    if (is_mega_mkv_url(url) and resolved_ccv_post is not None and getattr(resolved_ccv_post, "post_type", ""))
                    else (
                        "animes"
                        if is_animeyt_url(url) or is_animeflv_url(url) or "/anime" in url_l
                        else ("tvshows" if "/series/" in url_l or "/ver-serie" in url_l or "/serie/" in url_l else "movies")
                    )
                )
            )
            ficha_post = SimpleNamespace(
                title=probe.title or resolved_fname,
                original_title=orig_title_val,
                post_type=pt_ficha,
                year=year_val,
                rating=rating_val,
                runtime_min=int(round(probe.duration / 60)) if probe.duration > 0 else 0,
                genres=genres_val,
                languages=langs_val,
                servers=servers_val,
                overview=overview_val,
            )
            extra_lines: list[str] = []
            if probe.direct_size > 0:
                extra_lines.append(f"📊 **Peso base:** `{human_size(probe.direct_size)}`")
            if len(audio_tracks) > 1:
                extra_lines.append(f"🔊 **Pistas:** `{', '.join(t.label for t in audio_tracks[:6])}`")
            extra_lines.append("👇 **Elige calidad y acción:**")
            card_text = format_compucali_ficha_caption(ficha_post, extra_lines=extra_lines)
        else:
            card_text = (
                f"🌐 **Enlace Detectado**\n"
                f"`{DIVIDER}`\n"
                f"├ **Título:** `{safe_code(probe.title, 52, fallback='video_url')}`\n"
                f"├ **Duración:** `{dur_txt}`{size_txt}\n"
                f"{audio_line}"
                f"└ **Elige calidad y acción:**"
            )
        pending_urls[job_id]["card_text"] = card_text

        if poster_val and hasattr(anchor_msg, "reply_photo"):
            await safe_send_photo_card(
                anchor_msg,
                poster_val,
                card_text,
                reply_markup=kb,
            )
            with contextlib.suppress(Exception):
                await wait.delete()
        else:
            await safe_edit_panel(wait, card_text, reply_markup=kb)

    def _format_search_summary(
        query_text: str,
        results: list[CompucaliSearchResult],
        active_filter: str,
        page: int = 0,
        per_page: int = 6,
    ) -> str:
        filtered = results if active_filter == "all" else [r for r in results if r.post_type == active_filter]
        total = len(filtered)
        total_pages = max(1, (total + per_page - 1) // per_page)
        safe_page = max(0, min(page, total_pages - 1))
        start = safe_page * per_page
        page_items = filtered[start : start + per_page]
        type_lbl = {"all": "Todo", "movies": "Películas", "tvshows": "Series", "animes": "Animes"}.get(active_filter, "Todo")
        lines = [
            "🔎 **HYDROCOMPRESS · BUSCADOR COMPUCALI**",
            f"`{DIVIDER}`",
            "🎯 **CONSULTA**",
            f"├ Término: `{safe_code(query_text, 48)}`",
            f"└ Filtro: `{type_lbl}` · Resultados: `{total}`",
            "",
            "📚 **RESULTADOS DISPONIBLES**",
        ]
        if not page_items:
            lines.append("└ _No hay resultados en esta página._")
        for idx, item in enumerate(page_items, start=start + 1):
            meta_parts = []
            if item.rating and item.rating != "0":
                meta_parts.append(f"⭐ {item.rating}")
            if item.runtime_min > 0:
                meta_parts.append(f"{item.runtime_min}m")
            meta_s = f" · {' · '.join(meta_parts)}" if meta_parts else ""
            lines.append(f"• `{idx}.` **{safe_code(item.title, 52)}**{meta_s}")
        lines.append(f"\n📄 _Página {safe_page + 1}/{total_pages}. Selecciona un título para ver sus opciones._")
        return "\n".join(lines)

    async def _run_compucali_search(message: Message, query_text: str) -> None:
        assert message.from_user is not None
        clean_q = " ".join(query_text.split()).strip()
        if len(clean_q) < 2:
            await safe_reply_text(message, "⚠️ Escribe al menos 2 caracteres para buscar en CompucaliTV.")
            return
        wait = await safe_reply_text(message, f"🔎 **Buscando `{safe_code(clean_q, 48)}` en CompucaliTV...**")
        results = await search_compucalitv(clean_q, limit=0)
        if not results:
            await safe_edit_text(
                wait,
                f"❌ No encontré resultados en CompucaliTV para `{safe_code(clean_q, 48)}`.\n"
                "Prueba con una palabra clave más corta o el título original.",
            )
            return
        if len(pending_searches) > 80:
            for old_k in list(pending_searches.keys())[:20]:
                pending_searches.pop(old_k, None)
        search_id = secrets.token_hex(4)
        pending_searches[search_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "query": clean_q,
            "results": results,
            "filter": "all",
            "page": 0,
        }
        await safe_edit_text(
            wait,
            _format_search_summary(clean_q, results, "all"),
            reply_markup=build_compucali_search_keyboard(search_id, results, active_filter="all", page=0),
            disable_web_page_preview=True,
        )

    def _format_unified_search_summary(
        query_text: str,
        items: list[UnifiedSearchItem],
        active_source: str = "all",
        page: int = 0,
        per_page: int = 6,
    ) -> str:
        donghua_sites = {"seriesdonghua", "donghualife", "xiansear"}
        if active_source == "all":
            filtered = items
        elif active_source == "donghuas":
            filtered = [it for it in items if it.source_site in donghua_sites]
        else:
            filtered = [it for it in items if it.source_site == active_source]
        total = len(filtered)
        total_pages = max(1, (total + per_page - 1) // per_page)
        safe_page = max(0, min(page, total_pages - 1))
        start = safe_page * per_page
        page_items = filtered[start : start + per_page]
        src_lbl = {
            "all": "Todo (Cine, Series, Anime, Donghuas y Manga)",
            "compucalitv": "CompucaliTV", "mega_mkv": "Mega-MKV", "gatonplay": "Gatonplay",
            "animeyt": "AnimeYT", "animeflv": "AnimeFLV", "lacartoons": "LACartoons",
            "submanhwa": "SubManhwa", "olympus": "Olympus", "donghuas": "Donghuas (3 webs)",
            "seriesdonghua": "SeriesDonghua", "donghualife": "DonghuaLife", "xiansear": "Xiansear",
        }.get(active_source, "Todo")
        lines = [
            "🔎 **HYDROCOMPRESS · BUSCADOR UNIFICADO**",
            f"`{DIVIDER}`",
            "🎯 **CONSULTA Y FUENTE**",
            f"├ Término: `{safe_code(query_text, 48)}`",
            f"└ Fuente: `{src_lbl}` · Resultados: `{total}`",
            "",
            "📚 **RESULTADOS DISPONIBLES**",
        ]
        if not page_items:
            lines.append("└ _No hay resultados en esta página._")
        for idx, item in enumerate(page_items, start=start + 1):
            meta_parts: list[str] = [item.site_label]
            if item.year:
                meta_parts.append(item.year)
            if item.rating and item.rating != "0":
                meta_parts.append(f"⭐ {item.rating}")
            lines.append(f"• `{idx}.` {item.site_badge} **{safe_code(item.title, 48)}** · {' · '.join(meta_parts)}")
        lines.append(f"\n📄 _Página {safe_page + 1}/{total_pages}. Selecciona un título para abrir su ficha._")
        return "\n".join(lines)

    async def _run_unified_search(
        message: Message,
        query_text: str,
        *,
        initial_source: str = "all",
    ) -> None:
        assert message.from_user is not None
        clean_q = " ".join(query_text.split()).strip()
        if len(clean_q) < 2:
            await safe_reply_text(message, "⚠️ Escribe al menos 2 caracteres para buscar.")
            return
        src_desc = (
            "Gatonplayseries"
            if initial_source == "gatonplay"
            else "CompucaliTV, Mega-MKV, Gatonplay, AnimeYT, AnimeFLV, LACartoons, Donghuas y Manga"
        )
        wait = await safe_reply_text(
            message,
            f"🔎 **Buscando `{safe_code(clean_q, 48)}` en {src_desc}...**",
        )
        items = await search_unified(clean_q, source=initial_source, limit=0)
        if not items:
            await safe_edit_text(
                wait,
                f"❌ No encontré resultados para `{safe_code(clean_q, 48)}` en {src_desc}.\n"
                "Prueba con una palabra clave más corta o el título original.",
            )
            return
        if len(pending_unified_searches) > 80:
            for old_k in list(pending_unified_searches.keys())[:20]:
                pending_unified_searches.pop(old_k, None)
        search_id = secrets.token_hex(4)
        pending_unified_searches[search_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "query": clean_q,
            "items": items,
            "source": initial_source,
            "page": 0,
        }
        await safe_edit_text(
            wait,
            _format_unified_search_summary(clean_q, items, initial_source, page=0),
            reply_markup=build_unified_search_keyboard(search_id, items, active_source=initial_source, page=0),
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command(["buscar", "search", "compucali", "pelicula"]))
    async def cmd_buscar(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            awaiting_search_users.add(message.from_user.id)
            await safe_reply_text(
                message,
                "🔎 **Buscador Unificado (CompucaliTV + Mega-MKV + Cuevana3w + Anime + Donghuas + Manga)**\n"
                f"`{DIVIDER}`\n"
                "Envíame ahora el **nombre de la película, serie, anime, donghua o manga** que quieres buscar "
                "(o usa `/buscar nombre`, `/cancel` para cancelar).",
            )
            return
        awaiting_search_users.discard(message.from_user.id)
        await _run_unified_search(message, parts[1].strip())

    @app.on_message(filters.command(["gaton", "gatonplay", "gatonplayseries"]))
    async def cmd_gatonplay(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if not arg:
            awaiting_gaton_search_users.add(message.from_user.id)
            awaiting_search_users.discard(message.from_user.id)
            await safe_reply_text(
                message,
                "🎬 **Gatonplayseries (Películas y Series)**\n"
                f"`{DIVIDER}`\n"
                "Envíame ahora el **título a buscar** o un **enlace directo** de `gatonplayseries.com` "
                "(o usa `/gaton nombre`, `/cancel` para cancelar).\n"
                "ℹ️ *Las fichas muestran la contraseña RAR y los enlaces públicos/VIP.*",
            )
            return
        awaiting_gaton_search_users.discard(message.from_user.id)
        m_u = URL_REGEX.search(arg)
        if m_u and (
            is_gatonplay_url(m_u.group(0))
            or is_gatonplay_free_paste_url(m_u.group(0))
            or is_gatonplay_paste_url(m_u.group(0))
        ):
            opts = await _load_user_opts(message.from_user.id)
            await _analyze_and_present_url(
                message,
                m_u.group(0),
                message.from_user.id,
                _user_label(message),
                message.chat.id,
                opts,
            )
            return
        await _run_unified_search(message, arg, initial_source="gatonplay")

    def _format_anime_search_summary(
        query_text: str,
        results: list[Any],
        page: int = 0,
        per_page: int = 6,
        active_source: str = "all",
    ) -> str:
        if active_source in {"animeyt", "animeflv"}:
            filtered = [r for r in results if getattr(r, "source_site", "animeyt") == active_source]
        else:
            filtered = list(results)
        total = len(filtered)
        total_pages = max(1, (total + per_page - 1) // per_page)
        safe_page = max(0, min(page, total_pages - 1))
        start = safe_page * per_page
        page_items = filtered[start : start + per_page]
        src_lbl = {"all": "AnimeYT + AnimeFLV", "animeyt": "AnimeYT", "animeflv": "AnimeFLV"}.get(active_source, "AnimeYT + AnimeFLV")
        lines = [
            "🌸 **HYDROCOMPRESS · BUSCADOR DE ANIME**",
            f"`{DIVIDER}`",
            "🎯 **CONSULTA Y FUENTE**",
            f"├ Término: `{safe_code(query_text, 48)}`",
            f"└ Fuente: `{src_lbl}` · Resultados: `{total}`",
            "",
            "🍥 **ANIMES DISPONIBLES**",
        ]
        if not page_items:
            lines.append("└ _No hay resultados en esta página._")
        for idx, item in enumerate(page_items, start=start + 1):
            src = getattr(item, "source_site", "animeyt")
            badge = getattr(item, "site_badge", "") or ("🍥" if src == "animeflv" else "🌸")
            site_name = getattr(item, "site_label", "") or ("AnimeFLV" if src == "animeflv" else "AnimeYT")
            meta_parts: list[str] = [site_name]
            if getattr(item, "post_type", "") == "pelicula":
                meta_parts.append("Película")
            elif getattr(item, "post_type", "") == "tv":
                meta_parts.append("Serie")
            if getattr(item, "year", ""):
                meta_parts.append(str(item.year))
            lines.append(f"• `{idx}.` {badge} **{safe_code(item.title, 48)}** · {' · '.join(meta_parts)}")
        lines.append(f"\n📄 _Página {safe_page + 1}/{total_pages}. Selecciona un anime para ver sus episodios._")
        return "\n".join(lines)

    async def _run_anime_search(message: Message, query_text: str) -> None:
        assert message.from_user is not None
        clean_q = " ".join(query_text.split()).strip()
        if len(clean_q) < 2:
            await safe_reply_text(message, "⚠️ Escribe al menos 2 caracteres para buscar en AnimeYT / AnimeFLV.")
            return
        wait = await safe_reply_text(message, f"🌸 **Buscando `{safe_code(clean_q, 48)}` en AnimeYT y AnimeFLV...**")
        ayt_task = search_animeyt(clean_q, limit=0) if search_animeyt is not None else asyncio.sleep(0, result=[])
        afv_task = search_animeflv(clean_q, limit=0) if search_animeflv is not None else asyncio.sleep(0, result=[])
        ayt_res, afv_res = await asyncio.gather(ayt_task, afv_task, return_exceptions=True)

        ayt_list: list[UnifiedSearchItem] = []
        if isinstance(ayt_res, list):
            for r in ayt_res:
                ayt_list.append(
                    UnifiedSearchItem(
                        source_site="animeyt",
                        item_id=f"yt_{r.post_id}",
                        title=r.title,
                        url=r.url,
                        post_type=r.post_type or "animes",
                        year=getattr(r, "year", ""),
                        rating=getattr(r, "rating", ""),
                        overview=getattr(r, "overview", ""),
                        poster_url=getattr(r, "poster_url", ""),
                    )
                )
        afv_list: list[UnifiedSearchItem] = []
        if isinstance(afv_res, list):
            for r in afv_res:
                afv_list.append(
                    UnifiedSearchItem(
                        source_site="animeflv",
                        item_id=f"af_{r.post_id}",
                        title=r.title,
                        url=r.url,
                        post_type=r.post_type or "animes",
                        year=getattr(r, "year", ""),
                        rating=getattr(r, "rating", ""),
                        overview=getattr(r, "overview", ""),
                        poster_url=getattr(r, "poster_url", ""),
                    )
                )

        # Intercalar AnimeYT y AnimeFLV para mostrar ambas fuentes arriba
        results: list[UnifiedSearchItem] = []
        seen_urls: set[str] = set()
        for i in range(max(len(ayt_list), len(afv_list))):
            for bucket in (ayt_list, afv_list):
                if i < len(bucket):
                    cand = bucket[i]
                    nu = cand.url.rstrip("/").lower()
                    if nu not in seen_urls:
                        seen_urls.add(nu)
                        results.append(cand)

        if not results:
            await safe_edit_text(
                wait,
                f"❌ No encontré resultados en AnimeYT ni AnimeFLV para `{safe_code(clean_q, 48)}`.\n"
                "Prueba con otra palabra clave o el título original.",
            )
            return
        if len(pending_anime_searches) > 80:
            for old_k in list(pending_anime_searches.keys())[:20]:
                pending_anime_searches.pop(old_k, None)
        search_id = secrets.token_hex(4)
        pending_anime_searches[search_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "query": clean_q,
            "results": results,
            "source": "all",
            "page": 0,
        }
        await safe_edit_text(
            wait,
            _format_anime_search_summary(clean_q, results, page=0, active_source="all"),
            reply_markup=build_animeyt_search_keyboard(
                search_id, results, page=0, active_source="all", show_source_filters=True
            ),
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command(["anime", "animet", "animeyt", "animeflv"]))
    async def cmd_anime(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            awaiting_anime_search_users.add(message.from_user.id)
            await safe_reply_text(
                message,
                "🌸 **Buscador Anime (AnimeYT + AnimeFLV)**\n"
                f"`{DIVIDER}`\n"
                "Envíame ahora el **nombre del anime** que quieres buscar "
                "(o usa `/anime nombre`, `/cancel` para cancelar).",
            )
            return
        awaiting_anime_search_users.discard(message.from_user.id)
        await _run_anime_search(message, parts[1].strip())

    def _format_apk_search_summary(
        query_text: str,
        results: list[ApkSearchResult],
        active_store: str = "all",
        page: int = 0,
        per_page: int = 6,
    ) -> str:
        if active_store in {"uptodown", "apkpure"}:
            filtered = [r for r in results if getattr(r, "store", "") == active_store]
        else:
            filtered = list(results)
        total = len(filtered)
        total_pages = max(1, (total + per_page - 1) // per_page)
        safe_page = max(0, min(page, total_pages - 1))
        start = safe_page * per_page
        page_items = filtered[start : start + per_page]
        store_lbl = {"all": "Uptodown + APKPure", "uptodown": "Uptodown", "apkpure": "APKPure"}.get(active_store, "Uptodown + APKPure")
        lines = [
            "📱 **HYDROCOMPRESS · BUSCADOR DE APLICACIONES**",
            f"`{DIVIDER}`",
            "🎯 **CONSULTA Y TIENDAS**",
            f"├ Término: `{safe_code(query_text, 48)}`",
            f"└ Fuente: `{store_lbl}` · Resultados: `{total}`",
            "",
            "📦 **APLICACIONES DISPONIBLES**",
        ]
        if not page_items:
            lines.append("└ ⚠️ No hay resultados en esta tienda. Prueba cambiar a Todo.")
        for idx, item in enumerate(page_items, start=start + 1):
            badge = "🟢" if getattr(item, "store", "") == "uptodown" else "🔵"
            store_name = "Uptodown" if getattr(item, "store", "") == "uptodown" else "APKPure"
            package = str(getattr(item, "package_id", "") or "").strip()
            suffix = f" · `{safe_code(package, 54)}`" if package else ""
            lines.append(f"• `{idx}.` {badge} **{safe_code(item.title, 48)}** · {store_name}{suffix}")
        lines.append(f"\n📄 _Página {safe_page + 1}/{total_pages}. Elige una aplicación para abrir su ficha._")
        return "\n".join(lines)

    async def _show_apk_details(
        anchor_msg: Message,
        user_id: int,
        user_label: str,
        chat_id: int,
        app_url: str,
        *,
        wait_msg: Message | None = None,
        search_id: str = "",
        hint_item: ApkSearchResult | None = None,
    ) -> bool:
        if fetch_apk_app_details is None:
            return False
        details: ApkAppDetails | None = None
        with contextlib.suppress(Exception):
            details = await fetch_apk_app_details(app_url)
        if details is None:
            if wait_msg is not None:
                await safe_edit_panel(
                    wait_msg,
                    "⚠️ No se pudo cargar la ficha completa desde la tienda en este momento.\n"
                    "Prueba seleccionar la otra tienda (Uptodown / APKPure) o inténtalo más tarde.",
                )
            return False
        if hint_item is not None:
            hint_icon = str(getattr(hint_item, "icon_url", "") or "").strip()
            cur_icon = str(details.icon_url or "").strip()
            hint_valid = (
                bool(hint_icon)
                and not _is_generic_ui_icon_url(hint_icon)
                and not _is_mismatched_chrome_icon(
                    hint_icon,
                    app_title=str(details.title or ""),
                    package_id=str(details.package_id or ""),
                )
            )
            if hint_valid and not is_official_store_icon_url(cur_icon) and (
                not cur_icon
                or ("/icon/" in hint_icon.lower() and "/icon/" not in cur_icon.lower())
                or any(tok in cur_icon.lower() for tok in ("/screen/", "/screenshot", "feature-graphic", "banner"))
            ):
                details.icon_url = hint_icon
            if not details.package_id and getattr(hint_item, "package_id", ""):
                details.package_id = hint_item.package_id
            if not details.developer and getattr(hint_item, "developer", ""):
                details.developer = hint_item.developer

        if len(pending_apk_details) > 80:
            for old_k in list(pending_apk_details.keys())[:20]:
                pending_apk_details.pop(old_k, None)
        ctx_id = secrets.token_hex(4)
        pending_apk_details[ctx_id] = {
            "user_id": user_id,
            "user_label": user_label,
            "chat_id": chat_id,
            "details": details,
            "search_id": search_id,
            "ver_save_to_server": False,
        }
        cap = format_apk_ficha_caption(details)
        kb = build_apk_details_keyboard(
            ctx_id,
            details,
            has_back_to_search=bool(search_id and search_id in pending_apk_searches),
        )
        if details.icon_url and hasattr(anchor_msg, "reply_photo"):
            await safe_send_photo_card(anchor_msg, details.icon_url, cap, reply_markup=kb)
            if wait_msg is not None:
                with contextlib.suppress(Exception):
                    await wait_msg.delete()
        elif wait_msg is not None:
            await safe_edit_panel(wait_msg, cap, reply_markup=kb)
        else:
            await safe_reply_text(anchor_msg, cap, reply_markup=kb)
        return True

    async def _run_apk_search(message: Message, query_text: str) -> None:
        assert message.from_user is not None
        if search_apk_stores is None:
            await safe_reply_text(message, "⚠️ El módulo de búsqueda APK no está disponible.")
            return
        clean_q = " ".join(query_text.split()).strip()
        if is_apk_store_url(clean_q):
            wait = await safe_reply_text(message, "📱 **Cargando ficha APK desde la tienda...**")
            await _show_apk_details(
                message,
                message.from_user.id,
                _user_label(message),
                message.chat.id,
                clean_q,
                wait_msg=wait,
            )
            return
        if len(clean_q) < 2:
            await safe_reply_text(message, "⚠️ Escribe al menos 2 caracteres para buscar en Uptodown y APKPure.")
            return
        wait = await safe_reply_text(
            message,
            f"📱 **Buscando `{safe_code(clean_q, 48)}` en Uptodown y APKPure...**",
        )
        results = await search_apk_stores(clean_q, limit_per_store=0)
        if not results:
            await safe_edit_text(
                wait,
                f"❌ No encontré apps para `{safe_code(clean_q, 48)}` en Uptodown ni APKPure.\n"
                "Prueba con el nombre oficial de la app o el paquete (ej. `com.whatsapp`).",
            )
            return
        if len(pending_apk_searches) > 80:
            for old_k in list(pending_apk_searches.keys())[:20]:
                pending_apk_searches.pop(old_k, None)
        search_id = secrets.token_hex(4)
        pending_apk_searches[search_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "query": clean_q,
            "results": results,
            "store": "all",
            "page": 0,
        }
        await safe_edit_text(
            wait,
            _format_apk_search_summary(clean_q, results, active_store="all", page=0),
            reply_markup=build_apk_search_keyboard(search_id, results, active_store="all", page=0),
            disable_web_page_preview=True,
        )

    @app.on_message(filters.command(["apk", "apks"]))
    async def cmd_apk(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            awaiting_apk_search_users.add(message.from_user.id)
            awaiting_search_users.discard(message.from_user.id)
            awaiting_anime_search_users.discard(message.from_user.id)
            await safe_reply_text(
                message,
                "📱 **Buscador de APKs y XAPKs (Uptodown + APKPure)**\n"
                f"`{DIVIDER}`\n"
                "Envíame ahora el **nombre de la app o juego** (o pega un enlace de Uptodown / APKPure).\n"
                "También puedes usar `/apk nombre` directamente (o `/cancel` para salir).",
            )
            return
        awaiting_apk_search_users.discard(message.from_user.id)
        await _run_apk_search(message, parts[1].strip())

    async def _run_youtube_search(
        message: Message,
        query_text: str,
        *,
        exclude_shorts: bool = True,
    ) -> None:
        assert message.from_user is not None
        if search_youtube is None:
            await safe_reply_text(message, "⚠️ El módulo de búsqueda de YouTube no está disponible.")
            return
        clean_q = " ".join(query_text.split()).strip()
        if len(clean_q) < 2:
            await safe_reply_text(message, "⚠️ Escribe al menos 2 caracteres para buscar en YouTube.")
            return
        wait = await safe_reply_text(
            message,
            f"▶️ **Buscando `{safe_code(clean_q, 48)}` en YouTube...**",
        )
        results = await search_youtube(
            clean_q,
            exclude_shorts=exclude_shorts,
            limit=100,
            bin_dir=config.bin_dir,
            prefer_fast=False,
        )
        if not results:
            await safe_edit_text(
                wait,
                f"❌ No encontré videos de YouTube para `{safe_code(clean_q, 48)}`.\n"
                "Prueba con otra palabra clave o activa Shorts si buscabas un clip corto.",
            )
            return
        if len(pending_youtube_searches) > 80:
            for old_k in list(pending_youtube_searches.keys())[:20]:
                pending_youtube_searches.pop(old_k, None)
        search_id = secrets.token_hex(4)
        pending_youtube_searches[search_id] = {
            "user_id": message.from_user.id,
            "user_label": _user_label(message),
            "chat_id": message.chat.id,
            "query": clean_q,
            "results": results,
            "exclude_shorts": exclude_shorts,
            "page": 0,
        }
        summary_txt = format_youtube_search_summary(
            clean_q,
            results,
            page=0,
            per_page=6,
            exclude_shorts=exclude_shorts,
        )
        kb = build_youtube_search_keyboard(
            search_id,
            results,
            page=0,
            per_page=6,
            exclude_shorts=exclude_shorts,
        )
        lead_thumb = str(getattr(results[0], "thumbnail_url", "") or "").strip()
        if lead_thumb and hasattr(message, "reply_photo"):
            await safe_send_photo_card(message, lead_thumb, summary_txt, reply_markup=kb)
            with contextlib.suppress(Exception):
                await wait.delete()
        else:
            await safe_edit_text(
                wait,
                summary_txt,
                reply_markup=kb,
                disable_web_page_preview=True,
            )

    @app.on_message(filters.command(["youtube", "yt"]))
    async def cmd_youtube(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            awaiting_youtube_search_users.add(message.from_user.id)
            awaiting_search_users.discard(message.from_user.id)
            awaiting_anime_search_users.discard(message.from_user.id)
            awaiting_apk_search_users.discard(message.from_user.id)
            await safe_reply_text(
                message,
                "▶️ **Buscador de YouTube**\n"
                f"`{DIVIDER}`\n"
                "Envíame ahora lo que quieres buscar en YouTube (videos normales; Shorts ocultos por defecto).\n"
                "También puedes usar `/youtube consulta` o escribir `@bot consulta` en cualquier chat (`/cancel` para salir).",
            )
            return
        awaiting_youtube_search_users.discard(message.from_user.id)
        await _run_youtube_search(message, parts[1].strip())

    @app.on_message(
        filters.text
        & ~filters.command(
            [
                "start", "help", "id", "stats", "queue", "cancel", "cancelar", "auto", "ajustes", "misajustes", "config", "canal", "canales", "seguir",
                "buscar", "search", "compucali", "pelicula", "gaton", "gatonplay", "gatonplayseries",
                "futbol", "partidos", "anime", "animet", "animeyt", "animeflv",
                "youtube", "yt", "musica", "music", "letra", "lyrics", "social",
                "apk", "apks", "pcgames", "dodi", "libros", "libro", "manga", "manhwa", "submanhwa", "olympus", "estrenos", "novedades",
                "ranking", "top", "mediainfo", "ss", "setthumb", "delthumb", "setwatermark", "delwatermark",
                "ls", "lsmodo", "pack", "zip", "rar", "7z", "unzip", "extract", "leech", "live", "admin", "usage", "logs", "update",
                "audit", "incidentes", "incidents", "users", "adduser", "deluser", "purge", "cancelall",
                "seturl", "setduckdns", "webapptls",
                "login", "cancellogin", "logout", "setdump", "restart", "reiniciar", "proxy", "setytcookies", "ytcookies",
            ]
        )
    )
    async def on_text_message(_client: Client, message: Message) -> None:
        if not await _authorized(message):
            return
        assert message.from_user is not None
        text = (message.text or "").strip()

        if message.from_user.id in awaiting_ls_pack_name:
            awaiting_ls_pack_name.discard(message.from_user.id)
            if text.lower() in {"cancel", "cancelar", "salir"}:
                await _show_ls_pack_config(message, message.from_user.id, edit=False)
                return
            ctx_pk = _get_ls_sel_ctx(message.from_user.id)
            ctx_pk["name"] = sanitize_archive_stem(text.splitlines()[0].strip())
            await _show_ls_pack_config(message, message.from_user.id, edit=False)
            return

        if message.from_user.id in awaiting_ls_pack_pwd:
            awaiting_ls_pack_pwd.discard(message.from_user.id)
            with contextlib.suppress(Exception):
                await message.delete()
            if text.lower() in {"cancel", "cancelar", "salir"}:
                await _show_ls_pack_config(message, message.from_user.id, edit=False)
                return
            ctx_pk = _get_ls_sel_ctx(message.from_user.id)
            if text.lower() in {"sin", "none", "-", "quitar", "borrar"}:
                ctx_pk["password"] = ""
            else:
                ctx_pk["password"] = text.splitlines()[0].strip()
            await _show_ls_pack_config(message, message.from_user.id, edit=False)
            return

        if message.from_user.id in awaiting_ls_pack_split:
            awaiting_ls_pack_split.discard(message.from_user.id)
            low_sp = text.lower().replace("mb", "").strip()
            if low_sp in {"cancel", "cancelar", "salir"}:
                await _show_ls_pack_config(message, message.from_user.id, edit=False)
                return
            ctx_pk = _get_ls_sel_ctx(message.from_user.id)
            if low_sp in {"0", "sin", "none", "no", "quitar"}:
                ctx_pk["split_mb"] = 0
                await _show_ls_pack_config(message, message.from_user.id, edit=False)
                return
            if not low_sp.isdigit():
                await safe_reply_text(message, "⚠️ Envía un número entero en **MB** (ej. `250`, `700`, `1900`), o `0` para sin dividir.")
                awaiting_ls_pack_split.add(message.from_user.id)
                return
            mb_val = int(low_sp)
            if mb_val < 5 or mb_val > 50000:
                await safe_reply_text(message, "⚠️ El tamaño por parte debe estar entre **`5 MB`** y **`50000 MB`** (o `0` para sin dividir).")
                awaiting_ls_pack_split.add(message.from_user.id)
                return
            ctx_pk["split_mb"] = mb_val
            if mb_val > 2000:
                await safe_reply_text(
                    message,
                    f"ℹ️ Partes de `{mb_val} MB` configuradas *(nota: Telegram estándar limita envíos directos a ~2 GB por archivo).*",
                )
            await _show_ls_pack_config(message, message.from_user.id, edit=False)
            return

        if message.from_user.id in awaiting_ls_search:
            awaiting_ls_search.discard(message.from_user.id)
            ctx_ls = _get_ls_sel_ctx(message.from_user.id)
            rel_cur = str(ctx_ls.get("rel_path") or "")
            if text.lower() in {"cancel", "cancelar", "salir"}:
                await _show_ls(message, message.from_user.id, rel_path=rel_cur, edit=False)
                return
            ctx_ls["search"] = text.splitlines()[0].strip()[:64]
            ctx_ls["page"] = 0
            await _show_ls(message, message.from_user.id, rel_path=rel_cur, edit=False)
            return

        if message.from_user.id in awaiting_ls_rename:
            old_rel = awaiting_ls_rename.pop(message.from_user.id)
            ctx_ls = _get_ls_sel_ctx(message.from_user.id)
            rel_cur = str(ctx_ls.get("rel_path") or "")
            if text.lower() in {"cancel", "cancelar", "salir"}:
                await _show_ls(message, message.from_user.id, rel_path=rel_cur, edit=False, status_banner="ℹ️ Renombrado cancelado.")
                return
            new_name_raw = text.splitlines()[0].strip()
            try:
                new_rel, new_tgt = rename_workspace_entry(config.workspace_dir, config.data_dir, old_rel, new_name_raw)
                if direct_store is not None and hasattr(direct_store, "revoke_workspace_path"):
                    direct_store.revoke_workspace_path(old_rel)
                await _show_ls(
                    message,
                    message.from_user.id,
                    rel_path=rel_cur,
                    edit=False,
                    status_banner=f"✅ Renombrado a `{safe_code(new_tgt.name, 56)}`",
                )
            except Exception as exc:
                await _show_ls(
                    message,
                    message.from_user.id,
                    rel_path=rel_cur,
                    edit=False,
                    status_banner=f"⚠️ No se pudo renombrar: `{safe_code(exc, 120)}`",
                )
            return

        if message.from_user.id in awaiting_ls_mkdir:
            parent_rel = awaiting_ls_mkdir.pop(message.from_user.id)
            if text.lower() in {"cancel", "cancelar", "salir"}:
                await _show_ls(message, message.from_user.id, rel_path=parent_rel, edit=False)
                return
            try:
                _new_rel, new_dir = create_workspace_folder(config.workspace_dir, parent_rel, text.splitlines()[0].strip())
                await _show_ls(
                    message,
                    message.from_user.id,
                    rel_path=parent_rel,
                    edit=False,
                    status_banner=f"📁 Carpeta creada: `{safe_code(new_dir.name, 48)}`",
                )
            except Exception as exc:
                await _show_ls(
                    message,
                    message.from_user.id,
                    rel_path=parent_rel,
                    edit=False,
                    status_banner=f"⚠️ No se pudo crear la carpeta: `{safe_code(exc, 120)}`",
                )
            return

        if message.from_user.id in awaiting_ls_move_mkdir:
            mv_meta = awaiting_ls_move_mkdir.pop(message.from_user.id)
            parent_rel = str(mv_meta.get("parent_rel") or "")
            move_rels = list(mv_meta.get("rels") or [])
            if text.lower() in {"cancel", "cancelar", "salir"}:
                await _show_ls(message, message.from_user.id, rel_path=parent_rel, edit=False)
                return
            try:
                dest_rel, dest_dir = create_workspace_folder(config.workspace_dir, parent_rel, text.splitlines()[0].strip())
                moved_cnt = 0
                mv_errs: list[str] = []
                for s_rel in move_rels:
                    try:
                        move_workspace_entry(config.workspace_dir, config.data_dir, s_rel, dest_rel)
                        if direct_store is not None and hasattr(direct_store, "revoke_workspace_path"):
                            direct_store.revoke_workspace_path(s_rel)
                        moved_cnt += 1
                    except Exception as m_exc:
                        mv_errs.append(str(m_exc)[:60])
                ctx_ls = _get_ls_sel_ctx(message.from_user.id, parent_rel)
                ctx_ls["select_mode"] = False
                ctx_ls["selected"] = set()
                ctx_ls["move_rels"] = []
                banner = f"📂 Movidos `{moved_cnt}` elemento(s) a `/{safe_code(dest_dir.name, 40)}`"
                if mv_errs:
                    banner += f" (fallaron {len(mv_errs)})"
                await _show_ls(message, message.from_user.id, rel_path=parent_rel, edit=False, status_banner=banner)
            except Exception as exc:
                await _show_ls(
                    message,
                    message.from_user.id,
                    rel_path=parent_rel,
                    edit=False,
                    status_banner=f"⚠️ No se pudo crear/mover a la carpeta: `{safe_code(exc, 120)}`",
                )
            return

        if message.from_user.id in awaiting_ls_extract_pwd:
            ext_tok = awaiting_ls_extract_pwd.pop(message.from_user.id)
            with contextlib.suppress(Exception):
                await message.delete()
            if text.lower() in {"cancel", "cancelar", "salir"}:
                await safe_reply_text(message, "❌ Extracción cancelada. El archivo sigue guardado en `/ls`.")
                return
            ext_ctx = pending_ls_extract.get(ext_tok)
            if not ext_ctx:
                await safe_reply_text(message, "⚠️ La sesión de extracción expiró. Abre `/ls` e inténtalo de nuevo.")
                return
            try:
                arc_p = resolve_workspace_path(config.workspace_dir, str(ext_ctx.get("rel_path") or ""))
            except PermissionError:
                await safe_reply_text(message, "⛔ Ruta no permitida.")
                return
            if not arc_p.is_file():
                await safe_reply_text(message, "⚠️ El archivo ya no existe en `/ls`.")
                return
            pwd_in = text.splitlines()[0].strip()
            await _execute_extract_flow(
                message,
                message.from_user.id,
                arc_p,
                password=pwd_in,
                send_after=bool(ext_ctx.get("send_after")),
                edit=False,
                tok=ext_tok,
            )
            return

        if (
            text
            and callable(getattr(queue_mgr, "has_pending_password_prompt", None))
            and queue_mgr.has_pending_password_prompt(message.from_user.id)
            and not (getattr(user_session, "login_in_progress", False) and message.from_user.id == config.owner_id)
        ):
            pwd_cand = text.splitlines()[0].strip()
            if pwd_cand and queue_mgr.submit_password_input(message.from_user.id, pwd_cand):
                return

        m_mag = MAGNET_IN_TEXT_RE.search(text)
        if m_mag and is_magnet_link(m_mag.group(0)):
            awaiting_search_users.discard(message.from_user.id)
            awaiting_anime_search_users.discard(message.from_user.id)
            awaiting_apk_search_users.discard(message.from_user.id)
            awaiting_youtube_search_users.discard(message.from_user.id)
            awaiting_series_selection.pop(message.from_user.id, None)
            await message.reply_text(f"🚫 {TORRENT_DISABLED_MSG}")
            return

        m_url = URL_REGEX.search(text)
        if not m_url:
            uid = message.from_user.id
            if uid in awaiting_series_selection:
                s_job_id, season_num, page = awaiting_series_selection[uid]
                if text.lower() in {"cancel", "cancelar", "salir"}:
                    awaiting_series_selection.pop(uid, None)
                    await safe_reply_text(message, "❌ Selección por texto cancelada.")
                    return
                ctx = pending_series.get(s_job_id)
                if not ctx:
                    awaiting_series_selection.pop(uid, None)
                    await safe_reply_text(message, "⚠️ El panel de serie expiró. Envía el enlace nuevamente.")
                    return
                catalog_obj: SeriesCatalog = ctx["catalog"]
                season_obj = next((s for s in catalog_obj.seasons if s.season_number == season_num), None)
                if not season_obj or not season_obj.episodes:
                    awaiting_series_selection.pop(uid, None)
                    await safe_reply_text(message, "⚠️ Temporada no disponible.")
                    return
                matched_indices, invalid_tokens = parse_series_episode_selection(text, season_obj.episodes)
                if not matched_indices:
                    await safe_reply_text(
                        message,
                        "⚠️ No encontré capítulos válidos en esa lista.\n"
                        "Escribe números o rangos existentes (ej: `1,3,7,9` o `1,3,5-8`, o `cancelar`).",
                    )
                    return
                awaiting_series_selection.pop(uid, None)
                sel_map: dict[int, set[int]] = ctx.setdefault("selected_by_season", {})
                sel_map[season_num] = set(matched_indices)
                ctx["select_mode"] = True
                target_page = matched_indices[0] // 16 if matched_indices else page
                rendered = _series_season_payload(s_job_id, ctx, season_num, page=target_page)
                if rendered is not None:
                    panel_txt, panel_kb = rendered
                    old_panel = ctx.get("panel_message")
                    if old_panel is not None:
                        with contextlib.suppress(Exception):
                            await safe_edit_text(
                                old_panel,
                                panel_txt,
                                reply_markup=panel_kb,
                                disable_web_page_preview=True,
                            )
                    new_panel = await safe_reply_text(
                        message,
                        panel_txt,
                        reply_markup=panel_kb,
                        disable_web_page_preview=True,
                    )
                    ctx["panel_message"] = new_panel
                if invalid_tokens:
                    inv_lbl = ", ".join(invalid_tokens[:8])
                    await safe_reply_text(
                        message,
                        f"✅ Marcados `{len(matched_indices)}` capítulos. Ignorados (no existen): `{safe_code(inv_lbl, 80)}`.",
                    )
                return

            try:
                from handlers.music_handlers import (
                    _present_lyrics_query,
                    _present_music_query,
                    awaiting_lyrics_query_users,
                    awaiting_music_search_users,
                )

                if uid in awaiting_music_search_users:
                    awaiting_music_search_users.discard(uid)
                    await _present_music_query(_client, message, text, config, uid)
                    return
                if uid in awaiting_lyrics_query_users:
                    awaiting_lyrics_query_users.discard(uid)
                    from core.music_tools import clean_track_title_and_artist

                    lyr_t, lyr_a = clean_track_title_and_artist(text, "")
                    await _present_lyrics_query(message, lyr_t or text, lyr_a, uid=uid)
                    return
            except Exception as exc:
                logger.debug("Follow-up de música/letra falló: %s", exc)

            try:
                from handlers.social_handlers import awaiting_social_url_users

                if uid in awaiting_social_url_users:
                    awaiting_social_url_users.discard(uid)
                    await safe_reply_text(
                        message,
                        "⚠️ Envía un enlace válido (<code>https://...</code>) de TikTok, Instagram, X, Facebook, Pinterest o Reddit.",
                        parse_mode=ParseMode.HTML,
                    )
                    return
            except Exception as exc:
                logger.warning("Error verificando URL social en mensaje: %s", exc)

            if uid in awaiting_youtube_search_users:
                awaiting_youtube_search_users.discard(uid)
                await _run_youtube_search(message, text)
                return
            if uid in awaiting_apk_search_users:
                awaiting_apk_search_users.discard(uid)
                await _run_apk_search(message, text)
                return
            if uid in awaiting_anime_search_users:
                awaiting_anime_search_users.discard(uid)
                await _run_anime_search(message, text)
                return
            if uid in awaiting_gaton_search_users:
                awaiting_gaton_search_users.discard(uid)
                await _run_unified_search(message, text, initial_source="gatonplay")
                return
            if uid in awaiting_search_users:
                awaiting_search_users.discard(uid)
                await _run_unified_search(message, text)
                return
            if (
                getattr(message.chat, "type", None) == ChatType.PRIVATE
                and 2 <= len(text) <= 80
                and not text.startswith("/")
                and text.lower() not in {"hola", "ok", "vale", "si", "sí", "no", "gracias", "buenas"}
            ):
                await _run_unified_search(message, text)
            return

        awaiting_search_users.discard(message.from_user.id)
        awaiting_anime_search_users.discard(message.from_user.id)
        awaiting_apk_search_users.discard(message.from_user.id)
        awaiting_youtube_search_users.discard(message.from_user.id)
        awaiting_series_selection.pop(message.from_user.id, None)
        url = m_url.group(0)
        try:
            from core.music_tools import is_music_platform_url
            from handlers.music_handlers import _present_music_query, awaiting_lyrics_query_users, awaiting_music_search_users

            awaiting_lyrics_query_users.discard(message.from_user.id)
            if message.from_user.id in awaiting_music_search_users or is_music_platform_url(url):
                awaiting_music_search_users.discard(message.from_user.id)
                await _present_music_query(_client, message, url, config, message.from_user.id)
                return
        except Exception as exc:
            logger.debug("Auto-detección musical falló para %s: %s", url, exc)

        try:
            from core.social_downloader import is_social_url
            from handlers.social_handlers import _present_social_url, awaiting_social_url_users

            if message.from_user.id in awaiting_social_url_users or (is_social_url(url) and "/intent/" not in url.lower()):
                awaiting_social_url_users.discard(message.from_user.id)
                await _present_social_url(_client, message, url, config, message.from_user.id)
                return
        except Exception as exc:
            logger.debug("Auto-detección social falló para %s: %s", url, exc)

        opts = await _load_user_opts(message.from_user.id)
        await _analyze_and_present_url(
            message,
            url,
            message.from_user.id,
            _user_label(message),
            message.chat.id,
            opts,
        )

    # ──────────────────────── CALLBACKS ────────────────────────

    @app.on_callback_query(filters.regex(r"^ccv:"))
    async def cb_compucali_search(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action, search_id = parts[1], parts[2]
        ctx = pending_searches.get(search_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Búsqueda expirada. Usa /buscar de nuevo.",
            unauthorized_message="No tienes permiso para usar esta búsqueda.",
        ):
            return
        if action == "noop":
            await query.answer()
            return
        if action == "cancel":
            pending_searches.pop(search_id, None)
            await safe_edit_text(query.message, "❌ Búsqueda cerrada.")
            await query.answer()
            return
        results: list[CompucaliSearchResult] = ctx["results"]
        if action == "flt" and len(parts) > 3:
            ctx["filter"] = parts[3]
            ctx["page"] = 0
            await safe_edit_text(
                query.message,
                _format_search_summary(ctx["query"], results, ctx["filter"], page=0),
                reply_markup=build_compucali_search_keyboard(
                    search_id, results, active_filter=ctx["filter"], page=0
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pg" and len(parts) > 3 and parts[3].isdigit():
            ctx["page"] = int(parts[3])
            await safe_edit_text(
                query.message,
                _format_search_summary(ctx["query"], results, ctx["filter"], page=ctx["page"]),
                reply_markup=build_compucali_search_keyboard(
                    search_id, results, active_filter=ctx["filter"], page=ctx["page"]
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pick" and len(parts) > 3 and parts[3].isdigit():
            pid = int(parts[3])
            chosen = next((r for r in results if r.post_id == pid), None)
            if chosen is None:
                await query.answer("Resultado no encontrado.", show_alert=True)
                return
            await query.answer(f"Abriendo {chosen.title[:32]}...")
            opts = await _load_user_opts(ctx["user_id"])
            await _analyze_and_present_url(
                query.message,
                chosen.url,
                ctx["user_id"],
                ctx["user_label"],
                ctx["chat_id"],
                opts,
                wait_msg=None,
                hint_meta={
                    "poster_url": getattr(chosen, "poster_url", ""),
                    "overview": getattr(chosen, "overview", ""),
                    "year": getattr(chosen, "year", ""),
                    "rating": getattr(chosen, "rating", ""),
                    "source_site": "compucalitv",
                },
            )
            return

    @app.on_callback_query(filters.regex(r"^uni:"))
    async def cb_unified_search(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action, search_id = parts[1], parts[2]
        ctx = pending_unified_searches.get(search_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Búsqueda expirada. Usa /buscar de nuevo.",
            unauthorized_message="No tienes permiso para usar esta búsqueda.",
        ):
            return
        if action == "noop":
            await query.answer()
            return
        if action == "cancel":
            pending_unified_searches.pop(search_id, None)
            await safe_edit_text(query.message, "❌ Búsqueda cerrada.")
            await query.answer()
            return
        items: list[UnifiedSearchItem] = ctx["items"]
        if action == "flt" and len(parts) > 3:
            ctx["source"] = parts[3]
            ctx["page"] = 0
            await safe_edit_text(
                query.message,
                _format_unified_search_summary(ctx["query"], items, ctx["source"], page=0),
                reply_markup=build_unified_search_keyboard(
                    search_id, items, active_source=ctx["source"], page=0
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pg" and len(parts) > 3 and parts[3].isdigit():
            ctx["page"] = int(parts[3])
            await safe_edit_text(
                query.message,
                _format_unified_search_summary(ctx["query"], items, ctx["source"], page=ctx["page"]),
                reply_markup=build_unified_search_keyboard(
                    search_id, items, active_source=ctx["source"], page=ctx["page"]
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pick" and len(parts) > 3:
            item_id = parts[3]
            chosen = next((it for it in items if it.item_id == item_id), None)
            if chosen is None:
                await query.answer("Resultado no encontrado.", show_alert=True)
                return
            await query.answer(f"Abriendo {chosen.title[:32]}...")
            opts = await _load_user_opts(ctx["user_id"])
            await _analyze_and_present_url(
                query.message,
                chosen.url,
                ctx["user_id"],
                ctx["user_label"],
                ctx["chat_id"],
                opts,
                wait_msg=None,
                hint_meta={
                    "poster_url": chosen.poster_url,
                    "overview": chosen.overview,
                    "year": chosen.year,
                    "rating": chosen.rating,
                    "source_site": chosen.source_site,
                },
            )
            return

    @app.on_callback_query(filters.regex(r"^ayt:"))
    async def cb_animeyt_search(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action, search_id = parts[1], parts[2]
        ctx = pending_anime_searches.get(search_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Búsqueda expirada. Usa /anime de nuevo.",
            unauthorized_message="No tienes permiso para usar esta búsqueda.",
        ):
            return
        if action == "noop":
            await query.answer()
            return
        if action == "cancel":
            pending_anime_searches.pop(search_id, None)
            await safe_edit_text(query.message, "❌ Búsqueda cerrada.")
            await query.answer()
            return
        results: list[Any] = ctx["results"]
        cur_src = str(ctx.get("source") or "all")
        if action == "flt" and len(parts) > 3:
            ctx["source"] = parts[3]
            ctx["page"] = 0
            await safe_edit_text(
                query.message,
                _format_anime_search_summary(ctx["query"], results, page=0, active_source=ctx["source"]),
                reply_markup=build_animeyt_search_keyboard(
                    search_id, results, page=0, active_source=ctx["source"], show_source_filters=True
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pg" and len(parts) > 3 and parts[3].isdigit():
            ctx["page"] = int(parts[3])
            await safe_edit_text(
                query.message,
                _format_anime_search_summary(ctx["query"], results, page=ctx["page"], active_source=cur_src),
                reply_markup=build_animeyt_search_keyboard(
                    search_id, results, page=ctx["page"], active_source=cur_src, show_source_filters=True
                ),
                disable_web_page_preview=True,
            )
            await query.answer()
            return
        if action == "pick" and len(parts) > 3:
            pid = parts[3]
            chosen = next(
                (
                    r
                    for r in results
                    if getattr(r, "item_id", "") == pid
                    or getattr(r, "post_id", "") == pid
                    or getattr(r, "slug", "") == pid
                ),
                None,
            )
            if chosen is None:
                await query.answer("Resultado no encontrado.", show_alert=True)
                return
            await query.answer(f"Abriendo {chosen.title[:32]}...")
            opts = await _load_user_opts(ctx["user_id"])
            await _analyze_and_present_url(
                query.message,
                chosen.url,
                ctx["user_id"],
                ctx["user_label"],
                ctx["chat_id"],
                opts,
                wait_msg=None,
                hint_meta={
                    "poster_url": getattr(chosen, "poster_url", ""),
                    "overview": getattr(chosen, "overview", ""),
                    "year": getattr(chosen, "year", ""),
                    "rating": getattr(chosen, "rating", ""),
                    "source_site": getattr(chosen, "source_site", ""),
                },
            )
            return

    async def _enqueue_apk_job(
        q_obj: CallbackQuery,
        ctx_obj: dict[str, Any],
        *,
        version_opt: Any = None,
        save_to_server: bool = False,
    ) -> None:
        details: ApkAppDetails = ctx_obj["details"]
        chosen_url = str(getattr(version_opt, "url", "") or details.latest_download_page or details.url)
        raw_chosen_ver = str(getattr(version_opt, "version", "") or details.version or "")
        chosen_ver = clean_apk_version(raw_chosen_ver, title=details.title)
        chosen_ptype = str(getattr(version_opt, "package_type", "") or details.package_type or "APK").upper()
        chosen_size_txt = str(getattr(version_opt, "size_text", "") or details.size_text or "")

        fname = build_apk_filename(
            details.title,
            version=chosen_ver,
            package_id=details.package_id,
            package_type=chosen_ptype,
        )
        base_opts = await _load_user_opts(ctx_obj["user_id"])
        job_opts = CompressionOptions.from_saved_dict(
            base_opts.to_dict(),
            watermark_text=base_opts.watermark_text,
            watermark_pos=base_opts.watermark_pos,
            send_as_document=True,
        )
        is_photo_card = bool(getattr(q_obj.message, "photo", None) or getattr(q_obj.message, "caption", None))
        dest_tag = " · 💾 /ls (48h)" if save_to_server else ""
        clean_lbl = safe_code(fname, 48, fallback="app.apk")
        if is_photo_card:
            with contextlib.suppress(Exception):
                await q_obj.message.edit_reply_markup(None)
            status_target = await safe_reply_text(
                q_obj.message,
                f"⏳ **Encolando paquete...** · `{clean_lbl}`{dest_tag}",
            )
        else:
            status_target = q_obj.message

        job_id = secrets.token_hex(4)
        job = CompressionJob(
            job_id=job_id,
            user_id=ctx_obj["user_id"],
            user_label=ctx_obj["user_label"],
            chat_id=ctx_obj["chat_id"],
            status_message=status_target,
            filename=fname,
            preserve_filename=True,
            options=job_opts,
            source_url=chosen_url,
            action_kind="leech",
            save_to_server=save_to_server,
            dedup_key=make_canonical_item_key(
                f"{details.store}:{details.package_id or details.url}:{chosen_ver or 'latest'}"
            ),
            poster_url=str(details.icon_url or ""),
            media_meta={
                "title": str(details.title or fname),
                "rating": str(details.rating or ""),
                "overview": str(details.overview or ""),
                "source_site": str(details.store or ""),
                "apk_package": str(details.package_id or ""),
                "apk_version": chosen_ver,
                "apk_format": chosen_ptype,
                "apk_store": str(details.store or ""),
                "apk_developer": str(details.developer or ""),
                "apk_android_req": str(getattr(version_opt, "android_req", "") or details.android_req or ""),
                "apk_size_text": chosen_size_txt,
            },
        )
        pos = await queue_mgr.enqueue(job)
        await safe_edit_text(
            status_target,
            f"⏳ **APK en cola (`#{pos}`)** · `{clean_lbl}` (`{chosen_ptype}`){dest_tag}",
        )
        await q_obj.answer("Paquete añadido a la cola.")

    @app.on_callback_query(filters.regex(r"^apk:"))
    async def cb_apk_actions(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action, key_id = parts[1], parts[2]
        if action in {"noop", "vnoop"}:
            await query.answer()
            return

        # Acciones sobre la lista de búsqueda
        if action in {"flt", "pg", "pick", "cancel"}:
            s_ctx = pending_apk_searches.get(key_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=config.owner_id,
                resource_exists=bool(s_ctx),
                expired_message="Búsqueda APK expirada. Usa /apk de nuevo.",
                unauthorized_message="No tienes permiso para usar esta búsqueda APK.",
            ):
                return
            if action == "cancel":
                pending_apk_searches.pop(key_id, None)
                await safe_edit_text(query.message, "❌ Búsqueda APK cerrada.")
                await query.answer()
                return
            results: list[ApkSearchResult] = s_ctx["results"]
            cur_store = str(s_ctx.get("store") or "all")
            if action == "flt" and len(parts) > 3:
                s_ctx["store"] = parts[3]
                s_ctx["page"] = 0
                await safe_edit_text(
                    query.message,
                    _format_apk_search_summary(s_ctx["query"], results, s_ctx["store"], page=0),
                    reply_markup=build_apk_search_keyboard(key_id, results, active_store=s_ctx["store"], page=0),
                    disable_web_page_preview=True,
                )
                await query.answer()
                return
            if action == "pg" and len(parts) > 3 and parts[3].isdigit():
                s_ctx["page"] = int(parts[3])
                await safe_edit_text(
                    query.message,
                    _format_apk_search_summary(s_ctx["query"], results, cur_store, page=s_ctx["page"]),
                    reply_markup=build_apk_search_keyboard(
                        key_id, results, active_store=cur_store, page=s_ctx["page"]
                    ),
                    disable_web_page_preview=True,
                )
                await query.answer()
                return
            if action == "pick" and len(parts) > 3:
                item_id = parts[3]
                chosen = next((r for r in results if getattr(r, "item_id", "") == item_id), None)
                if chosen is None:
                    await query.answer("Aplicación no encontrada.", show_alert=True)
                    return
                await query.answer(f"Cargando ficha de {chosen.title[:28]}...")
                loading_apk = await safe_reply_text(
                    query.message,
                    f"📱 **Cargando ficha de `{safe_code(chosen.title, 48)}`...**",
                )
                await _show_apk_details(
                    query.message,
                    s_ctx["user_id"],
                    s_ctx["user_label"],
                    s_ctx["chat_id"],
                    chosen.url,
                    wait_msg=loading_apk,
                    search_id=key_id,
                    hint_item=chosen,
                )
                return

        # Acciones sobre ficha APK y selector de versiones
        d_ctx = pending_apk_details.get(key_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=d_ctx.get("user_id") if d_ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(d_ctx),
            expired_message="Ficha APK expirada. Usa /apk de nuevo.",
            unauthorized_message="No tienes permiso para gestionar esta ficha APK.",
        ):
            return
        details: ApkAppDetails = d_ctx["details"]
        search_id = str(d_ctx.get("search_id") or "")

        if action == "close":
            pending_apk_details.pop(key_id, None)
            await safe_edit_panel(query.message, "❌ Ficha APK cerrada.")
            await query.answer()
            return
        if action == "backsrc":
            s_ctx = pending_apk_searches.get(search_id)
            if not await authorize_callback_owner(
                query,
                resource_owner_id=s_ctx.get("user_id") if s_ctx else None,
                bot_owner_id=config.owner_id,
                resource_exists=bool(s_ctx),
                expired_message="Lista de resultados expirada.",
                unauthorized_message="No tienes permiso para usar esta búsqueda APK.",
            ):
                return
            pending_apk_details.pop(key_id, None)
            sum_txt = _format_apk_search_summary(
                s_ctx["query"], s_ctx["results"], s_ctx.get("store", "all"), page=int(s_ctx.get("page") or 0)
            )
            src_kb = build_apk_search_keyboard(
                search_id, s_ctx["results"], active_store=s_ctx.get("store", "all"), page=int(s_ctx.get("page") or 0)
            )
            if getattr(query.message, "photo", None):
                await safe_reply_text(query.message, sum_txt, reply_markup=src_kb, disable_web_page_preview=True)
                with contextlib.suppress(Exception):
                    await query.message.delete()
            else:
                await safe_edit_panel(query.message, sum_txt, reply_markup=src_kb)
            await query.answer()
            return
        if action in {"dl", "ls"}:
            pending_apk_details.pop(key_id, None)
            await _enqueue_apk_job(query, d_ctx, save_to_server=(action == "ls"))
            return
        if action in {"vers", "vpg", "vdest", "vficha", "vdl"}:
            versions = list(details.versions or [])
            if action == "vficha":
                cap = format_apk_ficha_caption(details)
                kb = build_apk_details_keyboard(
                    key_id,
                    details,
                    has_back_to_search=bool(search_id and search_id in pending_apk_searches),
                )
                await safe_edit_panel(query.message, cap, reply_markup=kb)
                await query.answer()
                return
            if not versions:
                await query.answer("No hay otras versiones listadas para esta app.", show_alert=True)
                return
            pg = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            if action == "vdest":
                d_ctx["ver_save_to_server"] = not bool(d_ctx.get("ver_save_to_server"))
            if action == "vdl":
                v_idx = pg
                if v_idx < 0 or v_idx >= len(versions):
                    await query.answer("Versión no disponible.", show_alert=True)
                    return
                chosen_opt = versions[v_idx]
                save_srv = bool(d_ctx.get("ver_save_to_server"))
                pending_apk_details.pop(key_id, None)
                await _enqueue_apk_job(query, d_ctx, version_opt=chosen_opt, save_to_server=save_srv)
                return

            ver_cap = (
                f"📚 **Versiones disponibles · {safe_code(details.title, 48)}**\n"
                f"`{DIVIDER}`\n"
                f"├ **Paquete:** `{safe_code(details.package_id or 'N/D', 52)}`\n"
                f"├ **Versiones encontradas:** `{len(versions)}`\n"
                "└ **Pulsa una versión para descargarla directamente:**"
            )
            ver_kb = build_apk_versions_keyboard(
                key_id,
                versions,
                page=pg,
                save_to_server=bool(d_ctx.get("ver_save_to_server")),
            )
            await safe_edit_panel(query.message, ver_cap, reply_markup=ver_kb)
            await query.answer()
            return

    @app.on_callback_query(filters.regex(r"^menu:"))
    async def cb_menu(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        uid = query.from_user.id
        is_owner = uid == config.owner_id
        act = (query.data or "").split(":", 1)[1]

        if act == "home":
            _clear_user_awaiting_inputs(uid)
            txt, kb = await _build_home_panel(uid)
            await safe_edit_text(query.message, txt, reply_markup=kb)
            await query.answer()
            return

        if act == "cancel_input":
            _clear_user_awaiting_inputs(uid)
            txt, kb = await _build_home_panel(uid)
            await safe_edit_text(query.message, txt, reply_markup=kb)
            await query.answer("Entrada cancelada.")
            return

        if act == "buscar":
            _clear_user_awaiting_inputs(uid)
            awaiting_search_users.add(uid)
            await safe_edit_text(
                query.message,
                "🔎 **Buscador Unificado**\n"
                f"`{DIVIDER}`\n"
                "Busca al instante en **CompucaliTV + Cuevana3w + Anime + Donghuas + Manga**.\n\n"
                "💬 Envíame ahora el **nombre de la película, serie, anime o manga**:",
                reply_markup=build_search_prompt_keyboard(),
            )
            await query.answer("Escribe el título a buscar.")
            return

        if act == "animet":
            _clear_user_awaiting_inputs(uid)
            awaiting_anime_search_users.add(uid)
            await safe_edit_text(
                query.message,
                "🌸 **Buscador de Anime (AnimeYT + AnimeFLV)**\n"
                f"`{DIVIDER}`\n"
                "💬 Envíame ahora el **nombre del anime** que deseas buscar:",
                reply_markup=build_search_prompt_keyboard(),
            )
            await query.answer("Escribe el nombre del anime.")
            return

        if act == "gaton":
            _clear_user_awaiting_inputs(uid)
            awaiting_gaton_search_users.add(uid)
            await safe_edit_text(
                query.message,
                "🎬 **Buscador de Cine y Series (Gatonplayseries)**\n"
                f"`{DIVIDER}`\n"
                "💬 Envíame el **título** o pega un **enlace** de `gatonplayseries.com`:",
                reply_markup=build_search_prompt_keyboard(),
            )
            await query.answer("Escribe la película o serie.")
            return

        if act == "apk":
            _clear_user_awaiting_inputs(uid)
            awaiting_apk_search_users.add(uid)
            await safe_edit_text(
                query.message,
                "📱 **Buscador de APKs y XAPKs (Uptodown + APKPure)**\n"
                f"`{DIVIDER}`\n"
                "💬 Envíame el **nombre de la app o juego** (o pega un enlace):",
                reply_markup=build_search_prompt_keyboard(),
            )
            await query.answer("Escribe el nombre de la app.")
            return

        if act == "libros":
            from handlers.books_handlers import awaiting_books_search_users

            _clear_user_awaiting_inputs(uid)
            awaiting_books_search_users.add(uid)
            await safe_edit_text(
                query.message,
                "📚 **Buscador de Libros en Español**\n"
                f"`{DIVIDER}`\n"
                "💬 Envíame el **título, autor o temática**:\n"
                "*(Ej: `Don Quijote`, `autor:Julio Verne`, `tema:historia`)*",
                reply_markup=build_search_prompt_keyboard(),
            )
            await query.answer("Escribe tu búsqueda de libro.")
            return

        if act == "manga":
            from handlers.manga_handlers import awaiting_manga_search_users

            _clear_user_awaiting_inputs(uid)
            awaiting_manga_search_users.add(uid)
            await safe_edit_text(
                query.message,
                "📖 **Buscador de Manga / Manhwa (SubManhwa + Olympus)**\n"
                f"`{DIVIDER}`\n"
                "💬 Envíame el **nombre del manga** o pega el enlace de la serie:",
                reply_markup=build_search_prompt_keyboard(),
            )
            await query.answer("Escribe el nombre del manga.")
            return

        if act == "pcgames":
            from handlers.pcgames_handlers import awaiting_pcgames_search_users

            _clear_user_awaiting_inputs(uid)
            awaiting_pcgames_search_users.add(uid)
            await safe_edit_text(
                query.message,
                "🎮 **Buscador de Juegos PC (Gamezfull + DODI Repacks)**\n"
                f"`{DIVIDER}`\n"
                "💬 Envíame el **nombre del juego** o pega su enlace:",
                reply_markup=build_search_prompt_keyboard(),
            )
            await query.answer("Escribe el nombre del juego.")
            return

        if act == "youtube":
            _clear_user_awaiting_inputs(uid)
            awaiting_youtube_search_users.add(uid)
            await safe_edit_text(
                query.message,
                "▶️ **Buscador de YouTube**\n"
                f"`{DIVIDER}`\n"
                "💬 Envíame lo que quieres buscar (o pega un enlace de YouTube):",
                reply_markup=build_search_prompt_keyboard(),
            )
            await query.answer("Escribe tu búsqueda de YouTube.")
            return

        if act == "estrenos":
            await query.answer("Cargando estrenos...")
            user_lbl = f"@{query.from_user.username}" if query.from_user.username else (query.from_user.first_name or str(uid))
            await _present_compucali_catalog(
                query.message,
                uid,
                user_lbl,
                query.message.chat.id,
                route_type="estrenos",
                wait_msg=query.message,
                site="compucalitv",
            )
            return

        if act == "futbol":
            await query.answer("Abriendo Fútbol Libre...")
            await safe_edit_text(
                query.message,
                "⚽ **Fútbol Libre**\n"
                f"`{DIVIDER}`\n"
                "Usa el comando `/futbol` para abrir la agenda de partidos y transmisión en vivo.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menú", callback_data="menu:home")]]),
            )
            return

        if act == "settings":
            txt, kb = await _build_settings_panel(uid)
            await safe_edit_text(query.message, txt, reply_markup=kb)
            await query.answer()
            return

        if act in {"toggle_auto", "toggle_auto_cfg"}:
            u = await db.get_user(uid)
            nxt = not (u.auto_mode if u else False)
            await db.set_auto_mode(uid, nxt)
            if act == "toggle_auto_cfg":
                txt, kb = await _build_settings_panel(uid)
                await safe_edit_text(query.message, txt, reply_markup=kb)
            else:
                txt, kb = await _build_home_panel(uid)
                await safe_edit_text(query.message, txt, reply_markup=kb)
            await query.answer(f"Modo Lotes {'ON' if nxt else 'OFF'}")
            return

        if act.startswith("ujobs:"):
            raw_n = act.split(":", 1)[1].strip()
            if not raw_n.isdigit():
                await query.answer("Valor inválido.", show_alert=True)
                return
            req_n = int(raw_n)
            if hasattr(queue_mgr, "set_user_pref_cap"):
                applied = await queue_mgr.set_user_pref_cap(uid, req_n)
            else:
                applied = max(1, min(int(getattr(config, "max_user_concurrent_jobs", 1) or 1), req_n))
            txt, kb = await _build_settings_panel(uid)
            await safe_edit_text(query.message, txt, reply_markup=kb)
            if applied == 1:
                await query.answer("Límite estricto: 1 (en orden FIFO).")
            else:
                await query.answer(f"Límite estricto: {applied} simultáneas.")
            return

        if act == "toggle_doc":
            u = await db.get_user(uid)
            nxt_doc = not bool(u and getattr(u, "send_as_document", False))
            await db.set_send_as_document(uid, nxt_doc)
            txt, kb = await _build_settings_panel(uid)
            await safe_edit_text(query.message, txt, reply_markup=kb)
            await query.answer(f"Modo de envío: {'Documento' if nxt_doc else 'Video'}")
            return

        if act == "toggle_lscapture":
            cur_ls = await _get_ls_capture_mode(uid)
            nxt_ls = not cur_ls
            await _set_ls_capture_mode(uid, nxt_ls)
            txt, kb = await _build_settings_panel(uid)
            await safe_edit_text(query.message, txt, reply_markup=kb)
            await query.answer(f"Captura /ls: {'ON' if nxt_ls else 'OFF'}")
            return

        if act == "cycle_wm_pos":
            u = await db.get_user(uid)
            wm_txt = str(getattr(u, "watermark_text", "") or "") if u else ""
            if not wm_txt:
                await query.answer("No tienes marca de agua activa.", show_alert=True)
                return
            pos_order = ["br", "bl", "tl", "tr"]
            cur_pos = str(getattr(u, "watermark_pos", "br") or "br").lower()
            nxt_pos = pos_order[(pos_order.index(cur_pos) + 1) % len(pos_order)] if cur_pos in pos_order else "br"
            await db.set_watermark(uid, wm_txt, nxt_pos)
            txt, kb = await _build_settings_panel(uid)
            await safe_edit_text(query.message, txt, reply_markup=kb)
            await query.answer(f"Posición de marca: {nxt_pos.upper()}")
            return

        if act == "clear_canal":
            await db.set_output_channel(uid, None)
            txt, kb = await _build_settings_panel(uid)
            await safe_edit_text(query.message, txt, reply_markup=kb)
            await query.answer("Destino restablecido a este chat.")
            return

        if act == "del_thumb":
            await db.set_custom_thumb(uid, None)
            txt, kb = await _build_settings_panel(uid)
            await safe_edit_text(query.message, txt, reply_markup=kb)
            await query.answer("🗑️ Miniatura personalizada eliminada.")
            return

        if act == "del_wm":
            await db.set_watermark(uid, "")
            txt, kb = await _build_settings_panel(uid)
            await safe_edit_text(query.message, txt, reply_markup=kb)
            await query.answer("🗑️ Marca de agua eliminada.")
            return

        if act == "tip_canal":
            await safe_edit_text(
                query.message,
                "🎯 **Configurar Canal o Grupo Destino (`/canal`)**\n"
                f"`{DIVIDER}`\n"
                "├ **En un grupo:** envía `/canal aqui` dentro del grupo.\n"
                "├ **En un canal:** pon al bot como admin y envía `/canal @tu_canal` o `/canal -100ID`.\n"
                "└ **Volver al chat privado:** envía `/canal off`.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver a Ajustes", callback_data="menu:settings")]]),
            )
            await query.answer()
            return

        if act == "tip_thumb":
            await safe_edit_text(
                query.message,
                "🖼️ **Miniatura y Marca de Agua**\n"
                f"`{DIVIDER}`\n"
                "├ **Miniatura:** responde a una foto con `/setthumb`.\n"
                "└ **Marca de agua:** envía `/setwatermark br @TuCanal` (`tl|tr|bl|br`).",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver a Ajustes", callback_data="menu:settings")]]),
            )
            await query.answer()
            return

        if act == "stats":
            await safe_edit_text(
                query.message,
                await _build_stats_text(),
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("⚙️ Ajustes", callback_data="menu:settings"),
                            InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
                        ]
                    ]
                ),
            )
            await query.answer()
            return

        if act == "queue":
            await safe_edit_text(
                query.message,
                _build_queue_text(),
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🔄 Refrescar", callback_data="menu:queue"),
                            InlineKeyboardButton("🏠 Menú", callback_data="menu:home"),
                        ]
                    ]
                ),
            )
            await query.answer()
            return

        if act == "help":
            await safe_edit_text(
                query.message,
                format_help_card("main", is_owner=is_owner),
                reply_markup=build_help_keyboard("main", is_owner=is_owner),
            )
            await query.answer()
            return

        if act.startswith("help_cat:"):
            cat = act.split(":", 1)[1]
            if cat == "admin" and not is_owner:
                cat = "main"
            await safe_edit_text(
                query.message,
                format_help_card(cat, is_owner=is_owner),
                reply_markup=build_help_keyboard(cat, is_owner=is_owner),
            )
            await query.answer()
            return

    @app.on_callback_query(filters.regex(r"^opt:"))
    async def cb_compress_opt(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) != 3:
            return
        _, action, job_id = parts
        ctx = pending_compress.get(job_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Esta sesión de opciones expiró.",
            unauthorized_message="No tienes permiso para gestionar esta sesión.",
        ):
            return

        opts: CompressionOptions = ctx["options"]
        if action == "cancel":
            pending_compress.pop(job_id, None)
            await query.message.edit_text("❌ Compresión cancelada.")
            await query.answer()
            return

        if action == "codec":
            order = ["x265", "x264", "av1"]
            opts.codec = order[(order.index(opts.codec) + 1) % len(order)] if opts.codec in order else "x265"
        elif action == "crf":
            order = [22, 24, 26, 28, 30, 32]
            opts.target_mb = 0
            opts.crf = order[(order.index(opts.crf) + 1) % len(order)] if opts.crf in order else 26
        elif action == "res":
            order = ["original", "1080", "720", "480", "360"]
            opts.resolution = order[(order.index(opts.resolution) + 1) % len(order)] if opts.resolution in order else "original"
        elif action == "preset":
            order = ["ultrafast", "veryfast", "fast", "medium", "slow"]
            opts.preset = order[(order.index(opts.preset) + 1) % len(order)] if opts.preset in order else "medium"
        elif action == "audio":
            order = ["aac_128", "aac_96", "opus_96", "copy", "mute"]
            opts.audio_mode = order[(order.index(opts.audio_mode) + 1) % len(order)] if opts.audio_mode in order else "aac_128"
        elif action == "cont":
            opts.container = "mkv" if opts.container == "mp4" else "mp4"
        elif action == "fps":
            order = [0, 30, 24]
            opts.fps_limit = order[(order.index(opts.fps_limit) + 1) % len(order)] if opts.fps_limit in order else 0
        elif action == "doc":
            opts.send_as_document = not opts.send_as_document
            await db.set_send_as_document(ctx["user_id"], opts.send_as_document)
        elif action == "hdr":
            opts.hdr_to_sdr = not opts.hdr_to_sdr
        elif action == "crop":
            opts.auto_crop = not opts.auto_crop
        elif action == "subs":
            opts.burn_subtitles = not opts.burn_subtitles
        elif action == "loud":
            opts.loudnorm = not opts.loudnorm
        elif action == "deband":
            opts.deband = not opts.deband
        elif action == "bloat":
            opts.anti_bloat = not opts.anti_bloat
        elif action == "parts":
            cur_p = int(getattr(opts, "split_parts_mb", 0) or 0)
            opts.split_parts_mb = (
                PART_SIZE_CYCLE[(PART_SIZE_CYCLE.index(cur_p) + 1) % len(PART_SIZE_CYCLE)]
                if cur_p in PART_SIZE_CYCLE
                else -1
            )
        elif action == "dest":
            ctx["save_to_server"] = not bool(ctx.get("save_to_server"))
        elif action == "save":
            await db.save_default_options(ctx["user_id"], opts.to_dict())
            await query.answer("✅ Preset guardado como predeterminado.", show_alert=True)
            return
        elif action == "pack":
            pending_compress.pop(job_id, None)
            uid = int(ctx["user_id"])
            local_p: Path | None = ctx.get("local_input_path")
            src_msg: Message | None = ctx.get("source_message")
            fname_v = str(ctx.get("filename") or "video.mp4")
            if local_p is not None and local_p.is_file():
                target_p = local_p
            elif src_msg is not None:
                await safe_edit_text(query.message, f"📥 **Guardando `{safe_code(fname_v, 42)}` en `/ls` para empaquetar...**")
                dest_v = unique_workspace_path(config.workspace_dir, fname_v)
                dl_res = await app.download_media(src_msg, file_name=str(dest_v))
                if not dl_res or not dest_v.exists():
                    await safe_edit_text(query.message, f"❌ No se pudo descargar `{safe_code(fname_v, 42)}` desde Telegram.")
                    return
                register_workspace_ttl(config.workspace_dir, config.data_dir, dest_v)
                target_p = dest_v
            else:
                await query.answer("No se encontró el archivo de origen.", show_alert=True)
                return
            ws_res = config.workspace_dir.resolve()
            try:
                rel_v = target_p.resolve().relative_to(ws_res).as_posix()
            except ValueError:
                dest_v = unique_workspace_path(config.workspace_dir, target_p.name)
                await asyncio.to_thread(shutil.copy2, target_p, dest_v)
                register_workspace_ttl(config.workspace_dir, config.data_dir, dest_v)
                rel_v = dest_v.resolve().relative_to(ws_res).as_posix()
            parent_rel = Path(rel_v).parent.as_posix()
            ctx_sel = _get_ls_sel_ctx(uid, "" if parent_rel == "." else parent_rel)
            ctx_sel["rel_path"] = "" if parent_rel == "." else parent_rel
            ctx_sel["select_mode"] = True
            ctx_sel["selected"] = {rel_v}
            ctx_sel["name"] = sanitize_archive_stem(target_p.name)
            ctx_sel["back_to_ls"] = True
            await _show_ls_pack_config(query.message, uid, edit=True)
            await query.answer()
            return
        elif action == "remux_ui":
            pending_compress.pop(job_id, None)
            await query.answer("Inspeccionando pistas...")
            await _open_remux_panel(
                status_msg=query.message,
                job_id=job_id,
                user_id=ctx["user_id"],
                user_label=ctx["user_label"],
                chat_id=ctx["chat_id"],
                filename=ctx["filename"],
                expected_size=ctx["expected_size"],
                options=opts,
                source_message=ctx.get("source_message"),
                local_input_path=ctx.get("local_input_path"),
                save_to_server=bool(ctx.get("save_to_server")),
            )
            return
        elif action in {"go", "sample", "remux_mp4", "audio_mp3"}:
            pending_compress.pop(job_id, None)
            if action == "sample":
                opts.sample_sec = 15
            akind: ActionKind = (
                "remux_mp4" if action == "remux_mp4" else ("audio_mp3" if action == "audio_mp3" else "compress")
            )
            save_srv = bool(ctx.get("save_to_server"))
            job = CompressionJob(
                job_id=job_id,
                user_id=ctx["user_id"],
                user_label=ctx["user_label"],
                chat_id=ctx["chat_id"],
                status_message=query.message,
                filename=ctx["filename"],
                options=opts,
                source_message=ctx["source_message"],
                local_input_path=ctx["local_input_path"],
                expected_size=ctx["expected_size"],
                action_kind=akind,
                save_to_server=save_srv,
            )
            pos = await queue_mgr.enqueue(job)
            dest_tag = " · 💾 /ls (48h)" if save_srv else ""
            await safe_edit_text(
                query.message,
                f"⏳ **Encolado (`#{pos}`)** · `{safe_code(ctx['filename'], 44)}`{dest_tag}\n• Trabajo `{job_id}`",
            )
            await query.answer("Trabajo añadido a la cola.")
            return

        with contextlib.suppress(Exception):
            await query.message.edit_reply_markup(
                build_compress_options_keyboard(
                    job_id,
                    opts,
                    save_to_server=bool(ctx.get("save_to_server")),
                )
            )
        if action == "dest":
            await query.answer(
                "Guardar en Servidor (/ls · 48h)" if ctx.get("save_to_server") else "Enviar resultado a Telegram"
            )
        else:
            await query.answer()

    @app.on_callback_query(filters.regex(r"^rmx:"))
    async def cb_remux_opt(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action = parts[1]
        job_id = parts[2]
        ctx = pending_remux.get(job_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Esta sesión de remux expiró.",
            unauthorized_message="No tienes permiso para gestionar este remux.",
        ):
            return

        info = ctx["info"]
        plan: RemuxPlan = ctx["plan"]
        toast = ""

        if action == "cancel":
            pending_remux.pop(job_id, None)
            if ctx.get("owns_temp_dir") and ctx.get("temp_dir"):
                await asyncio.to_thread(shutil.rmtree, ctx["temp_dir"], True)
            await safe_edit_text(query.message, "❌ Remux cancelado.")
            await query.answer()
            return
        elif action == "cont":
            plan.container = "mkv" if plan.container == "mp4" else "mp4"
            toast = f"Salida: {plan.container.upper()}"
        elif action == "tomkv":
            plan.container = "mkv"
            toast = "Salida cambiada a MKV"
        elif action == "a" and len(parts) == 4:
            try:
                t_idx = int(parts[3])
            except ValueError:
                return
            if t_idx in plan.audio_indices:
                plan.audio_indices.remove(t_idx)
            else:
                plan.audio_indices.append(t_idx)
            plan = plan.normalized()
        elif action == "s" and len(parts) == 4:
            try:
                t_idx = int(parts[3])
            except ValueError:
                return
            if t_idx in plan.subtitle_indices:
                plan.subtitle_indices.remove(t_idx)
            else:
                plan.subtitle_indices.append(t_idx)
            plan = plan.normalized()
        elif action == "defa":
            if len(plan.audio_indices) >= 2:
                cur_d = plan.default_audio_index
                pos = plan.audio_indices.index(cur_d) if cur_d in plan.audio_indices else -1
                plan.default_audio_index = plan.audio_indices[(pos + 1) % len(plan.audio_indices)]
                toast = f"Audio default: #{plan.audio_indices.index(plan.default_audio_index) + 1}"
        elif action == "es":
            plan, a_es, s_es = apply_spanish_only_preset(info, plan)
            if a_es == 0 and s_es == 0:
                toast = "No se detectaron pistas en español en los metadatos."
            else:
                toast = f"Solo español: {a_es} audio(s), {s_es} sub(s)"
        elif action == "nosub":
            plan.subtitle_indices = []
            plan.default_subtitle_index = None
            toast = "Subtítulos quitados"
        elif action == "all":
            plan.audio_indices = [st.index for st in info.audio_streams]
            plan.subtitle_indices = [st.index for st in info.subtitle_streams]
            plan = plan.normalized()
            toast = "Todas las pistas activadas"
        elif action == "fixsubs":
            compat = check_remux_compatibility(info, plan)
            drop_set = set(compat.incompatible_sub_indices)
            plan.subtitle_indices = [i for i in plan.subtitle_indices if i not in drop_set]
            plan = plan.normalized()
            toast = f"Se quitaron {len(drop_set)} sub(s) incompatibles con MP4"
        elif action == "chap":
            plan.keep_chapters = not plan.keep_chapters
            toast = "Conservar capítulos" if plan.keep_chapters else "Quitar capítulos"
        elif action == "dest":
            ctx["save_to_server"] = not bool(ctx.get("save_to_server"))
            toast = "Guardar en Servidor (/ls · 48h)" if ctx["save_to_server"] else "Enviar resultado a Telegram"
        elif action == "go":
            compat = check_remux_compatibility(info, plan)
            if not compat.ok:
                await query.answer(compat.blockers[0][:190], show_alert=True)
                return
            pending_remux.pop(job_id, None)
            save_srv = bool(ctx.get("save_to_server"))
            akind: ActionKind = "remux_mkv" if plan.container == "mkv" else "remux_mp4"
            job = CompressionJob(
                job_id=job_id,
                user_id=ctx["user_id"],
                user_label=ctx["user_label"],
                chat_id=ctx["chat_id"],
                status_message=query.message,
                filename=ctx["filename"],
                options=ctx["options"],
                source_message=ctx.get("source_message"),
                local_input_path=ctx.get("local_input_path"),
                expected_size=ctx["expected_size"],
                action_kind=akind,
                save_to_server=save_srv,
                media_meta={"remux_plan": plan.to_dict()},
            )
            pos = await queue_mgr.enqueue(job)
            dest_tag = " · 💾 /ls (48h)" if save_srv else ""
            await safe_edit_text(
                query.message,
                f"⏳ **Encolado (`#{pos}`)** · Remux `{plan.container.upper()}` (`-c copy`) · `{safe_code(ctx['filename'], 40)}`{dest_tag}\n• Trabajo `{job_id}`",
            )
            await query.answer("Remux añadido a la cola.")
            return
        else:
            await query.answer()
            return

        ctx["plan"] = plan
        save_srv = bool(ctx.get("save_to_server"))
        await safe_edit_text(
            query.message,
            format_remux_summary(info, plan, ctx["filename"], save_to_server=save_srv),
            reply_markup=build_remux_keyboard(job_id, info, plan, save_to_server=save_srv),
        )
        await query.answer(toast[:190] if toast else "")

    @app.on_callback_query(filters.regex(r"^urlq:"))
    async def cb_url_quality(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action = parts[1]
        job_id = parts[2]
        ctx = pending_urls.get(job_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Enlace expirado.",
            unauthorized_message="No tienes permiso para gestionar este enlace.",
        ):
            return
        if action == "cancel":
            pending_urls.pop(job_id, None)
            await safe_edit_panel(query.message, "❌ Descarga cancelada.")
            await query.answer()
            return

        if action == "series":
            parent_url = str(ctx.get("parent_series_url") or "").strip()
            if not parent_url:
                await query.answer("Serie principal no disponible.", show_alert=True)
                return
            pending_urls.pop(job_id, None)
            await query.answer("Abriendo serie completa...")
            await _analyze_and_present_url(
                query.message,
                parent_url,
                ctx["user_id"],
                ctx["user_label"],
                ctx["chat_id"],
                ctx["options"],
                wait_msg=query.message,
            )
            return

        if action == "alang":
            chosen_lang = parts[3].strip() if len(parts) > 3 else ""
            ctx["audio_lang"] = chosen_lang
            audio_tracks = ctx.get("audio_tracks") or []
            # Reconstruir teclado preservando las calidades originales no hace falta si modificamos solo la fila de audio,
            # pero si no guardamos qualities, actualizamos los botones de audio in-place desde reply_markup actual:
            old_kb = getattr(query.message, "reply_markup", None)
            if old_kb and getattr(old_kb, "inline_keyboard", None) and audio_tracks:
                new_rows = []
                for row in old_kb.inline_keyboard:
                    new_row = []
                    for btn in row:
                        cb = getattr(btn, "callback_data", "") or ""
                        if cb.startswith(f"urlq:alang:{job_id}:"):
                            b_lang = cb.split(":")[-1]
                            clean_lbl = btn.text.lstrip("✅🔊 ").strip()
                            mark = "✅" if b_lang == chosen_lang else "🔊"
                            new_row.append(InlineKeyboardButton(f"{mark} {clean_lbl}", callback_data=cb))
                        else:
                            new_row.append(btn)
                    new_rows.append(new_row)
                with contextlib.suppress(Exception):
                    await query.message.edit_reply_markup(InlineKeyboardMarkup(new_rows))
            await query.answer(f"Idioma de audio: {chosen_lang or 'Predeterminado'}")
            return

        if action == "parts":
            u_opts: CompressionOptions = ctx["options"]
            cur_p = int(getattr(u_opts, "split_parts_mb", 0) or 0)
            next_p = (
                PART_SIZE_CYCLE[(PART_SIZE_CYCLE.index(cur_p) + 1) % len(PART_SIZE_CYCLE)]
                if cur_p in PART_SIZE_CYCLE
                else -1
            )
            u_opts.split_parts_mb = next_p
            parts_lbl = format_parts_mode_label(next_p)
            old_kb = getattr(query.message, "reply_markup", None)
            if old_kb and getattr(old_kb, "inline_keyboard", None):
                new_rows = []
                for row in old_kb.inline_keyboard:
                    new_row = []
                    for btn in row:
                        cb = getattr(btn, "callback_data", "") or ""
                        if cb == f"urlq:parts:{job_id}":
                            new_row.append(
                                InlineKeyboardButton(
                                    f"🧩 Comprimir en partes: {parts_lbl}",
                                    callback_data=cb,
                                )
                            )
                        else:
                            new_row.append(btn)
                    new_rows.append(new_row)
                with contextlib.suppress(Exception):
                    await query.message.edit_reply_markup(InlineKeyboardMarkup(new_rows))
            await query.answer(f"Partes al vuelo: {parts_lbl}")
            return

        if action == "dest":
            new_dest = not bool(ctx.get("save_to_server"))
            ctx["save_to_server"] = new_dest
            dest_lbl = "💾 Destino: Servidor (/ls · 48h)" if new_dest else "📦 Destino: Enviar a Telegram"
            old_kb = getattr(query.message, "reply_markup", None)
            if old_kb and getattr(old_kb, "inline_keyboard", None):
                new_rows = []
                for row in old_kb.inline_keyboard:
                    new_row = []
                    for btn in row:
                        cb = getattr(btn, "callback_data", "") or ""
                        if cb == f"urlq:dest:{job_id}":
                            new_row.append(InlineKeyboardButton(dest_lbl, callback_data=cb))
                        else:
                            new_row.append(btn)
                    new_rows.append(new_row)
                with contextlib.suppress(Exception):
                    await query.message.edit_reply_markup(InlineKeyboardMarkup(new_rows))
            await query.answer("Guardar en Servidor (/ls · 48h)" if new_dest else "Enviar resultado a Telegram")
            return

        async def _enqueue_url_job_from_ctx(
            q_obj: CallbackQuery,
            ctx_obj: dict[str, Any],
            jid: str,
            *,
            action_str: str,
            max_h: int | None,
            preferred_source_url: str = "",
            preferred_source_label: str = "",
            preferred_provider: str = "",
            excluded_source_urls: list[str] | None = None,
            strict_resolution: bool = True,
        ) -> None:
            pending_urls.pop(jid, None)
            save_to_server = (action_str == "save") or bool(ctx_obj.get("save_to_server"))
            is_non_video = bool(
                ctx_obj.get("is_non_video")
                or is_non_video_file(ctx_obj.get("filename") or ctx_obj.get("title", ""), ctx_obj.get("url", ""))
            )
            is_live = bool(ctx_obj["is_live"]) and not is_non_video
            akind: ActionKind = (
                "audio_mp3"
                if action_str == "mp3"
                else (
                    "leech"
                    if (is_non_video or action_str == "save")
                    else (
                        ("record_live_compress" if action_str == "comp" else "record_live_raw")
                        if is_live
                        else ("compress" if action_str == "comp" else "leech")
                    )
                )
            )
            raw_name = str(ctx_obj.get("filename") or ctx_obj.get("title") or ("archivo" if is_non_video else "video"))
            norm_raw_name = raw_name.replace(": ", " - ").replace(":", " -")
            safe_title = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in norm_raw_name).strip(" .") or (
                "archivo" if is_non_video else "video"
            )
            base_opts: CompressionOptions = ctx_obj["options"]
            job_opts = CompressionOptions.from_saved_dict(
                base_opts.to_dict(),
                watermark_text=base_opts.watermark_text,
                watermark_pos=base_opts.watermark_pos,
                send_as_document=True if (is_non_video or action_str == "mp3") else base_opts.send_as_document,
            )
            selected_alang = "" if is_non_video else str(ctx_obj.get("audio_lang") or "")
            if selected_alang:
                job_opts.preferred_audio_lang = selected_alang
            direct_vid_exts = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".ts", ".m4v"}
            safe_ext = Path(safe_title).suffix.lower()
            is_curated_site = str(ctx_obj.get("extractor_key") or "").lower() in {"compucalitv", "mega_mkv", "gatonplay", "animeyt", "animeflv"}
            preserve_name = is_non_video or is_curated_site
            if is_non_video:
                max_h = None
                job_filename = safe_title[:120]
            elif action_str == "mp3":
                max_h = None
                base_stem = Path(safe_title).stem if safe_ext in direct_vid_exts else safe_title
                job_filename = f"{(base_stem or safe_title)[:64]}.mp3"
            elif action_str == "raw" and ctx_obj.get("is_direct_file") and safe_ext in direct_vid_exts:
                job_filename = safe_title[:120]
                preserve_name = True
            else:
                base_stem = Path(safe_title).stem if safe_ext in direct_vid_exts else safe_title
                max_stem_len = 110 if is_curated_site else 64
                job_filename = f"{(base_stem or safe_title)[:max_stem_len]}.mp4"
            job_source_url = ctx_obj["url"]
            if ctx_obj.get("extractor_key") == "gofile" and "/d/" in str(ctx_obj.get("page_url") or "").lower():
                job_source_url = str(ctx_obj["page_url"])

            is_photo_card = bool(getattr(q_obj.message, "photo", None) or getattr(q_obj.message, "caption", None))
            clean_title_lbl = safe_code(job_filename if is_non_video else safe_title, 44, fallback="archivo")
            audio_tag = f" · 🔊 {selected_alang}" if selected_alang else ""
            doc_tag = " (Documento)" if is_non_video else ""
            dest_tag = " · 💾 /ls (48h)" if save_to_server else ""
            srv_tag = f" · 🌐 {safe_code(preferred_source_label, 24)}" if preferred_source_label else ""
            if is_photo_card:
                with contextlib.suppress(Exception):
                    await q_obj.message.edit_reply_markup(None)
                status_target = await safe_reply_text(
                    q_obj.message,
                    f"⏳ **Encolando...** · `{clean_title_lbl}`{srv_tag}{dest_tag}",
                )
            else:
                status_target = q_obj.message

            job = CompressionJob(
                job_id=jid,
                user_id=ctx_obj["user_id"],
                user_label=ctx_obj["user_label"],
                chat_id=ctx_obj["chat_id"],
                status_message=status_target,
                filename=job_filename,
                preserve_filename=preserve_name,
                options=job_opts,
                source_url=job_source_url,
                download_max_height=max_h,
                download_headers=ctx_obj.get("headers") or {},
                download_cookies=ctx_obj.get("cookies") or [],
                download_audio_lang=selected_alang,
                action_kind=akind,
                save_to_server=save_to_server,
                try_dvr=is_live,
                dedup_key=ctx_obj["dedup_key"],
                poster_url=str(ctx_obj.get("poster_url") or ""),
                media_meta={
                    "title": str(ctx_obj.get("title") or safe_title),
                    "year": str(ctx_obj.get("year") or ""),
                    "rating": str(ctx_obj.get("rating") or ""),
                    "overview": str(ctx_obj.get("overview") or ""),
                    "audio_lang": selected_alang,
                    "source_site": str(ctx_obj.get("source_site") or ctx_obj.get("extractor_key") or ""),
                    **dict(ctx_obj.get("extra_meta") or {}),
                },
                preferred_source_url=preferred_source_url,
                preferred_source_label=preferred_source_label,
                preferred_provider=preferred_provider,
                excluded_source_urls=list(excluded_source_urls or []),
                strict_resolution=strict_resolution,
            )
            pos = await queue_mgr.enqueue(job)
            mp3_tag = " · 🎵 MP3" if action_str == "mp3" else doc_tag
            await safe_edit_text(
                status_target,
                f"⏳ **Encolado (`#{pos}`)** · `{clean_title_lbl}` (`{max_h}p`{audio_tag}){srv_tag}{dest_tag}"
                if max_h
                else f"⏳ **Encolado (`#{pos}`)** · `{clean_title_lbl}`{mp3_tag}{audio_tag}{srv_tag}{dest_tag}",
            )
            await q_obj.answer("Enlace añadido a la cola.")

        max_h = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() and int(parts[3]) > 0 else None
        ccv_post_ctx = ctx.get("ccv_post")
        base_cands = list(ctx.get("server_candidates") or [])
        if action in {"comp", "raw", "save"} and (ccv_post_ctx is not None or base_cands):
            if ccv_post_ctx is not None:
                if (ctx.get("extractor_key") == "mega_mkv" or is_mega_mkv_url(str(ctx.get("page_url") or ""))) and list_mega_mkv_server_candidates is not None:
                    step2_cands = list_mega_mkv_server_candidates(ccv_post_ctx, max_height=max_h)
                elif (ctx.get("extractor_key") == "gatonplay" or is_gatonplay_url(str(ctx.get("page_url") or ""))) and list_gatonplay_server_candidates is not None:
                    step2_cands = list_gatonplay_server_candidates(
                        ccv_post_ctx,
                        max_height=max_h,
                        audio_lang=str(ctx.get("audio_lang") or ""),
                    )
                elif list_compucalitv_server_candidates is not None:
                    step2_cands = list_compucalitv_server_candidates(ccv_post_ctx, max_height=max_h)
                else:
                    step2_cands = list(base_cands)
            else:
                step2_cands = list(base_cands)
            if step2_cands:
                ctx["chosen_action"] = action
                ctx["chosen_height"] = max_h
                ctx["step2_candidates"] = step2_cands
                act_txt = (
                    "💾 Guardar en /ls"
                    if (action == "save" or ctx.get("save_to_server"))
                    else ("🎬 Comprimir" if action == "comp" else "📥 Leech")
                )
                res_txt = f"{max_h}p" if max_h else "Mejor"
                srv_caption = (
                    f"🔌 **Selecciona el servidor de descarga**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Título:** `{safe_code(ctx.get('title') or ctx.get('filename'), 52)}`\n"
                    f"├ **Calidad:** `{res_txt}` · **Acción:** `{act_txt}`\n"
                    f"├ **Servidores encontrados:** `{len(step2_cands)}`\n"
                    f"└ Elige **Auto** o un servidor específico (si falla podrás elegir otro al instante):"
                )
                await safe_edit_panel(
                    query.message,
                    srv_caption,
                    reply_markup=build_server_select_keyboard(
                        job_id,
                        step2_cands,
                        selected_height=max_h,
                    ),
                )
                await query.answer(f"Elige servidor ({len(step2_cands)} disponibles)")
                return

        await _enqueue_url_job_from_ctx(query, ctx, job_id, action_str=action, max_h=max_h)

    @app.on_callback_query(filters.regex(r"^srv:"))
    async def cb_server_select(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action = parts[1]
        job_id = parts[2]
        ctx = pending_urls.get(job_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Enlace expirado.",
            unauthorized_message="No tienes permiso para gestionar este enlace.",
        ):
            return
        if action == "cancel":
            pending_urls.pop(job_id, None)
            await safe_edit_panel(query.message, "❌ Descarga cancelada.")
            await query.answer()
            return
        if action == "back":
            card_text = str(ctx.get("card_text") or f"🌐 **{safe_code(ctx.get('title') or 'Enlace', 52)}**\n└ Elige calidad y acción:")
            back_kb = build_url_quality_keyboard(
                job_id,
                list(ctx.get("qualities") or []),
                has_chapters=bool(ctx.get("chapters")),
                audio_tracks=ctx.get("audio_tracks") or [],
                selected_audio_lang=str(ctx.get("audio_lang") or ""),
                is_non_video=bool(ctx.get("is_non_video")),
                split_parts_mb=getattr(ctx["options"], "split_parts_mb", 0),
                save_to_server=bool(ctx.get("save_to_server")),
                show_save_option=True,
                has_parent_series=bool(ctx.get("parent_series_url")),
            )
            await safe_edit_panel(query.message, card_text, reply_markup=back_kb)
            await query.answer("Elige otra calidad.")
            return

        chosen_action = str(ctx.get("chosen_action") or "raw")
        chosen_h = ctx.get("chosen_height")
        cands = list(ctx.get("step2_candidates") or ctx.get("server_candidates") or [])
        pref_url = ""
        pref_lbl = ""
        pref_prov = ""
        eff_h = chosen_h
        if action == "pick":
            idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
            if idx < 0 or idx >= len(cands):
                await query.answer("Servidor no disponible.", show_alert=True)
                return
            cand = cands[idx]
            pref_url = str(getattr(cand, "url", "") or "")
            pref_lbl = str(getattr(cand, "label", "") or "")
            pref_prov = str(getattr(cand, "provider", "") or "")
            cand_h = int(getattr(cand, "height", 0) or 0)
            if cand_h > 0:
                eff_h = cand_h
        elif action != "auto":
            return

        pending_urls.pop(job_id, None)
        save_to_server = (chosen_action == "save") or bool(ctx.get("save_to_server"))
        is_non_video = bool(
            ctx.get("is_non_video")
            or is_non_video_file(ctx.get("filename") or ctx.get("title", ""), ctx.get("url", ""))
        )
        is_live = bool(ctx["is_live"]) and not is_non_video
        akind: ActionKind = (
            "leech"
            if (is_non_video or chosen_action == "save")
            else (
                ("record_live_compress" if chosen_action == "comp" else "record_live_raw")
                if is_live
                else ("compress" if chosen_action == "comp" else "leech")
            )
        )
        raw_name = str(ctx.get("filename") or ctx.get("title") or ("archivo" if is_non_video else "video"))
        norm_raw_name = raw_name.replace(": ", " - ").replace(":", " -")
        safe_title = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in norm_raw_name).strip(" .") or (
            "archivo" if is_non_video else "video"
        )
        base_opts: CompressionOptions = ctx["options"]
        job_opts = CompressionOptions.from_saved_dict(
            base_opts.to_dict(),
            watermark_text=base_opts.watermark_text,
            watermark_pos=base_opts.watermark_pos,
            send_as_document=True if is_non_video else base_opts.send_as_document,
        )
        selected_alang = "" if is_non_video else str(ctx.get("audio_lang") or "")
        if selected_alang:
            job_opts.preferred_audio_lang = selected_alang
        direct_vid_exts = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".ts", ".m4v"}
        safe_ext = Path(safe_title).suffix.lower()
        is_curated_site = str(ctx.get("extractor_key") or "").lower() in {"compucalitv", "mega_mkv", "gatonplay", "animeyt", "animeflv"}
        preserve_name = is_non_video or is_curated_site
        if is_non_video:
            eff_h = None
            job_filename = safe_title[:120]
        elif chosen_action == "raw" and ctx.get("is_direct_file") and safe_ext in direct_vid_exts:
            job_filename = safe_title[:120]
            preserve_name = True
        else:
            base_stem = Path(safe_title).stem if safe_ext in direct_vid_exts else safe_title
            max_stem_len = 110 if is_curated_site else 64
            job_filename = f"{(base_stem or safe_title)[:max_stem_len]}.mp4"

        is_photo_card = bool(getattr(query.message, "photo", None) or getattr(query.message, "caption", None))
        clean_title_lbl = safe_code(job_filename if is_non_video else safe_title, 44, fallback="archivo")
        audio_tag = f" · 🔊 {selected_alang}" if selected_alang else ""
        doc_tag = " (Documento)" if is_non_video else ""
        dest_tag = " · 💾 /ls (48h)" if save_to_server else ""
        srv_tag = f" · 🌐 {safe_code(pref_lbl, 24)}" if pref_lbl else " · ⚡ Auto"
        if is_photo_card:
            with contextlib.suppress(Exception):
                await query.message.edit_reply_markup(None)
            status_target = await safe_reply_text(
                query.message,
                f"⏳ **Encolando...** · `{clean_title_lbl}`{srv_tag}{dest_tag}",
            )
        else:
            status_target = query.message

        job = CompressionJob(
            job_id=job_id,
            user_id=ctx["user_id"],
            user_label=ctx["user_label"],
            chat_id=ctx["chat_id"],
            status_message=status_target,
            filename=job_filename,
            preserve_filename=preserve_name,
            options=job_opts,
            source_url=ctx["url"],
            download_max_height=eff_h,
            download_headers=ctx.get("headers") or {},
            download_cookies=ctx.get("cookies") or [],
            download_audio_lang=selected_alang,
            action_kind=akind,
            save_to_server=save_to_server,
            try_dvr=is_live,
            dedup_key=ctx["dedup_key"],
            poster_url=str(ctx.get("poster_url") or ""),
            media_meta={
                "title": str(ctx.get("title") or safe_title),
                "year": str(ctx.get("year") or ""),
                "rating": str(ctx.get("rating") or ""),
                "overview": str(ctx.get("overview") or ""),
                "audio_lang": selected_alang,
                "source_site": str(ctx.get("source_site") or ctx.get("extractor_key") or ""),
                **dict(ctx.get("extra_meta") or {}),
            },
            preferred_source_url=pref_url,
            preferred_source_label=pref_lbl,
            preferred_provider=pref_prov,
            strict_resolution=True,
        )
        pos = await queue_mgr.enqueue(job)
        await safe_edit_text(
            status_target,
            f"⏳ **Encolado (`#{pos}`)** · `{clean_title_lbl}` (`{eff_h}p`{audio_tag}){srv_tag}{dest_tag}"
            if eff_h
            else f"⏳ **Encolado (`#{pos}`)** · `{clean_title_lbl}`{doc_tag}{audio_tag}{srv_tag}{dest_tag}",
        )
        await query.answer(f"Encolado en {pref_lbl or 'Auto'}.")

    @app.on_callback_query(filters.regex(r"^srvr:"))
    async def cb_server_retry(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action = parts[1]
        retry_token = parts[2]
        rctx = queue_mgr.pending_retry_jobs.get(retry_token)
        retry_owner = getattr(rctx.get("job"), "user_id", None) if rctx else None
        if not await authorize_callback_owner(
            query,
            resource_owner_id=retry_owner,
            bot_owner_id=config.owner_id,
            resource_exists=bool(rctx),
            expired_message="Este respaldo expiró. Envía el enlace nuevamente.",
            unauthorized_message="No tienes permiso para gestionar este respaldo.",
        ):
            return
        if action == "cancel":
            queue_mgr.pending_retry_jobs.pop(retry_token, None)
            with contextlib.suppress(Exception):
                await query.message.edit_reply_markup(None)
            await query.answer("Respaldo cerrado.")
            return

        cands = list(rctx.get("candidates") or [])
        orig_job: CompressionJob = rctx["job"]
        tried_urls = list(rctx.get("tried_urls") or [])
        pref_url = ""
        pref_lbl = "Auto (restantes)"
        pref_prov = ""
        max_h = orig_job.download_max_height

        if action == "pick":
            idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
            if idx < 0 or idx >= len(cands):
                await query.answer("Servidor no disponible.", show_alert=True)
                return
            cand = cands[idx]
            pref_url = str(getattr(cand, "url", "") or "")
            pref_lbl = str(getattr(cand, "label", "") or "Servidor")
            pref_prov = str(getattr(cand, "provider", "") or "")
            cand_h = int(getattr(cand, "height", 0) or 0)
            if cand_h > 0:
                max_h = cand_h
        elif action != "auto":
            return

        queue_mgr.pending_retry_jobs.pop(retry_token, None)
        with contextlib.suppress(Exception):
            await query.message.edit_reply_markup(None)

        new_job_id = secrets.token_hex(4)
        base_opts = orig_job.options
        new_opts = CompressionOptions.from_saved_dict(
            base_opts.to_dict(),
            watermark_text=base_opts.watermark_text,
            watermark_pos=base_opts.watermark_pos,
            send_as_document=base_opts.send_as_document,
        )
        res_tag = f" (`{max_h}p`)" if max_h else ""
        status_target = await safe_reply_text(
            query.message,
            f"🔁 **Reintentando `{safe_code(orig_job.filename, 44)}`{res_tag}** · 🌐 `{safe_code(pref_lbl, 28)}`...",
        )
        new_job = CompressionJob(
            job_id=new_job_id,
            user_id=orig_job.user_id,
            user_label=orig_job.user_label,
            chat_id=orig_job.chat_id,
            status_message=status_target,
            filename=orig_job.filename,
            preserve_filename=orig_job.preserve_filename,
            options=new_opts,
            source_url=orig_job.source_url,
            download_max_height=max_h,
            download_headers=dict(orig_job.download_headers or {}),
            download_cookies=list(orig_job.download_cookies or []),
            download_audio_lang=orig_job.download_audio_lang,
            action_kind=orig_job.action_kind,
            expect_video=orig_job.expect_video,
            save_to_server=orig_job.save_to_server,
            try_dvr=orig_job.try_dvr,
            dedup_key=orig_job.dedup_key,
            poster_url=orig_job.poster_url,
            media_meta=dict(orig_job.media_meta or {}),
            preferred_source_url=pref_url,
            preferred_source_label=pref_lbl,
            preferred_provider=pref_prov,
            excluded_source_urls=tried_urls,
            strict_resolution=orig_job.strict_resolution,
        )
        pos = await queue_mgr.enqueue(new_job)
        await safe_edit_text(
            status_target,
            f"⏳ **Reintento encolado (`#{pos}`)** · `{safe_code(orig_job.filename, 44)}`{res_tag} · 🌐 `{safe_code(pref_lbl, 28)}`",
        )
        await query.answer(f"Reintentando en {pref_lbl}")

    @app.on_callback_query(filters.regex(r"^chap:"))
    async def cb_chapters(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            await query.answer("Datos inválidos.", show_alert=True)
            return
        action, job_id = parts[1], parts[2]
        ctx = pending_urls.get(job_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Lista de capítulos expirada.",
            unauthorized_message="No tienes permiso para gestionar estos capítulos.",
        ):
            return
        chapters: list[DetectedChapter] = ctx.get("chapters") or []
        if action == "list":
            await safe_edit_text(
                query.message,
                f"📚 **Capítulos Detectados ({len(chapters)})**\n`{DIVIDER}`\nElige uno o descarga todos:",
                reply_markup=build_sniffer_chapters_keyboard(job_id, chapters),
            )
            await query.answer()
            return
        if action == "cancel":
            pending_urls.pop(job_id, None)
            await safe_edit_text(query.message, "❌ Cancelado.")
            await query.answer()
            return

        selected: list[DetectedChapter] = []
        akind: ActionKind = "leech"
        if action == "one" and len(parts) > 3 and parts[3].isdigit():
            idx = int(parts[3])
            selected = [c for c in chapters if c.index == idx]
        elif action == "all_raw":
            selected = parse_episode_range("all", chapters)
            akind = "leech"
        elif action == "all_comp":
            selected = parse_episode_range("all", chapters)
            akind = "compress"

        pending_urls.pop(job_id, None)
        if not selected:
            await query.answer("No se seleccionó ningún capítulo.", show_alert=True)
            return

        for ch in selected[:25]:
            sub_id = secrets.token_hex(4)
            st_msg = await safe_reply_text(query.message, f"⏳ **Cap {ch.number}** (`{sub_id}`) en cola...")
            await queue_mgr.enqueue(
                CompressionJob(
                    job_id=sub_id,
                    user_id=ctx["user_id"],
                    user_label=ctx["user_label"],
                    chat_id=ctx["chat_id"],
                    status_message=st_msg,
                    filename=f"Cap_{ch.number:02d}.mp4",
                    options=ctx["options"],
                    source_url=ch.url,
                    download_headers=ctx.get("headers") or {},
                    download_cookies=ctx.get("cookies") or [],
                    action_kind=akind,
                    dedup_key=make_canonical_item_key(ch.url),
                )
            )
        await query.answer(f"Encolados {len(selected[:25])} capítulo(s).")

    @app.on_callback_query(filters.regex(r"^ser:"))
    async def cb_series(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action = parts[1]
        job_id = parts[2]
        ctx = pending_series.get(job_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Catálogo de serie expirado. Envía el enlace nuevamente.",
            unauthorized_message="No tienes permiso para gestionar esta serie.",
        ):
            return
        ctx["panel_message"] = query.message
        catalog: SeriesCatalog = ctx["catalog"]

        cur_height = int(ctx.get("max_height") or 0)
        cur_action: ActionKind = "compress" if ctx.get("action_kind") == "compress" else "leech"

        async def _render_series_home() -> None:
            txt, kb = _series_home_payload(job_id, ctx)
            await safe_edit_panel(
                query.message,
                txt,
                reply_markup=kb,
            )

        async def _render_season_view(season_num: int, page: int = 0) -> bool:
            rendered = _series_season_payload(job_id, ctx, season_num, page=page)
            if rendered is None:
                await query.answer("Temporada no encontrada.", show_alert=True)
                return False
            txt, kb = rendered
            await safe_edit_panel(
                query.message,
                txt,
                reply_markup=kb,
            )
            return True

        if action == "noop":
            await query.answer()
            return

        if action == "cancel":
            pending_series.pop(job_id, None)
            awaiting_series_selection.pop(query.from_user.id, None)
            await safe_edit_panel(query.message, "❌ Selección de serie cancelada.")
            await query.answer()
            return

        if action == "back":
            awaiting_series_selection.pop(query.from_user.id, None)
            await _render_series_home()
            await query.answer()
            return

        if action == "watch":
            watch_url = str(ctx.get("source_url") or catalog.series_url or "").strip()
            if not watch_url.startswith(("http://", "https://")):
                await query.answer("URL no válida para seguimiento.", show_alert=True)
                return
            all_eps = sorted(
                [ep for sea in catalog.seasons for ep in sea.episodes],
                key=lambda e: (int(e.season or 1) * 10000 + int(e.episode or 0), e.url),
            )
            latest_ord = 0
            latest_tag = ""
            if all_eps:
                top_ep = all_eps[-1]
                latest_ord = max(0, int(top_ep.season or 1)) * 10000 + max(0, int(top_ep.episode or 0))
                latest_tag = f"T{top_ep.season:02d}E{top_ep.episode:02d}"
            rec = await db.add_watched_channel(
                user_id=ctx["user_id"],
                chat_id=ctx["chat_id"],
                channel_url=watch_url,
                channel_name=catalog.series_title,
                post_action=cur_action,
                max_height=cur_height if cur_height > 0 else None,
                watch_kind="series",
                last_episode_num=latest_ord,
                last_live_id=latest_tag,
            )
            await safe_reply_text(
                query.message,
                f"🔔 **Siguiendo estrenos de `{safe_code(rec.channel_name or catalog.series_title, 48)}`**\n"
                f"`{DIVIDER}`\n"
                f"├ **Último capítulo registrado:** `{latest_tag or 'Pendiente'}`\n"
                f"├ **Acción automática:** `{'🎬 Comprimir' if rec.post_action == 'compress' else '⚡ Leech'}`\n"
                f"└ Te avisaré y encolaré cada nuevo capítulo apenas salga (gestiona con `/seguir` o `/canales`).",
                disable_web_page_preview=True,
            )
            await query.answer("🔔 Serie añadida a estrenos automáticos.")
            return

        if action == "rescan":
            awaiting_series_selection.pop(query.from_user.id, None)
            rescan_url = str(catalog.series_url or ctx.get("source_url") or "").strip()
            if not rescan_url:
                await query.answer("No hay URL disponible para re-escanear.", show_alert=True)
                return
            await query.answer("Re-escaneando con Playwright...")
            await safe_edit_text(
                query.message,
                "🔄 **Re-escaneando serie con Playwright...**\n"
                f"`{DIVIDER}`\n"
                "Expandiendo pestañas y listas dinámicas; espera un momento.",
                disable_web_page_preview=True,
            )
            old_selected_ep_nums: dict[int, set[int]] = {}
            for sn, idx_set in (ctx.get("selected_by_season") or {}).items():
                old_sea = next((s for s in catalog.seasons if s.season_number == sn), None)
                if old_sea:
                    old_selected_ep_nums[sn] = {
                        old_sea.episodes[i].episode
                        for i in idx_set
                        if 0 <= i < len(old_sea.episodes)
                    }

            new_catalog = None
            with contextlib.suppress(Exception):
                new_catalog = await extract_series_catalog(
                    rescan_url,
                    bin_dir=config.bin_dir,
                    force_playwright=True,
                )
            if new_catalog and new_catalog.seasons:
                ctx["catalog"] = new_catalog
                catalog = new_catalog
                remapped: dict[int, set[int]] = {}
                for new_sea in new_catalog.seasons:
                    wanted_nums = old_selected_ep_nums.get(new_sea.season_number)
                    if wanted_nums:
                        remapped[new_sea.season_number] = {
                            i for i, ep in enumerate(new_sea.episodes) if ep.episode in wanted_nums
                        }
                ctx["selected_by_season"] = remapped

            if len(parts) > 3 and parts[3].isdigit():
                s_num = int(parts[3])
                pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                if next((s for s in catalog.seasons if s.season_number == s_num), None) is not None:
                    await _render_season_view(s_num, pg)
                    return
            await _render_series_home()
            return

        if action == "res":
            idx = SERIES_RESOLUTION_CYCLE.index(cur_height) if cur_height in SERIES_RESOLUTION_CYCLE else 0
            cur_height = SERIES_RESOLUTION_CYCLE[(idx + 1) % len(SERIES_RESOLUTION_CYCLE)]
            ctx["max_height"] = cur_height
            if len(parts) > 3 and parts[3].isdigit():
                s_num = int(parts[3])
                pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                if not await _render_season_view(s_num, pg):
                    return
            else:
                await _render_series_home()
            await query.answer(f"Resolución: {format_series_res_label(cur_height)}")
            return

        if action == "act":
            cur_action = "compress" if cur_action == "leech" else "leech"
            ctx["action_kind"] = cur_action
            if len(parts) > 3 and parts[3].isdigit():
                s_num = int(parts[3])
                pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                if not await _render_season_view(s_num, pg):
                    return
            else:
                await _render_series_home()
            await query.answer(f"Modo: {'Comprimir' if cur_action == 'compress' else 'Leech'}")
            return

        if action == "batch":
            new_defer = not bool(ctx.get("defer_upload"))
            ctx["defer_upload"] = new_defer
            if len(parts) > 3 and parts[3].isdigit():
                s_num = int(parts[3])
                pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                if not await _render_season_view(s_num, pg):
                    return
            else:
                await _render_series_home()
            await query.answer(
                "Entrega: Esperar lote y subir en orden" if new_defer else "Entrega: Subir cada capítulo al instante"
            )
            return

        if action == "dest":
            new_dest = not bool(ctx.get("save_to_server"))
            ctx["save_to_server"] = new_dest
            if len(parts) > 3 and parts[3].isdigit():
                s_num = int(parts[3])
                pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                if not await _render_season_view(s_num, pg):
                    return
            else:
                await _render_series_home()
            await query.answer(
                "Destino: Guardar en Servidor (/ls · 48h)" if new_dest else "Destino: Enviar a Telegram"
            )
            return

        if action == "srv":
            prov_cycle = (
                "",
                "pixeldrain",
                "gofile",
                "mediafire",
                "mega",
                "megaup",
                "buzzheavier",
                "krakenfiles",
                "transfer",
                "embed",
                "magnet",
            )
            cur_prov = str(ctx.get("preferred_provider") or "").lower()
            nxt_idx = (prov_cycle.index(cur_prov) + 1) % len(prov_cycle) if cur_prov in prov_cycle else 0
            nxt_prov = prov_cycle[nxt_idx]
            ctx["preferred_provider"] = nxt_prov
            if len(parts) > 3 and parts[3].isdigit():
                s_num = int(parts[3])
                pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
                if not await _render_season_view(s_num, pg):
                    return
            else:
                await _render_series_home()
            await query.answer(f"Servidor preferido: {format_server_provider_label(nxt_prov)}")
            return

        if action == "msel" and len(parts) > 3 and parts[3].isdigit():
            s_num = int(parts[3])
            pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            new_msel = not bool(ctx.get("select_mode"))
            ctx["select_mode"] = new_msel
            if await _render_season_view(s_num, pg):
                await query.answer("Modo selección múltiple ACTIVADO" if new_msel else "Modo selección múltiple DESACTIVADO")
            return

        if action == "txt" and len(parts) > 3 and parts[3].isdigit():
            s_num = int(parts[3])
            pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            season = next((s for s in catalog.seasons if s.season_number == s_num), None)
            if not season:
                await query.answer("Temporada no encontrada.", show_alert=True)
                return
            awaiting_series_selection[query.from_user.id] = (job_id, s_num, pg)
            await safe_reply_text(
                query.message,
                f"⌨️ **Selección manual · Temporada {s_num}**\n"
                f"`{DIVIDER}`\n"
                "Envía los capítulos exactos que quieres bajar separados por coma o rango.\n"
                "• Ejemplos: `1,3,7,9` · `1,3,5-8` · `todos`\n"
                "• Escribe `cancelar` para salir sin cambios.",
            )
            await query.answer("Escribe los números en el chat.")
            return

        if action == "selall" and len(parts) > 3 and parts[3].isdigit():
            s_num = int(parts[3])
            pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            season = next((s for s in catalog.seasons if s.season_number == s_num), None)
            if not season:
                await query.answer("Temporada no encontrada.", show_alert=True)
                return
            ctx.setdefault("selected_by_season", {})[s_num] = set(range(len(season.episodes)))
            ctx["select_mode"] = True
            if await _render_season_view(s_num, pg):
                await query.answer(f"Marcados {len(season.episodes)} capítulos.")
            return

        if action == "clear" and len(parts) > 3 and parts[3].isdigit():
            s_num = int(parts[3])
            pg = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            ctx.setdefault("selected_by_season", {})[s_num] = set()
            if await _render_season_view(s_num, pg):
                await query.answer("Selección limpiada.")
            return

        if action in {"s", "p"} and len(parts) > 3 and parts[3].isdigit():
            season_num = int(parts[3])
            page = int(parts[4]) if action == "p" and len(parts) > 4 and parts[4].isdigit() else 0
            if await _render_season_view(season_num, page):
                await query.answer()
            return

        max_h_arg = cur_height if cur_height > 0 else None
        res_tag = f" · `{cur_height}p`" if max_h_arg else ""

        if action == "selgo" and len(parts) > 3 and parts[3].isdigit():
            season_num = int(parts[3])
            season = next((s for s in catalog.seasons if s.season_number == season_num), None)
            if not season or not season.episodes:
                await query.answer("No hay capítulos en esta temporada.", show_alert=True)
                return
            sel_indices = sorted(
                i for i in (ctx.get("selected_by_season") or {}).get(season_num, set())
                if 0 <= i < len(season.episodes)
            )
            if not sel_indices:
                await query.answer("Selecciona al menos un capítulo primero.", show_alert=True)
                return
            pending_series.pop(job_id, None)
            awaiting_series_selection.pop(query.from_user.id, None)
            chosen_eps = [season.episodes[i] for i in sel_indices]
            queued_positions = await _enqueue_series_episodes(
                query.message,
                ctx,
                chosen_eps,
                title_label=f"Selección T{season.season_number} ({len(chosen_eps)} caps)",
            )
            mode_lbl = "Comprimir" if cur_action == "compress" else "Leech"
            await query.answer(f"Encolados {len(queued_positions)} capítulos ({mode_lbl}).")
            return

        if action == "all" and len(parts) > 3 and parts[3].isdigit():
            season_num = int(parts[3])
            season = next((s for s in catalog.seasons if s.season_number == season_num), None)
            if not season or not season.episodes:
                await query.answer("No hay capítulos en esta temporada.", show_alert=True)
                return
            pending_series.pop(job_id, None)
            awaiting_series_selection.pop(query.from_user.id, None)
            queued_positions = await _enqueue_series_episodes(
                query.message,
                ctx,
                season.episodes,
                title_label=f"Temporada {season.season_number}",
            )
            mode_lbl = "Comprimir" if cur_action == "compress" else "Leech"
            await query.answer(f"Encolados {len(queued_positions)} capítulos ({mode_lbl}).")
            return

        if action == "ep" and len(parts) > 4 and parts[3].isdigit() and parts[4].isdigit():
            season_num = int(parts[3])
            abs_idx = int(parts[4])
            season = next((s for s in catalog.seasons if s.season_number == season_num), None)
            if not season or abs_idx < 0 or abs_idx >= len(season.episodes):
                await query.answer("Capítulo no encontrado.", show_alert=True)
                return
            ep = season.episodes[abs_idx]
            if ctx.get("select_mode"):
                sel_set = ctx.setdefault("selected_by_season", {}).setdefault(season_num, set())
                if abs_idx in sel_set:
                    sel_set.remove(abs_idx)
                    ans_txt = f"▫️ Desmarcado {ep.episode_label}"
                else:
                    sel_set.add(abs_idx)
                    ans_txt = f"✅ Marcado {ep.episode_label} ({len(sel_set)} elegidos)"
                pg = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else (abs_idx // 16)
                await _render_season_view(season_num, pg)
                await query.answer(ans_txt)
                return

            sub_id = secrets.token_hex(4)
            target_name = ep.formatted_filename("mp4")
            mode_lbl = "Comprimir" if cur_action == "compress" else "Leech"
            st_msg = await safe_reply_text(
                query.message,
                f"⏳ **Encolando** `{safe_code(target_name, 52)}` (`{sub_id}`)...",
            )
            save_to_server = bool(ctx.get("save_to_server"))
            pref_prov = str(ctx.get("preferred_provider") or "")
            pos = await queue_mgr.enqueue(
                CompressionJob(
                    job_id=sub_id,
                    user_id=ctx["user_id"],
                    user_label=ctx["user_label"],
                    chat_id=ctx["chat_id"],
                    status_message=st_msg,
                    filename=target_name,
                    preserve_filename=True,
                    options=ctx["options"],
                    source_url=ep.url,
                    download_max_height=max_h_arg,
                    download_headers=dict(catalog.headers),
                    download_cookies=list(catalog.cookies),
                    action_kind=cur_action,
                    save_to_server=save_to_server,
                    preferred_provider=pref_prov,
                    dedup_key=make_canonical_item_key(ep.url),
                    poster_url=str(ctx.get("poster_url") or ""),
                    media_meta={
                        "title": catalog.series_title,
                        "season": int(ep.season or 1),
                        "episode": int(ep.episode or 0),
                        "year": str(ctx.get("year") or ""),
                        "rating": str(ctx.get("rating") or ""),
                        "overview": str(ctx.get("overview") or ""),
                        "source_site": str(ctx.get("source_site") or ""),
                    },
                )
            )
            dest_tag = " · 💾 /ls (48h)" if save_to_server else ""
            await safe_edit_text(
                st_msg,
                f"📥 **Encolado (`#{pos}`)** · `{safe_code(target_name, 52)}` ({mode_lbl}{res_tag}{dest_tag})",
            )
            await query.answer(f"Cap {ep.episode_label} añadido ({mode_lbl}).")
            return

        if action in {"cur_raw", "cur_comp"}:
            cur_ep = catalog.current_episode
            if cur_ep is None:
                await query.answer("No hay capítulo directo activo.", show_alert=True)
                return
            pending_series.pop(job_id, None)
            awaiting_series_selection.pop(query.from_user.id, None)
            sub_id = secrets.token_hex(4)
            target_name = cur_ep.formatted_filename("mp4")
            akind: ActionKind = "compress" if action == "cur_comp" else "leech"
            save_to_server = bool(ctx.get("save_to_server"))
            pref_prov = str(ctx.get("preferred_provider") or "")
            is_photo_card = bool(getattr(query.message, "photo", None) or getattr(query.message, "caption", None))
            dest_tag = " · 💾 /ls (48h)" if save_to_server else ""
            if is_photo_card:
                with contextlib.suppress(Exception):
                    await query.message.edit_reply_markup(None)
                status_target = await safe_reply_text(
                    query.message,
                    f"⏳ **Encolando...** · `{safe_code(target_name, 52)}`{dest_tag}",
                )
            else:
                status_target = query.message
            pos = await queue_mgr.enqueue(
                CompressionJob(
                    job_id=sub_id,
                    user_id=ctx["user_id"],
                    user_label=ctx["user_label"],
                    chat_id=ctx["chat_id"],
                    status_message=status_target,
                    filename=target_name,
                    preserve_filename=True,
                    options=ctx["options"],
                    source_url=cur_ep.url,
                    download_max_height=max_h_arg,
                    download_headers=dict(catalog.headers),
                    download_cookies=list(catalog.cookies),
                    action_kind=akind,
                    save_to_server=save_to_server,
                    preferred_provider=pref_prov,
                    dedup_key=make_canonical_item_key(cur_ep.url),
                    poster_url=str(ctx.get("poster_url") or ""),
                    media_meta={
                        "title": catalog.series_title,
                        "season": int(cur_ep.season or 1),
                        "episode": int(cur_ep.episode or 0),
                        "year": str(ctx.get("year") or ""),
                        "rating": str(ctx.get("rating") or ""),
                        "overview": str(ctx.get("overview") or ""),
                        "source_site": str(ctx.get("source_site") or ""),
                    },
                )
            )
            mode_lbl = "Comprimir" if akind == "compress" else "Leech"
            await safe_edit_text(
                status_target,
                f"⏳ **Encolado (`#{pos}`)** · `{safe_code(target_name, 52)}` ({mode_lbl}{res_tag}{dest_tag})",
            )
            await query.answer("Capítulo añadido a la cola.")

    @app.on_callback_query(filters.regex(r"^ch:"))
    async def cb_channels(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            return
        parts = (query.data or "").split(":")
        act = parts[1]
        uid = query.from_user.id

        if act == "tog" and len(parts) > 2:
            await db.toggle_watched_channel(int(parts[2]))
        elif act == "act" and len(parts) > 2:
            await db.toggle_watched_channel_action(int(parts[2]))
        elif act == "del" and len(parts) > 2:
            await db.delete_watched_channel(int(parts[2]))
        elif act == "chk" and len(parts) > 2 and live_monitor is not None:
            await query.answer("Comprobando canal...")
            _, msg = await live_monitor.check_channel_now(int(parts[2]))
            await safe_reply_text(query.message, msg, disable_web_page_preview=True)
            return
        elif act == "check_all" and live_monitor is not None:
            await query.answer("Comprobando todos...")
            started = await live_monitor.check_all_channels()
            await query.message.reply_text(f"🔎 Revisión completada: `{started}` directo(s) nuevo(s) iniciado(s).")
            return
        elif act == "clear_hist":
            cleared = await db.clear_processed_history()
            await query.answer(f"Historial limpiado ({cleared} registros).", show_alert=True)

        channels = await db.list_watched_channels(user_id=uid)
        if act == "list":
            if not channels:
                await safe_edit_text(
                    query.message,
                    "📡 **Canales y Series Seguidos**\n"
                    f"`{DIVIDER}`\n"
                    "No sigues ningún canal o serie todavía.\n\n"
                    "├ **En vivo:** `/canales https://twitch.tv/canal`\n"
                    "└ **Series/Anime:** `/seguir <url_serie>`",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menú", callback_data="menu:home")]]),
                )
            else:
                await safe_edit_text(
                    query.message,
                    f"📡 **Canales y Series Seguidos ({len(channels)})**\n`{DIVIDER}`\n"
                    "🔴 En vivo · 📺 Serie/Anime — Toca para gestionar:",
                    reply_markup=build_channels_keyboard(channels),
                    disable_web_page_preview=True,
                )
            await query.answer()
            return
        with contextlib.suppress(Exception):
            await query.message.edit_reply_markup(build_channels_keyboard(channels))
        await query.answer()

    @app.on_callback_query(filters.regex(r"^ls:"))
    async def cb_ls(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":", 2)
        act = parts[1]
        arg = parts[2] if len(parts) > 2 else ""
        uid = query.from_user.id

        if act == "noop":
            await query.answer()
            return

        if act == "capmode":
            cur_cap = await _get_ls_capture_mode(uid)
            await _set_ls_capture_mode(uid, not cur_cap)
            rel_cur, _ = pending_ls_state.get(uid, ("", []))
            await _show_ls(query.message, uid, rel_path=rel_cur, edit=True)
            await query.answer(
                "Modo Captura ON: todo se guardará en /ls."
                if not cur_cap
                else "Modo Captura OFF: vuelve el flujo normal."
            )
            return

        if act == "selmode":
            ctx_sel = _get_ls_sel_ctx(uid)
            enabled = arg == "1"
            ctx_sel["select_mode"] = enabled
            if not enabled:
                ctx_sel["selected"] = set()
                ctx_sel["password"] = ""
            rel_cur = str(ctx_sel.get("rel_path") or "")
            await _show_ls(query.message, uid, rel_path=rel_cur, edit=True)
            await query.answer()
            return

        if act == "back":
            ctx_sel = _get_ls_sel_ctx(uid)
            await _show_ls(query.message, uid, rel_path=str(ctx_sel.get("rel_path") or ""), edit=True)
            await query.answer()
            return

        if act == "flt":
            ctx_sel = _get_ls_sel_ctx(uid)
            ctx_sel["filter"] = arg if arg in {"all", "video", "archive", "dir", "other"} else "all"
            ctx_sel["page"] = 0
            await _show_ls(query.message, uid, rel_path=str(ctx_sel.get("rel_path") or ""), edit=True)
            await query.answer()
            return

        if act == "sort":
            ctx_sel = _get_ls_sel_ctx(uid)
            order = ("name", "size", "date")
            cur_s = str(ctx_sel.get("sort") or "name")
            nxt_s = order[(order.index(cur_s) + 1) % len(order)] if cur_s in order else "name"
            ctx_sel["sort"] = nxt_s
            ctx_sel["page"] = 0
            await _show_ls(query.message, uid, rel_path=str(ctx_sel.get("rel_path") or ""), edit=True)
            lbl_s = {"name": "Nombre", "size": "Tamaño ↓", "date": "Fecha ↓"}[nxt_s]
            await query.answer(f"Orden: {lbl_s}")
            return

        if act == "search":
            _clear_user_awaiting_inputs(uid)
            awaiting_ls_search.add(uid)
            await safe_reply_text(
                query.message,
                "🔎 Envía el **texto a buscar** en la carpeta actual (o escribe `cancelar`).",
            )
            await query.answer()
            return

        if act == "clrsearch":
            ctx_sel = _get_ls_sel_ctx(uid)
            ctx_sel["search"] = ""
            ctx_sel["page"] = 0
            await _show_ls(query.message, uid, rel_path=str(ctx_sel.get("rel_path") or ""), edit=True)
            await query.answer("Búsqueda limpiada.")
            return

        if act == "mkdir":
            ctx_sel = _get_ls_sel_ctx(uid)
            _clear_user_awaiting_inputs(uid)
            awaiting_ls_mkdir[uid] = str(ctx_sel.get("rel_path") or "")
            await safe_reply_text(
                query.message,
                "📁 Envía el **nombre de la nueva carpeta** (o escribe `cancelar`).",
            )
            await query.answer()
            return

        if act == "page":
            ctx_sel = _get_ls_sel_ctx(uid)
            ctx_sel["page"] = int(arg) if arg.isdigit() else 0
            await _show_ls(query.message, uid, rel_path=str(ctx_sel.get("rel_path") or ""), edit=True)
            await query.answer()
            return

        if act == "pgfirst":
            ctx_sel = _get_ls_sel_ctx(uid)
            ctx_sel["page"] = 0
            await _show_ls(query.message, uid, rel_path=str(ctx_sel.get("rel_path") or ""), edit=True)
            await query.answer()
            return

        if act == "pglast":
            ctx_sel = _get_ls_sel_ctx(uid)
            rel_cur, entries_cur = pending_ls_state.get(uid, (str(ctx_sel.get("rel_path") or ""), []))
            eff_size = max(1, int(ctx_sel.get("page_size") or 10))
            ctx_sel["page"] = max(0, (len(entries_cur) - 1) // eff_size)
            await _show_ls(query.message, uid, rel_path=rel_cur, edit=True)
            await query.answer()
            return

        if act == "bsend":
            ctx_sel = _get_ls_sel_ctx(uid)
            sel_rels = sorted(set(ctx_sel.get("selected") or set()))
            if not sel_rels:
                await query.answer("No hay archivos marcados.", show_alert=True)
                return
            files_to_send: list[Path] = []
            skipped_dirs = 0
            for s_rel in sel_rels:
                try:
                    t_p = resolve_workspace_path(config.workspace_dir, s_rel)
                    if t_p.is_file():
                        files_to_send.append(t_p)
                    elif t_p.is_dir():
                        skipped_dirs += 1
                except PermissionError:
                    continue
            if not files_to_send:
                await query.answer("Marca al menos un archivo (las carpetas no se envían directas).", show_alert=True)
                return
            opts = await _load_user_opts(uid)
            for idx_f, fp in enumerate(files_to_send, start=1):
                job_id = secrets.token_hex(4)
                st_msg = await safe_reply_text(
                    query.message,
                    f"⏳ Encolando ({idx_f}/{len(files_to_send)}): `{safe_code(fp.name, 42)}`...",
                )
                await queue_mgr.enqueue(
                    CompressionJob(
                        job_id=job_id,
                        user_id=uid,
                        user_label=query.from_user.first_name or str(uid),
                        chat_id=query.message.chat.id,
                        status_message=st_msg,
                        filename=fp.name,
                        options=opts,
                        local_input_path=fp,
                        expected_size=fp.stat().st_size,
                        action_kind="leech",
                    )
                )
            ctx_sel["select_mode"] = False
            ctx_sel["selected"] = set()
            skip_note = f" ({skipped_dirs} carpeta(s) omitida(s))" if skipped_dirs else ""
            await _show_ls(
                query.message,
                uid,
                rel_path=str(ctx_sel.get("rel_path") or ""),
                edit=True,
                status_banner=f"📤 Encolados `{len(files_to_send)}` archivo(s) para envío{skip_note}.",
            )
            await query.answer(f"{len(files_to_send)} archivo(s) encolados.")
            return

        if act == "bdel":
            ctx_sel = _get_ls_sel_ctx(uid)
            sel_rels = sorted(set(ctx_sel.get("selected") or set()))
            if not sel_rels:
                await query.answer("No hay elementos marcados.", show_alert=True)
                return
            sel_b, sel_f = measure_workspace_items(config.workspace_dir, sel_rels)
            await safe_edit_text(
                query.message,
                f"⚠️ **Confirmar borrado por lotes**\n"
                f"`{DIVIDER}`\n"
                f"├ **Elementos marcados:** `{len(sel_rels)}`\n"
                f"├ **Archivos incluidos:** `{sel_f}`\n"
                f"└ **Espacio a liberar:** `{human_size(sel_b)}`\n\n"
                "Esta acción no se puede deshacer.",
                reply_markup=build_ls_batch_delete_confirm_keyboard(len(sel_rels)),
            )
            await query.answer()
            return

        if act == "bdelok":
            ctx_sel = _get_ls_sel_ctx(uid)
            sel_rels = sorted(set(ctx_sel.get("selected") or set()))
            if not sel_rels:
                await query.answer("No hay elementos marcados.", show_alert=True)
                await _show_ls(query.message, uid, rel_path=str(ctx_sel.get("rel_path") or ""), edit=True)
                return
            deleted_cnt, freed_b, failed_names = delete_workspace_entries(
                config.workspace_dir, config.data_dir, sel_rels
            )
            if direct_store is not None and hasattr(direct_store, "revoke_workspace_path"):
                for s_rel in sel_rels:
                    try:
                        direct_store.revoke_workspace_path(s_rel)
                    except Exception as rev_exc:
                        logger.warning("No se pudo revocar link HTTP de %s: %s", s_rel, rev_exc)
            ctx_sel["select_mode"] = False
            ctx_sel["selected"] = set()
            banner = f"🗑️ Borrados `{deleted_cnt}` elemento(s) · Liberado: `{human_size(freed_b)}`"
            if failed_names:
                banner += f" (fallaron {len(failed_names)})"
            await _show_ls(
                query.message,
                uid,
                rel_path=str(ctx_sel.get("rel_path") or ""),
                edit=True,
                status_banner=banner,
            )
            await query.answer(f"Borrados {deleted_cnt} elemento(s).")
            return

        if act == "bmv":
            ctx_sel = _get_ls_sel_ctx(uid)
            sel_rels = sorted(set(ctx_sel.get("selected") or set()))
            if not sel_rels:
                await query.answer("No hay elementos marcados.", show_alert=True)
                return
            dest_dirs = list_workspace_dirs_recursive(config.workspace_dir, exclude_rels=set(sel_rels))
            ctx_sel["move_rels"] = sel_rels
            ctx_sel["move_dirs"] = dest_dirs
            await safe_edit_text(
                query.message,
                f"📂 **Mover `{len(sel_rels)}` elemento(s)**\n"
                f"`{DIVIDER}`\n"
                "Elige la carpeta de destino:",
                reply_markup=build_ls_move_keyboard(dest_dirs),
            )
            await query.answer()
            return

        if act == "mvgo":
            ctx_sel = _get_ls_sel_ctx(uid)
            dest_dirs = list(ctx_sel.get("move_dirs") or [])
            move_rels = list(ctx_sel.get("move_rels") or [])
            d_idx = int(arg) if arg.isdigit() else -1
            if not move_rels or d_idx < 0 or d_idx >= len(dest_dirs):
                await query.answer("Destino inválido o sesión expirada.", show_alert=True)
                await _show_ls(query.message, uid, rel_path=str(ctx_sel.get("rel_path") or ""), edit=True)
                return
            dest_rel = dest_dirs[d_idx]
            moved_cnt = 0
            mv_errs: list[str] = []
            for s_rel in move_rels:
                try:
                    move_workspace_entry(config.workspace_dir, config.data_dir, s_rel, dest_rel)
                    if direct_store is not None and hasattr(direct_store, "revoke_workspace_path"):
                        direct_store.revoke_workspace_path(s_rel)
                    moved_cnt += 1
                except Exception as m_exc:
                    logger.warning("No se pudo mover %s -> %s: %s", s_rel, dest_rel, m_exc)
                    mv_errs.append(str(m_exc)[:60])
            ctx_sel["select_mode"] = False
            ctx_sel["selected"] = set()
            ctx_sel["move_rels"] = []
            ctx_sel["move_dirs"] = []
            dest_lbl = f"/{dest_rel}" if dest_rel else "/"
            banner = f"📂 Movidos `{moved_cnt}` elemento(s) a `{safe_code(dest_lbl, 48)}`"
            if mv_errs:
                banner += f" (fallaron {len(mv_errs)}: {safe_code(mv_errs[0], 40)})"
            await _show_ls(
                query.message,
                uid,
                rel_path=str(ctx_sel.get("rel_path") or ""),
                edit=True,
                status_banner=banner,
            )
            await query.answer(f"Movidos {moved_cnt} elemento(s).")
            return

        if act == "mvnew":
            ctx_sel = _get_ls_sel_ctx(uid)
            move_rels = list(ctx_sel.get("move_rels") or [])
            if not move_rels:
                await query.answer("No hay elementos para mover.", show_alert=True)
                return
            _clear_user_awaiting_inputs(uid)
            awaiting_ls_move_mkdir[uid] = {
                "parent_rel": str(ctx_sel.get("rel_path") or ""),
                "rels": move_rels,
            }
            await safe_reply_text(
                query.message,
                "📁 Envía el **nombre de la nueva carpeta destino** para mover los elementos (o `cancelar`).",
            )
            await query.answer()
            return

        if act == "selall":
            rel_cur, entries_cur = pending_ls_state.get(
                uid,
                ("", list_workspace_dir(config.workspace_dir, "", data_dir=config.data_dir)),
            )
            ctx_sel = _get_ls_sel_ctx(uid, rel_cur)
            ctx_sel["select_mode"] = True
            ctx_sel["selected"] = {e.rel_path for e in entries_cur}
            await _show_ls(query.message, uid, rel_path=rel_cur, edit=True)
            await query.answer(f"{len(ctx_sel['selected'])} elemento(s) marcados.")
            return

        if act == "selnone":
            rel_cur, _ = pending_ls_state.get(uid, ("", []))
            ctx_sel = _get_ls_sel_ctx(uid, rel_cur)
            ctx_sel["selected"] = set()
            await _show_ls(query.message, uid, rel_path=rel_cur, edit=True)
            await query.answer("Selección limpiada.")
            return

        if act == "pack":
            await _show_ls_pack_config(query.message, uid, edit=True)
            await query.answer()
            return

        if act == "pkfmt":
            ctx_sel = _get_ls_sel_ctx(uid)
            ctx_sel["fmt"] = arg if arg in {"zip", "7z", "rar"} else "zip"
            await _show_ls_pack_config(query.message, uid, edit=True)
            await query.answer(f"Formato: {ctx_sel['fmt'].upper()}")
            return

        if act == "pklvl":
            ctx_sel = _get_ls_sel_ctx(uid)
            ctx_sel["level"] = arg if arg in {"store", "normal", "max"} else "store"
            await _show_ls_pack_config(query.message, uid, edit=True)
            await query.answer(f"Nivel: {ctx_sel['level']}")
            return

        if act == "pksplit":
            ctx_sel = _get_ls_sel_ctx(uid)
            if arg == "custom":
                awaiting_ls_pack_name.discard(uid)
                awaiting_ls_pack_pwd.discard(uid)
                awaiting_ls_pack_split.add(uid)
                await safe_reply_text(
                    query.message,
                    "🧩 Envía el tamaño de cada parte en **MB** (ej. `250`, `700`, `1900`), "
                    "`0` para sin dividir, o `cancelar`.",
                )
                await query.answer()
                return
            ctx_sel["split_mb"] = int(arg) if arg.isdigit() else 0
            await _show_ls_pack_config(query.message, uid, edit=True)
            await query.answer(f"División: {format_archive_split_label(ctx_sel['split_mb'])}")
            return

        if act == "pkname":
            awaiting_ls_pack_pwd.discard(uid)
            awaiting_ls_pack_split.discard(uid)
            awaiting_ls_pack_name.add(uid)
            await safe_reply_text(
                query.message,
                "✏️ Envía el nuevo **nombre** para el paquete (sin extensión), o escribe `cancelar`.",
            )
            await query.answer()
            return

        if act == "pkpwd":
            awaiting_ls_pack_name.discard(uid)
            awaiting_ls_pack_split.discard(uid)
            awaiting_ls_pack_pwd.add(uid)
            await safe_reply_text(
                query.message,
                "🔐 Envía la **contraseña** para cifrar el paquete (borraré tu mensaje por seguridad), "
                "escribe `sin` para quitarla o `cancelar` para volver.",
            )
            await query.answer()
            return

        if act == "pkgo":
            ctx_sel = _get_ls_sel_ctx(uid)
            sel_rels = sorted(set(ctx_sel.get("selected") or set()))
            if not sel_rels:
                await query.answer("No hay elementos seleccionados.", show_alert=True)
                await _show_ls(query.message, uid, rel_path=str(ctx_sel.get("rel_path") or ""), edit=True)
                return
            raw_fmt = str(ctx_sel.get("fmt") or "zip").strip().lower()
            fmt = raw_fmt if raw_fmt in {"zip", "7z", "rar"} else "zip"
            lvl = str(ctx_sel.get("level") or "store")
            split_mb = max(0, int(ctx_sel.get("split_mb") or 0))
            out_rel_dir = str(ctx_sel.get("rel_path") or "")
            arch_name = str(ctx_sel.get("name") or _default_pack_name(out_rel_dir, set(sel_rels)))
            pwd_val = str(ctx_sel.get("password") or "") or None
            orig_bytes, orig_files = measure_workspace_items(config.workspace_dir, sel_rels)
            split_txt = f" · **Partes:** `{format_archive_split_label(split_mb)}`" if split_mb > 0 else ""
            await safe_edit_text(
                query.message,
                f"📦 **Empaquetando `{len(sel_rels)}` elemento(s) (`{orig_files}` archivo(s))...**\n"
                f"├ **Formato:** `{fmt.upper()}` · **Nivel:** `{lvl}`{split_txt}\n"
                f"└ **Tamaño origen:** `{human_size(orig_bytes)}`",
            )
            try:
                packed_paths = await create_workspace_archive_parts(
                    config.workspace_dir,
                    sel_rels,
                    out_rel_dir,
                    arch_name,
                    config.bin_dir,
                    fmt=fmt,
                    level=lvl,
                    password=pwd_val,
                    split_mb=split_mb,
                )
            except Exception as exc:
                await safe_edit_text(
                    query.message,
                    f"❌ **No se pudo crear el paquete:**\n`{safe_code(exc, 240)}`\n\n"
                    "Tus archivos originales siguen intactos en `/ls`.",
                    reply_markup=build_ls_pack_config_keyboard(
                        fmt,
                        lvl,
                        bool(pwd_val),
                        split_mb=split_mb,
                        back_to_ls=bool(ctx_sel.get("back_to_ls")),
                    ),
                )
                return

            ws_res = config.workspace_dir.resolve()
            pack_rels: list[str] = []
            pack_sizes: list[int] = []
            exp_at = 0.0
            for pp in packed_paths:
                exp_at = register_workspace_ttl(config.workspace_dir, config.data_dir, pp)
                pack_rels.append(pp.resolve().relative_to(ws_res).as_posix())
                pack_sizes.append(pp.stat().st_size)
            total_pack_sz = sum(pack_sizes)
            pack_tok = secrets.token_hex(4)
            if len(pending_ls_pack_results) > 80:
                for old_k in list(pending_ls_pack_results.keys())[:20]:
                    pending_ls_pack_results.pop(old_k, None)
            pending_ls_pack_results[pack_tok] = {
                "owner_id": uid,
                "pack_rel": pack_rels[0],
                "pack_rels": pack_rels,
                "pack_name": packed_paths[0].name,
                "pack_size": total_pack_sz,
                "pack_sizes": pack_sizes,
                "orig_rels": sel_rels,
                "orig_bytes": orig_bytes,
                "expires_at": exp_at,
                "resolved": False,
            }
            ctx_sel["select_mode"] = False
            ctx_sel["selected"] = set()
            ctx_sel["password"] = ""
            ctx_sel["name"] = ""
            ctx_sel["back_to_ls"] = False
            ratio_txt = f"{(total_pack_sz / orig_bytes * 100.0):.1f}%" if orig_bytes > 0 else "N/D"
            if len(packed_paths) == 1:
                files_line = f"├ **Archivo:** `{safe_code(packed_paths[0].name, 72)}`\n"
            else:
                preview_names = ", ".join(p.name for p in packed_paths[:3])
                if len(packed_paths) > 3:
                    preview_names += f", ... (+{len(packed_paths) - 3})"
                files_line = (
                    f"├ **Partes generadas:** `{len(packed_paths)}` volumen(es)\n"
                    f"├ **Archivos:** `{safe_code(preview_names, 110)}`\n"
                )
            await safe_edit_text(
                query.message,
                f"✅ **Paquete creado en `/ls`**\n"
                f"`{DIVIDER}`\n"
                f"{files_line}"
                f"├ **Tamaño final:** `{human_size(total_pack_sz)}` (`{ratio_txt}` del original)\n"
                f"├ **Empaquetados:** `{len(sel_rels)}` ítem(s) (`{human_size(orig_bytes)}`)\n"
                f"└ **¿Qué hacemos con los archivos originales?**",
                reply_markup=build_ls_pack_done_keyboard(
                    pack_tok,
                    len(sel_rels),
                    orig_bytes,
                    show_originals_actions=True,
                    part_count=len(packed_paths),
                ),
            )
            await query.answer("Paquete creado.")
            return

        if act in {"pkkeep", "pkdel", "pksend", "pklink"}:
            res_ctx = pending_ls_pack_results.get(arg)
            if not res_ctx:
                await query.answer("Este paquete ya expiró del panel. Abre /ls.", show_alert=True)
                return
            if uid != config.owner_id and uid != int(res_ctx.get("owner_id") or 0):
                await query.answer("Solo quien creó este paquete o el dueño puede gestionarlo.", show_alert=True)
                return
            pack_rels = list(res_ctx.get("pack_rels") or [str(res_ctx.get("pack_rel") or "")])
            pack_rels_set = {r for r in pack_rels if r}
            part_count = max(1, len(pack_rels))
            if act == "pkkeep":
                res_ctx["resolved"] = True
                await safe_edit_text(
                    query.message,
                    f"✅ **Paquete listo y originales conservados**\n"
                    f"`{DIVIDER}`\n"
                    f"└ **Archivo:** `{safe_code(res_ctx['pack_name'], 72)}` "
                    f"(`{part_count}` parte(s) · `{human_size(res_ctx['pack_size'])}`)",
                    reply_markup=build_ls_pack_done_keyboard(
                        arg,
                        0,
                        0,
                        show_originals_actions=False,
                        part_count=part_count,
                    ),
                )
                await query.answer("Originales conservados.")
                return
            if act == "pkdel":
                if res_ctx.get("resolved"):
                    await query.answer("Ya se aplicó una acción sobre los originales.")
                    return
                pack_targets_res = set()
                for pr in pack_rels_set:
                    with contextlib.suppress(PermissionError):
                        pack_targets_res.add(resolve_workspace_path(config.workspace_dir, pr).resolve())
                deleted_cnt = 0
                for o_rel in list(res_ctx.get("orig_rels") or []):
                    if o_rel in pack_rels_set:
                        continue
                    try:
                        o_tgt = resolve_workspace_path(config.workspace_dir, o_rel)
                        if o_tgt.resolve() in pack_targets_res:
                            continue
                        if o_tgt.is_dir():
                            await asyncio.to_thread(shutil.rmtree, o_tgt, True)
                            deleted_cnt += 1
                        elif o_tgt.exists():
                            o_tgt.unlink(missing_ok=True)
                            deleted_cnt += 1
                        remove_workspace_ttl(config.data_dir, o_rel)
                        if direct_store is not None and hasattr(direct_store, "revoke_workspace_path"):
                            direct_store.revoke_workspace_path(o_rel)
                    except Exception as del_exc:
                        logger.warning("No se pudo eliminar original %s tras empaquetar: %s", o_rel, del_exc)
                res_ctx["resolved"] = True
                await safe_edit_text(
                    query.message,
                    f"🗑️ **Originales eliminados (`{deleted_cnt}`) y espacio liberado (`{human_size(res_ctx['orig_bytes'])}`)**\n"
                    f"`{DIVIDER}`\n"
                    f"└ **Paquete conservado:** `{safe_code(res_ctx['pack_name'], 72)}` "
                    f"(`{part_count}` parte(s) · `{human_size(res_ctx['pack_size'])}`)",
                    reply_markup=build_ls_pack_done_keyboard(
                        arg,
                        0,
                        0,
                        show_originals_actions=False,
                        part_count=part_count,
                    ),
                )
                await query.answer(f"Eliminados {deleted_cnt} originales.")
                return
            if act == "pksend":
                existing_targets: list[Path] = []
                for pr in pack_rels:
                    with contextlib.suppress(PermissionError):
                        pt = resolve_workspace_path(config.workspace_dir, pr)
                        if pt.is_file():
                            existing_targets.append(pt)
                if not existing_targets:
                    await query.answer("El paquete ya no existe en /ls.", show_alert=True)
                    return
                opts = await _load_user_opts(uid)
                for idx_p, pt in enumerate(existing_targets, start=1):
                    job_id = secrets.token_hex(4)
                    part_tag = f" ({idx_p}/{len(existing_targets)})" if len(existing_targets) > 1 else ""
                    st_msg = await safe_reply_text(
                        query.message, f"⏳ Encolando `{safe_code(pt.name, 40)}`{part_tag}..."
                    )
                    await queue_mgr.enqueue(
                        CompressionJob(
                            job_id=job_id,
                            user_id=uid,
                            user_label=query.from_user.first_name or str(uid),
                            chat_id=query.message.chat.id,
                            status_message=st_msg,
                            filename=pt.name,
                            options=opts,
                            local_input_path=pt,
                            expected_size=pt.stat().st_size,
                            action_kind="leech",
                        )
                    )
                await query.answer(f"{len(existing_targets)} archivo(s) añadidos a la cola.")
                return
            if act == "pklink":
                if direct_store is None or not hasattr(direct_store, "register_workspace_file"):
                    await query.answer("Servidor HTTP directo no disponible.", show_alert=True)
                    return
                if not direct_store.get_effective_base_url():
                    await direct_store.auto_detect_public_url()
                st = direct_store.status_summary()
                registered_links: list[tuple[str, int, str, str, str, float]] = []
                for pr in pack_rels:
                    with contextlib.suppress(PermissionError):
                        pt = resolve_workspace_path(config.workspace_dir, pr)
                        if not pt.is_file():
                            continue
                        tok, stream_url, dl_url, eff_exp = direct_store.register_workspace_file(
                            pr,
                            owner_id=uid,
                            expires_at=res_ctx.get("expires_at"),
                        )
                        rem_h = max(1.0, (eff_exp - time.time()) / 3600.0) if eff_exp else DEFAULT_WORKSPACE_TTL_HOURS
                        registered_links.append((pt.name, pt.stat().st_size, tok, stream_url, dl_url, rem_h))
                if not registered_links:
                    await query.answer("El paquete ya no existe en /ls.", show_alert=True)
                    return
                if len(registered_links) == 1:
                    fn, fsz, tok, stream_url, dl_url, rem_h = registered_links[0]
                    card_txt = format_workspace_saved_card(
                        filename=fn,
                        size_bytes=fsz,
                        stream_url=stream_url,
                        download_url=dl_url,
                        ttl_hours=rem_h,
                        port=int(st.get("port") or 8080),
                        is_video=False,
                        title_prefix="🔗 **Enlace HTTP Directo (`/ls`)**",
                    )
                    kb = build_workspace_saved_keyboard(tok, stream_url, dl_url, is_video=False, include_ls_btn=True)
                    await safe_reply_text(query.message, card_txt, reply_markup=kb, disable_web_page_preview=True)
                else:
                    lines = [
                        f"🔗 **Enlaces HTTP Directos ({len(registered_links)} partes)**",
                        f"`{DIVIDER}`",
                    ]
                    for idx_l, (fn, fsz, _tok, _su, du, _rh) in enumerate(registered_links, start=1):
                        lines.append(f"{idx_l}. `{safe_code(fn, 48)}` ({human_size(fsz)})\n{du}")
                    await safe_reply_text(
                        query.message,
                        "\n".join(lines),
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:")]]),
                        disable_web_page_preview=True,
                    )
                await query.answer(f"{len(registered_links)} enlace(s) generado(s).")
                return

        if act == "open":
            # Confirmar el callback antes de listar: Telegram invalida consultas
            # que permanecen pendientes mientras se calcula la vista.
            with contextlib.suppress(Exception):
                await query.answer()
            await _show_ls(query.message, uid, rel_path=arg, edit=True)
            return

        if act == "refresh":
            with contextlib.suppress(Exception):
                await query.answer()
            ctx_sel = _get_ls_sel_ctx(uid)
            await _show_ls(query.message, uid, rel_path=str(ctx_sel.get("rel_path") or ""), edit=True)
            return

        if act == "parent":
            with contextlib.suppress(Exception):
                await query.answer()
            ctx_sel = _get_ls_sel_ctx(uid)
            current_rel = str(ctx_sel.get("rel_path") or "")
            parent_rel = current_rel.rsplit("/", 1)[0] if "/" in current_rel else ""
            await _show_ls(query.message, uid, rel_path=parent_rel, edit=True)
            return

        if act == "openidx":
            with contextlib.suppress(Exception):
                await query.answer()
            state_rel, state_entries = pending_ls_state.get(uid, ("", []))
            try:
                entry_idx = int(arg)
            except (TypeError, ValueError):
                entry_idx = -1
            if entry_idx < 0 or entry_idx >= len(state_entries):
                await safe_reply_text(query.message, "⚠️ Esta vista de /ls expiró. Ejecuta /ls de nuevo.")
                return
            target_entry = state_entries[entry_idx]
            if not target_entry.is_dir:
                await safe_reply_text(query.message, "⚠️ La carpeta ya no está disponible. Actualiza /ls.")
                return
            await _show_ls(query.message, uid, rel_path=target_entry.rel_path, edit=True)
            return

        if act == "tokpack":
            token = arg.strip()
            rel = ""
            if direct_store is not None and hasattr(direct_store, "get_workspace_entry_by_token"):
                meta = direct_store.get_workspace_entry_by_token(token)
                if meta:
                    owner_meta = int(meta.get("owner_id") or 0)
                    if uid != config.owner_id and owner_meta and uid != owner_meta:
                        await query.answer("Solo quien guardó este archivo o el dueño puede empaquetarlo.", show_alert=True)
                        return
                    rel = str(meta.get("rel_path") or "")
            if not rel:
                ext_ctx = pending_ls_extract.get(token)
                if ext_ctx:
                    owner_meta = int(ext_ctx.get("owner_id") or 0)
                    if uid != config.owner_id and owner_meta and uid != owner_meta:
                        await query.answer("Solo quien guardó este archivo o el dueño puede empaquetarlo.", show_alert=True)
                        return
                    rel = str(ext_ctx.get("rel_path") or "")
            if not rel:
                await query.answer("Este archivo ya no está en /ls o expiró el botón.", show_alert=True)
                return
            try:
                tgt = resolve_workspace_path(config.workspace_dir, rel)
            except PermissionError:
                await query.answer("Ruta no permitida.", show_alert=True)
                return
            if not tgt.exists():
                await query.answer("El archivo ya no existe en /ls.", show_alert=True)
                return
            parent_rel = Path(rel).parent.as_posix()
            ctx_sel = _get_ls_sel_ctx(uid, "" if parent_rel == "." else parent_rel)
            ctx_sel["rel_path"] = "" if parent_rel == "." else parent_rel
            ctx_sel["select_mode"] = True
            ctx_sel["selected"] = {rel}
            ctx_sel["name"] = sanitize_archive_stem(tgt.name)
            ctx_sel["back_to_ls"] = True
            await _show_ls_pack_config(query.message, uid, edit=True)
            await query.answer()
            return

        if act == "tokdel":
            token = arg.strip()
            meta = (
                direct_store.get_workspace_entry_by_token(token)
                if (direct_store is not None and hasattr(direct_store, "get_workspace_entry_by_token"))
                else None
            )
            rel = ""
            owner_meta = 0
            if meta:
                rel = str(meta.get("rel_path") or "")
                owner_meta = int(meta.get("owner_id") or 0)
            else:
                ext_ctx = pending_ls_extract.get(token)
                if ext_ctx:
                    rel = str(ext_ctx.get("rel_path") or "")
                    owner_meta = int(ext_ctx.get("owner_id") or 0)
            if not rel:
                await query.answer("El archivo ya fue eliminado o expiró.", show_alert=False)
                with contextlib.suppress(Exception):
                    await safe_edit_text(query.message, "🗑️ **Este archivo ya no está en el servidor (`/ls`).**")
                return
            if uid != config.owner_id and owner_meta and uid != owner_meta:
                await query.answer("Solo quien guardó este archivo o el dueño puede borrarlo.", show_alert=True)
                return
            try:
                target = resolve_workspace_path(config.workspace_dir, rel)
            except PermissionError:
                await query.answer("Ruta no permitida.", show_alert=True)
                return
            freed = target.stat().st_size if target.is_file() else 0
            if target.is_dir():
                await asyncio.to_thread(shutil.rmtree, target, True)
            else:
                target.unlink(missing_ok=True)
            remove_workspace_ttl(config.data_dir, rel)
            if direct_store is not None:
                with contextlib.suppress(Exception):
                    direct_store.revoke_token(token)
                with contextlib.suppress(Exception):
                    direct_store.revoke_workspace_path(rel)
            pending_ls_extract.pop(token, None)
            freed_txt = f" · Espacio liberado: `{human_size(freed)}`" if freed > 0 else ""
            await query.answer("Archivo eliminado y link revocado.")
            with contextlib.suppress(Exception):
                await safe_edit_text(
                    query.message,
                    f"🗑️ **Archivo eliminado del servidor (`/ls`)**\n"
                    f"`{DIVIDER}`\n"
                    f"├ **Elemento:** `{safe_code(Path(rel).name or rel, 64)}`\n"
                    f"└ Enlace HTTP directo desactivado al instante{freed_txt}.",
                )
            return

        rel_path, entries = pending_ls_state.get(
            uid,
            ("", list_workspace_dir(config.workspace_dir, "", data_dir=config.data_dir)),
        )
        idx = int(arg) if arg.isdigit() else -1
        if idx < 0 or idx >= len(entries):
            await query.answer("Elemento desactualizado; refrescando /ls...", show_alert=False)
            await _show_ls(query.message, uid, rel_path=rel_path, edit=True)
            return

        entry = entries[idx]
        target = resolve_workspace_path(config.workspace_dir, entry.rel_path)

        if act == "sel":
            ctx_sel = _get_ls_sel_ctx(uid, rel_path)
            ctx_sel["select_mode"] = True
            sel_s: set[str] = ctx_sel["selected"]
            if entry.rel_path in sel_s:
                sel_s.discard(entry.rel_path)
            else:
                sel_s.add(entry.rel_path)
            await _show_ls(query.message, uid, rel_path=rel_path, edit=True)
            await query.answer()
            return

        if act == "packdir":
            ctx_sel = _get_ls_sel_ctx(uid, rel_path)
            ctx_sel["rel_path"] = rel_path
            ctx_sel["select_mode"] = True
            ctx_sel["selected"] = {entry.rel_path}
            ctx_sel["name"] = sanitize_archive_stem(entry.name)
            ctx_sel["back_to_ls"] = True
            await _show_ls_pack_config(query.message, uid, edit=True)
            await query.answer()
            return

        if act == "link":
            if not target.is_file():
                await query.answer("Solo los archivos individuales tienen enlace directo.", show_alert=True)
                return
            if direct_store is None or not hasattr(direct_store, "register_workspace_file"):
                await query.answer("Servidor HTTP directo no disponible.", show_alert=True)
                return
            if not direct_store.get_effective_base_url():
                await direct_store.auto_detect_public_url()
            ttl_map = load_workspace_ttl(config.data_dir)
            exp = ttl_map.get(entry.rel_path)
            tok, stream_url, dl_url, eff_exp = direct_store.register_workspace_file(
                entry.rel_path,
                owner_id=uid,
                expires_at=exp,
            )
            rem_h = max(1.0, (eff_exp - time.time()) / 3600.0) if eff_exp else DEFAULT_WORKSPACE_TTL_HOURS
            st = direct_store.status_summary()
            vid_flag = bool(entry.is_video or is_video_file(target))
            card_txt = format_workspace_saved_card(
                filename=entry.name,
                size_bytes=entry.size,
                stream_url=stream_url,
                download_url=dl_url,
                ttl_hours=rem_h,
                port=int(st.get("port") or 8080),
                is_video=vid_flag,
                title_prefix="🔗 **Enlace HTTP Directo (`/ls`)**",
            )
            kb = build_workspace_saved_keyboard(
                tok,
                stream_url,
                dl_url,
                is_video=vid_flag,
                include_ls_btn=True,
                include_pack_btn=True,
            )
            await safe_reply_text(query.message, card_txt, reply_markup=kb, disable_web_page_preview=True)
            await query.answer("Enlace HTTP generado.")
            return

        if act == "item":
            icon = "📁" if entry.is_dir else ("🗜️" if entry.is_archive else ("🎬" if entry.is_video else "📄"))
            pin_txt = "📌 Fijado (no expira)" if getattr(entry, "is_pinned", False) else (
                f"⏳ {max(1, (int(entry.ttl_remaining_sec) + 3599) // 3600)}h restantes"
                if int(getattr(entry, "ttl_remaining_sec", 0) or 0) > 0
                else "Sin expiración registrada"
            )
            sz_txt = "Carpeta" if entry.is_dir else human_size(entry.size)
            mtime_val = float(getattr(entry, "mtime", 0.0) or 0.0)
            date_txt = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime_val)) if mtime_val > 0 else "N/D"
            await safe_edit_text(
                query.message,
                f"{icon} **Elemento en `/ls`**\n"
                f"`{DIVIDER}`\n"
                f"├ **Nombre:** `{safe_code(entry.name, 72)}`\n"
                f"├ **Ruta:** `/{safe_code(entry.rel_path, 72)}`\n"
                f"├ **Tamaño:** `{sz_txt}` · **Fecha:** `{date_txt}`\n"
                f"└ **Retención:** `{pin_txt}`",
                reply_markup=build_ls_item_keyboard(idx, entry),
            )
            await query.answer()
            return

        if act == "ren":
            _clear_user_awaiting_inputs(uid)
            awaiting_ls_rename[uid] = entry.rel_path
            await safe_reply_text(
                query.message,
                f"✏️ Envía el **nuevo nombre** para `{safe_code(entry.name, 60)}`\n"
                "(se conserva la extensión automáticamente si no la escribes; o escribe `cancelar`).",
            )
            await query.answer()
            return

        if act == "mv":
            ctx_sel = _get_ls_sel_ctx(uid, rel_path)
            dest_dirs = list_workspace_dirs_recursive(config.workspace_dir, exclude_rels={entry.rel_path})
            ctx_sel["move_rels"] = [entry.rel_path]
            ctx_sel["move_dirs"] = dest_dirs
            await safe_edit_text(
                query.message,
                f"📂 **Mover `{safe_code(entry.name, 56)}`**\n"
                f"`{DIVIDER}`\n"
                "Elige la carpeta de destino:",
                reply_markup=build_ls_move_keyboard(dest_dirs),
            )
            await query.answer()
            return

        if act == "pin":
            if getattr(entry, "is_pinned", False):
                unpin_workspace_path(config.data_dir, entry.rel_path)
                new_pin = False
                toast = "Elemento desfijado."
            else:
                pin_workspace_path(config.workspace_dir, config.data_dir, entry.rel_path)
                new_pin = True
                toast = "Elemento fijado (protegido del borrado 48h)."
            entry.is_pinned = new_pin
            pin_txt = "📌 Fijado (no expira)" if new_pin else "⏳ Volvió a retención normal"
            sz_txt = "Carpeta" if entry.is_dir else human_size(entry.size)
            icon = "📁" if entry.is_dir else ("🗜️" if entry.is_archive else ("🎬" if entry.is_video else "📄"))
            await safe_edit_text(
                query.message,
                f"{icon} **Elemento en `/ls`**\n"
                f"`{DIVIDER}`\n"
                f"├ **Nombre:** `{safe_code(entry.name, 72)}`\n"
                f"├ **Ruta:** `/{safe_code(entry.rel_path, 72)}`\n"
                f"├ **Tamaño:** `{sz_txt}`\n"
                f"└ **Retención:** `{pin_txt}`",
                reply_markup=build_ls_item_keyboard(idx, entry),
            )
            await query.answer(toast)
            return

        if act == "remux":
            if not target.is_file():
                await query.answer("Solo aplica a archivos de video.", show_alert=True)
                return
            await query.answer("Analizando pistas...")
            opts = await _load_user_opts(uid)
            wait_rmx = await safe_reply_text(query.message, f"🔍 **Analizando pistas de `{safe_code(entry.name, 44)}`...**")
            await _open_remux_panel(
                status_msg=wait_rmx,
                job_id=secrets.token_hex(4),
                user_id=uid,
                user_label=query.from_user.first_name or str(uid),
                chat_id=query.message.chat.id,
                filename=entry.name,
                expected_size=entry.size,
                options=opts,
                local_input_path=target,
                save_to_server=True,
            )
            return

        if act == "mediainfo":
            if not target.is_file():
                await query.answer("Solo aplica a archivos.", show_alert=True)
                return
            await query.answer("Analizando MediaInfo...")
            wait_mi = await safe_reply_text(query.message, f"🔍 **Inspeccionando `{safe_code(entry.name, 44)}`...**")
            try:
                info_mi = await probe_media(target)
                await safe_edit_text(wait_mi, format_mediainfo_report(info_mi, filename=entry.name))
            except Exception as exc:
                await safe_edit_text(wait_mi, f"❌ Error inspeccionando MediaInfo: `{safe_code(exc, 180)}`")
            return

        if act == "ss":
            if not target.is_file():
                await query.answer("Solo aplica a videos.", show_alert=True)
                return
            await query.answer("Generando capturas...")
            wait_ss = await safe_reply_text(query.message, f"📸 **Generando capturas de `{safe_code(entry.name, 44)}`...**")
            tmp_ss = config.work_dir / f"ss_ls_{secrets.token_hex(3)}"
            tmp_ss.mkdir(parents=True, exist_ok=True)
            try:
                info_ss = await probe_media(target)
                grid_p = await generate_screenshot_grid(target, tmp_ss / "grid_3x3.jpg", info_ss.duration)
                await query.message.reply_photo(
                    str(grid_p),
                    caption=f"🖼️ Cuadrícula 3×3 · `{safe_code(entry.name, 48)}`",
                )
                await wait_ss.delete()
            except Exception as exc:
                await safe_edit_text(wait_ss, f"❌ Error generando capturas: `{safe_code(exc, 180)}`")
            finally:
                await asyncio.to_thread(shutil.rmtree, tmp_ss, True)
            return

        if act == "del":
            if target.is_dir():
                await asyncio.to_thread(shutil.rmtree, target, True)
            else:
                target.unlink(missing_ok=True)
            remove_workspace_ttl(config.data_dir, entry.rel_path)
            if direct_store is not None and hasattr(direct_store, "revoke_workspace_path"):
                direct_store.revoke_workspace_path(entry.rel_path)
            await _show_ls(query.message, uid, rel_path=rel_path, edit=True)
            await query.answer("Eliminado.")
        elif act == "extract":
            await query.answer("Preparando extracción...")
            await _execute_extract_flow(query.message, uid, target, password=None, send_after=False, edit=True)
        elif act in {"comp", "send"}:
            opts = await _load_user_opts(uid)
            job_id = secrets.token_hex(4)
            st_msg = await safe_reply_text(query.message, f"⏳ Encolando `{safe_code(entry.name, 40)}`...")
            await queue_mgr.enqueue(
                CompressionJob(
                    job_id=job_id,
                    user_id=uid,
                    user_label=query.from_user.first_name or str(uid),
                    chat_id=query.message.chat.id,
                    status_message=st_msg,
                    filename=entry.name,
                    options=opts,
                    local_input_path=target,
                    expected_size=entry.size,
                    action_kind="compress" if act == "comp" else "leech",
                )
            )
            await query.answer("Añadido a la cola.")

    @app.on_callback_query(filters.regex(r"^chatarc:"))
    async def cb_chat_archive(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":", 2)
        if len(parts) < 3:
            return
        _, action, tok = parts
        uid = query.from_user.id
        ext_ctx = pending_ls_extract.get(tok)
        if not ext_ctx:
            await query.answer("Esta sesión expiró. Abre /ls para gestionar el archivo.", show_alert=True)
            return
        owner_meta = int(ext_ctx.get("owner_id") or 0)
        if uid != config.owner_id and owner_meta and uid != owner_meta:
            await query.answer("Solo quien envió este archivo o el dueño puede gestionarlo.", show_alert=True)
            return
        try:
            arc_p = resolve_workspace_path(config.workspace_dir, str(ext_ctx.get("rel_path") or ""))
        except PermissionError:
            await query.answer("Ruta no permitida.", show_alert=True)
            return
        if not arc_p.is_file():
            await query.answer("El archivo ya no existe en /ls.", show_alert=True)
            return

        if action == "extpwd":
            ext_ctx["send_after"] = False
            awaiting_ls_extract_pwd[uid] = tok
            await safe_reply_text(
                query.message,
                f"🔐 Envía la **contraseña** para descomprimir `{safe_code(arc_p.name, 56)}` "
                "(borraré tu mensaje por seguridad), o escribe `cancelar`.",
            )
            await query.answer()
            return

        if action in {"ext", "extsend"}:
            send_flag = action == "extsend"
            ext_ctx["send_after"] = send_flag
            await query.answer("Descomprimiendo...")
            await _execute_extract_flow(
                query.message,
                uid,
                arc_p,
                password=None,
                send_after=send_flag,
                edit=True,
                tok=tok,
            )
            return

        if action == "ldcancel":
            ext_ctx.pop("ld_password", None)
            await query.answer("Extracción cancelada. No se borró ninguna parte.")
            await safe_edit_text(
                query.message,
                "❌ **Extracción con poco disco cancelada.** Todas las partes siguen intactas en `/ls`.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📁 Abrir /ls", callback_data="ls:open:")]]),
            )
            return

        if action == "ldstop":
            ev = active_ls_extract_cancels.get(tok)
            if ev is not None:
                ev.set()
                await query.answer("Deteniendo extracción...")
            else:
                await query.answer("No hay extracción activa para este archivo.")
            return

        if action == "ldok":
            saved_pw = ext_ctx.get("ld_password")
            send_flag = bool(ext_ctx.get("send_after"))
            await query.answer("Iniciando extracción con poco disco...")
            asyncio.create_task(
                _execute_extract_flow(
                    query.message,
                    uid,
                    arc_p,
                    password=saved_pw,
                    send_after=send_flag,
                    edit=True,
                    tok=tok,
                    confirmed_low_disk=True,
                )
            )
            return

    @app.on_callback_query(filters.regex(r"^fld:"))
    async def cb_host_folder(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action, job_id = parts[1], parts[2]
        ctx = pending_folders.get(job_id)
        if not ctx:
            await query.answer("Carpeta expirada. Envía el enlace nuevamente.", show_alert=True)
            return
        ctx_owner = ctx.get("user_id")
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx_owner,
            bot_owner_id=config.owner_id,
            unauthorized_message="No tienes permiso para gestionar esta carpeta.",
        ):
            return

        folder: HostFolder = ctx["folder"]

        async def _render_folder() -> None:
            txt, kb = _folder_payload(job_id, ctx)
            await safe_edit_text(
                query.message,
                txt,
                reply_markup=kb,
                disable_web_page_preview=True,
            )

        if action == "noop":
            await query.answer()
            return

        if action == "cancel":
            pending_folders.pop(job_id, None)
            await safe_edit_text(query.message, "❌ Selección de carpeta cancelada.")
            await query.answer()
            return

        if action == "pg" and len(parts) > 3 and parts[3].isdigit():
            ctx["page"] = int(parts[3])
            await _render_folder()
            await query.answer()
            return

        if action == "tog" and len(parts) > 3 and parts[3].isdigit():
            idx = int(parts[3])
            if 0 <= idx < len(folder.items):
                sel: set[int] = ctx.setdefault("selected", set())
                if idx in sel:
                    sel.remove(idx)
                    ans = f"⬜ Desmarcado {folder.items[idx].name[:26]}"
                else:
                    sel.add(idx)
                    ans = f"✅ Marcado ({len(sel)} elegidos)"
                if len(parts) > 4 and parts[4].isdigit():
                    ctx["page"] = int(parts[4])
                await _render_folder()
                await query.answer(ans)
            else:
                await query.answer("Archivo no encontrado.", show_alert=True)
            return

        if action == "selall":
            ctx["selected"] = set(range(len(folder.items)))
            if len(parts) > 3 and parts[3].isdigit():
                ctx["page"] = int(parts[3])
            await _render_folder()
            await query.answer(f"Marcados {len(folder.items)} archivos.")
            return

        if action == "clear":
            ctx["selected"] = set()
            if len(parts) > 3 and parts[3].isdigit():
                ctx["page"] = int(parts[3])
            await _render_folder()
            await query.answer("Selección limpiada.")
            return

        if action == "act":
            if ctx.get("has_videos"):
                ctx["action_kind"] = "compress" if ctx.get("action_kind") != "compress" else "leech"
                await _render_folder()
                await query.answer(f"Modo: {'Comprimir' if ctx['action_kind'] == 'compress' else 'Leech'}")
            else:
                await query.answer("Esta carpeta solo contiene documentos (Leech).", show_alert=True)
            return

        if action == "batch":
            ctx["defer_upload"] = not bool(ctx.get("defer_upload"))
            await _render_folder()
            await query.answer(
                "Entrega: Esperar lote y subir en orden"
                if ctx["defer_upload"]
                else "Entrega: Subir al instante"
            )
            return

        if action == "parts":
            f_opts: CompressionOptions = ctx["options"]
            cur_p = int(getattr(f_opts, "split_parts_mb", 0) or 0)
            f_opts.split_parts_mb = (
                PART_SIZE_CYCLE[(PART_SIZE_CYCLE.index(cur_p) + 1) % len(PART_SIZE_CYCLE)]
                if cur_p in PART_SIZE_CYCLE
                else -1
            )
            await _render_folder()
            await query.answer(f"Partes al vuelo: {format_parts_mode_label(f_opts.split_parts_mb)}")
            return

        if action == "dest":
            ctx["save_to_server"] = not bool(ctx.get("save_to_server"))
            await _render_folder()
            await query.answer(
                "Destino: Guardar en Servidor (/ls · 48h)"
                if ctx["save_to_server"]
                else "Destino: Enviar a Telegram"
            )
            return

        if action == "selgo":
            sel_indices = sorted(i for i in ctx.get("selected", set()) if 0 <= i < len(folder.items))
            if not sel_indices:
                await query.answer("Marca al menos un archivo primero.", show_alert=True)
                return
            pending_folders.pop(job_id, None)
            chosen = [folder.items[i] for i in sel_indices]
            positions = await _enqueue_folder_items(query.message, ctx, chosen)
            await query.answer(f"Encolados {len(positions)} archivo(s).")
            return

        if action == "all":
            pending_folders.pop(job_id, None)
            positions = await _enqueue_folder_items(query.message, ctx, list(folder.items))
            await query.answer(f"Encolados {len(positions)} archivo(s).")
            return

    @app.on_callback_query(filters.regex(r"^job:"))
    async def cb_job(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":", 2)
        if len(parts) != 3:
            await query.answer()
            return
        _, act, job_id = parts
        job_owner = queue_mgr.get_job_owner_id(job_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=job_owner,
            bot_owner_id=config.owner_id,
            resource_exists=job_owner is not None,
            expired_message="El trabajo ya no existe o expiró.",
            unauthorized_message="No tienes permiso para modificar este trabajo.",
        ):
            return
        if act == "cancel":
            ok = queue_mgr.cancel_job(job_id)
            await query.answer("Cancelando trabajo..." if ok else "El trabajo ya terminó.")
        elif act == "stop_dvr":
            ok = queue_mgr.stop_dvr_job(job_id)
            await query.answer("Deteniendo grabación DVR y procesando..." if ok else "DVR no activo.")

    @app.on_callback_query(filters.regex(r"^pw:"))
    async def cb_archive_password(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":", 2)
        if len(parts) != 3:
            await query.answer()
            return
        _, act, job_id = parts
        prompt_owner = queue_mgr.get_password_prompt_owner_id(job_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=prompt_owner,
            bot_owner_id=config.owner_id,
            resource_exists=prompt_owner is not None,
            expired_message="La solicitud de contraseña expiró o ya no existe.",
            unauthorized_message="No tienes permiso para responder a este trabajo.",
        ):
            return
        if act == "skip":
            ok = queue_mgr.resolve_password_prompt_by_job(job_id, None)
            await query.answer("Omitiendo archivo comprimido..." if ok else "La espera ya terminó.")
        elif act == "cancel":
            queue_mgr.cancel_job(job_id)
            await query.answer("Cancelando trabajo...")

    @app.on_callback_query(filters.regex(r"^ldconfirm:"))
    async def cb_low_disk_confirm(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":", 2)
        if len(parts) != 3:
            await query.answer()
            return
        _, act, job_id = parts
        confirm_owner = queue_mgr.get_low_disk_confirm_owner_id(job_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=confirm_owner,
            bot_owner_id=config.owner_id,
            resource_exists=confirm_owner is not None,
            expired_message="La confirmación expiró o ya no existe.",
            unauthorized_message="No tienes permiso para confirmar este trabajo.",
        ):
            return
        if act == "yes":
            ok = queue_mgr.resolve_low_disk_confirm_by_job(job_id, True)
            await query.answer("Confirmado: iniciando extracción con poco disco." if ok else "La solicitud ya expiró.")
        elif act == "no":
            ok = queue_mgr.resolve_low_disk_confirm_by_job(job_id, False)
            await query.answer("Cancelado: no se borró ninguna parte." if ok else "La solicitud ya expiró.")

    async def _handle_catalog_callback(query: CallbackQuery) -> None:
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            await query.answer()
            return
        prefix, action, cat_id = parts[0], parts[1], parts[2]
        ctx = pending_catalogs.get(cat_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Catálogo expirado. Usa /estrenos o /ranking de nuevo.",
            unauthorized_message="No tienes permiso para usar este catálogo.",
        ):
            return
        if action == "cancel":
            pending_catalogs.pop(cat_id, None)
            with contextlib.suppress(Exception):
                await query.message.delete()
            await query.answer("Cerrado.")
            return
        if action == "noop":
            await query.answer()
            return
        cur_site = str(ctx.get("site") or "compucalitv")
        if prefix == "est" and action == "src" and len(parts) > 3:
            new_site = "mega_mkv" if parts[3] == "mega_mkv" else "compucalitv"
            ctx["site"] = new_site
            cur_route = str(ctx.get("route_type") or "estrenos")
            if cur_route == "ranking" and new_site == "mega_mkv":
                cur_route = "estrenos"
                ctx["route_type"] = cur_route
            site_lbl = "Mega-MKV" if new_site == "mega_mkv" else "CompucaliTV"
            await query.answer(f"Cargando {site_lbl}...")
            cat_arg = cur_route if cur_route in {"movies", "tvshows", "animes"} else "all"
            if new_site == "mega_mkv":
                items = await fetch_mega_mkv_estrenos(category=cat_arg, page=1) if fetch_mega_mkv_estrenos else []
            else:
                items = await fetch_compucalitv_estrenos(category=cat_arg, page=1) if fetch_compucalitv_estrenos else []
            ctx["items"] = items
            ctx["page"] = 0
            kb = build_compucali_catalog_keyboard(
                cat_id,
                items,
                cur_route,
                page=0,
                ranking_period=str(ctx.get("period") or "week"),
                active_site=new_site,
            )
            await safe_edit_panel(query.message, _format_catalog_caption(ctx), reply_markup=kb)
            return
        if prefix == "est" and action == "cat" and len(parts) > 3:
            cat = parts[3]
            await query.answer(f"Cargando {cat}...")
            if cur_site == "mega_mkv":
                items = await fetch_mega_mkv_estrenos(category=cat, page=1) if fetch_mega_mkv_estrenos else []
            else:
                items = await fetch_compucalitv_estrenos(category=cat, page=1) if fetch_compucalitv_estrenos else []
            ctx["route_type"] = cat
            ctx["items"] = items
            ctx["page"] = 0
            kb = build_compucali_catalog_keyboard(
                cat_id,
                items,
                cat,
                page=0,
                ranking_period=str(ctx.get("period") or "week"),
                active_site=cur_site,
            )
            await safe_edit_panel(query.message, _format_catalog_caption(ctx), reply_markup=kb)
            return
        if prefix == "rnk" and action == "per" and len(parts) > 3:
            period = parts[3]
            await query.answer(f"Cargando ranking ({period})...")
            items = await fetch_compucalitv_ranking(period=period) if fetch_compucalitv_ranking else []
            ctx["site"] = "compucalitv"
            ctx["route_type"] = "ranking"
            ctx["period"] = period
            ctx["items"] = items
            ctx["page"] = 0
            kb = build_compucali_catalog_keyboard(
                cat_id,
                items,
                "ranking",
                page=0,
                ranking_period=period,
                active_site="compucalitv",
            )
            await safe_edit_panel(query.message, _format_catalog_caption(ctx), reply_markup=kb)
            return
        if prefix == "est" and action == "pg" and len(parts) > 3 and parts[3].isdigit():
            page = int(parts[3])
            ctx["page"] = page
            items = list(ctx.get("items") or [])
            kb = build_compucali_catalog_keyboard(
                cat_id,
                items,
                str(ctx.get("route_type") or "estrenos"),
                page=page,
                ranking_period=str(ctx.get("period") or "week"),
                active_site=cur_site,
            )
            await safe_edit_panel(query.message, _format_catalog_caption(ctx), reply_markup=kb)
            await query.answer()
            return
        if prefix == "est" and action == "pick" and len(parts) > 3 and parts[3].isdigit():
            abs_idx = int(parts[3])
            items = list(ctx.get("items") or [])
            if abs_idx < 0 or abs_idx >= len(items):
                await query.answer("Título no encontrado.", show_alert=True)
                return
            chosen = items[abs_idx]
            await query.answer(f"Abriendo {str(getattr(chosen, 'title', ''))[:32]}...")
            opts = await _load_user_opts(ctx["user_id"])
            await _analyze_and_present_url(
                query.message,
                chosen.url,
                ctx["user_id"],
                ctx["user_label"],
                ctx["chat_id"],
                opts,
                wait_msg=None,
                hint_meta={
                    "poster_url": getattr(chosen, "poster_url", ""),
                    "overview": getattr(chosen, "overview", ""),
                    "year": getattr(chosen, "year", ""),
                    "rating": getattr(chosen, "rating", ""),
                    "genres": list(getattr(chosen, "genres", None) or []),
                    "source_site": cur_site,
                },
            )
            return

    @app.on_callback_query(filters.regex(r"^est:"))
    async def cb_estrenos(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        await _handle_catalog_callback(query)

    @app.on_callback_query(filters.regex(r"^rnk:"))
    async def cb_ranking(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        await _handle_catalog_callback(query)

    @app.on_callback_query(filters.regex(r"^ytb:"))
    async def cb_youtube_search(_client: Client, query: CallbackQuery) -> None:
        if not await _authorized(query):
            await query.answer("No autorizado.", show_alert=True)
            return
        parts = (query.data or "").split(":")
        if len(parts) < 3:
            return
        action, search_id = parts[1], parts[2]
        ctx = pending_youtube_searches.get(search_id)
        if not await authorize_callback_owner(
            query,
            resource_owner_id=ctx.get("user_id") if ctx else None,
            bot_owner_id=config.owner_id,
            resource_exists=bool(ctx),
            expired_message="Búsqueda expirada. Usa /youtube de nuevo.",
            unauthorized_message="No tienes permiso para usar esta búsqueda.",
        ):
            return
        if action == "noop":
            await query.answer()
            return
        if action == "cancel":
            pending_youtube_searches.pop(search_id, None)
            await safe_edit_panel(query.message, "❌ Búsqueda de YouTube cerrada.")
            await query.answer()
            return

        results = list(ctx.get("results") or [])
        exclude_shorts = bool(ctx.get("exclude_shorts", True))
        if action == "shorts":
            if search_youtube is None:
                await query.answer("Búsqueda no disponible.", show_alert=True)
                return
            exclude_shorts = not exclude_shorts
            ctx["exclude_shorts"] = exclude_shorts
            ctx["page"] = 0
            new_res = await search_youtube(
                str(ctx.get("query") or ""),
                exclude_shorts=exclude_shorts,
                limit=100,
                bin_dir=config.bin_dir,
                prefer_fast=False,
            )
            if new_res:
                results = new_res
                ctx["results"] = new_res
            lead_idx = 0
            lead_thumb = (
                str(getattr(results[lead_idx], "thumbnail_url", "") or "").strip()
                if results
                else ""
            )
            await safe_edit_panel(
                query.message,
                format_youtube_search_summary(
                    str(ctx.get("query") or ""),
                    results,
                    page=0,
                    per_page=6,
                    exclude_shorts=exclude_shorts,
                ),
                reply_markup=build_youtube_search_keyboard(
                    search_id,
                    results,
                    page=0,
                    per_page=6,
                    exclude_shorts=exclude_shorts,
                ),
                photo_url=lead_thumb or None,
            )
            await query.answer("Shorts ocultos" if exclude_shorts else "Shorts incluidos")
            return

        if action == "pg" and len(parts) > 3 and parts[3].isdigit():
            page = int(parts[3])
            ctx["page"] = page
            total_pages = max(1, (len(results) + 5) // 6)
            safe_pg = max(0, min(page, total_pages - 1))
            lead_idx = safe_pg * 6
            lead_thumb = (
                str(getattr(results[lead_idx], "thumbnail_url", "") or "").strip()
                if 0 <= lead_idx < len(results)
                else ""
            )
            await safe_edit_panel(
                query.message,
                format_youtube_search_summary(
                    str(ctx.get("query") or ""),
                    results,
                    page=safe_pg,
                    per_page=6,
                    exclude_shorts=exclude_shorts,
                ),
                reply_markup=build_youtube_search_keyboard(
                    search_id,
                    results,
                    page=safe_pg,
                    per_page=6,
                    exclude_shorts=exclude_shorts,
                ),
                photo_url=lead_thumb or None,
            )
            await query.answer()
            return

        if action == "pick" and len(parts) > 3 and parts[3].isdigit():
            idx = int(parts[3])
            if idx < 0 or idx >= len(results):
                await query.answer("Video no encontrado.", show_alert=True)
                return
            chosen = results[idx]
            await query.answer(f"Analizando {str(getattr(chosen, 'title', ''))[:32]}...")
            opts = await _load_user_opts(ctx["user_id"])
            await _analyze_and_present_url(
                query.message,
                chosen.url,
                ctx["user_id"],
                ctx["user_label"],
                ctx["chat_id"],
                opts,
                wait_msg=None,
                hint_meta={
                    "poster_url": str(getattr(chosen, "thumbnail_url", "") or ""),
                    "source_site": "youtube",
                },
            )
            return

    async def on_youtube_inline_query(client_obj: Client, inline_query: InlineQuery) -> None:
        if not await _authorized(inline_query):
            await inline_query.answer(
                [],
                cache_time=5,
                is_personal=True,
                switch_pm_text="🔒 Bot privado · Abrir bot",
                switch_pm_parameter="auth",
            )
            return
        _ht_mod = sys.modules.get("hydrogram.types")
        article_cls = InlineQueryResultArticle or getattr(_ht_mod, "InlineQueryResultArticle", None)
        text_content_cls = InputTextMessageContent or getattr(_ht_mod, "InputTextMessageContent", None)
        if search_youtube is None or article_cls is None or text_content_cls is None:
            await inline_query.answer([], cache_time=5, is_personal=True)
            return

        raw_q = " ".join(str(getattr(inline_query, "query", "") or "").split()).strip()
        if len(raw_q) < 2:
            await inline_query.answer(
                [],
                cache_time=5,
                is_personal=True,
                switch_pm_text="🔎 Escribe para buscar videos en YouTube",
                switch_pm_parameter="yt_help",
            )
            return

        raw_off = str(getattr(inline_query, "offset", "") or "").strip()
        offset = int(raw_off) if raw_off.isdigit() else 0
        per_page = 6
        results = await search_youtube(
            raw_q,
            exclude_shorts=True,
            limit=100,
            bin_dir=config.bin_dir,
            prefer_fast=(offset == 0),
        )
        page_items = results[offset : offset + per_page]
        next_offset = str(offset + per_page) if (offset + per_page) < len(results) else ""
        bot_uname = await _resolve_bot_username(client_obj)

        articles: list[Any] = []
        for idx, item in enumerate(page_items, start=offset):
            meta_bits = [f"⏱️ {item.duration_text or 'N/D'}"]
            if item.channel:
                meta_bits.append(f"👤 {item.channel}")
            if item.views_text:
                meta_bits.append(f"👁️ {item.views_text}")
            desc = " · ".join(meta_bits)[:220]
            msg_txt = (
                f"▶️ {item.title}\n"
                f"⏱️ {item.duration_text or 'N/D'}"
                + (f" · 👤 {item.channel}" if item.channel else "")
                + f"\n{item.url}"
            )
            kb_markup = (
                InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🎬 Elegir calidad / MP3 en el bot",
                                url=f"https://t.me/{bot_uname}?start=yt_{item.video_id}",
                            )
                        ]
                    ]
                )
                if bot_uname
                else None
            )
            articles.append(
                article_cls(
                    id=f"yt_{idx}_{item.video_id}",
                    title=item.title[:128],
                    description=desc,
                    thumb_url=item.thumbnail_url or None,
                    input_message_content=text_content_cls(msg_txt),
                    reply_markup=kb_markup,
                )
            )

        await inline_query.answer(
            articles,
            cache_time=60,
            is_personal=True,
            next_offset=next_offset,
        )

    if callable(getattr(app, "on_inline_query", None)):
        app.on_inline_query()(on_youtube_inline_query)

