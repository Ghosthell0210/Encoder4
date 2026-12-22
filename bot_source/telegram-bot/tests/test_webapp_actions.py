"""Pruebas integrales para la Fase 4 (acciones y control operativo de la Telegram Mini App)."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_aiohttp_stub_if_missing() -> bool:
    """Usa aiohttp real si está instalado; si no, crea un stub mínimo con soporte de add_route/content.read."""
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

import hashlib  # noqa: E402
import hmac  # noqa: E402
from urllib.parse import urlencode  # noqa: E402

from config import BotConfig  # noqa: E402
from core.database import Database  # noqa: E402
from core.direct_link_store import DirectLinkStore  # noqa: E402
from core.webapp_api import WebAppAPI  # noqa: E402

TEST_BOT_TOKEN = "987654321:TEST_TOKEN_PHASE4_ONLY_ABC"
OWNER_ID = 10001
AUTH_USER_ID = 20002
OTHER_USER_ID = 20003
DENIED_USER_ID = 30003


def _sign_init_data(user: dict[str, object], *, bot_token: str = TEST_BOT_TOKEN, auth_date: int | None = None) -> str:
    fields: dict[str, str] = {
        "auth_date": str(int(time.time()) if auth_date is None else int(auth_date)),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps(user, separators=(",", ":"), ensure_ascii=False),
    }
    data_check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields.keys()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(fields)


class _FakeContent:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            return self._data
        return self._data[:n]


def _req(
    *,
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    match_info: dict[str, str] | None = None,
    json_body: object | None = None,
    raw_body: bytes | None = None,
) -> types.SimpleNamespace:
    if raw_body is not None:
        payload = raw_body
    elif json_body is not None:
        payload = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
    else:
        payload = b""
    return types.SimpleNamespace(
        headers=dict(headers or {}),
        query=dict(query or {}),
        match_info=dict(match_info or {}),
        content=_FakeContent(payload),
    )


def _json(resp: object) -> dict[str, object]:
    return json.loads(resp.text)  # type: ignore[attr-defined]


class _FakeJob:
    def __init__(self, job_id: str, user_id: int, filename: str, stage: str = "Descargando") -> None:
        self.job_id = job_id
        self.user_id = user_id
        self.user_label = f"u_{user_id}"
        self.filename = filename
        self.stage = stage
        self.action_kind = "compress"
        self.expected_size = 1024
        self.created_at = time.time() - 5
        self.batch_id = ""
        self.ffmpeg_pid = None


class _FakeQueue:
    concurrency_limit = 2

    def __init__(self, active: list[_FakeJob], pending: list[_FakeJob]) -> None:
        self._active = list(active)
        self._pending = list(pending)
        self.cancelled_ids: list[str] = []
        self.cancel_user_calls: list[int] = []
        self.cancel_all_calls = 0

    def get_queue_snapshot(self):
        return list(self._active), list(self._pending)

    def active_job_pids(self):
        return {}

    def threads_per_job(self) -> int:
        return 2

    def set_concurrency_limit(self, val: int) -> None:
        self.concurrency_limit = int(val)

    def cancel_job(self, job_id: str) -> bool:
        self.cancelled_ids.append(job_id)
        for lst in (self._active, self._pending):
            for idx, job in enumerate(lst):
                if job.job_id == job_id:
                    lst.pop(idx)
                    return True
        return False

    async def cancel_user_jobs(self, user_id: int) -> int:
        self.cancel_user_calls.append(user_id)
        before = len(self._active) + len(self._pending)
        self._active = [j for j in self._active if j.user_id != user_id]
        self._pending = [j for j in self._pending if j.user_id != user_id]
        return before - (len(self._active) + len(self._pending))

    async def cancel_all(self) -> int:
        self.cancel_all_calls += 1
        cnt = len(self._active) + len(self._pending)
        self._active.clear()
        self._pending.clear()
        return cnt


class TestWebAppActionsPhase4(unittest.TestCase):
    def _build_env(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        ws_dir = data_dir / "workspace"
        work_dir = tmp_path / "work"
        links_dir = tmp_path / "links"
        for d in (data_dir, ws_dir, work_dir, links_dir):
            d.mkdir(parents=True, exist_ok=True)
        cfg = BotConfig(
            api_id=1234,
            api_hash="HASH_TEST",
            bot_token=TEST_BOT_TOKEN,
            owner_id=OWNER_ID,
            base_dir=BOT_ROOT,
            data_dir=data_dir,
            workspace_dir=ws_dir,
            work_dir=work_dir,
            links_dir=links_dir,
            db_path=data_dir / "bot.db",
            agent_api_enabled=False,
            agent_auth_secret="",
            direct_link_enabled=True,
            public_download_base_url="https://bot.example.com",
            webapp_enabled=True,
            webapp_url="https://bot.example.com/webapp",
            webapp_initdata_max_age=3600,
        )
        return cfg

    def _headers(self, uid: int, username: str) -> dict[str, str]:
        return {
            "X-Telegram-Init-Data": _sign_init_data({"id": uid, "username": username, "first_name": username}),
            "Origin": "https://bot.example.com",
        }

    def test_operations_cancel_rbac_and_confirmation(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = self._build_env(Path(tmp))
                db = Database(cfg.db_path)
                await db.init(owner_id=OWNER_ID, default_access_mode="private", default_concurrent_jobs=2, default_max_threads=4, default_uploader="split")
                await db.add_user(AUTH_USER_ID, added_by=OWNER_ID, username="ana")
                await db.add_user(OTHER_USER_ID, added_by=OWNER_ID, username="luis")

                q = _FakeQueue(
                    active=[_FakeJob("j_owner", OWNER_ID, "o.mp4"), _FakeJob("j_ana1", AUTH_USER_ID, "a1.mp4")],
                    pending=[_FakeJob("j_ana2", AUTH_USER_ID, "a2.mp4"), _FakeJob("j_luis", OTHER_USER_ID, "l.mp4")],
                )
                api = WebAppAPI(cfg, db=db, queue_mgr=q, direct_store=DirectLinkStore(cfg))
                act = api.actions

                owner_h = self._headers(OWNER_ID, "boss")
                ana_h = self._headers(AUTH_USER_ID, "ana")
                den_h = self._headers(DENIED_USER_ID, "no")

                # Usuario denegado -> 403
                r = await act.handle_cancel_job(_req(headers=den_h, json_body={"job_id": "j_ana1"}))
                self.assertEqual(r.status, 403)

                # Autorizado no puede cancelar tarea ajena -> 403
                r_forb = await act.handle_cancel_job(_req(headers=ana_h, json_body={"job_id": "j_owner"}))
                self.assertEqual(r_forb.status, 403)
                self.assertEqual(_json(r_forb)["error"], "forbidden_other_job")

                # Autorizado cancela su propia tarea -> 200
                r_ok = await act.handle_cancel_job(_req(headers=ana_h, json_body={"job_id": "j_ana1"}))
                self.assertEqual(r_ok.status, 200)
                self.assertTrue(_json(r_ok)["cancelled"])
                self.assertIn("j_ana1", q.cancelled_ids)

                # cancel-mine requiere confirm=True
                r_noconf = await act.handle_cancel_mine(_req(headers=ana_h, json_body={}))
                self.assertEqual(r_noconf.status, 400)
                r_mine = await act.handle_cancel_mine(_req(headers=ana_h, json_body={"confirm": True}))
                self.assertEqual(r_mine.status, 200)
                self.assertEqual(_json(r_mine)["cancelled_count"], 1)
                self.assertEqual(q.cancel_user_calls, [AUTH_USER_ID])

                # cancel-all prohibido para authorized -> 403
                r_all_forb = await act.handle_cancel_all(_req(headers=ana_h, json_body={"confirm": True}))
                self.assertEqual(r_all_forb.status, 403)

                # cancel-all requiere confirmación incluso para owner
                r_all_noconf = await act.handle_cancel_all(_req(headers=owner_h, json_body={}))
                self.assertEqual(r_all_noconf.status, 400)

                # Owner cancela toda la cola -> 200
                r_all = await act.handle_cancel_all(_req(headers=owner_h, json_body={"confirm": True}))
                self.assertEqual(r_all.status, 200)
                self.assertEqual(_json(r_all)["cancelled_count"], 2)
                self.assertEqual(q.cancel_all_calls, 1)

                # Preflight CORS seguro (sin *)
                r_opt = await act.handle_preflight(_req(headers={"Origin": "https://bot.example.com"}))
                self.assertEqual(r_opt.status, 204)
                self.assertEqual(r_opt.headers.get("Access-Control-Allow-Origin"), "https://bot.example.com")
                self.assertNotEqual(r_opt.headers.get("Access-Control-Allow-Origin"), "*")

                await db.close()

        asyncio.run(_run())

    def test_filesystem_security_symlinks_metadata_and_links(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                cfg = self._build_env(tmp_path)
                db = Database(cfg.db_path)
                await db.init(owner_id=OWNER_ID, default_access_mode="private", default_concurrent_jobs=2, default_max_threads=4, default_uploader="split")
                await db.add_user(AUTH_USER_ID, added_by=OWNER_ID, username="ana")
                await db.add_user(OTHER_USER_ID, added_by=OWNER_ID, username="luis")

                store = DirectLinkStore(cfg)
                api = WebAppAPI(cfg, db=db, direct_store=store)
                act = api.actions
                owner_h = self._headers(OWNER_ID, "boss")
                ana_h = self._headers(AUTH_USER_ID, "ana")
                luis_h = self._headers(OTHER_USER_ID, "luis")

                # Archivos semilla y symlinks (uno fuera y otro dentro)
                secret_out = tmp_path / "secret.txt"
                secret_out.write_text("TOP_SECRET", encoding="utf-8")
                src_file = cfg.workspace_dir / "video.mp4"
                src_file.write_bytes(b"0123456789" * 10)
                sym_out = cfg.workspace_dir / "sym_out.mp4"
                sym_in = cfg.workspace_dir / "sym_in.mp4"
                os.symlink(secret_out, sym_out)
                os.symlink(src_file, sym_in)

                # mkdir válido y bloqueo de nombres peligrosos
                r_mk_bad = await act.handle_fs_mkdir(_req(headers=ana_h, json_body={"parent_path": "", "name": "a/b"}))
                self.assertEqual(r_mk_bad.status, 400)
                r_mk_env = await act.handle_fs_mkdir(_req(headers=ana_h, json_body={"parent_path": "", "name": ".env"}))
                self.assertEqual(r_mk_env.status, 400)
                r_mk = await act.handle_fs_mkdir(_req(headers=ana_h, json_body={"parent_path": "", "name": "Peliculas"}))
                self.assertEqual(r_mk.status, 200)
                self.assertTrue((cfg.workspace_dir / "Peliculas").is_dir())

                # Listar carpetas
                r_dirs = await act.handle_fs_dirs(_req(headers=ana_h))
                self.assertEqual(r_dirs.status, 200)
                self.assertIn("Peliculas", _json(r_dirs)["dirs"])

                # Bloqueo traversal, archivos protegidos y symlinks (tanto externos como internos)
                for bad in ("../secret.txt", "/etc/passwd", "a\\b", "x\x00y", ".env", "bot.db", "sym_out.mp4", "sym_in.mp4"):
                    r_del_bad = await act.handle_fs_delete(_req(headers=ana_h, json_body={"paths": [bad], "confirm": True}))
                    self.assertEqual(r_del_bad.status, 403, f"No bloqueó ruta peligrosa: {bad!r}")

                # Crear enlace /dl/ para video.mp4 (propiedad de Ana)
                r_lnk = await act.handle_links_create(_req(headers=ana_h, json_body={"path": "video.mp4"}))
                self.assertEqual(r_lnk.status, 200)
                tok = str(_json(r_lnk)["token"])
                self.assertIn(f"/dl/{tok}/video.mp4", str(_json(r_lnk)["stream_url"]))

                # Luis no ve ni puede revocar enlace de Ana
                r_list_luis = await act.handle_links_list(_req(headers=luis_h))
                self.assertEqual(_json(r_list_luis)["links"], [])
                r_rev_forb = await act.handle_links_revoke(_req(headers=luis_h, json_body={"token": tok}))
                self.assertEqual(r_rev_forb.status, 403)

                # Pin y Rename preservando extensión y actualizando ruta del enlace
                r_pin = await act.handle_fs_pin(_req(headers=ana_h, json_body={"path": "video.mp4", "pinned": True}))
                self.assertEqual(r_pin.status, 200)
                r_ren = await act.handle_fs_rename(_req(headers=ana_h, json_body={"path": "video.mp4", "new_name": "peli_final"}))
                self.assertEqual(r_ren.status, 200)
                self.assertEqual(_json(r_ren)["new_path"], "peli_final.mp4")
                meta = store.get_workspace_entry_by_token(tok)
                self.assertIsNotNone(meta)
                self.assertEqual(meta["rel_path"], "peli_final.mp4")
                self.assertTrue(meta["pinned"])

                # Move hacia carpeta destino + bloqueo de mover carpeta dentro de sí misma
                r_mv = await act.handle_fs_move(_req(headers=ana_h, json_body={"path": "peli_final.mp4", "dest_dir": "Peliculas"}))
                self.assertEqual(r_mv.status, 200)
                self.assertEqual(_json(r_mv)["new_path"], "Peliculas/peli_final.mp4")

                r_sub = await act.handle_fs_mkdir(_req(headers=ana_h, json_body={"parent_path": "Peliculas", "name": "Sub"}))
                self.assertEqual(r_sub.status, 200)
                r_mv_self = await act.handle_fs_move(_req(headers=ana_h, json_body={"path": "Peliculas", "dest_dir": "Peliculas/Sub"}))
                self.assertEqual(r_mv_self.status, 400)

                # Conflicto 409 en rename si destino ya existe
                (cfg.workspace_dir / "dup.mp4").write_bytes(b"dup")
                (cfg.workspace_dir / "Peliculas" / "dup.mp4").write_bytes(b"dup2")
                r_mv_conf = await act.handle_fs_move(_req(headers=ana_h, json_body={"path": "dup.mp4", "dest_dir": "Peliculas"}))
                self.assertEqual(r_mv_conf.status, 409)

                # Delete exige confirm=True y revoca enlaces asociados
                r_del_nc = await act.handle_fs_delete(_req(headers=owner_h, json_body={"paths": ["Peliculas/peli_final.mp4"]}))
                self.assertEqual(r_del_nc.status, 400)
                r_del = await act.handle_fs_delete(_req(headers=owner_h, json_body={"paths": ["Peliculas/peli_final.mp4"], "confirm": True}))
                self.assertEqual(r_del.status, 200)
                self.assertEqual(_json(r_del)["deleted"], 1)
                self.assertIsNone(store.get_workspace_entry_by_token(tok))

                await db.close()

        asyncio.run(_run())

    def test_media_validation_artifacts_and_symlink_protection(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                cfg = self._build_env(tmp_path)
                db = Database(cfg.db_path)
                await db.init(owner_id=OWNER_ID, default_access_mode="private", default_concurrent_jobs=2, default_max_threads=4, default_uploader="split")
                await db.add_user(AUTH_USER_ID, added_by=OWNER_ID, username="ana")
                api = WebAppAPI(cfg, db=db, direct_store=DirectLinkStore(cfg))
                act = api.actions
                ana_h = self._headers(AUTH_USER_ID, "ana")

                vid = cfg.workspace_dir / "sample.mp4"
                vid.write_bytes(b"fake")

                # Rechazar contenedor / códec inválido
                r_bad_c = await act.handle_media_remux(_req(headers=ana_h, json_body={"path": "sample.mp4", "container": "avi"}))
                self.assertEqual(r_bad_c.status, 400)
                r_bad_a = await act.handle_media_audio(_req(headers=ana_h, json_body={"path": "sample.mp4", "codec": "wav"}))
                self.assertEqual(r_bad_a.status, 400)
                # Rechazar traversal en media
                r_trav = await act.handle_media_mediainfo(_req(headers=ana_h, json_body={"path": "../outside.mp4"}))
                self.assertEqual(r_trav.status, 403)

                # Artefactos privados: regex estricta, bloqueo de symlink y propiedad obligatoria
                art_dir = cfg.data_dir / "webapp_artifacts"
                art_dir.mkdir(parents=True, exist_ok=True)
                real_img = art_dir / "grid_1234567890_abcd1234.jpg"
                real_img.write_bytes(b"\xff\xd8\xff\xd9")
                sym_img = art_dir / "grid_1234567890_eeee1111.jpg"
                os.symlink(real_img, sym_img)

                # Sin registrar en el registro de propiedad -> 404 (nunca sirve archivos arbitrarios)
                r_art_unreg = await act.handle_media_artifact(_req(headers=ana_h, match_info={"name": real_img.name}))
                self.assertEqual(r_art_unreg.status, 404)

                act.register_artifact(
                    filename=real_img.name,
                    task_id="ss_test_01",
                    owner_id=AUTH_USER_ID,
                    rel_path="sample.mp4",
                )

                r_art_bad = await act.handle_media_artifact(_req(headers=ana_h, match_info={"name": "../bot.db"}))
                self.assertEqual(r_art_bad.status, 400)
                r_art_sym = await act.handle_media_artifact(_req(headers=ana_h, match_info={"name": sym_img.name}))
                self.assertEqual(r_art_sym.status, 403)
                r_art_ok = await act.handle_media_artifact(_req(headers=ana_h, match_info={"name": real_img.name}))
                self.assertEqual(r_art_ok.status, 200)
                self.assertEqual(r_art_ok.headers.get("Cache-Control"), "private, no-store")

                # mediainfo captura error limpio cuando ffprobe falla o no puede leer
                with patch("core.webapp_actions.probe_media", new=AsyncMock(side_effect=RuntimeError("ffprobe mock error"))):
                    r_mi_err = await act.handle_media_mediainfo(_req(headers=ana_h, json_body={"path": "sample.mp4"}))
                    self.assertEqual(r_mi_err.status, 500)
                    self.assertEqual(_json(r_mi_err)["error"], "mediainfo_failed")

                await db.close()

        asyncio.run(_run())

    def test_admin_settings_users_backups_system_locks_and_sse_wakeup(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                cfg = self._build_env(tmp_path)
                db = Database(cfg.db_path)
                await db.init(owner_id=OWNER_ID, default_access_mode="private", default_concurrent_jobs=2, default_max_threads=4, default_uploader="split")
                await db.add_user(AUTH_USER_ID, added_by=OWNER_ID, username="ana")
                await db.set_setting("user_session_string", "ULTRA_SECRET_SESSION")

                restarted = asyncio.Event()

                async def _on_restart() -> None:
                    restarted.set()

                q = _FakeQueue([], [])
                api = WebAppAPI(cfg, db=db, queue_mgr=q, direct_store=DirectLinkStore(cfg), on_restart_requested=_on_restart)
                act = api.actions
                owner_h = self._headers(OWNER_ID, "boss")
                ana_h = self._headers(AUTH_USER_ID, "ana")

                # Authorized no puede tocar endpoints admin
                for handler, body in (
                    (act.handle_admin_settings_schema, None),
                    (act.handle_admin_settings_update, {"key": "max_concurrent_jobs", "value": "3", "confirm": True}),
                    (act.handle_admin_users_add, {"user_id": 44444, "username": "x"}),
                    (act.handle_admin_users_remove, {"user_id": AUTH_USER_ID, "confirm": True}),
                    (act.handle_admin_backups_create, {"confirm": True}),
                    (act.handle_admin_system_restart, {"confirm": True}),
                    (act.handle_admin_system_update, {"confirm": True}),
                ):
                    r_f = await handler(_req(headers=ana_h, json_body=body))
                    self.assertEqual(r_f.status, 403)

                # Ajustes: esquema, clave segura válida, rechazo de valor inválido y rechazo de claves sensibles
                r_sch = await act.handle_admin_settings_schema(_req(headers=owner_h))
                self.assertEqual(r_sch.status, 200)
                keys = {i["key"] for i in _json(r_sch)["editable"]}
                self.assertIn("max_concurrent_jobs", keys)
                self.assertNotIn("bot_token", keys)

                r_set_ok = await act.handle_admin_settings_update(_req(headers=owner_h, json_body={"key": "max_concurrent_jobs", "value": 4, "confirm": True}))
                self.assertEqual(r_set_ok.status, 200)
                self.assertEqual(await db.get_setting("max_concurrent_jobs"), "4")
                self.assertEqual(q.concurrency_limit, 4)

                r_ar_ok = await act.handle_admin_settings_update(_req(headers=owner_h, json_body={"key": "futbol_tg_autorecord", "value": "1", "confirm": True}))
                self.assertEqual(r_ar_ok.status, 200)
                r_ar_bad = await act.handle_admin_settings_update(_req(headers=owner_h, json_body={"key": "futbol_tg_autorecord", "value": "si", "confirm": True}))
                self.assertEqual(r_ar_bad.status, 400)

                for secret_key in ("bot_token", "user_session_string", "web_proxy_pool", "rtmp_key"):
                    r_sec = await act.handle_admin_settings_update(_req(headers=owner_h, json_body={"key": secret_key, "value": "evil", "confirm": True}))
                    self.assertEqual(r_sec.status, 403)

                # Verificar espejo y log de auditoría sin secretos
                audit_path = cfg.data_dir / "webapp_audit.log"
                self.assertTrue(audit_path.is_file())
                audit_txt = audit_path.read_text(encoding="utf-8")
                self.assertNotIn(TEST_BOT_TOKEN, audit_txt)
                self.assertNotIn("ULTRA_SECRET_SESSION", audit_txt)

                # Usuarios: alta, baja, y protección estricta del owner
                r_add_bad = await act.handle_admin_users_add(_req(headers=owner_h, json_body={"user_id": True}))
                self.assertEqual(r_add_bad.status, 400)
                r_add = await act.handle_admin_users_add(_req(headers=owner_h, json_body={"user_id": 55555, "username": "nuevo"}))
                self.assertEqual(r_add.status, 200)
                self.assertTrue(await db.is_authorized(55555, OWNER_ID))

                r_rem_owner = await act.handle_admin_users_remove(_req(headers=owner_h, json_body={"user_id": OWNER_ID, "confirm": True}))
                self.assertEqual(r_rem_owner.status, 403)
                self.assertEqual(_json(r_rem_owner)["error"], "cannot_remove_owner")

                r_rem = await act.handle_admin_users_remove(_req(headers=owner_h, json_body={"user_id": 55555, "confirm": True}))
                self.assertEqual(r_rem.status, 200)
                self.assertTrue(_json(r_rem)["removed"])

                # Copias de seguridad: dos creaciones rápidas no se sobrescriben y omiten secretos
                r_b1 = await act.handle_admin_backups_create(_req(headers=owner_h, json_body={"confirm": True}))
                r_b2 = await act.handle_admin_backups_create(_req(headers=owner_h, json_body={"confirm": True}))
                self.assertEqual(r_b1.status, 200)
                self.assertEqual(r_b2.status, 200)
                n1, n2 = str(_json(r_b1)["name"]), str(_json(r_b2)["name"])
                self.assertNotEqual(n1, n2)

                b1_txt = (cfg.data_dir / "backups" / n1).read_text(encoding="utf-8")
                self.assertNotIn("ULTRA_SECRET_SESSION", b1_txt)

                r_blist = await act.handle_admin_backups_list(_req(headers=owner_h))
                self.assertEqual(len(_json(r_blist)["backups"]), 2)

                # Bloqueo de traversal y symlink en descarga de backup
                r_bd_bad = await act.handle_admin_backups_download(_req(headers=owner_h, match_info={"name": "../bot.db"}))
                self.assertEqual(r_bd_bad.status, 400)
                sym_bk = cfg.data_dir / "backups" / "hydrocompress_backup_20261222_000000_abcdef.json"
                os.symlink(cfg.data_dir / "backups" / n1, sym_bk)
                r_bd_sym = await act.handle_admin_backups_download(_req(headers=owner_h, match_info={"name": sym_bk.name}))
                self.assertEqual(r_bd_sym.status, 403)
                r_bd_ok = await act.handle_admin_backups_download(_req(headers=owner_h, match_info={"name": n1}))
                self.assertEqual(r_bd_ok.status, 200)

                r_merge_bad = await act.handle_admin_backups_merge(_req(headers=owner_h, json_body={"confirm": True, "payload": {"bad": 1}}))
                self.assertEqual(r_merge_bad.status, 400)

                # Duplicado en vuelo (409) y rate limit (429)
                dup = act._begin_inflight(_req(), "k_dup")
                self.assertIsNone(dup)
                dup2 = act._begin_inflight(_req(), "k_dup")
                self.assertIsNotNone(dup2)
                self.assertEqual(dup2.status, 409)
                act._end_inflight("k_dup")

                owner_id_obj = types.SimpleNamespace(user_id=OWNER_ID, role="owner")
                for _ in range(3):
                    r_rl = act._rate_guard(_req(), owner_id_obj, "test:rl", 3, 60.0)  # type: ignore[arg-type]
                    self.assertIsNone(r_rl)
                r_rl4 = act._rate_guard(_req(), owner_id_obj, "test:rl", 3, 60.0)  # type: ignore[arg-type]
                self.assertIsNotNone(r_rl4)
                self.assertEqual(r_rl4.status, 429)

                # Bloqueo mutuo de update/restart y rate limit (max 2/60s)
                r_res_nc = await act.handle_admin_system_restart(_req(headers=owner_h, json_body={}))
                self.assertEqual(r_res_nc.status, 400)
                with patch("core.webapp_actions.pull_from_github_detailed", new=AsyncMock(return_value=(True, "Sin cambios", False, {}))):
                    r_upd = await act.handle_admin_system_update(_req(headers=owner_h, json_body={"confirm": True}))
                    self.assertEqual(r_upd.status, 202)
                    # Mientras update está activo, restart responde 409
                    r_res_lock = await act.handle_admin_system_restart(_req(headers=owner_h, json_body={"confirm": True}))
                    self.assertEqual(r_res_lock.status, 409)
                    await asyncio.sleep(0.05)

                # 3er intento de reinicio dentro de 60s debe ser bloqueado por rate limit (429)
                r_res_429 = await act.handle_admin_system_restart(_req(headers=owner_h, json_body={"confirm": True}))
                self.assertEqual(r_res_429.status, 429)

                # Fuera de ventana de rate limit (instancia limpia), restart invoca on_restart_requested
                api_clean = WebAppAPI(cfg, db=db, queue_mgr=q, direct_store=DirectLinkStore(cfg), on_restart_requested=_on_restart)
                r_res_ok = await api_clean.actions.handle_admin_system_restart(_req(headers=owner_h, json_body={"confirm": True}))
                self.assertEqual(r_res_ok.status, 202)
                await asyncio.wait_for(restarted.wait(), timeout=2.5)

                # SSE wakeup inmediato para múltiples clientes concurrentes
                w1, w2 = asyncio.Event(), asyncio.Event()
                api._sse_waiters.add(w1)
                api._sse_waiters.add(w2)
                api.notify_sse_update()
                self.assertTrue(w1.is_set())
                self.assertTrue(w2.is_set())

                await db.close()

        asyncio.run(_run())

    def test_audit_artifact_ownership_and_restart_persistence(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                cfg = self._build_env(tmp_path)
                db = Database(cfg.db_path)
                await db.init(owner_id=OWNER_ID, default_access_mode="private", default_concurrent_jobs=2, default_max_threads=4, default_uploader="split")
                await db.add_user(AUTH_USER_ID, added_by=OWNER_ID, username="ana")
                await db.add_user(OTHER_USER_ID, added_by=OWNER_ID, username="luis")

                api = WebAppAPI(cfg, db=db, direct_store=DirectLinkStore(cfg))
                act = api.actions
                owner_h = self._headers(OWNER_ID, "boss")
                ana_h = self._headers(AUTH_USER_ID, "ana")
                luis_h = self._headers(OTHER_USER_ID, "luis")
                den_h = self._headers(DENIED_USER_ID, "no")

                art_dir = cfg.data_dir / "webapp_artifacts"
                art_dir.mkdir(parents=True, exist_ok=True)
                ana_img = art_dir / "grid_1700000001_aaaa1111bbbb2222.jpg"
                ana_img.write_bytes(b"\xff\xd8\xff\xe0ANA_GRID\xff\xd9")
                unreg_img = art_dir / "grid_1700000002_cccc3333dddd4444.jpg"
                unreg_img.write_bytes(b"\xff\xd8\xff\xe0UNREG\xff\xd9")
                sym_img = art_dir / "grid_1700000003_eeee5555ffff6666.jpg"
                os.symlink(ana_img, sym_img)

                act.register_artifact(
                    filename=ana_img.name,
                    task_id="ss_ana_1",
                    owner_id=AUTH_USER_ID,
                    rel_path="ana/video.mp4",
                )

                # Propietario creador y owner descargan (200)
                self.assertEqual((await act.handle_media_artifact(_req(headers=ana_h, match_info={"name": ana_img.name}))).status, 200)
                self.assertEqual((await act.handle_media_artifact(_req(headers=owner_h, match_info={"name": ana_img.name}))).status, 200)
                # Otro usuario autorizado -> 403; denegado -> 403
                self.assertEqual((await act.handle_media_artifact(_req(headers=luis_h, match_info={"name": ana_img.name}))).status, 403)
                self.assertEqual((await act.handle_media_artifact(_req(headers=den_h, match_info={"name": ana_img.name}))).status, 403)
                # Inexistente, arbitrario no registrado, traversal y symlink
                self.assertEqual((await act.handle_media_artifact(_req(headers=owner_h, match_info={"name": "grid_1700000099_0000111122223333.jpg"}))).status, 404)
                self.assertEqual((await act.handle_media_artifact(_req(headers=owner_h, match_info={"name": unreg_img.name}))).status, 404)
                self.assertEqual((await act.handle_media_artifact(_req(headers=owner_h, match_info={"name": "../bot.db"}))).status, 400)
                self.assertEqual((await act.handle_media_artifact(_req(headers=owner_h, match_info={"name": sym_img.name}))).status, 403)

                # El archivo de registro está protegido contra operaciones del explorador
                r_del_reg = await act.handle_fs_delete(_req(headers=owner_h, json_body={"paths": ["webapp_artifacts_registry.json"], "confirm": True}))
                self.assertEqual(r_del_reg.status, 403)

                # Simulación de reinicio del bot: nueva instancia carga webapp_artifacts_registry.json
                api_restarted = WebAppAPI(cfg, db=db, direct_store=DirectLinkStore(cfg))
                act_r = api_restarted.actions
                self.assertEqual((await act_r.handle_media_artifact(_req(headers=ana_h, match_info={"name": ana_img.name}))).status, 200)
                self.assertEqual((await act_r.handle_media_artifact(_req(headers=owner_h, match_info={"name": ana_img.name}))).status, 200)
                self.assertEqual((await act_r.handle_media_artifact(_req(headers=luis_h, match_info={"name": ana_img.name}))).status, 403)

                # Eliminación del artefacto -> 404 y limpia registro
                self.assertTrue(act_r.delete_artifact(ana_img.name))
                self.assertEqual((await act_r.handle_media_artifact(_req(headers=owner_h, match_info={"name": ana_img.name}))).status, 404)
                self.assertNotIn(ana_img.name, act_r._load_artifacts_registry())

                # Si un archivo registrado desaparece en disco, devuelve 404 y limpia entrada obsoleta
                gone_img = art_dir / "grid_1700000004_1234567890abcdef.jpg"
                gone_img.write_bytes(b"\xff\xd8\xff\xd9")
                act_r.register_artifact(filename=gone_img.name, task_id="ss_gone", owner_id=AUTH_USER_ID)
                gone_img.unlink()
                self.assertEqual((await act_r.handle_media_artifact(_req(headers=ana_h, match_info={"name": gone_img.name}))).status, 404)
                self.assertNotIn(gone_img.name, act_r._load_artifacts_registry())

                # Registro corrupto -> falla cerrado (404)
                keep_img = art_dir / "grid_1700000005_fedcba9876543210.jpg"
                keep_img.write_bytes(b"\xff\xd8\xff\xd9")
                act_r.register_artifact(filename=keep_img.name, task_id="ss_keep", owner_id=AUTH_USER_ID)
                act_r._artifacts_registry_path().write_text("{corrupt", encoding="utf-8")
                self.assertEqual((await act_r.handle_media_artifact(_req(headers=owner_h, match_info={"name": keep_img.name}))).status, 404)

                await db.close()

        asyncio.run(_run())

    def test_audit_audio_cancellation_and_lifecycle_real_ffmpeg(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg no está instalado en este entorno.")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                cfg = self._build_env(tmp_path)
                db = Database(cfg.db_path)
                await db.init(owner_id=OWNER_ID, default_access_mode="private", default_concurrent_jobs=2, default_max_threads=4, default_uploader="split")
                await db.add_user(AUTH_USER_ID, added_by=OWNER_ID, username="ana")
                await db.add_user(OTHER_USER_ID, added_by=OWNER_ID, username="luis")

                api = WebAppAPI(cfg, db=db, direct_store=DirectLinkStore(cfg))
                act = api.actions
                ana_h = self._headers(AUTH_USER_ID, "ana")
                luis_h = self._headers(OTHER_USER_ID, "luis")

                # Generar media real: corto (1s) para éxito y largo (45s) para cancelación en curso
                short_mkv = cfg.workspace_dir / "short.mkv"
                long_mkv = cfg.workspace_dir / "long.mkv"
                bad_mkv = cfg.workspace_dir / "bad.mkv"
                bad_mkv.write_bytes(b"NOT_A_REAL_MEDIA_FILE")

                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                        "-c:a", "pcm_s16le", str(short_mkv),
                    ],
                    check=True,
                )
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "anoisesrc=color=pink:duration=45",
                        "-c:a", "pcm_s16le", str(long_mkv),
                    ],
                    check=True,
                )

                async def _wait_terminal(task_id: str, timeout: float = 15.0) -> dict[str, object]:
                    deadline = time.monotonic() + timeout
                    while time.monotonic() < deadline:
                        info = act._media_tasks[task_id]
                        if info["status"] in {"completed", "failed", "cancelled"}:
                            return info
                        await asyncio.sleep(0.05)
                    self.fail(f"La tarea {task_id} no terminó en {timeout}s (estado={act._media_tasks[task_id]['status']})")

                # 1. Cancelación en curso con FFmpeg real + bloqueo de cancelación ajena + idempotencia
                r_start = await act.handle_media_audio(_req(headers=ana_h, json_body={"path": "long.mkv", "codec": "mp3"}))
                self.assertEqual(r_start.status, 202)
                tid_long = str(_json(r_start)["task_id"])
                self.assertEqual(act._media_tasks[tid_long]["status"], "queued")

                # Esperar a que pase a running (FFmpeg lanzado)
                deadline = time.monotonic() + 5.0
                while act._media_tasks[tid_long]["status"] != "running" and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                self.assertEqual(act._media_tasks[tid_long]["status"], "running")

                # Otro usuario no puede cancelar
                r_other = await act.handle_media_task_cancel(_req(headers=luis_h, json_body={"task_id": tid_long}))
                self.assertEqual(r_other.status, 403)
                self.assertEqual(act._media_tasks[tid_long]["status"], "running")

                # Cancelar por su dueña -> pasa a 'cancelling', NO directamente a 'cancelled'
                r_cancel = await act.handle_media_task_cancel(_req(headers=ana_h, json_body={"task_id": tid_long}))
                self.assertEqual(r_cancel.status, 200)
                self.assertEqual(_json(r_cancel)["task_status"], "cancelling")
                self.assertEqual(act._media_tasks[tid_long]["status"], "cancelling")

                # Cancelación repetida mientras cancela -> idempotente
                r_cancel_dup = await act.handle_media_task_cancel(_req(headers=ana_h, json_body={"task_id": tid_long}))
                self.assertEqual(r_cancel_dup.status, 200)
                self.assertTrue(_json(r_cancel_dup).get("already_cancelling"))

                final_long = await _wait_terminal(tid_long)
                self.assertEqual(final_long["status"], "cancelled")
                self.assertEqual(final_long["output_path"], "")
                self.assertIsNone(final_long["cancel_event"])
                self.assertFalse((cfg.workspace_dir / "long.mp3").exists())

                # Cancelación repetida tras terminar -> no revierte estado
                r_cancel_after = await act.handle_media_task_cancel(_req(headers=ana_h, json_body={"task_id": tid_long}))
                self.assertEqual(r_cancel_after.status, 200)
                self.assertTrue(_json(r_cancel_after).get("already_finished"))
                self.assertEqual(act._media_tasks[tid_long]["status"], "cancelled")

                # 2. Cancelación antes de iniciar (cuando todavía está en 'queued')
                r_pre = await act.handle_media_audio(_req(headers=ana_h, json_body={"path": "short.mkv", "codec": "opus"}))
                self.assertEqual(r_pre.status, 202)
                tid_pre = str(_json(r_pre)["task_id"])
                r_pre_c = await act.handle_media_task_cancel(_req(headers=ana_h, json_body={"task_id": tid_pre}))
                self.assertEqual(r_pre_c.status, 200)
                final_pre = await _wait_terminal(tid_pre)
                self.assertEqual(final_pre["status"], "cancelled")
                self.assertFalse((cfg.workspace_dir / "short.opus").exists())

                # 3. Extracción normal completada (y no afectada por cancelaciones previas)
                r_ok = await act.handle_media_audio(_req(headers=ana_h, json_body={"path": "short.mkv", "codec": "opus"}))
                self.assertEqual(r_ok.status, 202)
                tid_ok = str(_json(r_ok)["task_id"])
                final_ok = await _wait_terminal(tid_ok)
                self.assertEqual(final_ok["status"], "completed")
                out_opus = cfg.workspace_dir / str(final_ok["output_path"])
                self.assertTrue(out_opus.is_file())
                self.assertGreater(out_opus.stat().st_size, 0)

                # Cancelación tardía sobre tarea completada no cambia el estado ni borra el archivo
                r_late = await act.handle_media_task_cancel(_req(headers=ana_h, json_body={"task_id": tid_ok}))
                self.assertEqual(r_late.status, 200)
                self.assertTrue(_json(r_late).get("already_finished"))
                self.assertEqual(act._media_tasks[tid_ok]["status"], "completed")
                self.assertTrue(out_opus.is_file())

                # 4. Error real de FFmpeg -> estado 'failed' y sin archivo residual
                r_err = await act.handle_media_audio(_req(headers=ana_h, json_body={"path": "bad.mkv", "codec": "mp3"}))
                self.assertEqual(r_err.status, 202)
                tid_err = str(_json(r_err)["task_id"])
                final_err = await _wait_terminal(tid_err)
                self.assertEqual(final_err["status"], "failed")
                self.assertFalse((cfg.workspace_dir / "bad.mp3").exists())

                await db.close()

        asyncio.run(_run())

    def test_audit_concurrent_screenshots_isolated_real_ffmpeg(self) -> None:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe no están instalados en este entorno.")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                cfg = self._build_env(tmp_path)
                db = Database(cfg.db_path)
                await db.init(owner_id=OWNER_ID, default_access_mode="private", default_concurrent_jobs=2, default_max_threads=4, default_uploader="split")
                await db.add_user(AUTH_USER_ID, added_by=OWNER_ID, username="ana")
                await db.add_user(OTHER_USER_ID, added_by=OWNER_ID, username="luis")

                api = WebAppAPI(cfg, db=db, direct_store=DirectLinkStore(cfg))
                act = api.actions
                ana_h = self._headers(AUTH_USER_ID, "ana")
                luis_h = self._headers(OTHER_USER_ID, "luis")
                owner_h = self._headers(OWNER_ID, "boss")

                # Dos videos reales visualmente distintos
                vid_red = cfg.workspace_dir / "red_video.mp4"
                vid_blue = cfg.workspace_dir / "blue_video.mp4"
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "color=c=red:s=320x240:d=10",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-t", "10", str(vid_red),
                    ],
                    check=True,
                )
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=10",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-t", "10", str(vid_blue),
                    ],
                    check=True,
                )

                r1, r2 = await asyncio.gather(
                    act.handle_media_screenshots(_req(headers=ana_h, json_body={"path": "red_video.mp4"})),
                    act.handle_media_screenshots(_req(headers=luis_h, json_body={"path": "blue_video.mp4"})),
                )
                self.assertEqual(r1.status, 200)
                self.assertEqual(r2.status, 200)

                d1, d2 = _json(r1), _json(r2)
                n1, n2 = str(d1["artifact_name"]), str(d2["artifact_name"])
                self.assertNotEqual(n1, n2)
                self.assertTrue(str(d1["task_id"]).startswith("ss_"))
                self.assertTrue(str(d2["task_id"]).startswith("ss_"))

                art_dir = cfg.data_dir / "webapp_artifacts"
                p1, p2 = art_dir / n1, art_dir / n2
                self.assertTrue(p1.is_file())
                self.assertTrue(p2.is_file())

                h1 = hashlib.sha256(p1.read_bytes()).hexdigest()
                h2 = hashlib.sha256(p2.read_bytes()).hexdigest()
                self.assertNotEqual(h1, h2)

                # Sin directorios ni frames temporales huérfanos
                leftovers = [p.name for p in art_dir.iterdir() if p.name.startswith(("ss_grid_", "_ss_frame_"))]
                self.assertEqual(leftovers, [])

                # Control de propiedad sobre las capturas recién creadas
                self.assertEqual((await act.handle_media_artifact(_req(headers=ana_h, match_info={"name": n1}))).status, 200)
                self.assertEqual((await act.handle_media_artifact(_req(headers=luis_h, match_info={"name": n1}))).status, 403)
                self.assertEqual((await act.handle_media_artifact(_req(headers=luis_h, match_info={"name": n2}))).status, 200)
                self.assertEqual((await act.handle_media_artifact(_req(headers=ana_h, match_info={"name": n2}))).status, 403)
                self.assertEqual((await act.handle_media_artifact(_req(headers=owner_h, match_info={"name": n1}))).status, 200)
                self.assertEqual((await act.handle_media_artifact(_req(headers=owner_h, match_info={"name": n2}))).status, 200)

                await db.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
