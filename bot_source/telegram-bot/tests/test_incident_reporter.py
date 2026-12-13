from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.server
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()


class _SqliteAsyncConn:
    """Adaptador async ligero sobre sqlite3 estándar para entornos de test sin aiosqlite."""

    def __init__(self, db_path: str) -> None:
        self._raw = sqlite3.connect(db_path)
        self._raw.row_factory = sqlite3.Row

    async def executescript(self, sql: str) -> None:
        self._raw.executescript(sql)

    def execute(self, sql: str, params=()):
        raw = self._raw

        class _Ctx:
            def __init__(self) -> None:
                self._cur = raw.execute(sql, params)

            @property
            def rowcount(self) -> int:
                return self._cur.rowcount

            def __await__(self):
                async def _ret():
                    return self

                return _ret().__await__()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a) -> None:
                self._cur.close()

            async def fetchone(self):
                return self._cur.fetchone()

            async def fetchall(self):
                return self._cur.fetchall()

        return _Ctx()

    async def commit(self) -> None:
        self._raw.commit()

    async def close(self) -> None:
        self._raw.close()


async def _connect_sqlite(db_path: str) -> _SqliteAsyncConn:
    return _SqliteAsyncConn(db_path)


if "aiosqlite" not in sys.modules:
    try:
        importlib.import_module("aiosqlite")
    except ImportError:
        asql = types.ModuleType("aiosqlite")
        asql.Connection = _SqliteAsyncConn
        asql.Row = sqlite3.Row
        asql.connect = _connect_sqlite
        sys.modules["aiosqlite"] = asql

import supervisor  # noqa: E402
from config import BotConfig  # noqa: E402
from core import database, uploader  # noqa: E402
from core.database import Database  # noqa: E402
from core.incident_reporter import (  # noqa: E402
    IncidentReporter,
    build_incident_fingerprint,
    contains_forbidden_code_or_exec,
    redact_secrets,
    redact_structure,
    validate_diagnostic_payload,
)
from core.self_healer import SelfHealingSupervisor  # noqa: E402
from core.uploader import DirectLinkStore  # noqa: E402


class _FakeBotClient:
    def __init__(self) -> None:
        self.sent: list[tuple[int | str, str]] = []

    async def send_message(self, chat_id: int | str, text: str, **_kwargs: object) -> None:
        self.sent.append((chat_id, text))


class _FakeHttpContent:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def read(self, limit: int = -1) -> bytes:
        return self._body if limit < 0 else self._body[:limit]


class _FakeHttpRequest:
    def __init__(
        self,
        *,
        headers: dict[str, str] | None = None,
        query: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> None:
        self.headers = headers or {}
        self.query = query or {}
        self.content = _FakeHttpContent(body)


def _fake_json_response(data: object, status: int = 200) -> SimpleNamespace:
    return SimpleNamespace(status=status, body=json.dumps(data, ensure_ascii=False), data=data)


def _make_config(tmp_path: Path, **overrides: object) -> BotConfig:
    data_dir = tmp_path / "data"
    work_dir = tmp_path / "temp_work"
    links_dir = tmp_path / "links"
    ws_dir = data_dir / "workspace"
    bin_dir = tmp_path / "bin"
    for d in (data_dir, work_dir, links_dir, ws_dir, bin_dir):
        d.mkdir(parents=True, exist_ok=True)
    cfg = BotConfig(
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
        bot_token="123456789:ABCDEFGHijklmnopQRSTUVwxyz123456",
        owner_id=999000111,
        base_dir=tmp_path,
        data_dir=data_dir,
        work_dir=work_dir,
        links_dir=links_dir,
        workspace_dir=ws_dir,
        bin_dir=bin_dir,
        db_path=data_dir / "bot.db",
        direct_link_enabled=True,
        direct_link_host="127.0.0.1",
        direct_link_port=0,
        agent_enabled=True,
        agent_api_enabled=True,
        agent_auth_secret="super-agent-secret-token",
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


class IncidentReporterTests(unittest.TestCase):
    def test_redacts_tokens_secrets_sessions_phones_and_emails(self) -> None:
        fake_session = "1BVtsOHQBu9z" + ("A" * 100) + "=="
        with patch.dict(
            os.environ,
            {
                "BOT_TOKEN": "987654321:XYZ_secret_bot_token_value_12345",
                "API_HASH": "fedcba9876543210fedcba9876543210",
                "AGENT_AUTH_SECRET": "agent_secret_xyz_999",
            },
            clear=False,
        ):
            raw = (
                "Fallo en conexión BOT_TOKEN=987654321:XYZ_secret_bot_token_value_12345 "
                "API_HASH=fedcba9876543210fedcba9876543210 "
                "proxy=socks5://usuario1:claveSuperSecreta@10.0.0.2:1080 "
                f"Authorization: Bearer agent_secret_xyz_999 "
                f"USER_SESSION_STRING={fake_session} "
                "telefono=+53 5555-1234 correo=admin@example.com"
            )
            cleaned = redact_secrets(raw)
            for sensitive in (
                "XYZ_secret_bot_token_value_12345",
                "fedcba9876543210fedcba9876543210",
                "claveSuperSecreta",
                "agent_secret_xyz_999",
                fake_session,
                "5555-1234",
                "admin@example.com",
            ):
                self.assertNotIn(sensitive, cleaned)
            self.assertIn("[REDACTED_", cleaned)

            nested = redact_structure(
                {
                    "module": "core.queue_manager",
                    "bot_token": "123456:abc",
                    "password": "my_password_123",
                    "nested": {"api_hash": "hashvalue", "msg": "Email: test@domain.org"},
                }
            )
            self.assertEqual(nested["module"], "core.queue_manager")
            self.assertEqual(nested["bot_token"], "[REDACTED_SECRET]")
            self.assertEqual(nested["password"], "[REDACTED_SECRET]")
            self.assertEqual(nested["nested"]["api_hash"], "[REDACTED_SECRET]")
            self.assertNotIn("test@domain.org", nested["nested"]["msg"])

    def test_fingerprint_stability_and_deduplication_with_rotating_log(self) -> None:
        fp1 = build_incident_fingerprint(
            "core.uploader",
            "RuntimeError",
            "Error en https://example.com/file?token=abcdef12345 job 991234 (id deadbeef99)",
            exit_code=1,
        )
        fp2 = build_incident_fingerprint(
            "core.uploader",
            "RuntimeError",
            "Error en https://example.com/file?token=zzzzzz99999 job 123456 (id 1122334455)",
            exit_code=1,
        )
        self.assertEqual(fp1, fp2)

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            reporter = IncidentReporter(
                data_dir=data_dir,
                base_dir=Path(tmp),
                enabled=True,
                webhook_url="http://127.0.0.1:9/unreachable",
                auth_secret="sec12345",
                timeout_sec=1.0,
                dedup_window_sec=60,
                log_max_mb=0.25,
            )
            with patch.object(reporter, "_post_webhook_sync", return_value=True) as mock_post:
                inc1 = reporter.report_incident(
                    source="bot",
                    module="core.uploader",
                    severity="error",
                    exception_type="RuntimeError",
                    summary="Falló job 1001 token=123456:ABCDEFGHIJKLMNOPQRSTUVWX",
                )
                reporter.flush(timeout_sec=1.0)
                inc2 = reporter.report_incident(
                    source="bot",
                    module="core.uploader",
                    severity="error",
                    exception_type="RuntimeError",
                    summary="Falló job 2002 token=123456:ABCDEFGHIJKLMNOPQRSTUVWX",
                )
                reporter.flush(timeout_sec=1.0)

            self.assertEqual(inc1["sent_status"], "queued")
            self.assertEqual(inc2["sent_status"], "dedup_skipped")
            self.assertEqual(inc2["repeat_count"], 2)
            self.assertEqual(mock_post.call_count, 1)

            log_file = data_dir / "incidents.log"
            self.assertTrue(log_file.is_file())
            log_text = log_file.read_text(encoding="utf-8")
            self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWX", log_text)

    def test_webhook_hmac_and_non_blocking_failure(self) -> None:
        received: list[tuple[dict[str, str], bytes]] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length)
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                received.append((hdrs, body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *_args: object) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            with tempfile.TemporaryDirectory() as tmp:
                reporter = IncidentReporter(
                    data_dir=Path(tmp) / "data",
                    base_dir=Path(tmp),
                    enabled=True,
                    webhook_url=f"http://127.0.0.1:{port}/webhook",
                    auth_secret="webhook-secret-42",
                    timeout_sec=2.0,
                )
                inc = reporter.report_incident(
                    source="supervisor",
                    module="core.queue_manager",
                    severity="critical",
                    exception_type="ZeroDivisionError",
                    summary="Crashed with API_HASH=abcdef1234567890",
                    exit_code=1,
                )
                reporter.flush(timeout_sec=2.0)

            self.assertEqual(len(received), 1)
            hdrs, body = received[0]
            expected_sig = "sha256=" + hmac.new(
                b"webhook-secret-42",
                body,
                hashlib.sha256,
            ).hexdigest()
            self.assertEqual(hdrs.get("x-hydrocompress-signature"), expected_sig)
            self.assertEqual(hdrs.get("authorization"), "Bearer webhook-secret-42")
            self.assertEqual(hdrs.get("x-hydrocompress-incident-id"), inc["incident_id"])
            decoded = json.loads(body.decode("utf-8"))
            self.assertNotIn("abcdef1234567890", decoded["summary"])
        finally:
            srv.shutdown()
            srv.server_close()

        # Unreachable endpoint must not crash caller
        with tempfile.TemporaryDirectory() as tmp:
            offline = IncidentReporter(
                data_dir=Path(tmp) / "data",
                base_dir=Path(tmp),
                enabled=True,
                webhook_url="http://127.0.0.1:9/dead",
                auth_secret="sec",
                timeout_sec=1.0,
            )
            inc_off = offline.report_incident(
                source="bot",
                module="bot",
                summary="Error offline",
            )
            self.assertEqual(inc_off["sent_status"], "queued")
            offline.flush(timeout_sec=1.5)

    def test_validate_diagnostic_payload_rejects_code_and_commands(self) -> None:
        self.assertTrue(contains_forbidden_code_or_exec("import os\nos.system('rm -rf /')"))
        self.assertTrue(contains_forbidden_code_or_exec("```python\nprint(1)\n```"))

        for bad in (
            {"root_cause": "test", "code": "print(1)"},
            {"root_cause": "test", "command": "ls -la"},
            {"root_cause": "test", "patch": "--- a/bot.py"},
            {"root_cause": "def hack():\n    pass", "recommended_fix": "ok"},
            {"root_cause": "ok", "recommended_fix": "Ejecutar eval('1+1')"},
            {"summary": "solo texto", "root_cause": "", "recommended_fix": "```bash\nid\n```"},
        ):
            ok, _norm, err = validate_diagnostic_payload(bad)
            self.assertFalse(ok, msg=f"Payload peligroso fue aceptado: {bad}")
            self.assertTrue(err)

        ok, norm, err = validate_diagnostic_payload(
            {
                "incident_id": "inc_20261210_abc123",
                "agent_name": "diag-agent",
                "severity": "HIGH",
                "affected_module": "core.host_extractors",
                "root_cause": "El API devolvió -9 (enlace expirado) BOT_TOKEN=123456:ABCDEFGHIJKLMNOPQRSTUVWX",
                "recommended_fix": "Clasificar código -9 como not_found sin reintentos.",
                "verification_steps": "Ejecutar unittest test_animeflv_and_fixes.py",
                "confidence": 0.92,
            }
        )
        self.assertTrue(ok, msg=err)
        self.assertEqual(norm["severity"], "high")
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWX", norm["root_cause"])
        self.assertTrue(norm["diagnostic_id"].startswith("diag_"))


class SupervisorTests(unittest.TestCase):
    def test_supervisor_preserves_exit_42_and_reports_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bot_py = tmp_path / "bot.py"
            bot_py.write_text("# dummy\n", encoding="utf-8")
            data_dir = tmp_path / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            bot_log = data_dir / "bot.log"
            bot_log.write_text(
                "2026-12-10 01:00:00 | ERROR | hydrocompress.queue | Fallo BOT_TOKEN=123456:ABCDEFGHIJKLMNOPQRSTUVWX\n"
                "Traceback (most recent call last):\n"
                '  File "bot.py", line 10, in <module>\n'
                "RuntimeError: boom\n",
                encoding="utf-8",
            )
            crash_marker = data_dir / "last_crash.json"

            exit_codes = iter([42, 1, 0])

            class _FakeProc:
                def __init__(self, rc: int) -> None:
                    self._rc = rc

                def wait(self) -> int:
                    return self._rc

                def poll(self) -> int:
                    return self._rc

                def send_signal(self, _sig: int) -> None:
                    return None

                def terminate(self) -> None:
                    return None

            spawned: list[list[str]] = []

            def _fake_popen(cmd: list[str], **_kwargs: object) -> _FakeProc:
                spawned.append(cmd)
                return _FakeProc(next(exit_codes))

            reports: list[dict[str, object]] = []

            class _StubReporter:
                @classmethod
                def from_env(cls, **_kw: object) -> _StubReporter:
                    return cls()

                def report_incident(self, **kw: object) -> dict[str, object]:
                    reports.append(dict(kw))
                    return {"incident_id": "inc_sup_test_01"}

                def flush(self, **_kw: object) -> None:
                    return None

            with (
                patch.object(supervisor, "_BASE_DIR", tmp_path),
                patch.object(supervisor, "_DATA_DIR", data_dir),
                patch.object(supervisor, "_BOT_LOG", bot_log),
                patch.object(supervisor, "_CRASH_MARKER", crash_marker),
                patch.object(supervisor, "_stop_requested", False),
                patch.object(supervisor, "BASE_BACKOFF_SEC", 0.01),
                patch.object(supervisor, "IncidentReporter", _StubReporter),
                patch.object(supervisor.subprocess, "Popen", side_effect=_fake_popen),
                patch.object(supervisor.signal, "signal"),
                patch.object(supervisor.time, "sleep"),
            ):
                rc = supervisor.run_supervisor()

            self.assertEqual(rc, 0)
            self.assertEqual(len(spawned), 3)
            # Only exit_code=1 must trigger crash report (42 and 0 do not)
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["exit_code"], 1)
            self.assertEqual(reports[0]["exception_type"], "RuntimeError")
            self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWX", str(reports[0]["summary"]))
            self.assertTrue(crash_marker.is_file())
            marker_json = json.loads(crash_marker.read_text(encoding="utf-8"))
            self.assertEqual(marker_json["incident_id"], "inc_sup_test_01")
            self.assertEqual(marker_json["exit_code"], 1)


class AgentDatabaseAndHttpApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_database_and_self_healer_handle_agent_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            db = Database(cfg.db_path)
            with patch.object(database.aiosqlite, "connect", side_effect=_connect_sqlite, create=True):
                await db.init(cfg.owner_id, "private", 1, 2, "split")
            try:
                fake_client = _FakeBotClient()
                queue_mgr = SimpleNamespace(_running=False)
                direct_store = DirectLinkStore(cfg)
                user_session = SimpleNamespace(is_connected=False, login_in_progress=False)
                healer = SelfHealingSupervisor(
                    client=fake_client,  # type: ignore[arg-type]
                    config=cfg,
                    db=db,
                    queue_mgr=queue_mgr,  # type: ignore[arg-type]
                    direct_store=direct_store,
                    user_session=user_session,  # type: ignore[arg-type]
                )

                inc = healer.report_incident(
                    source="bot",
                    module="core.uploader",
                    severity="error",
                    exception_type="HostLinkError",
                    summary="Transfer.it devolvió código -9",
                )
                await asyncio.sleep(0.05)

                # Reject dangerous diagnostic
                bad_ok, _bad_diag, bad_err = await healer.handle_agent_diagnostic(
                    {"incident_id": inc["incident_id"], "command": "whoami"}
                )
                self.assertFalse(bad_ok)
                self.assertIn("prohibido", bad_err.lower())
                self.assertEqual(len(fake_client.sent), 0)

                # Accept valid diagnostic -> saved in SQLite & notifies owner
                ok, diag, err = await healer.handle_agent_diagnostic(
                    {
                        "incident_id": inc["incident_id"],
                        "agent_name": "ai-doctor",
                        "severity": "high",
                        "affected_module": "core.host_extractors",
                        "root_cause": "Enlace Transfer.it expirado en nodo remoto.",
                        "recommended_fix": "Saltar URL rota y continuar con siguiente servidor.",
                        "confidence": 0.95,
                    }
                )
                self.assertTrue(ok, msg=err)
                self.assertEqual(len(fake_client.sent), 1)
                self.assertEqual(fake_client.sent[0][0], cfg.owner_id)
                self.assertIn(diag["diagnostic_id"], fake_client.sent[0][1])

                stored_incs = await db.list_agent_incidents(limit=5)
                stored_diags = await db.list_agent_diagnostics(limit=5, incident_id=inc["incident_id"])
                self.assertEqual(len(stored_incs), 1)
                self.assertEqual(stored_incs[0].incident_id, inc["incident_id"])
                self.assertEqual(len(stored_diags), 1)
                self.assertEqual(stored_diags[0].agent_name, "ai-doctor")
            finally:
                await db.close()

    async def test_direct_link_store_agent_endpoints_auth_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            db = Database(cfg.db_path)
            with patch.object(database.aiosqlite, "connect", side_effect=_connect_sqlite, create=True):
                await db.init(cfg.owner_id, "private", 1, 2, "split")
            try:
                fake_client = _FakeBotClient()
                queue_mgr = SimpleNamespace(_running=False)
                store = DirectLinkStore(cfg)
                user_session = SimpleNamespace(is_connected=False, login_in_progress=False)
                healer = SelfHealingSupervisor(
                    client=fake_client,  # type: ignore[arg-type]
                    config=cfg,
                    db=db,
                    queue_mgr=queue_mgr,  # type: ignore[arg-type]
                    direct_store=store,
                    user_session=user_session,  # type: ignore[arg-type]
                )
                (cfg.data_dir / "bot.log").write_text(
                    "2026-12-10 01:00:00 | ERROR | test | Fail BOT_TOKEN=123456:ABCDEFGHIJKLMNOPQRSTUVWX\n",
                    encoding="utf-8",
                )
                await db.record_agent_incident(
                    {
                        "incident_id": "inc_api_001",
                        "fingerprint": "fp01",
                        "severity": "error",
                        "source": "bot",
                        "module": "core.queue_manager",
                        "exception_type": "RuntimeError",
                        "summary": "Fallo con password=secret999",
                    }
                )

                store.set_agent_callbacks(
                    db=db,
                    status_provider=lambda: {"bot": "running", "active_jobs": 0},
                    diagnostic_handler=healer.handle_agent_diagnostic,
                )

                with patch.object(uploader.web, "json_response", side_effect=_fake_json_response, create=True):
                    # 1. Missing/bad auth -> 401
                    r_noauth = await store._handle_agent_status(_FakeHttpRequest())  # type: ignore[arg-type]
                    self.assertEqual(r_noauth.status, 401)
                    r_badauth = await store._handle_agent_status(
                        _FakeHttpRequest(headers={"Authorization": "Bearer wrong-token"})  # type: ignore[arg-type]
                    )
                    self.assertEqual(r_badauth.status, 401)

                    auth_hdr = {"Authorization": f"Bearer {cfg.agent_auth_secret}"}

                    # 2. Valid GET /agent/status
                    r_st = await store._handle_agent_status(
                        _FakeHttpRequest(headers=auth_hdr)  # type: ignore[arg-type]
                    )
                    self.assertEqual(r_st.status, 200)
                    self.assertEqual(r_st.data["status"], "ok")
                    self.assertEqual(r_st.data["bot"], "running")

                    # 3. Valid GET /agent/incidents
                    r_inc = await store._handle_agent_incidents(
                        _FakeHttpRequest(headers=auth_hdr, query={"limit": "10"})  # type: ignore[arg-type]
                    )
                    self.assertEqual(r_inc.status, 200)
                    self.assertEqual(len(r_inc.data["incidents"]), 1)
                    self.assertEqual(r_inc.data["incidents"][0]["incident_id"], "inc_api_001")

                    # 4. Valid GET /agent/logs -> redacted
                    r_log = await store._handle_agent_logs(
                        _FakeHttpRequest(
                            headers=auth_hdr,
                            query={"lines": "20", "errors_only": "1"},
                        )  # type: ignore[arg-type]
                    )
                    self.assertEqual(r_log.status, 200)
                    self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWX", r_log.data["content"])
                    self.assertIn("[REDACTED_", r_log.data["content"])

                    # 5. POST /agent/diagnostics rejects dangerous payload (400)
                    r_bad_diag = await store._handle_agent_diagnostics(
                        _FakeHttpRequest(
                            headers=auth_hdr,
                            body=json.dumps({"incident_id": "inc_api_001", "python_code": "print(1)"}).encode("utf-8"),
                        )  # type: ignore[arg-type]
                    )
                    self.assertEqual(r_bad_diag.status, 400)

                    # 6. POST /agent/diagnostics accepts valid diagnostic (200)
                    r_ok_diag = await store._handle_agent_diagnostics(
                        _FakeHttpRequest(
                            headers=auth_hdr,
                            body=json.dumps(
                                {
                                    "incident_id": "inc_api_001",
                                    "agent_name": "remote-diag",
                                    "severity": "medium",
                                    "root_cause": "Enlace caído 404",
                                    "recommended_fix": "Usar servidor alternativo",
                                }
                            ).encode("utf-8"),
                        )  # type: ignore[arg-type]
                    )
                    self.assertEqual(r_ok_diag.status, 200)
                    self.assertEqual(r_ok_diag.data["status"], "accepted")
                    self.assertEqual(r_ok_diag.data["incident_id"], "inc_api_001")

                    # 7. Disabled API fails closed (403)
                    cfg.agent_api_enabled = False
                    r_dis = await store._handle_agent_status(
                        _FakeHttpRequest(headers=auth_hdr)  # type: ignore[arg-type]
                    )
                    self.assertEqual(r_dis.status, 403)
            finally:
                await db.close()


if __name__ == "__main__":
    unittest.main()
