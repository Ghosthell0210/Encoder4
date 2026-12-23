"""Pruebas unitarias e integración TLS real para DuckDNS + Let's Encrypt DNS-01 en puerto aislado."""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_stubs_if_missing() -> None:
    def _has(name: str) -> bool:
        try:
            importlib.import_module(name)
            return True
        except ImportError:
            return False

    if not _has("aiohttp.web"):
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
                host: str = "127.0.0.1",
                port: int = 30035,
                *,
                ssl_context: ssl.SSLContext | None = None,
            ) -> None:
                self.runner = runner
                self.host = host
                self.port = port
                self.ssl_context = ssl_context
                self.started = False

            async def start(self) -> None:
                self.started = True

        def _json_response(payload: object, *, status: int = 200, headers: dict[str, str] | None = None) -> _Response:
            return _Response(
                text=json.dumps(payload, ensure_ascii=False),
                status=status,
                headers=headers,
                content_type="application/json",
            )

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

    if not _has("aiosqlite"):
        mod = types.ModuleType("aiosqlite")
        mod.Row = object  # type: ignore[attr-defined]
        mod.Connection = object  # type: ignore[attr-defined]
        sys.modules["aiosqlite"] = mod

    if not _has("dotenv"):
        mod = types.ModuleType("dotenv")
        mod.load_dotenv = lambda *a, **kw: None  # type: ignore[attr-defined]
        sys.modules["dotenv"] = mod

    if not _has("psutil"):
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

    if not _has("hydrogram.types"):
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


_ensure_stubs_if_missing()

from config import BotConfig, normalize_duckdns_domain  # noqa: E402
from core.incident_reporter import redact_secrets  # noqa: E402
from core.webapp_api import WebAppAPI  # noqa: E402
from core.webapp_tls import (  # noqa: E402
    WebAppTLSManager,
    _extract_lego_binary_from_tar,
    _sanitize_tls_text,
    activate_duckdns_tls_runtime,
    build_ssl_context,
    disable_duckdns_tls_runtime,
    inspect_certificate_sync,
    inspect_webapp_env_preflight,
    mask_secret_preview,
    resolve_isolated_webapp_port,
    update_duckdns_record_sync,
    upsert_env_vars_sync,
)


def _generate_self_signed_cert(cert_path: Path, key_path: Path, *, domain: str = "hydroapp.duckdns.org", days: int = 90) -> None:
    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        raise unittest.SkipTest("openssl CLI no disponible en este entorno")
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            str(days),
            "-subj",
            f"/CN={domain}",
            "-addext",
            f"subjectAltName=DNS:{domain}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"openssl req falló: {proc.stderr}")


class WebAppTLSTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.base_dir = self.root / "bot"
        self.bin_dir = self.base_dir / "bin"
        self.data_dir = self.base_dir / "data"
        self.workspace_dir = self.data_dir / "workspace"
        self.work_dir = self.base_dir / "temp_work"
        self.links_dir = self.base_dir / "temp_links"
        for d in (self.bin_dir, self.data_dir, self.workspace_dir, self.work_dir, self.links_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.cfg = BotConfig(
            api_id=123456,
            api_hash="0" * 32,
            bot_token="999999:DUMMY_BOT_SECRET_ABC123",
            owner_id=111222333,
            direct_link_port=30034,
            direct_link_enabled=True,
            base_dir=self.base_dir,
            bin_dir=self.bin_dir,
            data_dir=self.data_dir,
            workspace_dir=self.workspace_dir,
            work_dir=self.work_dir,
            links_dir=self.links_dir,
            db_path=self.data_dir / "bot.db",
            webapp_enabled=True,
            webapp_host="0.0.0.0",
            webapp_port=30035,
            webapp_tls_enabled=True,
            webapp_duckdns_domain="hydroapp.duckdns.org",
            webapp_duckdns_token="duck-secret-test-value-987654",
            webapp_acme_email="admin@example.org",
            webapp_public_ip="51.159.110.250",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normalize_duckdns_domain_validation(self) -> None:
        self.assertEqual(normalize_duckdns_domain("hydroapp"), "hydroapp.duckdns.org")
        self.assertEqual(normalize_duckdns_domain("https://Hydro-App.duckdns.org:30035/webapp"), "hydro-app.duckdns.org")
        self.assertEqual(normalize_duckdns_domain(""), "")
        for bad in ("hydroapp.example.com", "a.b.duckdns.org", "bad domain.duckdns.org", "https://user:pass@hydroapp.duckdns.org"):
            with self.assertRaises(ValueError):
                normalize_duckdns_domain(bad)

    def test_sanitize_and_duckdns_never_leak_token_in_errors(self) -> None:
        secret = "duck-secret-test-value-987654"
        raw = f"GET https://www.duckdns.org/update?domains=hydroapp&token={secret}&ip=51.159.110.250 failed"
        cleaned = _sanitize_tls_text(raw, secret)
        self.assertNotIn(secret, cleaned)
        self.assertNotIn("?token=duck", cleaned)

        env_redacted = redact_secrets(f"WEBAPP_DUCKDNS_TOKEN={secret}\nDUCKDNS_TOKEN={secret}")
        self.assertNotIn(secret, env_redacted)

        class _FailOpener:
            def __call__(self, req, timeout=20.0):
                raise OSError(f"failed url https://www.duckdns.org/update?domains=hydroapp&token={secret}&ip=51.159.110.250")

        with patch("urllib.request.urlopen", _FailOpener()):
            with self.assertRaises(RuntimeError) as ctx:
                update_duckdns_record_sync("hydroapp.duckdns.org", secret, "51.159.110.250")
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn(f"token={secret}", str(ctx.exception))

    def test_extract_lego_tar_blocks_traversal_and_symlinks(self) -> None:
        tar_path = self.root / "lego_pkg.tar.gz"
        dest_bin = self.bin_dir / "lego"
        payload = b"#!/bin/sh\necho lego\n" + (b"X" * (5 * 1024 * 1024 + 64))
        with tarfile.open(tar_path, "w:gz") as tf:
            evil = tarfile.TarInfo("../../evil_file")
            evil_data = b"pwn"
            evil.size = len(evil_data)
            tf.addfile(evil, io.BytesIO(evil_data))

            sym = tarfile.TarInfo("lego")
            sym.type = tarfile.SYMTYPE
            sym.linkname = "/etc/passwd"
            tf.addfile(sym)

            good = tarfile.TarInfo("./lego")
            good.size = len(payload)
            tf.addfile(good, io.BytesIO(payload))

        extracted = _extract_lego_binary_from_tar(tar_path, dest_bin)
        self.assertEqual(extracted, dest_bin)
        self.assertTrue(dest_bin.is_file())
        self.assertTrue(os.access(dest_bin, os.X_OK))
        self.assertFalse((self.root / "evil_file").exists())

    def test_inspect_certificate_and_real_tls_handshake(self) -> None:
        cert_file = self.data_dir / "webapp_tls" / "certificates" / "hydroapp.duckdns.org.crt"
        key_file = self.data_dir / "webapp_tls" / "certificates" / "hydroapp.duckdns.org.key"
        _generate_self_signed_cert(cert_file, key_file, domain="hydroapp.duckdns.org", days=90)

        ok, days_left, reason = inspect_certificate_sync(cert_file, key_file, domain="hydroapp.duckdns.org", min_remaining_days=30)
        self.assertTrue(ok, reason)
        self.assertIsNotNone(days_left)
        assert days_left is not None
        self.assertGreaterEqual(days_left, 88)

        wrong_dom, _, _ = inspect_certificate_sync(cert_file, key_file, domain="otro.duckdns.org", min_remaining_days=30)
        self.assertFalse(wrong_dom)

        expiring_cert = self.root / "short.crt"
        expiring_key = self.root / "short.key"
        _generate_self_signed_cert(expiring_cert, expiring_key, domain="hydroapp.duckdns.org", days=10)
        ok_short, short_days, _ = inspect_certificate_sync(
            expiring_cert, expiring_key, domain="hydroapp.duckdns.org", min_remaining_days=30
        )
        self.assertFalse(ok_short)
        self.assertIsNotNone(short_days)

        # Handshake TLS 1.2+ real contra socket servidor envuelto con build_ssl_context
        srv_ctx = build_ssl_context(cert_file, key_file)
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]
        server_err: list[BaseException] = []

        def _serve_once() -> None:
            try:
                conn, _ = srv_sock.accept()
                with conn, srv_ctx.wrap_socket(conn, server_side=True) as tls_conn:
                    tls_conn.recv(64)
                    tls_conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            except BaseException as exc:
                server_err.append(exc)

        th = threading.Thread(target=_serve_once, daemon=True)
        th.start()
        try:
            cli_ctx = ssl.create_default_context(cafile=str(cert_file))
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as raw_cli:
                with cli_ctx.wrap_socket(raw_cli, server_hostname="hydroapp.duckdns.org") as tls_cli:
                    tls_cli.sendall(b"GET /health HTTP/1.1\r\nHost: hydroapp.duckdns.org\r\n\r\n")
                    reply = tls_cli.recv(256)
            self.assertIn(b"200 OK", reply)
            self.assertEqual(server_err, [])
        finally:
            srv_sock.close()
            th.join(timeout=2.0)

    def test_ensure_certificate_reuses_valid_cert_and_runs_lego_when_missing(self) -> None:
        # 1) Si existe cert válido >=30d, NO invoca lego (protege rate limits Let's Encrypt)
        tls_dir = self.data_dir / "webapp_tls" / "certificates"
        cert_file = tls_dir / "hydroapp.duckdns.org.crt"
        key_file = tls_dir / "hydroapp.duckdns.org.key"
        _generate_self_signed_cert(cert_file, key_file, domain="hydroapp.duckdns.org", days=75)

        mgr = WebAppTLSManager(self.cfg)
        with patch.object(mgr, "_run_lego", side_effect=AssertionError("No debía invocar lego con cert vigente")):
            got_cert, got_key, updated = asyncio.run(mgr.ensure_certificate("hydroapp.duckdns.org"))
        self.assertEqual(got_cert, cert_file)
        self.assertEqual(got_key, key_file)
        self.assertFalse(updated)

        # 2) Si falta el certificado, ejecuta el binario lego v5 pasando DUCKDNS_TOKEN por env (nunca por argv)
        cert_file.unlink()
        key_file.unlink()
        argv_log = self.root / "lego_argv.txt"
        env_token_log = self.root / "lego_token.txt"
        fake_lego = self.bin_dir / "lego"
        openssl_bin = shutil.which("openssl")
        if not openssl_bin:
            self.skipTest("openssl CLI no disponible")

        fake_lego.write_text(
            f"""#!{sys.executable}
import os, sys, subprocess
from pathlib import Path

if "--version" in sys.argv:
    print("lego version v5.10.3 linux/amd64")
    sys.exit(0)

Path({str(argv_log)!r}).write_text(" ".join(sys.argv[1:]), encoding="utf-8")
Path({str(env_token_log)!r}).write_text(os.environ.get("DUCKDNS_TOKEN", ""), encoding="utf-8")

args = sys.argv[1:]
path_val = args[args.index("--path") + 1]
dom_val = args[args.index("--domains") + 1]
cert_dir = Path(path_val) / "certificates"
cert_dir.mkdir(parents=True, exist_ok=True)
subprocess.run(
    [
        {openssl_bin!r}, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(cert_dir / f"{{dom_val}}.key"),
        "-out", str(cert_dir / f"{{dom_val}}.crt"),
        "-days", "90",
        "-subj", f"/CN={{dom_val}}",
        "-addext", f"subjectAltName=DNS:{{dom_val}}",
    ],
    check=True,
    capture_output=True,
)
""",
            encoding="utf-8",
        )
        os.chmod(fake_lego, 0o755)

        class _OkResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n: int = -1) -> bytes:
                return b"OK"

        with patch("urllib.request.urlopen", return_value=_OkResp()):
            url, ssl_ctx = asyncio.run(mgr.prepare())

        self.assertEqual(url, "https://hydroapp.duckdns.org:30035/webapp")
        self.assertIsInstance(ssl_ctx, ssl.SSLContext)
        logged_argv = argv_log.read_text(encoding="utf-8")
        self.assertTrue(logged_argv.startswith("run "))
        self.assertIn("--dns duckdns", logged_argv)
        self.assertNotIn(self.cfg.webapp_duckdns_token, logged_argv)
        self.assertEqual(env_token_log.read_text(encoding="utf-8"), self.cfg.webapp_duckdns_token)
        key_mode = stat.S_IMODE(key_file.stat().st_mode)
        self.assertEqual(key_mode, 0o600)

        # 3) WebAppAPI pasa ssl_context a TCPSite en puerto 30035 separado de 30034
        api = WebAppAPI(self.cfg)
        api.set_allowed_origin(url)
        started = asyncio.run(api.start_standalone_server("0.0.0.0", 30035, ssl_context=ssl_ctx))
        self.assertTrue(started)
        self.assertEqual(api.standalone_port, 30035)
        site_ssl = getattr(api._standalone_site, "ssl_context", getattr(api._standalone_site, "_ssl_context", None))
        self.assertIs(site_ssl, ssl_ctx)
        asyncio.run(api.stop_standalone_server())

        # Y sigue rechazando usar el puerto protegido 30034 (/ls)
        blocked = asyncio.run(api.start_standalone_server("0.0.0.0", 30034, ssl_context=ssl_ctx))
        self.assertFalse(blocked)

    def test_upsert_env_preflight_and_duckdns_runtime_activation(self) -> None:
        env_file = self.root / ".env"
        env_file.write_text(
            "# Config Bot\n"
            "BOT_TOKEN=111222333:KEEP_ME_SAFE\n"
            "WEBAPP_ENABLED=1\n"
            "WEBAPP_CLOUDFLARED_ENABLED=1\n"
            "SERVER_PORT=30034\n",
            encoding="utf-8",
        )

        # Preflight inicial debe detectar cloudflared activo (NXDOMAIN) y falta de dist/TLS
        cfg_stale = BotConfig(
            api_id=123,
            api_hash="HASH",
            bot_token="111222333:TEST",
            owner_id=1001,
            base_dir=self.root,
            data_dir=self.data_dir,
            direct_link_port=30034,
            webapp_enabled=True,
            webapp_cloudflared_enabled=True,
            webapp_tls_enabled=False,
            webapp_port=0,
            webapp_dist_dir=str(self.root / "missing_dist"),
        )
        pf_before = inspect_webapp_env_preflight(cfg_stale)
        self.assertEqual(pf_before["mode"], "tunnel")
        self.assertFalse(pf_before["dist_ready"])
        self.assertTrue(any("trycloudflare.com" in msg for msg in pf_before["issues"]))

        # Bloquear inyección de saltos de línea en .env
        with self.assertRaises(ValueError):
            upsert_env_vars_sync(env_file, {"WEBAPP_DUCKDNS_DOMAIN": "bad\nINJECT=1"})

        # Certificado real generado previamente para hydroapp.duckdns.org
        tls_dir = self.data_dir / "webapp_tls" / "certificates"
        cert_file = tls_dir / "hydroapp.duckdns.org.crt"
        key_file = tls_dir / "hydroapp.duckdns.org.key"
        _generate_self_signed_cert(cert_file, key_file, domain="hydroapp.duckdns.org", days=60)

        fake_tunnel = types.SimpleNamespace(stop=AsyncMock())
        fake_menu_app = types.SimpleNamespace(set_chat_menu_button=AsyncMock())
        secret_tok = "DUCK_LIVE_SECRET_ABC999"

        class _DuckResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n: int = -1) -> bytes:
                return b"OK"

        # Evitar conflicto con puerto /ls (30034) aunque cfg tuviera 30034 o 0
        cfg_stale.webapp_port = 30034
        self.assertEqual(resolve_isolated_webapp_port(cfg_stale), 30035)

        with patch("urllib.request.urlopen", return_value=_DuckResp()):
            res = asyncio.run(
                activate_duckdns_tls_runtime(
                    cfg_stale,
                    raw_domain="hydroapp",
                    token=secret_tok,
                    email="owner@example.com",
                    explicit_ip="198.51.100.10",
                    webapp_tunnel=fake_tunnel,
                    app=fake_menu_app,
                )
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["port"], 30035)
        self.assertEqual(res["direct_link_port"], 30034)
        self.assertEqual(res["webapp_url"], "https://hydroapp.duckdns.org:30035/webapp")
        self.assertEqual(res["token_masked"], mask_secret_preview(secret_tok))
        self.assertNotIn(secret_tok, str(res["token_masked"]))
        fake_tunnel.stop.assert_awaited_once()

        written_env = env_file.read_text(encoding="utf-8")
        self.assertIn("# Config Bot", written_env)
        self.assertIn("BOT_TOKEN=111222333:KEEP_ME_SAFE", written_env)
        self.assertIn("SERVER_PORT=30034", written_env)
        self.assertIn("WEBAPP_TLS_ENABLED=1", written_env)
        self.assertIn("WEBAPP_CLOUDFLARED_ENABLED=0", written_env)
        self.assertIn("WEBAPP_PORT=30035", written_env)
        self.assertIn("WEBAPP_DUCKDNS_DOMAIN=hydroapp.duckdns.org", written_env)
        self.assertIn("WEBAPP_URL=https://hydroapp.duckdns.org:30035/webapp", written_env)

        pf_after = inspect_webapp_env_preflight(cfg_stale)
        self.assertEqual(pf_after["mode"], "tls_direct")
        self.assertTrue(pf_after["cert_valid"])
        self.assertEqual(pf_after["duckdns_token_masked"], mask_secret_preview(secret_tok))

        # Desactivar debe dejar WEBAPP_TLS_ENABLED=0 y SERVER_PORT intacto
        asyncio.run(
            disable_duckdns_tls_runtime(
                cfg_stale,
                webapp_tls=res["webapp_tls"],
                webapp_api=res["webapp_api"],
            )
        )
        self.assertIn("WEBAPP_TLS_ENABLED=0", env_file.read_text(encoding="utf-8"))
        self.assertFalse(cfg_stale.webapp_tls_enabled)


if __name__ == "__main__":
    unittest.main()
