"""Punto de entrada principal del Bot de Compresión de Videos para Telegram.

Arquitectura 100% Telegram nativa (sin panel web), construida con Hydrogram +
TgCrypto + FFmpeg para panel.plugged.host (Egg Python Generic Pelican/Pterodactyl).
Incluye auto-instalación rootless de FFmpeg/FFprobe, registro automático de
comandos nativos de Telegram y soporte opcional de cuenta (/login) para 4 GB Premium.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import shutil
import signal
import site
import sys
import tempfile
import time

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(line_buffering=True)
        except Exception:
            logging.getLogger("hydrocompress").warning("Error reconfigurando line_buffering en stream", exc_info=True)

_CONTAINER_BASE = Path("/home/container") if Path("/home/container").exists() else Path(__file__).resolve().parent
_raw_tmp = os.environ.get("TMPDIR", "").strip()
_CONTAINER_TMP = Path(_raw_tmp) if (_raw_tmp and not _raw_tmp.startswith(("/tmp", "/var/tmp"))) else (Path("/home/container/tmp") if Path("/home/container").exists() else (_CONTAINER_BASE / "tmp"))
_CONTAINER_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or ("/home/container/.cache" if Path("/home/container").exists() else str(_CONTAINER_BASE / ".cache")))
_CONTAINER_PW = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or ("/home/container/.playwright" if Path("/home/container").exists() else str(_CONTAINER_BASE / ".playwright")))

_CONTAINER_TMP.mkdir(parents=True, exist_ok=True)
_CONTAINER_CACHE.mkdir(parents=True, exist_ok=True)
(_CONTAINER_CACHE / "config").mkdir(parents=True, exist_ok=True)
(_CONTAINER_CACHE / "data").mkdir(parents=True, exist_ok=True)
_CONTAINER_PW.mkdir(parents=True, exist_ok=True)

os.environ["TMPDIR"] = str(_CONTAINER_TMP)
os.environ["TEMP"] = str(_CONTAINER_TMP)
os.environ["TMP"] = str(_CONTAINER_TMP)
os.environ["XDG_CACHE_HOME"] = str(_CONTAINER_CACHE)
os.environ["XDG_CONFIG_HOME"] = str(_CONTAINER_CACHE / "config")
os.environ["XDG_DATA_HOME"] = str(_CONTAINER_CACHE / "data")
os.environ["PIP_CACHE_DIR"] = str(_CONTAINER_CACHE / "pip")
os.environ["npm_config_cache"] = str(_CONTAINER_CACHE / "npm")
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_CONTAINER_PW)
tempfile.tempdir = str(_CONTAINER_TMP)

try:
    if os.access("/etc/resolv.conf", os.W_OK):
        with open("/etc/resolv.conf", "r", encoding="utf-8") as _rf:
            _r_content = _rf.read()
        if "1.1.1.1" not in _r_content and "8.8.8.8" not in _r_content:
            with open("/etc/resolv.conf", "a", encoding="utf-8") as _wf:
                _wf.write("\nnameserver 1.1.1.1\nnameserver 8.8.8.8\n")
except Exception as _resolv_exc:
    logging.getLogger("hydrocompress").warning("No se pudo ajustar /etc/resolv.conf: %s", _resolv_exc)

_py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
for _site_cand in (
    Path("/home/container/.local/lib") / _py_ver / "site-packages",
    _CONTAINER_BASE / ".local" / "lib" / _py_ver / "site-packages",
):
    if _site_cand.is_dir() and str(_site_cand) not in sys.path:
        site.addsitedir(str(_site_cand))

_MAIN_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_MAIN_LOOP)

from hydrogram import Client, idle
from hydrogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

from config import BotConfig, apply_runtime_settings_to_config
from core import net_guard
from core.archive_tools import cleanup_expired_workspace_files
from core.console_commands import console_command_loop
from core.database import Database
from core.ffmpeg_bootstrap import (
    ensure_7zz,
    ensure_curl_cffi,
    ensure_deno,
    ensure_ffmpeg,
    ensure_mega_crypto,
    ensure_patchright_full_chromium,
    ensure_playwright_chromium,
    ensure_tgcrypto,
    ensure_ytdlp,
    maybe_update_ytdlp,
    has_curl_cffi,
    verify_playwright_readiness,
    verify_ytdlp_runtime,
)
from core.ffmpeg_engine import is_encoder_available
from core.books_search import close_shared_books_sessions
from core.compucalitv import close_shared_compucalitv_sessions
from core.gatonplayseries import close_shared_gatonplay_sessions
from core.futbollibre import close_shared_futbol_sessions
from core.gamezfull import close_shared_gamezfull_sessions
from core.host_extractors import close_shared_host_sessions
from core.mega_mkv import close_shared_megamkv_sessions
from core.olympus_manga import close_shared_olympus_sessions
from core.futbol_scheduler import FutbolScheduler
from core.health_backup import HealthMonitor
from core.rtmp_streamer import RtmpLiveManager
from core.submanhwa import close_shared_submanhwa_sessions
from core.job_log_capture import install_job_log_handler
from core.live_monitor import LiveChannelMonitor
from core.logger_setup import setup_logging
from core.module_auditor import ModuleAuditor
from core.queue_manager import QueueManager
from core.self_healer import RESTART_EXIT_CODE, SelfHealingSupervisor
from core.uploader import DirectLinkStore, close_shared_uploader_sessions
from core.user_session import UserSessionManager
from handlers.admin_handlers import register_admin_handlers
from handlers.books_handlers import register_books_handlers
from handlers.futbol_handlers import register_futbol_handlers
from handlers.manga_handlers import register_manga_handlers
from handlers.music_handlers import register_music_handlers
from handlers.pcgames_handlers import register_pcgames_handlers
from handlers.social_handlers import register_social_handlers
from handlers.user_handlers import register_user_handlers
from sites.animeflv import AnimeFLVHandler
from sites.animeyt import AnimeYTHandler
from sites.compucalitv import CompucaliTVHandler
from sites.gatonplayseries import GatonplayseriesHandler
from sites.dodi_site import DodiRepacksHandler
from sites.gamezfull_site import GamezfullHandler
from sites.juegosdepcfull_site import JuegosDePCFullHandler
from sites.lacartoons_site import LaCartoonsHandler
from sites.mega_mkv import MegaMkvHandler
from sites.registry import register_site_handler
from sites.seriesdonghua import SeriesDonghuaHandler
from sites.xiansear import XiansearHandler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("hydrocompress")

USER_BOT_COMMANDS: list[BotCommand] = [
    BotCommand("start", "Menú principal y centro de funciones"),
    BotCommand("buscar", "Buscador unificado (Cine, Series, Anime, Manga)"),
    BotCommand("futbol", "Partidos de Fútbol Libre en vivo (RTMP / DVR)"),
    BotCommand("youtube", "Buscar en YouTube (video o MP3)"),
    BotCommand("musica", "Buscar y descargar música con carátula"),
    BotCommand("letra", "Buscar letras y archivos sincronizados .lrc"),
    BotCommand("social", "Descargar TikTok sin marca, IG, X, FB, Reddit"),
    BotCommand("anime", "Buscar anime en AnimeYT y AnimeFLV"),
    BotCommand("manga", "Buscar manga/manhwa en SubManhwa y Olympus"),
    BotCommand("apk", "Buscar y descargar APKs (Uptodown y APKPure)"),
    BotCommand("pcgames", "Buscar juegos de PC (Gamezfull, DODI y JuegosDePCFull)"),
    BotCommand("libros", "Buscar y descargar libros en español"),
    BotCommand("leech", "Descargar enlace o magnet sin recomprimir"),
    BotCommand("ls", "Explorador de archivos del servidor (48h)"),
    BotCommand("remux", "Limpiar pistas y cambiar contenedor sin recodificar"),
    BotCommand("unzip", "Descomprimir .zip/.rar/.7z en /ls"),
    BotCommand("canal", "Configurar canal o grupo de destino"),
    BotCommand("cancel", "Cancelar trabajos o búsquedas en curso"),
    BotCommand("help", "Guía interactiva de uso"),
]

OWNER_BOT_COMMANDS: list[BotCommand] = [
    *USER_BOT_COMMANDS,
    BotCommand("admin", "Centro de administración y servidor"),
    BotCommand("setytcookies", "Subir cookies seguras de YouTube (privado)"),
    BotCommand("ytcookies", "Estado, prueba o borrado de cookies YouTube"),
    BotCommand("setduckdns", "Configurar DuckDNS + HTTPS Mini App (30035)"),
    BotCommand("webapptls", "Diagnosticar o probar HTTPS de la Mini App"),
    BotCommand("seturl", "URL pública para enlaces directos /ls"),
    BotCommand("setdump", "Canal puente para archivos 2–4 GB"),
    BotCommand("login", "Vincular cuenta Telegram (4 GB / Auto-Live)"),
    BotCommand("logout", "Desconectar cuenta Telegram vinculada"),
    BotCommand("cancelall", "Cancelar toda la cola activa"),
]


async def _sync_bot_commands(app: Client, owner_id: int) -> None:
    """Registra el menú nativo '/' en Telegram separado por rol (usuarios vs dueño)."""
    try:
        await app.set_bot_commands(USER_BOT_COMMANDS, scope=BotCommandScopeDefault())
        logger.debug("Menú de comandos de usuario registrado (%d comandos).", len(USER_BOT_COMMANDS))
    except Exception as exc:
        logger.warning("No se pudieron registrar los comandos por defecto: %s", exc)

    try:
        await app.set_bot_commands(
            OWNER_BOT_COMMANDS,
            scope=BotCommandScopeChat(chat_id=owner_id),
        )
        logger.debug("Menú de comandos de dueño registrado para %s (%d comandos).", owner_id, len(OWNER_BOT_COMMANDS))
    except Exception as exc:
        logger.warning("No se pudo registrar el menú extendido del dueño (%s): %s", owner_id, exc)


def _check_tgcrypto(bin_dir: Path | None = None) -> None:
    if ensure_tgcrypto(bin_dir):
        logger.info("TgCrypto C-extension activa: cifrado MTProto a máxima velocidad.")
        return
    try:
        import tgcrypto  # noqa: F401

        logger.info("TgCrypto C-extension activa: transferencias MTProto a máxima velocidad.")
    except ImportError:
        logger.warning(
            "TgCrypto no disponible en este entorno (se usa AES puro Python). "
            "Para máxima velocidad instala `tgcrypto-c` (Python 3.12+) o `tgcrypto`."
        )


def _clean_startup_temps(config: BotConfig) -> None:
    shutil.rmtree(config.work_dir, ignore_errors=True)
    config.work_dir.mkdir(parents=True, exist_ok=True)
    config.links_dir.mkdir(parents=True, exist_ok=True)
    config.workspace_dir.mkdir(parents=True, exist_ok=True)
    cleanup_expired_workspace_files(config.workspace_dir, config.data_dir)


async def _bootstrap_heavy_packages(config: BotConfig) -> None:
    """Instala en segundo plano curl-cffi, crypto Mega y Playwright + Chromium fuera de /tmp."""
    logger.info(
        "Verificando dependencias pesadas fuera de /tmp (TMPDIR=%s | PLAYWRIGHT_BROWSERS_PATH=%s)...",
        os.environ.get("TMPDIR", ""),
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
    )
    try:
        mega_ok = await asyncio.to_thread(ensure_mega_crypto, config.bin_dir)
        logger.debug("Bootstrap Mega crypto listo=%s", mega_ok)
    except Exception as exc:
        logger.debug("Bootstrap Mega crypto diferido: %s", exc)

    try:
        curl_ok = await asyncio.to_thread(ensure_curl_cffi, config.bin_dir)
        logger.debug("Bootstrap curl-cffi listo=%s", curl_ok)
    except Exception as exc:
        logger.debug("Bootstrap curl-cffi diferido: %s", exc)

    if os.getenv("AUTO_INSTALL_PLAYWRIGHT", "1").strip() == "0":
        logger.info("AUTO_INSTALL_PLAYWRIGHT=0: instalación automática de Chromium desactivada.")
        return

    try:
        pw_ok, pw_msg = await asyncio.to_thread(ensure_playwright_chromium, config.bin_dir)
        pkg_ok, exe_path, pw_root, outside_tmp = verify_playwright_readiness(config.bin_dir)
        if pw_ok and pkg_ok:
            logger.info(
                "Playwright + Chromium verificados (fuera de /tmp=%s): %s | exe=%s | dir=%s",
                "sí" if outside_tmp else "no",
                pw_msg,
                exe_path or pw_root,
                pw_root,
            )
        else:
            logger.warning("Playwright/Chromium pendiente (se reintentará bajo demanda): %s", pw_msg)
    except Exception as exc:
        logger.warning("Error preparando Playwright/Chromium en segundo plano: %s", exc)

    try:
        pr_ok, pr_msg = await asyncio.to_thread(ensure_patchright_full_chromium, config.bin_dir)
        if pr_ok:
            logger.info("Anti-detección Patchright listo: %s", pr_msg)
        else:
            logger.warning("Patchright/Chromium completo pendiente: %s", pr_msg)
    except Exception as exc:
        logger.warning("Error preparando Patchright en segundo plano: %s", exc)


async def main() -> None:
    config = BotConfig.from_env()
    log_file = setup_logging(config.data_dir / "bot.log")
    install_job_log_handler()
    logger.info(
        "Rutas seguras en disco real activas | TMPDIR=%s | PLAYWRIGHT_BROWSERS_PATH=%s",
        os.environ.get("TMPDIR", ""),
        os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
    )
    logger.debug("Registro rotativo y Auto-Log por trabajo activos en: %s", log_file)

    ensure_ffmpeg(config.bin_dir)
    deno_rt = await asyncio.to_thread(ensure_deno, config.bin_dir)
    if not deno_rt:
        logger.warning("Sin runtime JavaScript (Deno/Node) disponible al arranque; YouTube EJS podría fallar.")
    ytdlp_cmd = await asyncio.to_thread(ensure_ytdlp, config.bin_dir)
    if ytdlp_cmd:
        # Comprobar GitHub en cada arranque, sin cooldown: el bot empieza usando
        # la versión más reciente disponible y registra si la actualización falla.
        updated, update_detail = await asyncio.to_thread(
            maybe_update_ytdlp,
            config.bin_dir,
            data_dir=config.data_dir,
            force=True,
        )
        logger.info(
            "yt-dlp actualización de arranque: %s | %s",
            "correcta" if updated else "sin actualización/no disponible",
            update_detail,
        )
        # Re-detectar y verificar el ejecutable exacto tras actualizar.
        ytdlp_cmd = await asyncio.to_thread(ensure_ytdlp, config.bin_dir)
        rt_info = await asyncio.to_thread(verify_ytdlp_runtime, config.bin_dir)
        logger.info(
            "yt-dlp verificado: cmd=%s | real=%s | ver=%s | js=%s(%s, ok=%s) | ejs=%s | pot=%s",
            rt_info["cmd"] or "no",
            rt_info["resolved_path"] or "no",
            rt_info["version"] or "?",
            rt_info["js_name"] or "no",
            rt_info["js_version"] or "?",
            rt_info["js_supported"],
            rt_info["ejs_ok"],
            rt_info["pot_ok"],
        )
        if rt_info["shadowed_paths"]:
            logger.warning(
                "Copias adicionales de yt-dlp detectadas (posible sombreado): %s",
                ", ".join(str(p) for p in rt_info["shadowed_paths"]),  # type: ignore[attr-defined]
            )
        if not rt_info["js_supported"]:
            logger.warning(
                "Runtime JS actual (%s %s) no cumple mínimo EJS (deno>=2.3.0 / node>=20.0.0).",
                rt_info["js_name"] or "ninguno",
                rt_info["js_version"] or "?",
            )
    if not ytdlp_cmd:
        logger.warning("yt-dlp no disponible al arranque; se reintentará al recibir enlaces.")
    curl_ok = await asyncio.to_thread(has_curl_cffi)
    sevenzip_exe = await asyncio.to_thread(ensure_7zz, config.bin_dir)
    if not sevenzip_exe:
        logger.debug("7zz no disponible al arranque.")
    av1_ok = await is_encoder_available("libsvtav1")
    logger.debug(
        "Binarios listos: yt-dlp=%s | js=%s | curl-cffi=%s | 7zz=%s | AV1=%s",
        bool(ytdlp_cmd),
        deno_rt[0] if deno_rt else "no",
        curl_ok,
        bool(sevenzip_exe),
        av1_ok,
    )
    await asyncio.to_thread(_check_tgcrypto, config.bin_dir)
    _clean_startup_temps(config)

    db = Database(config.db_path)
    await db.init(
        owner_id=config.owner_id,
        default_access_mode=config.default_access_mode,
        default_concurrent_jobs=config.max_concurrent_jobs,
        default_max_threads=config.max_cpu_threads,
        default_uploader=config.large_file_uploader,
    )
    apply_runtime_settings_to_config(config, await db.get_all_settings())

    net_guard.get_net_guard().configure_limits(
        min_delay_sec=config.domain_min_delay_sec,
        max_backoff_sec=config.domain_max_backoff_sec,
    )
    saved_proxies = await db.get_setting("web_proxy_pool", "")
    raw_proxy_pool = saved_proxies.strip() or config.web_proxy_pool
    if raw_proxy_pool:
        try:
            configured_px = net_guard.configure_proxies(raw_proxy_pool)
            logger.info("Pool de proxies web cargado (%d proxy/proxies).", len(configured_px))
        except ValueError as exc:
            logger.warning("Configuración de proxies web ignorada (%s).", exc)

    direct_store = DirectLinkStore(config)
    saved_public_url = await db.get_setting("public_download_base_url", "")
    if saved_public_url.strip():
        try:
            direct_store.set_public_base_url(saved_public_url)
        except ValueError as exc:
            logger.warning("URL pública guardada ignorada (%s).", exc)
    user_session = UserSessionManager(config)

    saved_session = config.user_session_string or await db.get_setting("user_session_string", "")
    if saved_session:
        try:
            await user_session.start_with_session(saved_session)
        except Exception as exc:
            logger.warning("No se pudo iniciar la sesión de cuenta Telegram guardada: %s", exc)

    app = Client(
        name=str(config.data_dir / "hydrocompress"),
        api_id=config.api_id,
        api_hash=config.api_hash,
        bot_token=config.bot_token,
        workers=8,
        max_concurrent_transmissions=6,
    )

    queue_mgr = QueueManager(
        client=app,
        config=config,
        db=db,
        direct_store=direct_store,
        user_session=user_session,
    )
    live_monitor = LiveChannelMonitor(
        client=app,
        config=config,
        db=db,
        queue_mgr=queue_mgr,
    )
    self_healer = SelfHealingSupervisor(
        client=app,
        config=config,
        db=db,
        queue_mgr=queue_mgr,
        direct_store=direct_store,
        user_session=user_session,
        live_monitor=live_monitor,
    )
    module_auditor = ModuleAuditor(
        client=app,
        config=config,
        db=db,
        queue_mgr=queue_mgr,
        direct_store=direct_store,
        user_session=user_session,
        live_monitor=live_monitor,
        self_healer=self_healer,
    )
    self_healer.install_loop_exception_handler(_MAIN_LOOP)

    def _build_agent_status_snapshot() -> dict[str, object]:
        active_jobs, pending_jobs = queue_mgr.get_queue_snapshot()
        return {
            "bot_username": "",
            "uptime_sec": round(max(0.0, time.time() - self_healer.stats.started_at), 1),
            "queue": {
                "active": len(active_jobs),
                "pending": len(pending_jobs),
                "concurrency": queue_mgr.concurrency_limit,
                "threads_per_job": queue_mgr.threads_per_job(),
            },
            "self_healer": {
                "internal_restarts": self_healer.stats.internal_restarts,
                "process_restarts": self_healer.stats.process_restarts,
                "last_event_summary": self_healer.stats.last_event_summary,
                "subsystem_restarts": dict(self_healer.stats.subsystem_restarts),
            },
            "user_session": user_session.status_label(),
        }

    direct_store.set_agent_callbacks(
        db=db,
        status_provider=_build_agent_status_snapshot,
        diagnostic_handler=self_healer.handle_agent_diagnostic,
    )
    restart_state = {"requested": False}

    async def _request_clean_restart() -> None:
        restart_state["requested"] = True
        if sys.platform != "win32":
            os.kill(os.getpid(), signal.SIGINT)
        else:
            raise SystemExit(RESTART_EXIT_CODE)

    webapp_api = None
    webapp_tunnel = None
    webapp_tls = None
    webapp_tls_enabled = bool(getattr(config, "webapp_tls_enabled", False))
    webapp_port_cfg = int(getattr(config, "webapp_port", 0) or 0)
    if bool(getattr(config, "webapp_enabled", False)):
        try:
            from core.webapp_tls import inspect_webapp_env_preflight

            wa_preflight = inspect_webapp_env_preflight(config)
            for wa_issue in wa_preflight.get("issues") or []:
                logger.warning("Preflight Mini App (.env): %s", wa_issue)
        except Exception as pf_exc:
            logger.warning("No se pudo ejecutar preflight de Mini App: %s", pf_exc)
        if webapp_port_cfg <= 0 and not direct_store.enabled:
            logger.warning(
                "WEBAPP_ENABLED=1 pero DIRECT_LINK_ENABLED=0 y WEBAPP_PORT no está definido; "
                "el servidor HTTP no iniciará /webapp ni /webapp/api/*."
            )
        else:
            if (
                not str(getattr(config, "webapp_url", "") or "").strip()
                and not bool(getattr(config, "webapp_cloudflared_enabled", False))
                and not webapp_tls_enabled
            ):
                logger.warning(
                    "WEBAPP_ENABLED=1 pero WEBAPP_URL está vacío o es inválido "
                    "(debe usar https:// sin credenciales, espacios ni query string)."
                )
            try:
                from core.webapp_api import WebAppAPI

                webapp_api = WebAppAPI(
                    config,
                    db=db,
                    queue_mgr=queue_mgr,
                    direct_store=direct_store,
                    module_auditor=module_auditor,
                    self_healer=self_healer,
                    user_session=user_session,
                    on_restart_requested=_request_clean_restart,
                )
                if webapp_port_cfg > 0:
                    logger.info(
                        "Mini App configurada en servidor aislado (WEBAPP_PORT=%s); puerto %s queda exclusivo para /ls.",
                        webapp_port_cfg,
                        config.direct_link_port,
                    )
                else:
                    direct_store.set_webapp_api(webapp_api)
            except Exception as webapp_exc:
                logger.warning("No se pudo inicializar la Mini App; el bot tradicional continuará activo: %s", webapp_exc)

    webapp_runtime: dict[str, object] = {
        "api": webapp_api,
        "tls": None,
        "tunnel": None,
    }
    health_monitor = HealthMonitor(
        client=app,
        config=config,
        db=db,
        domain_fail_threshold=2,
    )
    register_admin_handlers(
        app,
        config,
        db,
        queue_mgr,
        user_session,
        module_auditor=module_auditor,
        self_healer=self_healer,
        on_restart_requested=_request_clean_restart,
        direct_store=direct_store,
        health_monitor=health_monitor,
        webapp_runtime=webapp_runtime,
    )
    register_user_handlers(
        app,
        config,
        db,
        queue_mgr,
        user_session,
        live_monitor=live_monitor,
        direct_store=direct_store,
    )
    rtmp_manager = RtmpLiveManager(config.bin_dir)
    futbol_scheduler = FutbolScheduler(
        client=app,
        config=config,
        db=db,
        rtmp_manager=rtmp_manager,
    )
    register_pcgames_handlers(app, config, db, queue_mgr)
    register_books_handlers(app, config, db, queue_mgr)
    register_manga_handlers(app, config, db, queue_mgr)
    register_music_handlers(app, config, db, queue_mgr, direct_store=direct_store)
    register_social_handlers(app, config, db, queue_mgr, direct_store=direct_store)
    register_futbol_handlers(
        app,
        config,
        db,
        queue_mgr,
        rtmp_manager,
        user_session=user_session,
        futbol_scheduler=futbol_scheduler,
    )
    register_site_handler(SeriesDonghuaHandler())
    register_site_handler(XiansearHandler())
    register_site_handler(CompucaliTVHandler())
    register_site_handler(MegaMkvHandler())
    register_site_handler(GatonplayseriesHandler())
    register_site_handler(AnimeYTHandler())
    register_site_handler(AnimeFLVHandler())
    register_site_handler(GamezfullHandler())
    register_site_handler(DodiRepacksHandler())
    register_site_handler(JuegosDePCFullHandler())
    register_site_handler(LaCartoonsHandler())

    await direct_store.start()
    webapp_standalone_ok = False
    webapp_tls_ready_url = ""
    webapp_tls_error_msg = ""
    webapp_bind_host = str(getattr(config, "webapp_host", "127.0.0.1") or "127.0.0.1").strip() or "127.0.0.1"
    if webapp_api is not None and webapp_port_cfg > 0:
        if webapp_tls_enabled:
            if webapp_bind_host in {"127.0.0.1", "localhost"}:
                logger.info(
                    "WEBAPP_TLS_ENABLED=1 con WEBAPP_HOST=%s; ajustando bind a 0.0.0.0:%s para permitir acceso HTTPS directo.",
                    webapp_bind_host,
                    webapp_port_cfg,
                )
                webapp_bind_host = "0.0.0.0"
            try:
                from core.webapp_tls import WebAppTLSManager, _sanitize_tls_text

                webapp_tls = WebAppTLSManager(config)
                target_https_url, ssl_ctx = await webapp_tls.prepare(direct_store=direct_store)
                webapp_api.set_allowed_origin(target_https_url)
                webapp_standalone_ok = await webapp_api.start_standalone_server(
                    webapp_bind_host,
                    webapp_port_cfg,
                    ssl_context=ssl_ctx,
                )
                if webapp_standalone_ok:
                    webapp_tls_ready_url = target_https_url

                    async def _on_tls_reloaded(new_ctx: Any) -> None:
                        await webapp_api.reload_standalone_ssl(webapp_bind_host, webapp_port_cfg, new_ctx)

                    webapp_tls.start_maintenance_loop(
                        direct_store=direct_store,
                        on_ssl_reloaded=_on_tls_reloaded,
                    )
                else:
                    webapp_tls_error_msg = webapp_api.standalone_error or "No se pudo enlazar el servidor HTTPS."
            except Exception as tls_exc:
                token_val = str(getattr(config, "webapp_duckdns_token", "") or "")
                try:
                    from core.webapp_tls import _sanitize_tls_text

                    safe_err = _sanitize_tls_text(str(tls_exc), token_val)
                except Exception:
                    safe_err = "Error preparando certificado TLS/DuckDNS."
                webapp_tls_error_msg = safe_err
                logger.warning("No se pudo iniciar Mini App HTTPS (DuckDNS/TLS); el bot y /ls seguirán activos: %s", safe_err)
        else:
            try:
                webapp_standalone_ok = await webapp_api.start_standalone_server(
                    webapp_bind_host,
                    webapp_port_cfg,
                )
            except Exception as wa_start_exc:
                logger.warning("No se pudo iniciar servidor aislado de la Mini App: %s", wa_start_exc)
    elif webapp_api is not None and webapp_tls_enabled and webapp_port_cfg <= 0:
        logger.warning(
            "WEBAPP_TLS_ENABLED=1 requiere definir WEBAPP_PORT (ej. WEBAPP_PORT=30035 separado de /ls en %s).",
            config.direct_link_port,
        )

    await app.start()
    if getattr(config, "default_output_channel_id", 0):
        try:
            await app.get_chat(config.default_output_channel_id)
        except Exception as exc:
            logger.debug("No se pudo precargar grupo destino %s: %s", config.default_output_channel_id, exc)
    await _sync_bot_commands(app, config.owner_id)
    try:
        from core.webapp_telegram import sync_telegram_menu_button

        await sync_telegram_menu_button(app, config)
    except Exception as menu_exc:
        logger.warning("No se pudo sincronizar el botón de menú WebApp; el bot continuará activo: %s", menu_exc)

    if webapp_tls_ready_url:
        owner_id = int(getattr(config, "owner_id", 0) or 0)
        if owner_id > 0:
            try:
                await app.send_message(
                    owner_id,
                    f"Mini App lista (HTTPS directo): {webapp_tls_ready_url}\n"
                    f"Botón de menú actualizado automáticamente.",
                )
            except Exception as notify_exc:
                logger.warning("No se pudo notificar URL HTTPS de Mini App al owner: %s", notify_exc)
    elif webapp_tls_error_msg:
        owner_id = int(getattr(config, "owner_id", 0) or 0)
        if owner_id > 0:
            try:
                await app.send_message(
                    owner_id,
                    f"Aviso Mini App HTTPS: no se pudo activar TLS directo ({webapp_tls_error_msg[:220]}).\n"
                    f"El bot y /ls siguen funcionando normalmente.",
                )
            except Exception as notify_exc:
                logger.warning("No se pudo notificar fallo TLS de Mini App al owner: %s", notify_exc)

    if webapp_api is not None and bool(getattr(config, "webapp_cloudflared_enabled", False)):
        if webapp_tls_enabled:
            logger.info("WEBAPP_CLOUDFLARED_ENABLED=1 omitido porque WEBAPP_TLS_ENABLED=1 está activo.")
        else:
            tunnel_target_port = webapp_api.standalone_port if webapp_standalone_ok else (
                int(getattr(config, "direct_link_port", 0) or 0) if webapp_port_cfg <= 0 and direct_store.enabled else 0
            )
            if tunnel_target_port > 0:
                try:
                    from core.webapp_tunnel import WebAppTunnelManager
                    from core.webapp_telegram import sync_telegram_menu_button as _sync_menu_btn

                    async def _on_tunnel_url_ready(public_url: str) -> None:
                        base_or_full = public_url.rstrip("/")
                        target_webapp_url = base_or_full if base_or_full.endswith("/webapp") else f"{base_or_full}/webapp"
                        try:
                            normalized = webapp_api.set_allowed_origin(target_webapp_url)
                        except ValueError as url_exc:
                            logger.warning("URL del túnel rechazada por validación: %s", url_exc)
                            return
                        try:
                            await _sync_menu_btn(app, config)
                        except Exception as btn_exc:
                            logger.warning("No se pudo actualizar botón de menú tras iniciar cloudflared: %s", btn_exc)
                        owner_id = int(getattr(config, "owner_id", 0) or 0)
                        if owner_id > 0:
                            try:
                                await app.send_message(
                                    owner_id,
                                    f"Mini App lista (HTTPS): {normalized}\n"
                                    f"Botón de menú actualizado automáticamente.",
                                )
                            except Exception as notify_exc:
                                logger.warning("No se pudo notificar URL de Mini App al owner: %s", notify_exc)

                    webapp_tunnel = WebAppTunnelManager(config)
                    await webapp_tunnel.start(
                        f"http://127.0.0.1:{tunnel_target_port}",
                        on_url_ready=_on_tunnel_url_ready,
                    )
                    webapp_runtime["tunnel"] = webapp_tunnel
                except Exception as tunnel_exc:
                    logger.warning("No se pudo iniciar túnel cloudflared; el bot y /ls seguirán activos: %s", tunnel_exc)
            else:
                logger.warning("WEBAPP_CLOUDFLARED_ENABLED=1 pero no hay puerto HTTP de Mini App disponible para el túnel.")
    webapp_runtime["api"] = webapp_api
    webapp_runtime["tls"] = webapp_tls
    webapp_runtime["tunnel"] = webapp_tunnel
    await queue_mgr.start()
    await queue_mgr.restore_pending_jobs()
    await live_monitor.start()
    await futbol_scheduler.start()
    await health_monitor.start()
    await self_healer.start()
    startup_audit_task = asyncio.create_task(self_healer.handle_startup_notices(module_auditor))
    heavy_bootstrap_task = asyncio.create_task(_bootstrap_heavy_packages(config))

    async def _run_startup_port_probe() -> None:
        raw_port = os.getenv("PORT_PROBE_PORT", "").strip()
        if not raw_port:
            return
        try:
            probe_port = int(raw_port)
        except ValueError:
            logger.warning("PORT_PROBE_PORT inválido (%r); se omite autoprueba.", raw_port)
            return
        raw_dur = os.getenv("PORT_PROBE_DURATION", "0").strip()
        try:
            duration_sec = max(0, min(300, int(raw_dur or "0")))
        except ValueError:
            logger.warning("PORT_PROBE_DURATION inválido (%r); usando 0s.", raw_dur)
            duration_sec = 0
        pub_ip = os.getenv("PORT_PROBE_PUBLIC_IP", "").strip()
        if not pub_ip:
            from urllib.parse import urlparse

            base_url = str(getattr(config, "public_download_base_url", "") or "").strip()
            if base_url:
                pub_ip = str(urlparse(base_url).hostname or "").strip()
            if not pub_ip:
                pub_ip = str(getattr(direct_store, "detected_public_ip", "") or "").strip()

        import threading
        from check_port import run_probe

        stop_ev = threading.Event()
        try:
            res = await asyncio.to_thread(
                run_probe,
                host="0.0.0.0",
                port=probe_port,
                public_ip=pub_ip,
                duration_sec=duration_sec,
                exit_after_self_test=(duration_sec <= 0),
                allow_primary=False,
                stop_event=stop_ev,
            )
        except asyncio.CancelledError:
            stop_ev.set()
            raise
        except Exception as probe_exc:
            logger.warning("Error ejecutando autoprueba de puerto %s: %s", probe_port, probe_exc)
            return

        loop_ok = isinstance(res.get("loopback_test"), dict) and bool(res["loopback_test"].get("ok"))
        pub_info = res.get("public_self_test")
        pub_line = (
            f"OK ({pub_info.get('status')})"
            if isinstance(pub_info, dict) and pub_info.get("ok")
            else (
                f"ERROR ({pub_info.get('error') or pub_info.get('status')})"
                if isinstance(pub_info, dict)
                else "omitida"
            )
        )
        msg = (
            f"Autoprueba puerto {probe_port}\n"
            f"- Bind: {'OK' if res.get('bind_ok') else 'ERROR'}\n"
            f"- Local (127.0.0.1): {'OK' if loop_ok else 'ERROR'}\n"
            f"- Pública ({pub_ip or 'sin IP'}): {pub_line}\n"
            f"- Hits externos: {int(res.get('external_hits') or 0)}"
        )
        if res.get("error"):
            msg += f"\n- Detalle: {res['error']}"
        if res.get("ok"):
            logger.info("%s", msg.replace("\n", " | "))
        else:
            logger.warning("%s", msg.replace("\n", " | "))
        owner_id = int(getattr(config, "owner_id", 0) or 0)
        if owner_id > 0:
            try:
                await app.send_message(owner_id, msg)
            except Exception as notify_exc:
                logger.warning("No se pudo enviar resultado de autoprueba al owner: %s", notify_exc)

    port_probe_task = asyncio.create_task(_run_startup_port_probe())

    me = await app.get_me()
    cpu_tag = " auto" if config.cpu_auto_detected else ""
    ram_tag = " auto" if config.ram_auto_detected else ""
    disk_tag = " auto" if config.disk_auto_detected else ""
    logger.info(
        "Bot iniciado como @%s (ID: %s) | Presupuesto: %s%% CPU (%s hilos%s) · %.1f GiB RAM%s · %.1f GiB Disco%s | Cuenta: %s",
        me.username,
        me.id,
        config.max_cpu_threads * 100,
        config.max_cpu_threads,
        cpu_tag,
        config.max_ram_gb,
        ram_tag,
        config.max_disk_gb,
        disk_tag,
        user_session.status_label(),
    )
    logger.info(
        "Perfil de red: %d trabajo(s) simultáneos (máx %d/usuario) | MTProto máx %d socket(s) / %d en vuelo | HTTP máx 6 rangos / 8 fragmentos | Torrents P2P=DESACTIVADOS",
        queue_mgr.concurrency_limit,
        getattr(config, "max_user_concurrent_jobs", 1),
        config.fast_transfer_sockets,
        config.fast_transfer_workers,
    )

    console_task = asyncio.create_task(
        console_command_loop(db, queue_mgr, user_session, log_file=log_file)
    )

    try:
        await idle()
    finally:
        logger.info("Deteniendo bot y limpiando recursos...")
        port_probe_task.cancel()
        heavy_bootstrap_task.cancel()
        startup_audit_task.cancel()
        console_task.cancel()
        await self_healer.stop()
        await health_monitor.stop()
        await live_monitor.stop()
        await futbol_scheduler.stop()
        await rtmp_manager.stop()
        await queue_mgr.stop()
        await user_session.stop()
        await app.stop()
        await close_shared_books_sessions()
        await close_shared_gatonplay_sessions()
        await close_shared_futbol_sessions()
        await close_shared_submanhwa_sessions()
        await close_shared_olympus_sessions()
        await close_shared_host_sessions()
        await close_shared_gamezfull_sessions()
        await close_shared_compucalitv_sessions()
        await close_shared_megamkv_sessions()
        await close_shared_uploader_sessions()
        active_tls = webapp_runtime.get("tls") or webapp_tls
        active_tunnel = webapp_runtime.get("tunnel") or webapp_tunnel
        active_wa_api = webapp_runtime.get("api") or webapp_api
        if active_tls is not None:
            await active_tls.stop()
        if active_tunnel is not None:
            await active_tunnel.stop()
        if active_wa_api is not None:
            await active_wa_api.stop_standalone_server()
        await direct_store.stop()
        await db.close()
        logger.info("Apagado limpio completado.")

    if restart_state["requested"]:
        if os.getenv("HYDROCOMPRESS_SUPERVISED", "").strip() == "1":
            raise SystemExit(RESTART_EXIT_CODE)
        os.execv(sys.executable, [sys.executable, *sys.argv])


if __name__ == "__main__":
    try:
        _MAIN_LOOP.run_until_complete(main())
    except KeyboardInterrupt:
        pass
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        if code != 0:
            raise SystemExit(code)
