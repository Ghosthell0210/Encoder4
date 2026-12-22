"""Pruebas obligatorias para la Fase 2 (autenticación initData, API solo lectura, SSE y compatibilidad HTTP)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from urllib.parse import urlencode

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_aiohttp_stub_if_missing() -> bool:
    """Usa aiohttp real si está instalado; si no, crea un stub mínimo para ejercitar los handlers reales."""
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
            self.prepared = False
            self.eof = False
            self.chunks: list[bytes] = []

        async def prepare(self, _request: object) -> "_StreamResponse":
            self.prepared = True
            return self

        async def write(self, data: bytes) -> None:
            self.chunks.append(bytes(data))

        async def write_eof(self) -> None:
            self.eof = True

        @property
        def body_text(self) -> str:
            return b"".join(self.chunks).decode("utf-8", errors="replace")

    class _FileResponse(_Response):
        def __init__(self, path: Path, headers: dict[str, str] | None = None) -> None:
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

    class _CursorCtx:
        def __init__(self, cur: sqlite3.Cursor) -> None:
            self._cur = cur

        async def __aenter__(self) -> "_CursorCtx":
            return self

        async def __aexit__(self, *_a: object) -> None:
            self._cur.close()

        @property
        def rowcount(self) -> int:
            return self._cur.rowcount

        async def fetchone(self):
            return self._cur.fetchone()

        async def fetchall(self):
            return self._cur.fetchall()

        def __await__(self):
            async def _ret():
                return self

            return _ret().__await__()

    class _Conn:
        def __init__(self, raw: sqlite3.Connection) -> None:
            self._raw = raw

        @property
        def row_factory(self):
            return self._raw.row_factory

        @row_factory.setter
        def row_factory(self, val):
            self._raw.row_factory = val

        def execute(self, sql: str, params=()):
            return _CursorCtx(self._raw.execute(sql, params))

        async def executescript(self, sql: str) -> None:
            self._raw.executescript(sql)

        async def commit(self) -> None:
            self._raw.commit()

        async def close(self) -> None:
            self._raw.close()

    async def _connect(path: str, **_kw: object) -> _Conn:
        return _Conn(sqlite3.connect(path))

    mod.Connection = _Conn  # type: ignore[attr-defined]
    mod.connect = _connect  # type: ignore[attr-defined]
    sys.modules["aiosqlite"] = mod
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
HAS_REAL_AIOSQLITE = _ensure_aiosqlite_stub_if_missing()
HAS_REAL_PSUTIL = _ensure_psutil_stub_if_missing()
HAS_REAL_DOTENV = _ensure_dotenv_stub_if_missing()
HAS_REAL_HYDROGRAM = _ensure_hydrogram_stub_if_missing()

from aiohttp import web  # noqa: E402
from config import BotConfig, normalize_webapp_url  # noqa: E402
from core.database import Database  # noqa: E402
from core.direct_link_store import DirectLinkStore  # noqa: E402
from core.webapp_api import WebAppAPI  # noqa: E402
from core.webapp_auth import (  # noqa: E402
    WebAppAuthError,
    authenticate_webapp_init_data,
    verify_telegram_init_data,
)

TEST_BOT_TOKEN = "123456789:TEST_TOKEN_FOR_UNIT_TESTS_ONLY_XYZ"
OWNER_ID = 10001
AUTH_USER_ID = 20002
DENIED_USER_ID = 30003


def _sign_init_data(user: dict[str, object], *, bot_token: str = TEST_BOT_TOKEN, auth_date: int | None = None, extra: dict[str, str] | None = None) -> str:
    fields: dict[str, str] = {
        "auth_date": str(int(time.time()) if auth_date is None else int(auth_date)),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps(user, separators=(",", ":"), ensure_ascii=False),
    }
    if extra:
        fields.update(extra)
    data_check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields.keys()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret_key, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    fields["hash"] = sig
    return urlencode(fields)


def _fake_request(
    *,
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    match_info: dict[str, str] | None = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        headers=dict(headers or {}),
        query=dict(query or {}),
        match_info=dict(match_info or {}),
    )


def _parse_json(resp: object) -> dict[str, object]:
    return json.loads(resp.text)  # type: ignore[attr-defined]


class _FakeJob:
    def __init__(self, job_id: str, user_id: int, filename: str, stage: str, action_kind: str = "compress") -> None:
        self.job_id = job_id
        self.user_id = user_id
        self.user_label = f"user_{user_id}"
        self.filename = filename
        self.stage = stage
        self.action_kind = action_kind
        self.expected_size = 2048
        self.created_at = time.time() - 12
        self.batch_id = ""
        self.ffmpeg_pid = 4321 if job_id == "j_owner" else None


class _FakeQueue:
    concurrency_limit = 2

    def __init__(self, active: list[_FakeJob], pending: list[_FakeJob]) -> None:
        self._active = active
        self._pending = pending

    def get_queue_snapshot(self):
        return list(self._active), list(self._pending)

    def active_job_pids(self):
        return {j.job_id: j.ffmpeg_pid for j in self._active if j.ffmpeg_pid}

    def threads_per_job(self) -> int:
        return 3


class TestWebAppAuth(unittest.TestCase):
    def test_normalize_webapp_url_strict_https(self) -> None:
        self.assertEqual(normalize_webapp_url("https://bot.example.com/webapp/"), "https://bot.example.com/webapp")
        self.assertEqual(normalize_webapp_url(""), "")
        with self.assertRaises(ValueError):
            normalize_webapp_url("http://bot.example.com/webapp")
        with self.assertRaises(ValueError):
            normalize_webapp_url("https://user:pass@bot.example.com/webapp")
        with self.assertRaises(ValueError):
            normalize_webapp_url("https://bot.example.com/web app")

    def test_valid_signature_and_bad_or_tampered_or_expired(self) -> None:
        now = int(time.time())
        user = {"id": OWNER_ID, "username": "owner_u", "first_name": "Admin"}
        valid = _sign_init_data(user, auth_date=now)
        res = verify_telegram_init_data(valid, TEST_BOT_TOKEN, max_age_sec=300, now_ts=now)
        self.assertEqual(res["user"]["id"], OWNER_ID)

        # Firma incorrecta (otro token)
        wrong_sig = _sign_init_data(user, bot_token="999:OTHER_TOKEN", auth_date=now)
        with self.assertRaises(WebAppAuthError) as ctx1:
            verify_telegram_init_data(wrong_sig, TEST_BOT_TOKEN, max_age_sec=300, now_ts=now)
        self.assertEqual(ctx1.exception.code, "invalid_signature")

        # Datos manipulados (cambiar user id manteniendo el hash original)
        tampered = valid.replace(str(OWNER_ID), str(DENIED_USER_ID))
        with self.assertRaises(WebAppAuthError) as ctx2:
            verify_telegram_init_data(tampered, TEST_BOT_TOKEN, max_age_sec=300, now_ts=now)
        self.assertEqual(ctx2.exception.code, "invalid_signature")

        # Parámetro duplicado
        dup = valid + "&auth_date=" + str(now)
        with self.assertRaises(WebAppAuthError) as ctx3:
            verify_telegram_init_data(dup, TEST_BOT_TOKEN, max_age_sec=300, now_ts=now)
        self.assertEqual(ctx3.exception.code, "duplicate_or_empty_field")

        # auth_date caducado
        expired = _sign_init_data(user, auth_date=now - 500)
        with self.assertRaises(WebAppAuthError) as ctx4:
            verify_telegram_init_data(expired, TEST_BOT_TOKEN, max_age_sec=300, now_ts=now)
        self.assertEqual(ctx4.exception.code, "init_data_expired")

        # auth_date en el futuro
        future = _sign_init_data(user, auth_date=now + 600)
        with self.assertRaises(WebAppAuthError) as ctx5:
            verify_telegram_init_data(future, TEST_BOT_TOKEN, max_age_sec=300, now_ts=now)
        self.assertEqual(ctx5.exception.code, "auth_date_in_future")


class TestWebAppApiAndSSE(unittest.TestCase):
    def _run_with_env(self, coro):
        return asyncio.run(coro)

    def _build_env(self, tmp_path: Path, *, webapp_enabled: bool = True):
        data_dir = tmp_path / "data"
        ws_dir = data_dir / "workspace"
        work_dir = tmp_path / "work"
        links_dir = tmp_path / "links"
        for d in (data_dir, ws_dir, work_dir, links_dir):
            d.mkdir(parents=True, exist_ok=True)
        cfg = BotConfig(
            api_id=1234,
            api_hash="HASH_TEST_VALUE",
            bot_token=TEST_BOT_TOKEN,
            owner_id=OWNER_ID,
            base_dir=BOT_ROOT,
            data_dir=data_dir,
            workspace_dir=ws_dir,
            work_dir=work_dir,
            links_dir=links_dir,
            db_path=data_dir / "bot.db",
            agent_api_enabled=True,
            agent_auth_secret="AGENT_SECRET_TEST",
            webapp_enabled=webapp_enabled,
            webapp_url="https://bot.example.com/webapp",
            webapp_initdata_max_age=3600,
        )
        return cfg

    def test_end_to_end_read_endpoints_rbac_traversal_secrets_and_sse(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                cfg = self._build_env(tmp_path, webapp_enabled=True)
                db = Database(cfg.db_path)
                await db.init(
                    owner_id=OWNER_ID,
                    default_access_mode="private",
                    default_concurrent_jobs=2,
                    default_max_threads=4,
                    default_uploader="split",
                )
                await db.add_user(AUTH_USER_ID, added_by=OWNER_ID, username="autorizado")
                await db.set_setting("user_session_string", "SUPER_SECRET_SESSION")
                await db.set_setting("web_proxy_pool", "http://u:p@proxy.secret:8080")
                await db.set_setting("access_mode", "private")
                await db.set_user_futbol_rtmp(OWNER_ID, "rtmp://secret.stream/live", "RTMP_SECRET_KEY_123")
                await db.record_processed_item(
                    item_key="k1",
                    title="Episodio Demo",
                    source_url="https://host.example/video.mp4?token=SECRET_Q_TOKEN",
                    file_size=12345,
                    action_kind="leech",
                    category="anime",
                    dest_kind="tg",
                    source_site="demo",
                    delivery_url="https://bot.example.com/dl/tok123/file.mp4?sig=HIDE_ME",
                )

                # Logs con secreto embebido
                (cfg.data_dir / "bot.log").write_text(
                    f"INFO bot ready\nERROR leaked {TEST_BOT_TOKEN} in line\n",
                    encoding="utf-8",
                )
                # Workspace con archivo válido, subcarpeta y secreto fuera de ws
                secret_outside = tmp_path / "secret.txt"
                secret_outside.write_text("TOP_SECRET", encoding="utf-8")
                (cfg.workspace_dir / "clip.mp4").write_bytes(b"v" * 256)
                sub = cfg.workspace_dir / "Series"
                sub.mkdir()
                (sub / "ep1.mkv").write_bytes(b"e" * 512)
                link_escape = cfg.workspace_dir / "escape_link.txt"
                try:
                    os.symlink(secret_outside, link_escape)
                except OSError:
                    pass

                active_jobs = [
                    _FakeJob("j_owner", OWNER_ID, "owner_vid.mkv", "Comprimiendo H.265"),
                    _FakeJob("j_auth", AUTH_USER_ID, "auth_vid.mp4", "Descargando HLS"),
                ]
                pending_jobs = [_FakeJob("j_pend", AUTH_USER_ID, "pend.mp4", "En cola")]
                queue_mgr = _FakeQueue(active_jobs, pending_jobs)
                direct_store = DirectLinkStore(cfg)

                class _FakeAuditor:
                    async def run_full_audit(self, trigger: str = "webapp"):
                        return types.SimpleNamespace(
                            ok_count=3,
                            warn_count=0,
                            fail_count=0,
                            duration_ms=12,
                            checks=[types.SimpleNamespace(name="syntax", status="ok", detail="ok", duration_ms=5)],
                        )

                api = WebAppAPI(
                    cfg,
                    db=db,
                    queue_mgr=queue_mgr,
                    direct_store=direct_store,
                    module_auditor=_FakeAuditor(),
                    self_healer=types.SimpleNamespace(stats=types.SimpleNamespace(started_at=time.time() - 60)),
                    user_session=types.SimpleNamespace(status_label=lambda: "Inactiva"),
                    max_sse_clients=1,
                    sse_interval_sec=0.2,
                )

                owner_hdr = {
                    "X-Telegram-Init-Data": _sign_init_data({"id": OWNER_ID, "username": "owner_u", "first_name": "Boss"}),
                    "Origin": "https://bot.example.com",
                }
                auth_hdr = {
                    "Authorization": "tma " + _sign_init_data({"id": AUTH_USER_ID, "username": "autorizado", "first_name": "Ana"}),
                }
                denied_hdr = {
                    "X-Telegram-Init-Data": _sign_init_data({"id": DENIED_USER_ID, "username": "intruder", "first_name": "No"}),
                }

                # 5. Usuario no autorizado -> 403
                for handler in (
                    api.handle_me,
                    api.handle_overview,
                    api.handle_operations,
                    api.handle_history,
                    api.handle_fs_list,
                    api.handle_events,
                ):
                    r_den = await handler(_fake_request(headers=denied_hdr))
                    self.assertEqual(r_den.status, 403)

                # Sin initData -> 401
                r_noauth = await api.handle_me(_fake_request(headers={}))
                self.assertEqual(r_noauth.status, 401)

                # 6. Owner en /me, /overview y /operations
                r_owner_me = await api.handle_me(_fake_request(headers=owner_hdr))
                self.assertEqual(r_owner_me.status, 200)
                self.assertEqual(r_owner_me.headers.get("Cache-Control"), "no-store")
                self.assertEqual(r_owner_me.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(r_owner_me.headers.get("Access-Control-Allow-Origin"), "https://bot.example.com")
                d_owner_me = _parse_json(r_owner_me)
                self.assertEqual(d_owner_me["user"]["role"], "owner")

                r_owner_ov = await api.handle_overview(_fake_request(headers=owner_hdr))
                d_owner_ov = _parse_json(r_owner_ov)
                self.assertEqual(d_owner_ov["queue"]["active"], 2)
                self.assertIsInstance(d_owner_ov["resources"], dict)
                self.assertIn("cpu_pct", d_owner_ov["resources"])

                r_owner_ops = await api.handle_operations(_fake_request(headers=owner_hdr))
                d_owner_ops = _parse_json(r_owner_ops)
                self.assertEqual(d_owner_ops["counts"]["active"], 2)
                # No se inventan porcentajes
                self.assertIsNone(d_owner_ops["active"][0]["progress_pct"])
                self.assertEqual(d_owner_ops["active"][0]["stage"], "Comprimiendo H.265")

                # 7. Usuario autorizado: ve solo sus operaciones y no ve recursos privados del host
                r_auth_me = await api.handle_me(_fake_request(headers=auth_hdr))
                self.assertEqual(r_auth_me.status, 200)
                self.assertNotEqual(r_auth_me.headers.get("Access-Control-Allow-Origin"), "*")
                self.assertEqual(_parse_json(r_auth_me)["user"]["role"], "authorized")

                r_auth_ov = await api.handle_overview(_fake_request(headers=auth_hdr))
                d_auth_ov = _parse_json(r_auth_ov)
                self.assertEqual(d_auth_ov["queue"]["active"], 1)
                self.assertNotIn("resources", d_auth_ov)

                r_auth_ops = await api.handle_operations(_fake_request(headers=auth_hdr))
                d_auth_ops = _parse_json(r_auth_ops)
                self.assertEqual(d_auth_ops["counts"]["active"], 1)
                self.assertEqual(d_auth_ops["active"][0]["job_id"], "j_auth")

                # 10. Privacidad del historial: solo owner (403 para authorized/denied, 401 sin auth)
                r_hist_auth = await api.handle_history(_fake_request(headers=auth_hdr, query={"limit": "10"}))
                self.assertEqual(r_hist_auth.status, 403)
                r_hist_den = await api.handle_history(_fake_request(headers=denied_hdr, query={"limit": "10"}))
                self.assertEqual(r_hist_den.status, 403)
                r_hist_unauth = await api.handle_history(_fake_request(headers={}, query={"limit": "10"}))
                self.assertEqual(r_hist_unauth.status, 401)
                self.assertNotIn("history:read", _parse_json(r_auth_me)["user"]["permissions"])
                self.assertIn("history:read", d_owner_me["user"]["permissions"])

                # Owner sí puede consultar historial, sin query params (?token=... / ?sig=...)
                r_hist_owner = await api.handle_history(_fake_request(headers=owner_hdr, query={"limit": "10"}))
                self.assertEqual(r_hist_owner.status, 200)
                hist_txt = r_hist_owner.text
                self.assertNotIn("SECRET_Q_TOKEN", hist_txt)
                self.assertNotIn("HIDE_ME", hist_txt)
                # /overview del usuario autorizado no filtra filas de processed_history
                self.assertNotIn("SECRET_Q_TOKEN", r_auth_ov.text)
                self.assertNotIn("HIDE_ME", r_auth_ov.text)

                # 9. /fs/list válido y bloqueo estricto de path traversal
                r_fs_ok = await api.handle_fs_list(_fake_request(headers=auth_hdr, query={"path": "Series", "filter": "video"}))
                self.assertEqual(r_fs_ok.status, 200)
                d_fs_ok = _parse_json(r_fs_ok)
                self.assertEqual([e["name"] for e in d_fs_ok["entries"]], ["ep1.mkv"])

                for bad_path in ("../secret.txt", "Series/../../secret.txt", "/etc/passwd", "a\\b", "Series\x00x"):
                    r_bad = await api.handle_fs_list(_fake_request(headers=auth_hdr, query={"path": bad_path}))
                    self.assertEqual(r_bad.status, 403, f"Debió bloquear {bad_path!r}")

                # 8. Endpoints administrativos bloqueados para authorized y permitidos para owner
                for adm_handler in (
                    api.handle_admin_logs,
                    api.handle_admin_incidents,
                    api.handle_admin_audit,
                    api.handle_admin_settings,
                    api.handle_admin_users,
                ):
                    r_forb = await adm_handler(_fake_request(headers=auth_hdr))
                    self.assertEqual(r_forb.status, 403)
                    r_unauth = await adm_handler(_fake_request(headers={}))
                    self.assertEqual(r_unauth.status, 401)

                # 10. Filtrado estricto de secretos en admin endpoints
                r_logs = await api.handle_admin_logs(_fake_request(headers=owner_hdr, query={"file": "../../etc/passwd"}))
                self.assertEqual(r_logs.status, 200)
                self.assertEqual(_parse_json(r_logs)["file"], "bot.log")
                self.assertNotIn(TEST_BOT_TOKEN, r_logs.text)

                r_inc = await api.handle_admin_incidents(_fake_request(headers=owner_hdr))
                self.assertEqual(r_inc.status, 200)

                r_aud = await api.handle_admin_audit(_fake_request(headers=owner_hdr))
                self.assertEqual(r_aud.status, 200)
                self.assertEqual(_parse_json(r_aud)["overall"], "ok")

                r_set = await api.handle_admin_settings(_fake_request(headers=owner_hdr))
                self.assertEqual(r_set.status, 200)
                d_set = _parse_json(r_set)
                self.assertNotIn("SUPER_SECRET_SESSION", r_set.text)
                self.assertNotIn("proxy.secret", r_set.text)
                self.assertNotIn("HASH_TEST_VALUE", r_set.text)
                self.assertEqual(d_set["settings"].get("access_mode"), "private")
                self.assertGreaterEqual(d_set["omitted_sensitive_count"], 2)

                r_usr = await api.handle_admin_users(_fake_request(headers=owner_hdr))
                self.assertEqual(r_usr.status, 200)
                self.assertNotIn("RTMP_SECRET_KEY_123", r_usr.text)
                self.assertNotIn("secret.stream", r_usr.text)

                # 12. SSE: ready + retry + snapshot + limpieza de contador + límite de concurrencia
                r_sse = await api.handle_events(_fake_request(headers=owner_hdr, query={"once": "1"}))
                self.assertEqual(r_sse.status, 200)
                self.assertIn("text/event-stream", r_sse.headers.get("Content-Type", ""))
                sse_body = r_sse.body_text
                self.assertIn("retry: 3000", sse_body)
                self.assertIn("event: ready", sse_body)
                self.assertIn("event: snapshot", sse_body)
                self.assertEqual(api.active_sse_clients, 0)

                api._active_sse_clients = 1
                r_sse_429 = await api.handle_events(_fake_request(headers=owner_hdr))
                self.assertEqual(r_sse_429.status, 429)
                api._active_sse_clients = 0

                # 13. Compatibilidad de rutas existentes (/health, /dl/, /agent/*) con WebApp activada y desactivada
                direct_store.set_webapp_api(api)
                await direct_store.start()
                routes_on = {(m, p) for m, p, _ in direct_store._runner.app.router.routes}
                for expected in (
                    ("GET", "/health"),
                    ("GET", "/dl/{token}/{filename}"),
                    ("GET", "/agent/status"),
                    ("GET", "/agent/incidents"),
                    ("GET", "/agent/logs"),
                    ("POST", "/agent/diagnostics"),
                    ("GET", "/webapp/api/me"),
                    ("GET", "/webapp/api/overview"),
                    ("GET", "/webapp/api/operations"),
                    ("GET", "/webapp/api/history"),
                    ("GET", "/webapp/api/fs/list"),
                    ("GET", "/webapp/api/admin/logs"),
                    ("GET", "/webapp/api/admin/incidents"),
                    ("GET", "/webapp/api/admin/audit"),
                    ("GET", "/webapp/api/admin/settings"),
                    ("GET", "/webapp/api/admin/users"),
                    ("GET", "/webapp/api/events"),
                ):
                    self.assertIn(expected, routes_on)
                await direct_store.stop()

                cfg_off = self._build_env(tmp_path, webapp_enabled=False)
                ds_off = DirectLinkStore(cfg_off)
                ds_off.set_webapp_api(WebAppAPI(cfg_off, db=db))
                await ds_off.start()
                routes_off = {(m, p) for m, p, _ in ds_off._runner.app.router.routes}
                self.assertIn(("GET", "/health"), routes_off)
                self.assertIn(("GET", "/dl/{token}/{filename}"), routes_off)
                self.assertNotIn(("GET", "/webapp/api/me"), routes_off)
                await ds_off.stop()

                await db.close()

        self._run_with_env(_run())


if __name__ == "__main__":
    unittest.main()
