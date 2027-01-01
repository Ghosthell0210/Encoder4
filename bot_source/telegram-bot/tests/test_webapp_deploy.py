"""Pruebas de integración de despliegue (Fase 5): dist/ en aiohttp, rutas protegidas, MenuButtonWebApp y aislamiento."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_aiohttp_stub_if_missing() -> bool:
    try:
        importlib.import_module("aiohttp.web")
        return True
    except ImportError:
        pass

    aio = types.ModuleType("aiohttp")
    web = types.ModuleType("aiohttp.web")

    class _Router:
        def __init__(self) -> None:
            self.routes: list[tuple[str, str, object]] = []

        def add_get(self, path: str, handler: object) -> None:
            self.routes.append(("GET", path, handler))

        def add_post(self, path: str, handler: object) -> None:
            self.routes.append(("POST", path, handler))

        def add_route(self, method: str, path: str, handler: object) -> None:
            self.routes.append((method.upper(), path, handler))

    class _Application:
        def __init__(self) -> None:
            self.router = _Router()

    class _Response:
        def __init__(
            self,
            *,
            text: str = "",
            status: int = 200,
            headers: dict[str, str] | None = None,
            content_type: str = "text/plain",
        ) -> None:
            self.text = text
            self.status = status
            self.headers = dict(headers or {})
            self.content_type = content_type

    class _StreamResponse:
        def __init__(self, *, status: int = 200, headers: dict[str, str] | None = None) -> None:
            self.status = status
            self.headers = dict(headers or {})

    class _FileResponse(_Response):
        def __init__(self, path: Path, headers: dict[str, str] | None = None) -> None:
            self.path = Path(path)
            super().__init__(text=str(path), status=200, headers=headers)

    def _json_response(payload: object, *, status: int = 200, headers: dict[str, str] | None = None) -> _Response:
        return _Response(
            text=json.dumps(payload, ensure_ascii=False),
            status=status,
            headers=headers,
            content_type="application/json",
        )

    class _AppRunner:
        def __init__(self, app: _Application) -> None:
            self.app = app

        async def setup(self) -> None:
            return None

        async def cleanup(self) -> None:
            return None

    class _TCPSite:
        def __init__(
            self,
            runner: _AppRunner,
            host: str = "0.0.0.0",
            port: int = 8080,
            *,
            ssl_context: object = None,
        ) -> None:
            self.runner = runner
            self.host = host
            self.port = port
            self.ssl_context = ssl_context

        async def start(self) -> None:
            return None

    web.Application = _Application  # type: ignore[attr-defined]
    web.Request = object  # type: ignore[attr-defined]
    web.Response = _Response  # type: ignore[attr-defined]
    web.StreamResponse = _StreamResponse  # type: ignore[attr-defined]
    web.FileResponse = _FileResponse  # type: ignore[attr-defined]
    web.AppRunner = _AppRunner  # type: ignore[attr-defined]
    web.TCPSite = _TCPSite  # type: ignore[attr-defined]
    web.json_response = _json_response  # type: ignore[attr-defined]
    aio.web = web  # type: ignore[attr-defined]
    aio.ClientTimeout = lambda **kw: types.SimpleNamespace(**kw)  # type: ignore[attr-defined]
    sys.modules["aiohttp"] = aio
    sys.modules["aiohttp.web"] = web
    return False


def _ensure_aiosqlite_stub_if_missing() -> bool:
    try:
        importlib.import_module("aiosqlite")
        return True
    except ImportError:
        pass
    mod = types.ModuleType("aiosqlite")
    mod.Row = sqlite3.Row  # type: ignore[attr-defined]
    mod.Connection = sqlite3.Connection  # type: ignore[attr-defined]
    sys.modules["aiosqlite"] = mod
    return False


def _ensure_dotenv_stub_if_missing() -> bool:
    try:
        importlib.import_module("dotenv")
        return True
    except ImportError:
        pass
    mod = types.ModuleType("dotenv")
    mod.load_dotenv = lambda *a, **kw: None  # type: ignore[attr-defined]
    sys.modules["dotenv"] = mod
    return False


def _ensure_psutil_stub_if_missing() -> bool:
    try:
        importlib.import_module("psutil")
        return True
    except ImportError:
        pass
    mod = types.ModuleType("psutil")
    mod.Error = Exception  # type: ignore[attr-defined]
    mod.cpu_percent = lambda interval=None: 12.5  # type: ignore[attr-defined]
    mod.virtual_memory = lambda: types.SimpleNamespace(used=1024**3, total=4 * 1024**3)  # type: ignore[attr-defined]
    mod.Process = lambda pid=None: types.SimpleNamespace(  # type: ignore[attr-defined]
        memory_info=lambda: types.SimpleNamespace(rss=128 * 1024**2),
        num_threads=lambda: 2,
        children=lambda recursive=True: [],
    )
    sys.modules["psutil"] = mod
    return False


def _ensure_hydrogram_stub_if_missing() -> bool:
    try:
        importlib.import_module("hydrogram.types")
        return True
    except ImportError:
        pass
    hydro = types.ModuleType("hydrogram")
    hydro.__path__ = []  # type: ignore[attr-defined]
    enums = types.ModuleType("hydrogram.enums")
    errors = types.ModuleType("hydrogram.errors")
    htypes = types.ModuleType("hydrogram.types")

    class _ParseMode:
        MARKDOWN = "markdown"
        HTML = "html"
        DISABLED = "disabled"

    class _Placeholder:
        def __init__(self, *a: object, **kw: object) -> None:
            pass

    enums.ParseMode = _ParseMode  # type: ignore[attr-defined]
    errors.BadRequest = type("BadRequest", (Exception,), {})  # type: ignore[attr-defined]
    errors.FloodWait = type("FloodWait", (Exception,), {})  # type: ignore[attr-defined]
    errors.MessageNotModified = type("MessageNotModified", (Exception,), {})  # type: ignore[attr-defined]
    htypes.InlineKeyboardButton = _Placeholder  # type: ignore[attr-defined]
    htypes.InlineKeyboardMarkup = _Placeholder  # type: ignore[attr-defined]
    htypes.Message = _Placeholder  # type: ignore[attr-defined]
    htypes.CallbackQuery = _Placeholder  # type: ignore[attr-defined]
    hydro.Client = _Placeholder  # type: ignore[attr-defined]
    hydro.enums = enums  # type: ignore[attr-defined]
    hydro.errors = errors  # type: ignore[attr-defined]
    hydro.types = htypes  # type: ignore[attr-defined]
    sys.modules["hydrogram"] = hydro
    sys.modules["hydrogram.enums"] = enums
    sys.modules["hydrogram.errors"] = errors
    sys.modules["hydrogram.types"] = htypes
    return False


HAS_REAL_AIOHTTP = _ensure_aiohttp_stub_if_missing()
_ensure_aiosqlite_stub_if_missing()
_ensure_dotenv_stub_if_missing()
_ensure_psutil_stub_if_missing()
_ensure_hydrogram_stub_if_missing()

from aiohttp import web  # noqa: E402
from config import BotConfig, normalize_webapp_url  # noqa: E402
from core.direct_link_store import DirectLinkStore  # noqa: E402
from core.webapp_api import WebAppAPI  # noqa: E402
from core.webapp_static import WebAppStaticServer, resolve_webapp_dist_dir  # noqa: E402
from core.webapp_telegram import (  # noqa: E402
    apply_tunnel_webapp_url_and_sync_menu,
    format_webapp_ready_message,
    log_webapp_ready_status,
    sync_telegram_menu_button,
)

TEST_TOKEN = "111222333:TEST_PHASE5_SECRET_TOKEN_DO_NOT_LOG"


def _req(*, match_info: dict[str, str] | None = None) -> types.SimpleNamespace:
    return types.SimpleNamespace(headers={}, query={}, match_info=dict(match_info or {}))


class TestWebAppDeployPhase5(unittest.TestCase):
    def test_normalize_webapp_url_rejects_query_and_fragment(self) -> None:
        self.assertEqual(normalize_webapp_url("https://bot.example.com/webapp/"), "https://bot.example.com/webapp")
        with self.assertRaises(ValueError):
            normalize_webapp_url("https://bot.example.com/webapp?token=SECRET")
        with self.assertRaises(ValueError):
            normalize_webapp_url("https://bot.example.com/webapp#hash")
        with self.assertRaises(ValueError):
            normalize_webapp_url("http://bot.example.com/webapp")

    def test_static_server_spa_fallback_and_private_file_blocking(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                data_dir = root / "data"
                dist_dir = root / "dist"
                assets_dir = dist_dir / "assets"
                data_dir.mkdir(parents=True)
                assets_dir.mkdir(parents=True)

                index_html = dist_dir / "index.html"
                index_html.write_text("<html><body>MiniApp</body></html>", encoding="utf-8")
                js_bundle = assets_dir / "index-abc123.js"
                js_bundle.write_text("console.log('ok');", encoding="utf-8")
                css_bundle = assets_dir / "index-abc123.css"
                css_bundle.write_text("body{color:white;}", encoding="utf-8")
                # Archivo .map y secreto .env dentro de dist no deben servirse
                (assets_dir / "index-abc123.js.map").write_text("{}", encoding="utf-8")
                (dist_dir / ".env").write_text("BOT_TOKEN=SECRET", encoding="utf-8")
                (dist_dir / "bot.db").write_bytes(b"sqlite")
                secret_out = root / "secret.js"
                secret_out.write_text("alert(1)", encoding="utf-8")
                sym_js = assets_dir / "evil.js"
                os.symlink(secret_out, sym_js)

                cfg = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    base_dir=root / "bot",
                    data_dir=data_dir,
                    workspace_dir=data_dir / "workspace",
                    work_dir=root / "work",
                    links_dir=root / "links",
                    db_path=data_dir / "bot.db",
                    webapp_enabled=True,
                    webapp_url="https://bot.example.com/webapp",
                    webapp_dist_dir=str(dist_dir),
                )

                self.assertEqual(resolve_webapp_dist_dir(cfg), dist_dir.resolve())
                # Bloquea dist dentro de data_dir
                cfg_bad_dist = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    base_dir=root / "bot",
                    data_dir=data_dir,
                    workspace_dir=data_dir / "workspace",
                    work_dir=root / "work",
                    links_dir=root / "links",
                    db_path=data_dir / "bot.db",
                    webapp_enabled=True,
                    webapp_dist_dir=str(data_dir / "dist_inside"),
                )
                (data_dir / "dist_inside").mkdir()
                (data_dir / "dist_inside" / "index.html").write_text("x", encoding="utf-8")
                self.assertIsNone(resolve_webapp_dist_dir(cfg_bad_dist))

                srv = WebAppStaticServer(cfg)
                app = web.Application()
                self.assertTrue(srv.register_routes(app))

                # /webapp y rutas virtuales SPA devuelven index.html con CSP + frame-ancestors Telegram
                r_idx = await srv.handle_spa_index(_req())
                self.assertEqual(r_idx.status, 200)
                self.assertIn("frame-ancestors", r_idx.headers.get("Content-Security-Policy", ""))
                self.assertIn("telegram.org", r_idx.headers.get("Content-Security-Policy", ""))

                r_spa = await srv.handle_webapp_tail(_req(match_info={"tail": "operations"}))
                self.assertEqual(r_spa.status, 200)
                self.assertTrue(str(r_spa.text).endswith("index.html"))

                # Nunca hacer fallback SPA para /webapp/api/*
                r_api_miss = await srv.handle_webapp_tail(_req(match_info={"tail": "api/unknown"}))
                self.assertEqual(r_api_miss.status, 404)

                # Assets legítimos servidos con immutable cache
                r_js = await srv.handle_assets(_req(match_info={"rel": "index-abc123.js"}))
                self.assertEqual(r_js.status, 200)
                self.assertIn("immutable", r_js.headers.get("Cache-Control", ""))
                r_css = await srv.handle_assets(_req(match_info={"rel": "index-abc123.css"}))
                self.assertEqual(r_css.status, 200)

                # Bloqueo de .map, traversal, symlinks y archivos privados (.env, bot.db)
                for bad_asset in ("index-abc123.js.map", "../.env", "evil.js", "a\\b.js", ".hidden.js"):
                    r_bad = await srv.handle_assets(_req(match_info={"rel": bad_asset}))
                    self.assertEqual(r_bad.status, 404, f"Asset peligroso no bloqueado: {bad_asset}")

                for bad_tail in (".env", "sub/.env", "../bot.db", "a\\b"):
                    r_bt = await srv.handle_webapp_tail(_req(match_info={"tail": bad_tail}))
                    self.assertEqual(r_bt.status, 403, f"Tail peligroso no bloqueado: {bad_tail}")

                r_db = await srv.handle_webapp_tail(_req(match_info={"tail": "bot.db"}))
                self.assertEqual(r_db.status, 404)

                # Sin interceptar /health, /dl/, /agent/ ni / (Studio)
                ds = DirectLinkStore(cfg)
                ds.set_webapp_api(WebAppAPI(cfg))
                await ds.start()
                routes = {(m, p) for m, p, _ in ds._runner.app.router.routes}
                self.assertIn(("GET", "/health"), routes)
                self.assertIn(("GET", "/dl/{token}/{filename}"), routes)
                self.assertIn(("GET", "/webapp"), routes)
                self.assertIn(("GET", "/webapp/api/me"), routes)
                self.assertIn(("GET", "/assets/{rel:.*}"), routes)
                self.assertNotIn(("GET", "/"), routes)
                await ds.stop()

                # Cuando dist/ no existe, /webapp responde 503 sin romper arranque
                cfg_nodist = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    base_dir=root / "empty_bot",
                    data_dir=data_dir,
                    workspace_dir=data_dir / "workspace",
                    work_dir=root / "work",
                    links_dir=root / "links",
                    db_path=data_dir / "bot.db",
                    webapp_enabled=True,
                    webapp_url="https://bot.example.com/webapp",
                    webapp_dist_dir=str(root / "missing_dist"),
                )
                srv_missing = WebAppStaticServer(cfg_nodist)
                self.assertFalse(srv_missing.register_routes(web.Application()))
                r_503 = await srv_missing.handle_spa_index(_req())
                self.assertEqual(r_503.status, 503)

        asyncio.run(_run())

    def test_telegram_menu_button_native_fallback_disable_and_secret_redaction(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                data_dir = Path(tmp) / "data"
                data_dir.mkdir(parents=True)
                cfg = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=data_dir,
                    webapp_enabled=True,
                    webapp_url="https://bot.example.com/webapp",
                    webapp_menu_button_text="HydroCompress",
                )

                # Caso 1: disabled sin marcador -> no toca Telegram
                cfg_off = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=data_dir,
                    webapp_enabled=False,
                )
                app_noop = types.SimpleNamespace(set_chat_menu_button=AsyncMock())
                ok, reason = await sync_telegram_menu_button(app_noop, cfg_off)
                self.assertTrue(ok)
                self.assertEqual(reason, "disabled_unchanged")
                app_noop.set_chat_menu_button.assert_not_called()

                # Caso 2: HTTP / query string en WEBAPP_URL rechazado sin llamar API
                cfg_bad_url = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=data_dir,
                    webapp_enabled=True,
                    webapp_url="http://bot.example.com/webapp",
                )
                ok_bad, _ = await sync_telegram_menu_button(app_noop, cfg_bad_url)
                self.assertFalse(ok_bad)
                app_noop.set_chat_menu_button.assert_not_called()

                # Caso 3: Hydrogram nativo cuando existen MenuButtonWebApp y WebAppInfo
                class _MenuBtn:
                    def __init__(self, text: str, web_app: object) -> None:
                        self.text = text
                        self.web_app = web_app

                class _WebInfo:
                    def __init__(self, url: str) -> None:
                        self.url = url

                class _CmdBtn:
                    pass

                htypes = sys.modules["hydrogram.types"]
                htypes.MenuButtonWebApp = _MenuBtn  # type: ignore[attr-defined]
                htypes.WebAppInfo = _WebInfo  # type: ignore[attr-defined]
                htypes.MenuButtonCommands = _CmdBtn  # type: ignore[attr-defined]

                app_native = types.SimpleNamespace(set_chat_menu_button=AsyncMock())
                get_web_ok = AsyncMock(
                    return_value=(
                        True,
                        {"type": "web_app", "text": "HydroCompress", "web_app": {"url": "https://bot.example.com/webapp"}},
                    )
                )
                get_cmd_ok = AsyncMock(return_value=(True, {"type": "commands"}))
                with patch("core.webapp_telegram._call_bot_api_get_menu_button", new=get_web_ok):
                    ok_nat, reason_nat = await sync_telegram_menu_button(app_native, cfg)
                self.assertTrue(ok_nat)
                self.assertEqual(reason_nat, "enabled_hydrogram")
                self.assertTrue((data_dir / ".webapp_menu_active").is_file())
                btn_arg = app_native.set_chat_menu_button.call_args.kwargs["menu_button"]
                self.assertEqual(btn_arg.web_app.url, "https://bot.example.com/webapp")

                # Caso 4: Al desactivar con marcador activo, restaura commands y borra marcador
                with patch("core.webapp_telegram._call_bot_api_get_menu_button", new=get_cmd_ok):
                    ok_rst, reason_rst = await sync_telegram_menu_button(app_native, cfg_off)
                self.assertTrue(ok_rst)
                self.assertEqual(reason_rst, "reset_hydrogram")
                self.assertFalse((data_dir / ".webapp_menu_active").is_file())

                # Caso 5: Fallback Bot API si Hydrogram no expone set_chat_menu_button y redacción de token en errores
                app_no_native = types.SimpleNamespace()
                with (
                    patch(
                        "core.webapp_telegram._call_bot_api_set_menu_button",
                        new=AsyncMock(return_value=(True, "ok")),
                    ) as mock_api,
                    patch("core.webapp_telegram._call_bot_api_get_menu_button", new=get_web_ok),
                ):
                    ok_fb, reason_fb = await sync_telegram_menu_button(app_no_native, cfg)
                    self.assertTrue(ok_fb)
                    self.assertEqual(reason_fb, "enabled_bot_api")
                    payload = mock_api.call_args.args[1]
                    self.assertEqual(payload["menu_button"]["type"], "web_app")
                    self.assertEqual(payload["menu_button"]["web_app"]["url"], "https://bot.example.com/webapp")

                with patch(
                    "core.webapp_telegram._call_bot_api_set_menu_button",
                    new=AsyncMock(side_effect=RuntimeError(f"boom {TEST_TOKEN}")),
                ):
                    ok_err, msg_err = await sync_telegram_menu_button(app_no_native, cfg)
                    self.assertFalse(ok_err)
                    self.assertNotIn(TEST_TOKEN, msg_err)

                # Limpiar atributos añadidos al stub
                delattr(htypes, "MenuButtonWebApp")
                delattr(htypes, "WebAppInfo")
                delattr(htypes, "MenuButtonCommands")

        asyncio.run(_run())

    def test_telegram_menu_button_operational_error_fallback_both_fail_and_cancel(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                data_dir = Path(tmp) / "data"
                data_dir.mkdir(parents=True)
                cfg = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=data_dir,
                    webapp_enabled=True,
                    webapp_url="https://bot.example.com/webapp",
                    webapp_menu_button_text="HydroCompress",
                )
                cfg_off = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=data_dir,
                    webapp_enabled=False,
                )

                class _MenuBtn:
                    def __init__(self, text: str, web_app: object) -> None:
                        self.text = text
                        self.web_app = web_app

                class _WebInfo:
                    def __init__(self, url: str) -> None:
                        self.url = url

                class _CmdBtn:
                    pass

                htypes = sys.modules["hydrogram.types"]
                htypes.MenuButtonWebApp = _MenuBtn  # type: ignore[attr-defined]
                htypes.WebAppInfo = _WebInfo  # type: ignore[attr-defined]
                htypes.MenuButtonCommands = _CmdBtn  # type: ignore[attr-defined]
                try:
                    # Caso 1: Setter nativo presente lanza excepción operativa -> fallback Bot API exitoso (enable y disable)
                    app_op_err = types.SimpleNamespace(
                        set_chat_menu_button=AsyncMock(side_effect=RuntimeError(f"RPCError 400 {TEST_TOKEN}"))
                    )
                    get_web_ok = AsyncMock(
                        return_value=(
                            True,
                            {"type": "web_app", "text": "HydroCompress", "web_app": {"url": "https://bot.example.com/webapp"}},
                        )
                    )
                    get_cmd_ok = AsyncMock(return_value=(True, {"type": "commands"}))
                    with (
                        patch(
                            "core.webapp_telegram._call_bot_api_set_menu_button",
                            new=AsyncMock(return_value=(True, "ok")),
                        ) as mock_api,
                        patch("core.webapp_telegram._call_bot_api_get_menu_button", new=get_web_ok),
                        self.assertLogs("core.webapp_telegram", level="WARNING") as cm_fb,
                    ):
                        ok_fb, reason_fb = await sync_telegram_menu_button(app_op_err, cfg)
                        self.assertTrue(ok_fb)
                        self.assertEqual(reason_fb, "enabled_bot_api")
                        self.assertTrue((data_dir / ".webapp_menu_active").is_file())
                        mock_api.assert_awaited_once()
                        self.assertNotIn(TEST_TOKEN, "\n".join(cm_fb.output))

                    with (
                        patch(
                            "core.webapp_telegram._call_bot_api_set_menu_button",
                            new=AsyncMock(return_value=(True, "ok")),
                        ),
                        patch("core.webapp_telegram._call_bot_api_get_menu_button", new=get_cmd_ok),
                        self.assertLogs("core.webapp_telegram", level="WARNING"),
                    ):
                        ok_rst, reason_rst = await sync_telegram_menu_button(app_op_err, cfg_off)
                        self.assertTrue(ok_rst)
                        self.assertEqual(reason_rst, "reset_bot_api")
                        self.assertFalse((data_dir / ".webapp_menu_active").is_file())

                    # Caso 2: Ambos métodos fallan -> error sanitizado sin BOT_TOKEN ni en retorno ni en logs
                    with (
                        patch(
                            "core.webapp_telegram._call_bot_api_set_menu_button",
                            new=AsyncMock(return_value=(False, "Bad Gateway [REDACTED]")),
                        ) as mock_both_fail,
                        self.assertLogs("core.webapp_telegram", level="WARNING") as cm_both,
                    ):
                        ok_both, msg_both = await sync_telegram_menu_button(app_op_err, cfg)
                        self.assertFalse(ok_both)
                        self.assertIn("Bad Gateway", msg_both)
                        self.assertNotIn(TEST_TOKEN, msg_both)
                        self.assertNotIn(TEST_TOKEN, "\n".join(cm_both.output))
                        mock_both_fail.assert_awaited_once()

                    # Caso 3: CancelledError no debe ocultarse
                    app_cancel = types.SimpleNamespace(
                        set_chat_menu_button=AsyncMock(side_effect=asyncio.CancelledError())
                    )
                    with self.assertRaises(asyncio.CancelledError):
                        await sync_telegram_menu_button(app_cancel, cfg)
                finally:
                    delattr(htypes, "MenuButtonWebApp")
                    delattr(htypes, "WebAppInfo")
                    delattr(htypes, "MenuButtonCommands")

        asyncio.run(_run())

    def test_bundled_bot_dist_and_updater_asset_pruning(self) -> None:
        from core.git_updater import _sync_source_tree_with_files

        # 1) El repo del bot incluye un webapp_dist/ compilado limpio sin screenshots aistudio ni .map
        bundled_dist = BOT_ROOT / "webapp_dist"
        self.assertTrue((bundled_dist / "index.html").is_file(), "Falta bot_source/telegram-bot/webapp_dist/index.html")
        self.assertFalse((bundled_dist / "assets" / "aistudio").exists())
        self.assertEqual(list(bundled_dist.rglob("*.map")), [])

        cfg_bot = BotConfig(
            api_id=123,
            api_hash="HASH",
            bot_token=TEST_TOKEN,
            owner_id=1001,
            base_dir=BOT_ROOT,
            data_dir=BOT_ROOT / "data",
            webapp_enabled=True,
        )
        resolved_dist = resolve_webapp_dist_dir(cfg_bot)
        self.assertEqual(resolved_dist, bundled_dist.resolve())

        # 2) _sync_source_tree_with_files copia webapp_dist/ y poda bundles JS/CSS antiguos preservando .env y bot.db
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_bot = root / "repo" / "bot_source" / "telegram-bot"
            app_dir = root / "container"
            (src_bot / "core").mkdir(parents=True)
            (src_bot / "handlers").mkdir(parents=True)
            (src_bot / "webapp_dist" / "assets").mkdir(parents=True)
            (src_bot / "bot.py").write_text("# bot", encoding="utf-8")
            (src_bot / "webapp_dist" / "index.html").write_text("<html>new</html>", encoding="utf-8")
            (src_bot / "webapp_dist" / "assets" / "index-NEW999.js").write_text("console.log('new');", encoding="utf-8")

            (app_dir / "webapp_dist" / "assets").mkdir(parents=True)
            (app_dir / "webapp_dist" / "index.html").write_text("<html>old</html>", encoding="utf-8")
            (app_dir / "webapp_dist" / "assets" / "index-OLD111.js").write_text("console.log('old');", encoding="utf-8")
            (app_dir / ".env").write_text("WEBAPP_TLS_ENABLED=1\n", encoding="utf-8")
            (app_dir / "data").mkdir(parents=True)
            (app_dir / "data" / "bot.db").write_bytes(b"sqlite")

            cnt, changed = _sync_source_tree_with_files(src_bot, app_dir)
            self.assertGreaterEqual(cnt, 3)
            self.assertTrue((app_dir / "webapp_dist" / "assets" / "index-NEW999.js").is_file())
            self.assertFalse((app_dir / "webapp_dist" / "assets" / "index-OLD111.js").exists())
            self.assertIn("webapp_dist/assets/index-OLD111.js", changed)
            self.assertEqual((app_dir / ".env").read_text(encoding="utf-8"), "WEBAPP_TLS_ENABLED=1\n")
            self.assertTrue((app_dir / "data" / "bot.db").is_file())

    def test_quick_tunnel_propagates_url_verifies_get_menu_and_reports_failures_honestly(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                data_dir = Path(tmp) / "data"
                data_dir.mkdir(parents=True)

                # Caso 1: Quick Tunnel con WEBAPP_URL inicialmente vacía y set_allowed_origin aislado
                cfg = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=data_dir,
                    webapp_enabled=True,
                    webapp_url="",
                    webapp_menu_button_text="HydroCompress",
                    webapp_cloudflared_enabled=True,
                )

                class _IsolatingAPI:
                    def __init__(self) -> None:
                        self.last_origin = ""

                    def set_allowed_origin(self, webapp_url: str) -> str:
                        norm = normalize_webapp_url(webapp_url)
                        self.last_origin = norm
                        return norm

                fake_api = _IsolatingAPI()
                app_ok = types.SimpleNamespace(send_message=AsyncMock())
                expected_url = "https://quick-demo.trycloudflare.com/webapp"

                with (
                    patch(
                        "core.webapp_telegram._call_bot_api_set_menu_button",
                        new=AsyncMock(return_value=(True, "ok")),
                    ) as mock_set,
                    patch(
                        "core.webapp_telegram._call_bot_api_get_menu_button",
                        new=AsyncMock(
                            return_value=(
                                True,
                                {
                                    "type": "web_app",
                                    "text": "HydroCompress",
                                    "web_app": {"url": expected_url},
                                },
                            )
                        ),
                    ) as mock_get,
                    self.assertLogs("core.webapp_telegram", level="INFO") as cm_ok,
                ):
                    ok_url, norm_url, menu_ok, _ = await apply_tunnel_webapp_url_and_sync_menu(
                        app_ok,
                        cfg,
                        fake_api,
                        "https://quick-demo.trycloudflare.com/",
                    )

                self.assertTrue(ok_url)
                self.assertEqual(norm_url, expected_url)
                self.assertEqual(cfg.webapp_url, expected_url)
                self.assertEqual(fake_api.last_origin, expected_url)
                self.assertTrue(menu_ok)
                mock_set.assert_awaited_once()
                sent_payload = mock_set.call_args.args[1]
                self.assertEqual(sent_payload["menu_button"]["type"], "web_app")
                self.assertEqual(sent_payload["menu_button"]["web_app"]["url"], expected_url)
                self.assertEqual(
                    mock_get.await_args_list,
                    [call(TEST_TOKEN, chat_id=None), call(TEST_TOKEN, chat_id=1001)],
                )
                app_ok.send_message.assert_not_called()
                ok_logs = "\n".join(cm_ok.output)
                self.assertIn(expected_url, ok_logs)
                self.assertIn("Botón de menú actualizado automáticamente", ok_logs)
                self.assertNotIn(TEST_TOKEN, ok_logs)

                # Caso 2: Fallo de sincronización NO envía aviso al chat, pero SÍ registra log interno sin BOT_TOKEN
                data_dir_fail = Path(tmp) / "data_fail"
                data_dir_fail.mkdir(parents=True)
                cfg_fail = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=data_dir_fail,
                    webapp_enabled=True,
                    webapp_url="",
                    webapp_menu_button_text="HydroCompress",
                    webapp_cloudflared_enabled=True,
                )
                app_fail = types.SimpleNamespace(send_message=AsyncMock())
                with (
                    patch(
                        "core.webapp_telegram._call_bot_api_set_menu_button",
                        new=AsyncMock(return_value=(False, "HTTP 502 [REDACTED]")),
                    ),
                    self.assertLogs("core.webapp_telegram", level="WARNING") as cm_fail,
                ):
                    ok_url_f, _, menu_ok_f, reason_f = await apply_tunnel_webapp_url_and_sync_menu(
                        app_fail,
                        cfg_fail,
                        fake_api,
                        "https://quick-fail.trycloudflare.com",
                    )

                self.assertTrue(ok_url_f)
                self.assertFalse(menu_ok_f)
                self.assertIn("502", reason_f)
                self.assertNotIn(TEST_TOKEN, reason_f)
                self.assertFalse((data_dir_fail / ".webapp_menu_active").exists())
                app_fail.send_message.assert_not_called()
                fail_logs = "\n".join(cm_fail.output)
                self.assertNotIn("Botón de menú actualizado automáticamente", fail_logs)
                self.assertIn("no se pudo actualizar el botón de menú", fail_logs)
                self.assertNotIn(TEST_TOKEN, fail_logs)

                # Caso 3: Hydrogram nativo no refleja cambio en getChatMenuButton -> fallback Bot API,
                # y si getChatMenuButton sigue devolviendo commands tras Bot API -> falla honestamente
                class _MenuBtn:
                    def __init__(self, text: str, web_app: object) -> None:
                        self.text = text
                        self.web_app = web_app

                class _WebInfo:
                    def __init__(self, url: str) -> None:
                        self.url = url

                htypes = sys.modules["hydrogram.types"]
                htypes.MenuButtonWebApp = _MenuBtn  # type: ignore[attr-defined]
                htypes.WebAppInfo = _WebInfo  # type: ignore[attr-defined]
                try:
                    app_native = types.SimpleNamespace(set_chat_menu_button=AsyncMock(return_value=True))
                    bot_api_called = False

                    async def _fake_set_fb(token: str, payload: dict[str, object], **_kw: object) -> tuple[bool, str]:
                        nonlocal bot_api_called
                        bot_api_called = True
                        return True, "ok"

                    async def _fake_get_fb(token: str, *, chat_id: int | None = None, **_kw: object) -> tuple[bool | None, dict[str, object] | str]:
                        if not bot_api_called:
                            return True, {"type": "commands"}
                        return True, {"type": "web_app", "text": "HydroCompress", "web_app": {"url": expected_url}}

                    with (
                        patch("core.webapp_telegram._call_bot_api_get_menu_button", side_effect=_fake_get_fb) as mock_get_fb,
                        patch("core.webapp_telegram._call_bot_api_set_menu_button", side_effect=_fake_set_fb) as mock_set_fb,
                        self.assertLogs("core.webapp_telegram", level="WARNING"),
                    ):
                        ok_fb, reason_fb = await sync_telegram_menu_button(
                            app_native,
                            cfg,
                            webapp_url=expected_url,
                        )
                    self.assertTrue(ok_fb)
                    self.assertEqual(reason_fb, "enabled_bot_api")
                    self.assertGreaterEqual(mock_get_fb.await_count, 3)
                    mock_set_fb.assert_awaited_once()

                    # Ahora incluso Bot API deja type="commands" según getChatMenuButton -> debe fallar
                    data_dir_stale = Path(tmp) / "data_stale"
                    data_dir_stale.mkdir(parents=True)
                    cfg_stale = BotConfig(
                        api_id=123,
                        api_hash="HASH",
                        bot_token=TEST_TOKEN,
                        owner_id=1001,
                        data_dir=data_dir_stale,
                        webapp_enabled=True,
                        webapp_url=expected_url,
                    )
                    with (
                        patch(
                            "core.webapp_telegram._call_bot_api_get_menu_button",
                            new=AsyncMock(return_value=(True, {"type": "commands"})),
                        ),
                        patch(
                            "core.webapp_telegram._call_bot_api_set_menu_button",
                            new=AsyncMock(return_value=(True, "ok")),
                        ),
                        self.assertLogs("core.webapp_telegram", level="WARNING"),
                    ):
                        ok_stale, msg_stale = await sync_telegram_menu_button(app_native, cfg_stale)
                    self.assertFalse(ok_stale)
                    self.assertIn("commands", msg_stale)
                    self.assertFalse((data_dir_stale / ".webapp_menu_active").exists())

                    tls_fail_msg = format_webapp_ready_message(
                        "https://demo.duckdns.org:30035/webapp",
                        menu_ok=False,
                        menu_reason="getChatMenuButton devolvió type=commands",
                        direct_https=True,
                    )
                    self.assertNotIn("Botón de menú actualizado automáticamente", tls_fail_msg)
                    self.assertIn("no se pudo actualizar el botón de menú", tls_fail_msg)
                finally:
                    delattr(htypes, "MenuButtonWebApp")
                    delattr(htypes, "WebAppInfo")

        asyncio.run(_run())

    def test_tristate_verification_unverified_and_owner_chat_override(self) -> None:
        import core.webapp_telegram as wt

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                url = "https://owner-check.trycloudflare.com/webapp"

                # 1) aiohttp sin ClientSession -> devuelve unverified (False), sin anunciar actualización confirmada
                d_no_http = Path(tmp) / "no_http"
                d_no_http.mkdir(parents=True)
                cfg_no_http = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=d_no_http,
                    webapp_enabled=True,
                    webapp_url=url,
                )
                with (
                    patch("core.webapp_telegram._call_bot_api_set_menu_button", new=AsyncMock(return_value=(True, "ok"))),
                    self.assertLogs("core.webapp_telegram", level="WARNING"),
                ):
                    ok_nh, reason_nh = await sync_telegram_menu_button(types.SimpleNamespace(), cfg_no_http)
                self.assertFalse(ok_nh)
                self.assertTrue(reason_nh.startswith("unverified:"), f"Motivo inesperado: {reason_nh}")
                msg_nh = format_webapp_ready_message(url, menu_ok=ok_nh, menu_reason=reason_nh)
                self.assertNotIn("Botón de menú actualizado automáticamente", msg_nh)
                self.assertIn("configuración de botón enviada, pero no se pudo verificar", msg_nh)

                # 2) Error de red real al consultar getChatMenuButton -> unverified y sin filtrar BOT_TOKEN
                class _NetErrSession:
                    def __init__(self, **_kw: object) -> None:
                        pass

                    async def __aenter__(self) -> "_NetErrSession":
                        return self

                    async def __aexit__(self, *_a: object) -> None:
                        return None

                    def post(self, *_a: object, **_kw: object) -> object:
                        raise OSError(f"network reset https://api.telegram.org/bot{TEST_TOKEN}/getChatMenuButton")

                fake_aio_net = types.SimpleNamespace(
                    ClientSession=_NetErrSession,
                    ClientTimeout=lambda total=10.0: total,
                )
                d_net = Path(tmp) / "net_err"
                d_net.mkdir(parents=True)
                cfg_net = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=d_net,
                    webapp_enabled=True,
                    webapp_url=url,
                )
                with (
                    patch.object(wt, "aiohttp", fake_aio_net),
                    patch("core.webapp_telegram._call_bot_api_set_menu_button", new=AsyncMock(return_value=(True, "ok"))),
                    self.assertLogs("core.webapp_telegram", level="WARNING") as cm_net,
                ):
                    ok_net, reason_net = await sync_telegram_menu_button(types.SimpleNamespace(), cfg_net)
                self.assertFalse(ok_net)
                self.assertTrue(reason_net.startswith("unverified:"))
                self.assertNotIn(TEST_TOKEN, reason_net)
                self.assertNotIn(TEST_TOKEN, "\n".join(cm_net.output))

                # 3) Bot API falla al leer getChatMenuButton (HTTP 502 / ok=false) -> unverified
                class _Resp502:
                    status = 502

                    async def __aenter__(self) -> "_Resp502":
                        return self

                    async def __aexit__(self, *_a: object) -> None:
                        return None

                    async def json(self, **_kw: object) -> dict[str, object]:
                        return {"ok": False, "description": f"Bad Gateway {TEST_TOKEN}"}

                class _Http502Session:
                    def __init__(self, **_kw: object) -> None:
                        pass

                    async def __aenter__(self) -> "_Http502Session":
                        return self

                    async def __aexit__(self, *_a: object) -> None:
                        return None

                    def post(self, *_a: object, **_kw: object) -> _Resp502:
                        return _Resp502()

                fake_aio_502 = types.SimpleNamespace(
                    ClientSession=_Http502Session,
                    ClientTimeout=lambda total=10.0: total,
                )
                with (
                    patch.object(wt, "aiohttp", fake_aio_502),
                    patch("core.webapp_telegram._call_bot_api_set_menu_button", new=AsyncMock(return_value=(True, "ok"))),
                    self.assertLogs("core.webapp_telegram", level="WARNING") as cm_502,
                ):
                    ok_502, reason_502 = await sync_telegram_menu_button(types.SimpleNamespace(), cfg_net)
                self.assertFalse(ok_502)
                self.assertTrue(reason_502.startswith("unverified:"))
                self.assertIn("Bad Gateway", reason_502)
                self.assertNotIn(TEST_TOKEN, reason_502)
                self.assertNotIn(TEST_TOKEN, "\n".join(cm_502.output))

                # 4) Botón predeterminado web_app, pero chat del owner (1001) en commands -> repara con chat_id=1001
                set_calls: list[dict[str, object]] = []
                owner_state: dict[str, object] = {"type": "commands"}

                async def _set_owner_override(token: str, payload: dict[str, object], **_kw: object) -> tuple[bool, str]:
                    set_calls.append(payload)
                    if payload.get("chat_id") == 1001:
                        owner_state["type"] = "web_app"
                        owner_state["text"] = payload["menu_button"]["text"]  # type: ignore[index]
                        owner_state["web_app"] = payload["menu_button"]["web_app"]  # type: ignore[index]
                    return True, "ok"

                async def _get_owner_override(token: str, *, chat_id: int | None = None, **_kw: object) -> tuple[bool | None, dict[str, object] | str]:
                    if chat_id == 1001:
                        return True, dict(owner_state)
                    return True, {"type": "web_app", "text": "HydroCompress", "web_app": {"url": url}}

                d_ov = Path(tmp) / "owner_repaired"
                d_ov.mkdir(parents=True)
                cfg_ov = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=d_ov,
                    webapp_enabled=True,
                    webapp_url=url,
                )
                with (
                    patch("core.webapp_telegram._call_bot_api_set_menu_button", side_effect=_set_owner_override),
                    patch("core.webapp_telegram._call_bot_api_get_menu_button", side_effect=_get_owner_override),
                    self.assertLogs("core.webapp_telegram", level="WARNING"),
                ):
                    ok_ov, reason_ov = await sync_telegram_menu_button(types.SimpleNamespace(), cfg_ov)
                self.assertTrue(ok_ov)
                self.assertEqual(reason_ov, "enabled_bot_api")
                self.assertEqual(len(set_calls), 2)
                self.assertEqual(set_calls[1].get("chat_id"), 1001)
                self.assertEqual(set_calls[1]["menu_button"]["web_app"]["url"], url)  # type: ignore[index]

                # 5) Si el override del chat del owner persiste en commands tras reparar -> falla con discrepancia
                async def _get_owner_stuck(token: str, *, chat_id: int | None = None, **_kw: object) -> tuple[bool | None, dict[str, object] | str]:
                    if chat_id == 1001:
                        return True, {"type": "commands"}
                    return True, {"type": "web_app", "text": "HydroCompress", "web_app": {"url": url}}

                d_stuck = Path(tmp) / "owner_stuck"
                d_stuck.mkdir(parents=True)
                cfg_stuck = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=d_stuck,
                    webapp_enabled=True,
                    webapp_url=url,
                )
                with (
                    patch("core.webapp_telegram._call_bot_api_set_menu_button", new=AsyncMock(return_value=(True, "ok"))),
                    patch("core.webapp_telegram._call_bot_api_get_menu_button", side_effect=_get_owner_stuck),
                    self.assertLogs("core.webapp_telegram", level="WARNING"),
                ):
                    ok_stuck, reason_stuck = await sync_telegram_menu_button(types.SimpleNamespace(), cfg_stuck)
                self.assertFalse(ok_stuck)
                self.assertTrue(reason_stuck.startswith("discrepancy:"))
                self.assertIn("chat_id=1001", reason_stuck)
                self.assertFalse((d_stuck / ".webapp_menu_active").exists())

        asyncio.run(_run())

    def test_menu_api_sanitized_diagnostics_and_startup_no_chat_notice(self) -> None:
        import core.webapp_telegram as wt

        async def _run() -> None:
            url = "https://diag-demo.trycloudflare.com/webapp"
            with tempfile.TemporaryDirectory() as tmp:
                data_dir = Path(tmp) / "data"
                data_dir.mkdir(parents=True)
                cfg = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=data_dir,
                    webapp_enabled=True,
                    webapp_url=url,
                )

                class _FakeResp:
                    def __init__(self, status: int, body: dict[str, object]) -> None:
                        self.status = status
                        self._body = body

                    async def __aenter__(self) -> "_FakeResp":
                        return self

                    async def __aexit__(self, *_a: object) -> None:
                        return None

                    async def json(self, **_kw: object) -> dict[str, object]:
                        return dict(self._body)

                class _FakeDiagSession:
                    def __init__(self, **_kw: object) -> None:
                        pass

                    async def __aenter__(self) -> "_FakeDiagSession":
                        return self

                    async def __aexit__(self, *_a: object) -> None:
                        return None

                    def post(self, req_url: str, json: dict[str, object] | None = None, **_kw: object) -> _FakeResp:
                        if req_url.endswith("/setChatMenuButton"):
                            return _FakeResp(200, {"ok": True, "result": True, "debug_leak": TEST_TOKEN})
                        if req_url.endswith("/getChatMenuButton"):
                            return _FakeResp(200, {"ok": True, "result": {"type": "commands"}})
                        if req_url.endswith("/getMe"):
                            return _FakeResp(200, {"ok": True, "result": {"id": 998877, "username": "HydroTestBot"}})
                        return _FakeResp(404, {"ok": False, "description": "Not Found"})

                fake_aio = types.SimpleNamespace(
                    ClientSession=_FakeDiagSession,
                    ClientTimeout=lambda total=10.0: total,
                )
                with (
                    patch.object(wt, "aiohttp", fake_aio),
                    self.assertLogs("core.webapp_telegram", level="INFO") as cm_diag,
                ):
                    ok_diag, reason_diag = await sync_telegram_menu_button(types.SimpleNamespace(), cfg)

                self.assertFalse(ok_diag)
                self.assertTrue(reason_diag.startswith("discrepancy:"))
                diag_logs = "\n".join(cm_diag.output)
                self.assertIn("Bot API setChatMenuButton (predeterminado, web_app) -> HTTP 200", diag_logs)
                self.assertIn('"ok": true', diag_logs)
                self.assertIn("Bot API getChatMenuButton (predeterminado) -> HTTP 200", diag_logs)
                self.assertIn('"type": "commands"', diag_logs)
                self.assertIn("bot_id=998877 username=@HydroTestBot", diag_logs)
                self.assertNotIn(TEST_TOKEN, diag_logs)

                # Confirmar log_webapp_ready_status y ausencia de aviso "Mini App lista" en arranque HTTPS directo
                with self.assertLogs("core.webapp_telegram", level="INFO") as cm_ready:
                    logged = log_webapp_ready_status(
                        "https://demo.duckdns.org:30035/webapp",
                        menu_ok=True,
                        menu_reason="enabled_bot_api",
                        direct_https=True,
                    )
                self.assertIn("Mini App lista (HTTPS directo): https://demo.duckdns.org:30035/webapp", logged)
                self.assertIn("Botón de menú actualizado automáticamente", "\n".join(cm_ready.output))
                bot_py_src = (BOT_ROOT / "bot.py").read_text(encoding="utf-8")
                tls_ready_idx = bot_py_src.index("if webapp_tls_ready_url:")
                tls_err_idx = bot_py_src.index("elif webapp_tls_error_msg:")
                self.assertNotIn("send_message", bot_py_src[tls_ready_idx:tls_err_idx])

        asyncio.run(_run())

    def test_menu_retry_backoff_owner_diagnostic_and_background_recovery(self) -> None:
        import core.webapp_telegram as wt
        from core.webapp_telegram import MenuButtonSyncManager, apply_tunnel_webapp_url_and_sync_menu, sync_telegram_menu_button

        async def _run() -> None:
            url_old = "https://old-quick.trycloudflare.com/webapp"
            url_new = "https://new-quick.trycloudflare.com/webapp"
            with tempfile.TemporaryDirectory() as tmp:
                data_dir = Path(tmp) / "data"
                data_dir.mkdir(parents=True)
                cfg = BotConfig(
                    api_id=123,
                    api_hash="HASH",
                    bot_token=TEST_TOKEN,
                    owner_id=1001,
                    data_dir=data_dir,
                    webapp_enabled=True,
                    webapp_url=url_new,
                )

                # 1) Respuesta Telegram stale seguida de consistencia eventual -> éxito tras reintento
                def_calls = 0

                async def _eventual_get(token: str, *, chat_id: int | None = None, **_kw: object) -> tuple[bool | None, dict[str, object] | str]:
                    nonlocal def_calls
                    if chat_id is None:
                        def_calls += 1
                        if def_calls < 3:
                            return True, {"type": "web_app", "text": "HydroCompress", "web_app": {"url": url_old}}
                    return True, {"type": "web_app", "text": "HydroCompress", "web_app": {"url": url_new}}

                with (
                    patch("core.webapp_telegram._call_bot_api_set_menu_button", new=AsyncMock(return_value=(True, "ok"))) as mock_set,
                    patch("core.webapp_telegram._call_bot_api_get_menu_button", side_effect=_eventual_get) as mock_get,
                    self.assertLogs("core.webapp_telegram", level="INFO") as cm_ev,
                ):
                    ok_ev, reason_ev = await sync_telegram_menu_button(
                        types.SimpleNamespace(),
                        cfg,
                        webapp_url=url_new,
                        verify_retry_delays=(0.01, 0.01, 0.01),
                    )
                self.assertTrue(ok_ev)
                self.assertEqual(reason_ev, "enabled_bot_api")
                mock_set.assert_awaited_once()
                # Debe haber consultado también chat_id=1001 incluso cuando el predeterminado discrepaba
                self.assertIn(call(TEST_TOKEN, chat_id=1001), mock_get.await_args_list)
                ev_logs = "\n".join(cm_ev.output)
                self.assertIn("owner chat_id=1001 ya coincide (predeterminado discrepa)", ev_logs)
                self.assertIn("tras reintento 3/4", ev_logs)

                # 2) Diagnóstico getMe indica si bot_id coincide con el prefijo numérico de BOT_TOKEN (sin filtrar el token)
                class _GetMeResp:
                    status = 200

                    def __init__(self, body: dict[str, object]) -> None:
                        self._body = body

                    async def __aenter__(self) -> "_GetMeResp":
                        return self

                    async def __aexit__(self, *_a: object) -> None:
                        return None

                    async def json(self, **_kw: object) -> dict[str, object]:
                        return dict(self._body)

                class _GetMeSession:
                    def __init__(self, **_kw: object) -> None:
                        pass

                    async def __aenter__(self) -> "_GetMeSession":
                        return self

                    async def __aexit__(self, *_a: object) -> None:
                        return None

                    def post(self, req_url: str, **_kw: object) -> _GetMeResp:
                        if req_url.endswith("/getMe"):
                            return _GetMeResp({"ok": True, "result": {"id": 999999, "username": "OtherBot"}})
                        return _GetMeResp({"ok": True, "result": {"type": "commands"}})

                fake_aio_me = types.SimpleNamespace(
                    ClientSession=_GetMeSession,
                    ClientTimeout=lambda total=5.0: total,
                )
                with (
                    patch.object(wt, "aiohttp", fake_aio_me),
                    self.assertLogs("core.webapp_telegram", level="WARNING") as cm_me,
                ):
                    await wt._log_bot_identity_diagnostic("12345:SECRET_NEVER_LOG")
                me_logs = "\n".join(cm_me.output)
                self.assertIn("coincide_con_token=no", me_logs)
                self.assertNotIn("SECRET_NEVER_LOG", me_logs)

                # 3) Recuperación en segundo plano: falla inicialmente y se recupera luego
                mgr_ok = MenuButtonSyncManager(recovery_retry_delays=(0.02, 0.02))
                attempts_bg = 0
                bg_events: list[tuple[str, bool, str]] = []

                async def _flaky_sync(*_a: object, **_kw: object) -> tuple[bool, str]:
                    nonlocal attempts_bg
                    attempts_bg += 1
                    if attempts_bg == 1:
                        return False, "discrepancy: stale url"
                    return True, "enabled_bot_api"

                async def _on_bg(u: str, ok: bool, r: str) -> None:
                    bg_events.append((u, ok, r))

                with patch("core.webapp_telegram.sync_telegram_menu_button", side_effect=_flaky_sync):
                    ok_init, reason_init = await mgr_ok.sync_or_schedule_recovery(
                        types.SimpleNamespace(),
                        cfg,
                        webapp_url=url_new,
                        verify_retry_delays=(),
                        on_result=_on_bg,
                    )
                    self.assertFalse(ok_init)
                    self.assertTrue(reason_init.startswith("discrepancy:"))
                    await asyncio.sleep(0.12)
                self.assertEqual(mgr_ok.last_result, (True, "enabled_bot_api"))
                self.assertEqual(bg_events, [(url_new, True, "enabled_bot_api")])
                await mgr_ok.cancel()

                # 4) Reintentos agotados -> mantiene estado fallido honesto
                mgr_exhaust = MenuButtonSyncManager(recovery_retry_delays=(0.01, 0.01))
                with (
                    patch("core.webapp_telegram.sync_telegram_menu_button", new=AsyncMock(return_value=(False, "discrepancy: stuck"))),
                    self.assertLogs("core.webapp_telegram", level="WARNING") as cm_ex,
                ):
                    await mgr_exhaust.sync_or_schedule_recovery(
                        types.SimpleNamespace(),
                        cfg,
                        webapp_url=url_new,
                        verify_retry_delays=(),
                    )
                    await asyncio.sleep(0.1)
                self.assertFalse(mgr_exhaust.last_result[0])
                self.assertIn("agotados (2)", "\n".join(cm_ex.output))
                await mgr_exhaust.cancel()

                # 5) Rotación de URL en Quick Tunnel cancela el reintento obsoleto y sincroniza la nueva URL
                class _FakeAPI:
                    def set_allowed_origin(self, u: str) -> str:
                        return u

                mgr_rot = MenuButtonSyncManager(recovery_retry_delays=(0.5, 0.5))
                seen_urls: list[str] = []

                async def _sync_rot(_app: object, _cfg: object, *, webapp_url: str | None = None, **_kw: object) -> tuple[bool, str]:
                    seen_urls.append(str(webapp_url or ""))
                    if webapp_url == url_old:
                        return False, "discrepancy: old stale"
                    return True, "enabled_bot_api"

                with patch("core.webapp_telegram.sync_telegram_menu_button", side_effect=_sync_rot):
                    await apply_tunnel_webapp_url_and_sync_menu(
                        types.SimpleNamespace(),
                        cfg,
                        _FakeAPI(),
                        "https://old-quick.trycloudflare.com",
                        recovery_manager=mgr_rot,
                        verify_retry_delays=(),
                    )
                    self.assertTrue(mgr_rot.has_pending_retry)
                    ok_u, norm_u, ok_m, _ = await apply_tunnel_webapp_url_and_sync_menu(
                        types.SimpleNamespace(),
                        cfg,
                        _FakeAPI(),
                        "https://new-quick.trycloudflare.com",
                        recovery_manager=mgr_rot,
                        verify_retry_delays=(),
                    )
                    await asyncio.sleep(0.05)
                self.assertTrue(ok_u)
                self.assertEqual(norm_u, url_new)
                self.assertTrue(ok_m)
                self.assertFalse(mgr_rot.has_pending_retry)
                self.assertEqual(seen_urls, [url_old, url_new])
                await mgr_rot.cancel()

        asyncio.run(_run())

    def test_hydrogram_native_unverifiable_returns_unverified_without_redundant_bot_api_set(self) -> None:
        from core.webapp_telegram import sync_telegram_menu_button

        async def _run() -> None:
            class _MenuBtn:
                def __init__(self, text: str, web_app: object) -> None:
                    self.text = text
                    self.web_app = web_app

            class _WebInfo:
                def __init__(self, url: str) -> None:
                    self.url = url

            htypes = sys.modules["hydrogram.types"]
            htypes.MenuButtonWebApp = _MenuBtn  # type: ignore[attr-defined]
            htypes.WebAppInfo = _WebInfo  # type: ignore[attr-defined]
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    data_dir = Path(tmp) / "data"
                    data_dir.mkdir(parents=True)
                    url = "https://hydro-unver.trycloudflare.com/webapp"
                    cfg = BotConfig(
                        api_id=123,
                        api_hash="HASH",
                        bot_token=TEST_TOKEN,
                        owner_id=1001,
                        data_dir=data_dir,
                        webapp_enabled=True,
                        webapp_url=url,
                    )
                    app_native = types.SimpleNamespace(set_chat_menu_button=AsyncMock(return_value=True))
                    with (
                        patch(
                            "core.webapp_telegram._call_bot_api_get_menu_button",
                            new=AsyncMock(return_value=(None, "timeout_red")),
                        ),
                        patch(
                            "core.webapp_telegram._call_bot_api_set_menu_button",
                            new=AsyncMock(return_value=(True, "ok")),
                        ) as mock_set_api,
                        self.assertLogs("core.webapp_telegram", level="WARNING") as cm_uv,
                    ):
                        ok_uv, reason_uv = await sync_telegram_menu_button(app_native, cfg)
                    self.assertFalse(ok_uv)
                    self.assertTrue(reason_uv.startswith("unverified:"))
                    self.assertIn("timeout_red", reason_uv)
                    self.assertTrue((data_dir / ".webapp_menu_active").is_file())
                    mock_set_api.assert_not_awaited()
                    self.assertNotIn("configurado y verificado", "\n".join(cm_uv.output))
            finally:
                delattr(htypes, "MenuButtonWebApp")
                delattr(htypes, "WebAppInfo")

        asyncio.run(_run())

    def test_startup_menu_sync_deferred_for_named_tunnel_and_runs_on_ready(self) -> None:
        from core.webapp_telegram import (
            MenuButtonSyncManager,
            apply_tunnel_webapp_url_and_sync_menu,
            run_startup_menu_sync_if_needed,
            should_defer_startup_menu_sync,
        )
        from core.webapp_tunnel import WebAppTunnelManager

        def _cfg(**overrides: object) -> types.SimpleNamespace:
            base: dict[str, object] = {
                "webapp_enabled": True,
                "webapp_cloudflared_enabled": False,
                "webapp_cloudflared_token": "",
                "webapp_url": "",
                "bot_token": TEST_TOKEN,
            }
            base.update(overrides)
            return types.SimpleNamespace(**base)

        # 1) Matriz completa del helper de arranque
        self.assertFalse(should_defer_startup_menu_sync(_cfg(webapp_url="https://direct.example.com/webapp"), webapp_api_present=True, webapp_tls_enabled=False))
        self.assertFalse(should_defer_startup_menu_sync(_cfg(webapp_cloudflared_enabled=True, webapp_cloudflared_token="TOK", webapp_url="https://direct.example.com/webapp"), webapp_api_present=True, webapp_tls_enabled=True))
        self.assertFalse(should_defer_startup_menu_sync(_cfg(webapp_enabled=False, webapp_cloudflared_enabled=True, webapp_cloudflared_token="TOK", webapp_url="https://named.example.com/webapp"), webapp_api_present=True, webapp_tls_enabled=False))
        self.assertFalse(should_defer_startup_menu_sync(_cfg(webapp_cloudflared_enabled=True, webapp_cloudflared_token="TOK"), webapp_api_present=False, webapp_tls_enabled=False))
        # Quick Tunnel sin token pero con WEBAPP_URL previa -> TAMBIÉN debe diferir
        self.assertTrue(should_defer_startup_menu_sync(_cfg(webapp_cloudflared_enabled=True, webapp_url="https://old-leftover.trycloudflare.com/webapp"), webapp_api_present=True, webapp_tls_enabled=False))
        self.assertTrue(should_defer_startup_menu_sync(_cfg(webapp_cloudflared_enabled=True), webapp_api_present=True, webapp_tls_enabled=False))
        self.assertTrue(should_defer_startup_menu_sync(_cfg(webapp_cloudflared_enabled=True, webapp_cloudflared_token="TOK", webapp_url="https://named.example.com/webapp"), webapp_api_present=True, webapp_tls_enabled=False))

        # 2) Confirmar que bot.py invoca run_startup_menu_sync_if_needed antes de iniciar cloudflared
        bot_py_src = (BOT_ROOT / "bot.py").read_text(encoding="utf-8")
        gate_idx = bot_py_src.index("await run_startup_menu_sync_if_needed(")
        tunnel_idx = bot_py_src.index("webapp_tunnel = WebAppTunnelManager(config)")
        self.assertLess(gate_idx, tunnel_idx)

        # 3) Integración real con run_startup_menu_sync_if_needed + WebAppTunnelManager (named y Quick con URL previa)
        async def _run() -> None:
            import stat

            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)

                class _FakeAPI:
                    def set_allowed_origin(self, u: str) -> str:
                        return u

                # 3a) HTTPS directo sin cloudflared SÍ sincroniza inmediatamente
                direct_cfg = _cfg(webapp_url="https://direct.example.com/webapp")
                direct_calls: list[str] = []

                async def _record_direct(_app: object, cfg_arg: object, *, webapp_url: str | None = None, **_kw: object) -> tuple[bool, str]:
                    direct_calls.append(str(webapp_url or getattr(cfg_arg, "webapp_url", "")))
                    return True, "enabled_bot_api"

                with patch("core.webapp_telegram.sync_telegram_menu_button", side_effect=_record_direct):
                    deferred, d_ok, d_reason = await run_startup_menu_sync_if_needed(
                        types.SimpleNamespace(),
                        direct_cfg,
                        webapp_api_present=True,
                        webapp_tls_enabled=False,
                    )
                self.assertFalse(deferred)
                self.assertTrue(d_ok)
                self.assertEqual(d_reason, "enabled_bot_api")
                self.assertEqual(direct_calls, ["https://direct.example.com/webapp"])

                # 3b) Túnel nombrado con token + WEBAPP_URL: difiere hasta healthcheck positivo
                fake_named_bin = tmp_path / "cloudflared_named_boot"
                fake_named_bin.write_text(
                    "#!/usr/bin/env python3\n"
                    "import signal, time\n"
                    "stop = False\n"
                    "signal.signal(signal.SIGTERM, lambda *_: globals().update(stop=True))\n"
                    "print('INF Connected to named tunnel', flush=True)\n"
                    "while not stop:\n"
                    "    time.sleep(0.05)\n",
                    encoding="utf-8",
                )
                fake_named_bin.chmod(fake_named_bin.stat().st_mode | stat.S_IXUSR)

                named_url = "https://named-boot.example.com/webapp"
                cfg_named = types.SimpleNamespace(
                    bin_dir=tmp_path,
                    webapp_enabled=True,
                    webapp_cloudflared_enabled=True,
                    webapp_cloudflared_bin=str(fake_named_bin),
                    webapp_cloudflared_token="SECRET_BOOT_TOK",
                    webapp_cloudflared_protocol="http2",
                    webapp_url=named_url,
                    bot_token=TEST_TOKEN,
                )
                menu_sync_mgr = MenuButtonSyncManager(recovery_retry_delays=())
                synced_named: list[str] = []

                async def _record_named(_app: object, _cfg: object, *, webapp_url: str | None = None, **_kw: object) -> tuple[bool, str]:
                    synced_named.append(str(webapp_url or ""))
                    return True, "enabled_bot_api"

                async def _on_named_ready(public_url: str) -> None:
                    await apply_tunnel_webapp_url_and_sync_menu(
                        types.SimpleNamespace(),
                        cfg_named,
                        _FakeAPI(),
                        public_url,
                        recovery_manager=menu_sync_mgr,
                        verify_retry_delays=(),
                    )

                with patch("core.webapp_telegram.sync_telegram_menu_button", side_effect=_record_named):
                    deferred_n, ok_n, reason_n = await run_startup_menu_sync_if_needed(
                        types.SimpleNamespace(),
                        cfg_named,
                        webapp_api_present=True,
                        webapp_tls_enabled=False,
                    )
                    self.assertTrue(deferred_n)
                    self.assertFalse(ok_n)
                    self.assertEqual(reason_n, "deferred_cloudflared")
                    self.assertEqual(synced_named, [])

                    healthy = False

                    async def _health_gate(_u: str) -> tuple[bool, str]:
                        return (True, "ok_health") if healthy else (False, "health_http_502")

                    mgr_n = WebAppTunnelManager(
                        cfg_named,
                        dns_wait_timeout_sec=0.15,
                        health_wait_timeout_sec=0.15,
                        probe_interval_sec=0.02,
                        readiness_retry_interval_sec=0.08,
                        readiness_max_retries=2,
                    )
                    with (
                        patch.object(mgr_n, "_check_dns_ready", return_value=True),
                        patch.object(mgr_n, "_check_public_health", side_effect=_health_gate),
                    ):
                        self.assertTrue(await mgr_n.start("http://127.0.0.1:30035", on_url_ready=_on_named_ready))
                        await asyncio.sleep(0.2)
                        self.assertEqual(synced_named, [])
                        self.assertEqual(mgr_n.state, "preparing")
                        healthy = True
                        self.assertEqual(await mgr_n.wait_for_url(timeout_sec=2.0), named_url)
                    self.assertEqual(mgr_n.state, "ready")
                    self.assertEqual(synced_named, [named_url])
                    await menu_sync_mgr.cancel()
                    await mgr_n.stop()

                # 3c) Quick Tunnel (sin token) con WEBAPP_URL antigua preconfigurada: difiere y sincroniza solo la nueva URL trycloudflare validada
                fake_quick_bin = tmp_path / "cloudflared_quick_boot"
                fake_quick_bin.write_text(
                    "#!/usr/bin/env python3\n"
                    "import signal, time\n"
                    "stop = False\n"
                    "signal.signal(signal.SIGTERM, lambda *_: globals().update(stop=True))\n"
                    "print('INF | https://fresh-quick-77.trycloudflare.com |', flush=True)\n"
                    "print('INF Registered tunnel connection connIndex=0', flush=True)\n"
                    "while not stop:\n"
                    "    time.sleep(0.05)\n",
                    encoding="utf-8",
                )
                fake_quick_bin.chmod(fake_quick_bin.stat().st_mode | stat.S_IXUSR)

                stale_url = "https://stale-prev.trycloudflare.com/webapp"
                fresh_url = "https://fresh-quick-77.trycloudflare.com/webapp"
                cfg_quick = types.SimpleNamespace(
                    bin_dir=tmp_path,
                    webapp_enabled=True,
                    webapp_cloudflared_enabled=True,
                    webapp_cloudflared_bin=str(fake_quick_bin),
                    webapp_cloudflared_token="",
                    webapp_cloudflared_protocol="http2",
                    webapp_url=stale_url,
                    bot_token=TEST_TOKEN,
                )
                quick_sync_mgr = MenuButtonSyncManager(recovery_retry_delays=())
                synced_quick: list[str] = []

                async def _record_quick(_app: object, _cfg: object, *, webapp_url: str | None = None, **_kw: object) -> tuple[bool, str]:
                    synced_quick.append(str(webapp_url or ""))
                    return True, "enabled_bot_api"

                async def _on_quick_ready(public_url: str) -> None:
                    await apply_tunnel_webapp_url_and_sync_menu(
                        types.SimpleNamespace(),
                        cfg_quick,
                        _FakeAPI(),
                        public_url,
                        recovery_manager=quick_sync_mgr,
                        verify_retry_delays=(),
                    )

                with patch("core.webapp_telegram.sync_telegram_menu_button", side_effect=_record_quick):
                    deferred_q, _, _ = await run_startup_menu_sync_if_needed(
                        types.SimpleNamespace(),
                        cfg_quick,
                        webapp_api_present=True,
                        webapp_tls_enabled=False,
                    )
                    self.assertTrue(deferred_q)
                    self.assertEqual(synced_quick, [])

                    q_healthy = False

                    async def _q_health(_u: str) -> tuple[bool, str]:
                        return (True, "ok_health") if q_healthy else (False, "health_http_530")

                    mgr_q = WebAppTunnelManager(
                        cfg_quick,
                        dns_wait_timeout_sec=0.15,
                        health_wait_timeout_sec=0.15,
                        probe_interval_sec=0.02,
                        readiness_retry_interval_sec=0.08,
                        readiness_max_retries=2,
                    )
                    with (
                        patch.object(mgr_q, "_check_dns_ready", return_value=True),
                        patch.object(mgr_q, "_check_public_health", side_effect=_q_health),
                    ):
                        self.assertTrue(await mgr_q.start("http://127.0.0.1:30035", on_url_ready=_on_quick_ready))
                        await asyncio.sleep(0.2)
                        self.assertEqual(synced_quick, [])
                        self.assertNotIn(stale_url, synced_quick)
                        q_healthy = True
                        self.assertEqual(await mgr_q.wait_for_url(timeout_sec=2.0), "https://fresh-quick-77.trycloudflare.com")
                    self.assertEqual(synced_quick, [fresh_url])
                    self.assertEqual(cfg_quick.webapp_url, fresh_url)
                    await quick_sync_mgr.cancel()
                    await mgr_q.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
