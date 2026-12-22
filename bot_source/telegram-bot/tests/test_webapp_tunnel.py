"""Pruebas para servidor aislado WEBAPP_PORT (30035) y túnel automático cloudflared."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_stubs_if_missing() -> dict[str, bool]:
    available: dict[str, bool] = {}

    def _has(name: str) -> bool:
        try:
            importlib.import_module(name)
            return True
        except ImportError:
            return False

    available["aiohttp"] = _has("aiohttp.web")
    if not available["aiohttp"]:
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
            def __init__(self, *, text: str = "", status: int = 200, headers: dict[str, str] | None = None, content_type: str = "text/plain") -> None:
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

        class _AppRunner:
            def __init__(self, app: _Application) -> None:
                self.app = app
                self.cleaned = False

            async def setup(self) -> None:
                return None

            async def cleanup(self) -> None:
                self.cleaned = True

        class _TCPSite:
            def __init__(
                self,
                runner: _AppRunner,
                host: str = "127.0.0.1",
                port: int = 30035,
                *,
                ssl_context: object = None,
            ) -> None:
                self.runner = runner
                self.host = host
                self.port = port
                self.ssl_context = ssl_context
                self.started = False

            async def start(self) -> None:
                self.started = True

        def _json_response(payload: object, *, status: int = 200, headers: dict[str, str] | None = None) -> _Response:
            return _Response(text=json.dumps(payload, ensure_ascii=False), status=status, headers=headers, content_type="application/json")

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

    available["aiosqlite"] = _has("aiosqlite")
    if not available["aiosqlite"]:
        mod = types.ModuleType("aiosqlite")
        mod.Row = object  # type: ignore[attr-defined]
        mod.Connection = object  # type: ignore[attr-defined]
        sys.modules["aiosqlite"] = mod

    available["dotenv"] = _has("dotenv")
    if not available["dotenv"]:
        mod = types.ModuleType("dotenv")
        mod.load_dotenv = lambda *a, **kw: None  # type: ignore[attr-defined]
        sys.modules["dotenv"] = mod

    available["psutil"] = _has("psutil")
    if not available["psutil"]:
        mod = types.ModuleType("psutil")
        mod.Error = Exception  # type: ignore[attr-defined]
        mod.cpu_percent = lambda interval=None: 10.0  # type: ignore[attr-defined]
        mod.virtual_memory = lambda: types.SimpleNamespace(used=1024**3, total=4 * 1024**3)  # type: ignore[attr-defined]
        mod.Process = lambda pid=None: types.SimpleNamespace(  # type: ignore[attr-defined]
            memory_info=lambda: types.SimpleNamespace(rss=64 * 1024**2),
            num_threads=lambda: 2,
            children=lambda recursive=True: [],
            connections=lambda kind="inet": [],
        )
        sys.modules["psutil"] = mod

    available["hydrogram"] = _has("hydrogram.types")
    if not available["hydrogram"]:
        hydro = types.ModuleType("hydrogram")
        hydro.__path__ = []  # type: ignore[attr-defined]
        enums = types.ModuleType("hydrogram.enums")
        errors = types.ModuleType("hydrogram.errors")
        htypes = types.ModuleType("hydrogram.types")
        enums.ParseMode = types.SimpleNamespace(MARKDOWN="markdown", HTML="html", DISABLED="disabled")  # type: ignore[attr-defined]
        errors.BadRequest = type("BadRequest", (Exception,), {})  # type: ignore[attr-defined]
        errors.FloodWait = type("FloodWait", (Exception,), {})  # type: ignore[attr-defined]
        errors.MessageNotModified = type("MessageNotModified", (Exception,), {})  # type: ignore[attr-defined]
        class _P:
            def __init__(self, *a: object, **kw: object) -> None:
                pass
        htypes.InlineKeyboardButton = _P  # type: ignore[attr-defined]
        htypes.InlineKeyboardMarkup = _P  # type: ignore[attr-defined]
        htypes.Message = _P  # type: ignore[attr-defined]
        htypes.CallbackQuery = _P  # type: ignore[attr-defined]
        hydro.Client = _P  # type: ignore[attr-defined]
        hydro.enums = enums  # type: ignore[attr-defined]
        hydro.errors = errors  # type: ignore[attr-defined]
        hydro.types = htypes  # type: ignore[attr-defined]
        sys.modules["hydrogram"] = hydro
        sys.modules["hydrogram.enums"] = enums
        sys.modules["hydrogram.errors"] = errors
        sys.modules["hydrogram.types"] = htypes

    return available


_DEPS = _ensure_stubs_if_missing()

from config import BotConfig  # noqa: E402
from core.webapp_api import WebAppAPI  # noqa: E402
from core.webapp_tunnel import (  # noqa: E402
    WebAppTunnelManager,
    _validate_local_target_url,
    extract_trycloudflare_url,
)


class TestWebAppTunnelAndStandaloneServer(unittest.TestCase):
    def test_extract_trycloudflare_url_and_local_target_validation(self) -> None:
        self.assertEqual(
            extract_trycloudflare_url("INF | https://Hydro-Demo-1234.trycloudflare.com |"),
            "https://hydro-demo-1234.trycloudflare.com",
        )
        self.assertIsNone(extract_trycloudflare_url("http://hydro-demo-1234.trycloudflare.com"))
        self.assertIsNone(extract_trycloudflare_url("https://evil.example.com"))
        self.assertIsNone(extract_trycloudflare_url("https://a.trycloudflare.com.evil.com"))

        self.assertEqual(_validate_local_target_url("http://127.0.0.1:30035"), "http://127.0.0.1:30035")
        self.assertEqual(_validate_local_target_url("http://localhost:30035/"), "http://localhost:30035")
        for bad in ("https://127.0.0.1:30035", "http://51.159.110.250:30035", "http://127.0.0.1"):
            with self.assertRaises(ValueError):
                _validate_local_target_url(bad)

    def test_config_parses_webapp_port_and_cloudflared(self) -> None:
        env = {
            "API_ID": "12345",
            "API_HASH": "HASH_TEST",
            "BOT_TOKEN": "123:TEST_TOKEN",
            "OWNER_ID": "1001",
            "WEBAPP_ENABLED": "1",
            "WEBAPP_HOST": "127.0.0.1",
            "WEBAPP_PORT": "30035",
            "WEBAPP_CLOUDFLARED_ENABLED": "1",
            "WEBAPP_CLOUDFLARED_TOKEN": "SECRET_CF_TOKEN_DO_NOT_LOG",
            "WEBAPP_CLOUDFLARED_BIN": "/opt/bin/cloudflared",
            "WEBAPP_CLOUDFLARED_PROTOCOL": "http2",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = BotConfig.from_env()
        self.assertTrue(cfg.webapp_enabled)
        self.assertEqual(cfg.webapp_host, "127.0.0.1")
        self.assertEqual(cfg.webapp_port, 30035)
        self.assertTrue(cfg.webapp_cloudflared_enabled)
        self.assertEqual(cfg.webapp_cloudflared_token, "SECRET_CF_TOKEN_DO_NOT_LOG")
        self.assertEqual(cfg.webapp_cloudflared_bin, "/opt/bin/cloudflared")
        self.assertEqual(cfg.webapp_cloudflared_protocol, "http2")

        with patch.dict(os.environ, {**env, "WEBAPP_CLOUDFLARED_PROTOCOL": "invalid"}, clear=True):
            self.assertEqual(BotConfig.from_env().webapp_cloudflared_protocol, "http2")

    def test_standalone_server_isolation_collision_block_and_dynamic_cors(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                dist_dir = tmp_path / "dist"
                dist_dir.mkdir()
                (dist_dir / "index.html").write_text("<html>MiniApp</html>", encoding="utf-8")
                cfg = BotConfig(
                    api_id=1,
                    api_hash="h",
                    bot_token="123:TEST",
                    owner_id=10,
                    base_dir=tmp_path,
                    data_dir=tmp_path / "data",
                    workspace_dir=tmp_path / "data" / "workspace",
                    work_dir=tmp_path / "work",
                    links_dir=tmp_path / "links",
                    db_path=tmp_path / "data" / "bot.db",
                    direct_link_port=30034,
                    webapp_enabled=True,
                    webapp_url="",
                    webapp_dist_dir=str(dist_dir),
                    webapp_host="127.0.0.1",
                    webapp_port=30035,
                )
                api = WebAppAPI(cfg)

                # Bloquea colisión con 30034 (direct_link_port) y SERVER_PORT
                self.assertFalse(await api.start_standalone_server("127.0.0.1", 30034))
                with patch.dict(os.environ, {"SERVER_PORT": "41111"}):
                    self.assertFalse(await api.start_standalone_server("127.0.0.1", 41111))

                # Arranca aislado en 30035
                ok = await api.start_standalone_server("127.0.0.1", 30035)
                self.assertTrue(ok)
                self.assertEqual(api.standalone_port, 30035)
                runner = api._standalone_runner
                self.assertIsNotNone(runner)
                if not _DEPS["aiohttp"]:
                    paths = {p for (_m, p, _h) in runner.app.router.routes}  # type: ignore[union-attr]
                    self.assertIn("/health", paths)
                    self.assertIn("/", paths)
                    self.assertIn("/webapp", paths)
                    self.assertIn("/webapp/api/me", paths)
                    self.assertFalse(any(p.startswith("/dl/") or p.startswith("/agent/") for p in paths))

                # Actualización dinámica de origen CORS (incluyendo URL directa /webapp)
                norm = api.set_allowed_origin("https://test-mini.trycloudflare.com/webapp")
                self.assertEqual(norm, "https://test-mini.trycloudflare.com/webapp")
                self.assertEqual(cfg.webapp_url, "https://test-mini.trycloudflare.com/webapp")
                req_ok = types.SimpleNamespace(headers={"Origin": "https://test-mini.trycloudflare.com"})
                req_bad = types.SimpleNamespace(headers={"Origin": "https://evil.example.com"})
                self.assertEqual(api._cors_origin(req_ok), "https://test-mini.trycloudflare.com")
                self.assertEqual(api._cors_origin(req_bad), "")
                with self.assertRaises(ValueError):
                    api.set_allowed_origin("http://insecure.example.com")
                with self.assertRaises(ValueError):
                    api.set_allowed_origin("https://bad.example.com?token=LEAK")

                await api.stop_standalone_server()
                self.assertEqual(api.standalone_port, 0)
                if not _DEPS["aiohttp"]:
                    self.assertTrue(runner.cleaned)  # type: ignore[union-attr]

        asyncio.run(_run())

    def test_tunnel_manager_quick_and_named_real_subprocess(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                report_file = tmp_path / "argv_env.json"

                # Binario simulado real que emite URL trycloudflare y espera SIGTERM
                fake_bin = tmp_path / "cloudflared"
                fake_bin.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, signal, sys, time\n"
                    f"open({str(report_file)!r}, 'w', encoding='utf-8').write(json.dumps({{'argv': sys.argv[1:], 'has_token_env': bool(os.environ.get('TUNNEL_TOKEN'))}}))\n"
                    "stop = False\n"
                    "def _h(_s, _f):\n"
                    "    global stop\n"
                    "    stop = True\n"
                    "signal.signal(signal.SIGTERM, _h)\n"
                    "if 'run' in sys.argv:\n"
                    "    print('INF Connected to named tunnel', flush=True)\n"
                    "else:\n"
                    "    print('INF | https://hydro-quick-99.trycloudflare.com |', flush=True)\n"
                    "while not stop:\n"
                    "    time.sleep(0.05)\n",
                    encoding="utf-8",
                )
                fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

                # 1. Quick Tunnel
                received: list[str] = []

                async def _on_ready(url: str) -> None:
                    received.append(url)

                cfg_quick = types.SimpleNamespace(
                    bin_dir=tmp_path,
                    webapp_cloudflared_bin=str(fake_bin),
                    webapp_cloudflared_token="",
                    webapp_cloudflared_protocol="http2",
                    webapp_url="",
                )
                mgr = WebAppTunnelManager(cfg_quick, dns_wait_timeout_sec=0.0)
                started = await mgr.start("http://127.0.0.1:30035", on_url_ready=_on_ready)
                self.assertTrue(started)
                url = await mgr.wait_for_url(timeout_sec=5.0)
                self.assertEqual(url, "https://hydro-quick-99.trycloudflare.com")
                self.assertEqual(received, ["https://hydro-quick-99.trycloudflare.com"])
                await asyncio.sleep(0.1)
                info_q = json.loads(report_file.read_text(encoding="utf-8"))
                self.assertIn("--protocol", info_q["argv"])
                self.assertIn("http2", info_q["argv"])
                await mgr.stop()
                self.assertFalse(mgr.is_running)

                # 2. Named Tunnel: token SOLO por variable de entorno TUNNEL_TOKEN, jamás en argv
                secret_tok = "SUPER_SECRET_CF_TUNNEL_TOKEN_XYZ"
                cfg_named = types.SimpleNamespace(
                    bin_dir=tmp_path,
                    webapp_cloudflared_bin=str(fake_bin),
                    webapp_cloudflared_token=secret_tok,
                    webapp_cloudflared_protocol="http2",
                    webapp_url="https://mini.midominio.com/webapp",
                )
                mgr_n = WebAppTunnelManager(cfg_named, dns_wait_timeout_sec=0.0)
                started_n = await mgr_n.start("http://127.0.0.1:30035")
                self.assertTrue(started_n)
                self.assertEqual(await mgr_n.wait_for_url(timeout_sec=5.0), "https://mini.midominio.com/webapp")
                await asyncio.sleep(0.15)
                await mgr_n.stop()
                self.assertFalse(mgr_n.is_running)

                info = json.loads(report_file.read_text(encoding="utf-8"))
                self.assertTrue(info["has_token_env"])
                self.assertNotIn(secret_tok, " ".join(info["argv"]))

                # 3. Caída inesperada + espera DNS + reinicio automático con nueva URL
                counter_file = tmp_path / "run_count.txt"
                crash_bin = tmp_path / "cloudflared_crash_then_ok"
                crash_bin.write_text(
                    "#!/usr/bin/env python3\n"
                    "import pathlib, signal, sys, time\n"
                    f"cf = pathlib.Path({str(counter_file)!r})\n"
                    "n = int(cf.read_text()) + 1 if cf.exists() else 1\n"
                    "cf.write_text(str(n))\n"
                    "if n == 1:\n"
                    "    print('INF | https://dead-first-11.trycloudflare.com |', flush=True)\n"
                    "    print('FTL failed to register edge connection', flush=True)\n"
                    "    sys.exit(1)\n"
                    "stop = False\n"
                    "signal.signal(signal.SIGTERM, lambda *_: globals().update(stop=True))\n"
                    "print('INF | https://alive-second-22.trycloudflare.com |', flush=True)\n"
                    "print('INF Registered tunnel connection connIndex=0', flush=True)\n"
                    "while not stop:\n"
                    "    time.sleep(0.05)\n",
                    encoding="utf-8",
                )
                crash_bin.chmod(crash_bin.stat().st_mode | stat.S_IXUSR)

                urls_seen: list[str] = []

                async def _on_restarted(u: str) -> None:
                    urls_seen.append(u)

                cfg_sup = types.SimpleNamespace(
                    bin_dir=tmp_path,
                    webapp_cloudflared_bin=str(crash_bin),
                    webapp_cloudflared_token="",
                    webapp_cloudflared_protocol="http2",
                    webapp_url="",
                )
                mgr_sup = WebAppTunnelManager(
                    cfg_sup,
                    dns_wait_timeout_sec=3.0,
                    restart_backoff_base_sec=0.1,
                    restart_backoff_max_sec=0.2,
                )

                # La primera URL nunca resuelve en DNS y el proceso muere al instante; la segunda sí resuelve
                async def _fake_dns(hostname: str) -> bool:
                    return hostname == "alive-second-22.trycloudflare.com"

                with patch.object(mgr_sup, "_check_dns_ready", side_effect=_fake_dns):
                    self.assertTrue(await mgr_sup.start("http://127.0.0.1:30035", on_url_ready=_on_restarted))
                    deadline = asyncio.get_running_loop().time() + 6.0
                    while "https://alive-second-22.trycloudflare.com" not in urls_seen and asyncio.get_running_loop().time() < deadline:
                        await asyncio.sleep(0.05)

                self.assertEqual(urls_seen, ["https://alive-second-22.trycloudflare.com"])
                self.assertGreaterEqual(mgr_sup.restart_count, 1)
                self.assertEqual(mgr_sup.last_exit_code, 1)
                await mgr_sup.stop()
                self.assertFalse(mgr_sup.is_running)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
