from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()


class _SqliteAsyncConn:
    """Adaptador async mínimo sobre sqlite3 real para validar SQL y backup."""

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
                    return self._cur
                return _ret().__await__()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def fetchone(self):
                return self._cur.fetchone()

            async def fetchall(self):
                return self._cur.fetchall()

        return _Ctx()

    async def commit(self) -> None:
        self._raw.commit()

    async def close(self) -> None:
        self._raw.close()


async def _fake_aiosqlite_connect(path: str) -> _SqliteAsyncConn:
    return _SqliteAsyncConn(path)


_LOCAL_ASQL = types.ModuleType("aiosqlite")
_LOCAL_ASQL.Connection = _SqliteAsyncConn  # type: ignore[attr-defined]
_LOCAL_ASQL.Row = sqlite3.Row  # type: ignore[attr-defined]
_LOCAL_ASQL.connect = _fake_aiosqlite_connect  # type: ignore[attr-defined]

if "aiosqlite" not in sys.modules or not hasattr(sys.modules["aiosqlite"], "connect"):
    try:
        _real_asql = importlib.import_module("aiosqlite")
        if not hasattr(_real_asql, "connect"):
            raise ImportError("bare stub")
    except ImportError:
        sys.modules["aiosqlite"] = _LOCAL_ASQL

import hydrogram.errors as _herr  # noqa: E402

for _err_name in (
    "PasswordHashInvalid",
    "PhoneCodeExpired",
    "PhoneCodeInvalid",
    "PhoneNumberInvalid",
    "SessionPasswordNeeded",
):
    if not hasattr(_herr, _err_name):
        setattr(_herr, _err_name, type(_err_name, (Exception,), {}))

import hydrogram.types as _ht  # noqa: E402

for _t_name in ("Message", "CallbackQuery"):
    if not hasattr(_ht, _t_name):
        setattr(_ht, _t_name, object)

from test_phase2_fixes_and_features import _ensure_ui_and_handler_stubs  # noqa: E402

_ensure_ui_and_handler_stubs()

from core import database, health_backup  # noqa: E402
from core.resource_monitor import OwnerTelemetry  # noqa: E402
from handlers import admin_handlers  # noqa: E402


class _FakeUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class _FakeMessage:
    def __init__(self, user_id: int, text: str = "", *, document=None, reply_to_message=None) -> None:
        self.from_user = _FakeUser(user_id)
        self.text = text
        self.chat = types.SimpleNamespace(id=user_id)
        self.document = document
        self.reply_to_message = reply_to_message
        self._payload_bytes = b""
        self.replies: list[str] = []
        self.reply_markups: list[object] = []
        self.edits: list[str] = []
        self.documents: list[tuple[str, str, bytes]] = []
        self.stopped = False

    def stop_propagation(self) -> None:
        self.stopped = True

    async def download(self, file_name: str = ""):
        dest = Path(file_name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self._payload_bytes)
        return str(dest)

    async def reply_text(self, text: str, reply_markup=None, **_kwargs):
        self.replies.append(text)
        self.reply_markups.append(reply_markup)
        child = _FakeMessage(self.from_user.id, text)
        self._last_child = child
        return child

    async def edit_text(self, text: str, **_kwargs):
        self.edits.append(text)
        return self

    async def reply_document(self, path: str, caption: str = "", **_kwargs):
        raw = Path(path).read_bytes()
        self.documents.append((path, caption, raw))
        return self


class _FakeQuery:
    def __init__(self, user_id: int, data: str) -> None:
        self.from_user = _FakeUser(user_id)
        self.data = data
        self.message = _FakeMessage(user_id)
        self.answers: list[tuple[str, bool]] = []

    async def answer(self, text: str = "", show_alert: bool = False):
        self.answers.append((text, show_alert))


class _FakeClient:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.commands: dict[tuple[str, ...], object] = {}
        self.callbacks: list[object] = []

    async def send_message(self, chat_id: int, text: str, **_kwargs):
        self.sent.append((chat_id, text))
        return _FakeMessage(chat_id, text)

    def on_message(self, flt=None, **_kwargs):
        def _dec(fn):
            cmds = getattr(flt, "commands", None)
            if cmds:
                self.commands[tuple(cmds)] = fn
            return fn
        return _dec

    def on_callback_query(self, _flt=None):
        def _dec(fn):
            self.callbacks.append(fn)
            return fn
        return _dec


class _FakeConfig:
    def __init__(self, root: Path) -> None:
        self.owner_id = 42
        self.base_dir = root
        self.data_dir = root / "data"
        self.work_dir = root / "work"
        self.links_dir = root / "links"
        self.bin_dir = root / "bin"
        self.db_path = root / "data" / "bot.db"
        self.max_cpu_threads = 2
        self.large_file_uploader = "gofile"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.links_dir.mkdir(parents=True, exist_ok=True)
        self.bin_dir.mkdir(parents=True, exist_ok=True)


class TestHealthBackup(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_db_aiosqlite = database.aiosqlite
        if getattr(self._orig_db_aiosqlite, "__file__", None) is None and self._orig_db_aiosqlite is not _LOCAL_ASQL:
            database.aiosqlite = _LOCAL_ASQL  # type: ignore[assignment]

    def tearDown(self) -> None:
        database.aiosqlite = self._orig_db_aiosqlite

    def test_sanitize_and_build_safe_backup_excludes_all_secrets(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = _FakeConfig(root)
                db = database.Database(cfg.db_path)
                await db.init(
                    owner_id=42,
                    default_access_mode="private",
                    default_concurrent_jobs=1,
                    default_max_threads=2,
                    default_uploader="gofile",
                )
                try:
                    # Ajustes sensibles (JAMÁS deben exportarse)
                    secrets_map = {
                        "user_session_string": "SUPER_SECRET_SESSION",
                        "futbol_rtmp_key": "rtmp-key-xyz",
                        "futbol_rtmp_url": "rtmps://live.example/s/secret",
                        "web_proxy_pool": "http://admin:pass123@1.2.3.4:8080",
                        "custom_api_token": "tok_999",
                        "site_cookie": "cf_clearance=secret",
                        "db_password": "pw_secret",
                    }
                    for k, v in secrets_map.items():
                        await db.set_setting(k, v)

                    # Ajustes seguros (con query sensible en URL para comprobar recorte)
                    await db.set_setting("futbol_domain", "https://futbollibretvhd.org/?token=leak123")
                    await db.set_setting("futbol_tz", "America/Caracas")
                    await db.add_user(99, 42, "amigo")
                    await db.add_watched_channel(
                        user_id=42,
                        chat_id=42,
                        channel_url="https://example.com/live/ch1?token=secret_q",
                        channel_name="Canal Test",
                        post_action="notify",
                        max_height=720,
                    )
                    await db.add_futbol_favorite(
                        user_id=42,
                        chat_id=42,
                        keyword="Real Madrid",
                        keyword_norm="real madrid",
                        lead_minutes=15,
                        action="alert",
                    )
                    await db.upsert_futbol_schedule(
                        schedule_id="sch1",
                        user_id=42,
                        chat_id=42,
                        event_key="ev1",
                        match_title="Real Madrid vs Barça",
                        sport="LaLiga",
                        time_str="16:00",
                        start_ts=1797696000,
                        lead_minutes=10,
                        action="dvr",
                        source="manual",
                    )

                    payload = await health_backup.build_safe_backup_payload(db)
                    serialized = json.dumps(payload, ensure_ascii=False)

                    # Ningún secreto ni query ?token= debe existir en el JSON exportado
                    for secret_val in (
                        "SUPER_SECRET_SESSION",
                        "rtmp-key-xyz",
                        "rtmps://live.example/s/secret",
                        "pass123",
                        "tok_999",
                        "cf_clearance=secret",
                        "pw_secret",
                        "leak123",
                        "secret_q",
                    ):
                        self.assertNotIn(secret_val, serialized)
                    for skey in secrets_map:
                        self.assertNotIn(skey, payload["settings"])

                    self.assertGreaterEqual(payload["omitted_sensitive_keys_count"], len(secrets_map))
                    self.assertEqual(payload["settings"]["futbol_domain"], "https://futbollibretvhd.org")
                    self.assertEqual(payload["settings"]["futbol_tz"], "America/Caracas")
                    self.assertEqual(len(payload["users"]), 2)
                    self.assertEqual({u["user_id"] for u in payload["users"]}, {42, 99})
                    self.assertEqual(payload["watched_channels"][0]["channel_url"], "https://example.com/live/ch1")
                    self.assertEqual(len(payload["futbol_favorites"]), 1)
                    self.assertEqual(len(payload["futbol_schedules"]), 1)

                    # Rechaza rutas public/ y assets/
                    with self.assertRaises(ValueError):
                        health_backup.write_backup_json_temp(root / "public", payload)
                    with self.assertRaises(ValueError):
                        health_backup.write_backup_json_temp(root / "assets", payload)

                    temp_file = health_backup.write_backup_json_temp(cfg.work_dir, payload)
                    self.assertTrue(temp_file.is_file())
                    temp_file.unlink()
                finally:
                    await db.close()

        asyncio.run(_run())

    def test_health_monitor_transitions_antispam_recovery_and_mute(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = _FakeConfig(root)
                db = database.Database(cfg.db_path)
                await db.init(
                    owner_id=42,
                    default_access_mode="private",
                    default_concurrent_jobs=1,
                    default_max_threads=2,
                    default_uploader="gofile",
                )
                try:
                    client = _FakeClient()
                    state = {
                        "disk_free": 20 * 1024**3,
                        "disk_total": 50 * 1024**3,
                        "ram_used": 2 * 1024**3,
                        "ram_total": 8 * 1024**3,
                        "domain_status": "ok",
                    }

                    def _telem(_wd: Path, _th: int) -> OwnerTelemetry:
                        return OwnerTelemetry(
                            cpu_pct=15.0,
                            ram_used_bytes=state["ram_used"],
                            ram_total_bytes=state["ram_total"],
                            bot_ram_bytes=200 * 1024**2,
                            disk_free_bytes=state["disk_free"],
                            disk_total_bytes=state["disk_total"],
                        )

                    async def _probe(url: str) -> tuple[str, str, float]:
                        return state["domain_status"], f"HTTP test ({url})", 42.0

                    monitor = health_backup.HealthMonitor(
                        client=client,
                        config=cfg,
                        db=db,
                        domain_probe_fn=_probe,
                        telemetry_fn=_telem,
                        proxy_summary_fn=lambda: {"enabled": False, "count": 0, "active_masked": "", "proxies": []},
                        reminder_cooldown_sec=3600.0,
                    )

                    # 1. Todo OK -> cero alertas
                    await monitor.run_checks(include_system=True, include_network=True, notify=True)
                    self.assertEqual(len(client.sent), 0)

                    # 2. Caída de disco (<2GB), RAM alta (>90%) y dominio en fallo -> 1 alerta agrupada
                    state["disk_free"] = int(1.5 * 1024**3)
                    state["ram_used"] = int(7.5 * 1024**3)
                    state["domain_status"] = "fail"
                    await monitor.run_checks(include_system=True, include_network=True, notify=True)
                    self.assertEqual(len(client.sent), 1)
                    self.assertEqual(client.sent[0][0], 42)
                    self.assertIn("Alerta de Salud", client.sent[0][1])

                    # 3. Segundo tick igual en fallo -> anti-spam (NO envía duplicado)
                    await monitor.run_checks(include_system=True, include_network=True, notify=True)
                    self.assertEqual(len(client.sent), 1)

                    # 4. Escalada disco warn (<2GB) -> fail (<1GB) sí alerta inmediatamente
                    state["disk_free"] = int(0.5 * 1024**3)
                    await monitor.run_checks(include_system=True, include_network=False, notify=True)
                    self.assertEqual(len(client.sent), 2)

                    # 5. Recuperación -> envía aviso de recuperación
                    state["disk_free"] = 25 * 1024**3
                    state["ram_used"] = 2 * 1024**3
                    state["domain_status"] = "ok"
                    await monitor.run_checks(include_system=True, include_network=True, notify=True)
                    self.assertEqual(len(client.sent), 3)
                    self.assertIn("Recuperación", client.sent[2][1])

                    # 6. Con error_alerts="0" no envía alertas automáticas
                    await db.set_setting("error_alerts", "0")
                    state["domain_status"] = "fail"
                    await monitor.run_checks(include_system=False, include_network=True, notify=True)
                    self.assertEqual(len(client.sent), 3)
                finally:
                    await db.close()

        asyncio.run(_run())

    def test_owner_only_commands_and_backup_cleanup(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = _FakeConfig(root)
                db = database.Database(cfg.db_path)
                await db.init(
                    owner_id=42,
                    default_access_mode="private",
                    default_concurrent_jobs=1,
                    default_max_threads=2,
                    default_uploader="gofile",
                )
                try:
                    await db.set_setting("user_session_string", "TOP_SECRET_STR")
                    client = _FakeClient()
                    monitor = health_backup.HealthMonitor(
                        client=client,
                        config=cfg,
                        db=db,
                        domain_probe_fn=lambda url: asyncio.sleep(0, result=("ok", f"HTTP 200 ({url})", 12.0)),
                        telemetry_fn=lambda _wd, _th: OwnerTelemetry(
                            cpu_pct=5.0,
                            ram_used_bytes=2 * 1024**3,
                            ram_total_bytes=8 * 1024**3,
                            bot_ram_bytes=150 * 1024**2,
                            disk_free_bytes=20 * 1024**3,
                            disk_total_bytes=40 * 1024**3,
                        ),
                        proxy_summary_fn=lambda: {"enabled": False, "count": 0, "active_masked": "", "proxies": []},
                    )
                    admin_handlers.register_admin_handlers(
                        app=client,  # type: ignore[arg-type]
                        config=cfg,  # type: ignore[arg-type]
                        db=db,
                        queue_mgr=types.SimpleNamespace(concurrency_limit=1),  # type: ignore[arg-type]
                        user_session=types.SimpleNamespace(status_label=lambda: "OFF", login_in_progress=False),  # type: ignore[arg-type]
                        health_monitor=monitor,
                    )

                    cmd_salud = client.commands[("salud", "health")]
                    cmd_backup = client.commands[("backup", "respaldo")]
                    cb_admin = client.callbacks[0]

                    # Usuario no dueño: denegado sin filtrar datos
                    stranger_salud = _FakeMessage(99, "/salud")
                    await cmd_salud(client, stranger_salud)  # type: ignore[operator]
                    self.assertTrue(any("Solo el dueño" in r for r in stranger_salud.replies))

                    stranger_backup = _FakeMessage(99, "/backup")
                    await cmd_backup(client, stranger_backup)  # type: ignore[operator]
                    self.assertEqual(len(stranger_backup.documents), 0)
                    self.assertTrue(any("Solo el dueño" in r for r in stranger_backup.replies))

                    stranger_cb = _FakeQuery(99, "adm:backup")
                    await cb_admin(client, stranger_cb)  # type: ignore[operator]
                    self.assertEqual(len(stranger_cb.message.documents), 0)
                    self.assertTrue(stranger_cb.answers and stranger_cb.answers[0][1] is True)

                    # Dueño: /salud funciona
                    owner_salud = _FakeMessage(42, "/salud")
                    await cmd_salud(client, owner_salud)  # type: ignore[operator]
                    self.assertTrue(hasattr(owner_salud, "_last_child"))
                    self.assertIn("HYDROCOMPRESS · ESTADO DE SALUD", owner_salud._last_child.edits[-1])

                    # Dueño: /backup envía JSON sin secretos y borra archivo temporal
                    owner_backup = _FakeMessage(42, "/backup")
                    await cmd_backup(client, owner_backup)  # type: ignore[operator]
                    self.assertEqual(len(owner_backup.documents), 1)
                    doc_path, caption, doc_bytes = owner_backup.documents[0]
                    self.assertFalse(Path(doc_path).exists())
                    self.assertNotIn(b"TOP_SECRET_STR", doc_bytes)
                    self.assertIn("Respaldo JSON Seguro", caption)

                    # Dueño: toggle de alertas vía callback
                    toggle_q = _FakeQuery(42, "adm:health_alerts")
                    await cb_admin(client, toggle_q)  # type: ignore[operator]
                    self.assertEqual(await db.get_setting("error_alerts", "1"), "0")
                finally:
                    await db.close()

        asyncio.run(_run())

    def test_historial_query_filters_sanitization_and_prune(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = _FakeConfig(root)
                db = database.Database(cfg.db_path)
                await db.init(
                    owner_id=42,
                    default_access_mode="private",
                    default_concurrent_jobs=1,
                    default_max_threads=2,
                    default_uploader="gofile",
                )
                try:
                    await db.record_processed_item(
                        "k1",
                        title="Real Madrid Highlights.mp4",
                        source_url="https://cdn.example.com/hls/live.m3u8?token=leak_999",
                        file_size=50 * 1024 * 1024,
                        action_kind="leech",
                        category="file",
                    )
                    await db.record_processed_item(
                        "k2",
                        title="Pelicula Demo 2026.mp4",
                        source_url="https://example.org/peli",
                        file_size=200 * 1024 * 1024,
                        action_kind="compress",
                        category="movie",
                    )
                    await db.record_processed_item(
                        "k_old",
                        title="Viejo Archivo 2025.mkv",
                        source_url="https://example.org/old",
                        file_size=10 * 1024 * 1024,
                        action_kind="compress",
                        category="file",
                    )
                    # Envejecer k_old a 40 días atrás
                    import time as _time
                    await db.conn.execute(
                        "UPDATE processed_history SET created_at = ? WHERE item_key = ?;",
                        (int(_time.time()) - 40 * 86400, "k_old"),
                    )
                    await db.conn.commit()

                    all_items, cnt_all, total_b = await db.query_processed_history(filter_kind="all")
                    self.assertEqual(cnt_all, 3)
                    self.assertEqual(len(all_items), 3)
                    self.assertEqual(total_b, 260 * 1024 * 1024)

                    leech_items, cnt_leech, _ = await db.query_processed_history(filter_kind="leech")
                    self.assertEqual(cnt_leech, 1)
                    self.assertEqual(leech_items[0].item_key, "k1")

                    search_items, cnt_s, _ = await db.query_processed_history(query="Highlights")
                    self.assertEqual(cnt_s, 1)
                    self.assertEqual(search_items[0].item_key, "k1")

                    self.assertEqual(await db.count_old_processed_history(30), 1)

                    client = _FakeClient()
                    admin_handlers.register_admin_handlers(
                        app=client,  # type: ignore[arg-type]
                        config=cfg,  # type: ignore[arg-type]
                        db=db,
                        queue_mgr=types.SimpleNamespace(concurrency_limit=1),  # type: ignore[arg-type]
                        user_session=types.SimpleNamespace(status_label=lambda: "OFF", login_in_progress=False),  # type: ignore[arg-type]
                    )
                    cmd_hist = client.commands[("historial", "history")]
                    cb_admin = client.callbacks[0]

                    # No dueño denegado
                    stranger = _FakeMessage(99, "/historial")
                    await cmd_hist(client, stranger)  # type: ignore[operator]
                    self.assertTrue(any("Solo el dueño" in r for r in stranger.replies))

                    # Dueño consulta /historial y nunca ve ?token=leak_999
                    owner_msg = _FakeMessage(42, "/historial")
                    await cmd_hist(client, owner_msg)  # type: ignore[operator]
                    rendered = owner_msg.replies[-1]
                    self.assertIn("HYDROCOMPRESS · HISTORIAL DE PROCESADOS", rendered)
                    self.assertIn("Real Madrid Highlights.mp4", rendered)
                    self.assertNotIn("leak_999", rendered)

                    # Filtro Leech por callback
                    q_leech = _FakeQuery(42, "adm:hist_f:leech")
                    await cb_admin(client, q_leech)  # type: ignore[operator]
                    self.assertIn("Total: `1 elementos`", q_leech.message.edits[-1])

                    # Limpiar >30 días pide confirmación y luego poda solo k_old
                    q_prune = _FakeQuery(42, "adm:hist_prune")
                    await cb_admin(client, q_prune)  # type: ignore[operator]
                    self.assertIn("Limpiar Historial Antiguo", q_prune.message.edits[-1])

                    q_prune_ok = _FakeQuery(42, "adm:hist_prune_ok")
                    await cb_admin(client, q_prune_ok)  # type: ignore[operator]
                    _, remaining, _ = await db.query_processed_history()
                    self.assertEqual(remaining, 2)
                finally:
                    await db.close()

        asyncio.run(_run())

    def test_restore_json_merge_preserves_existing_and_blocks_secrets(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = _FakeConfig(root)
                db = database.Database(cfg.db_path)
                await db.init(
                    owner_id=42,
                    default_access_mode="private",
                    default_concurrent_jobs=1,
                    default_max_threads=2,
                    default_uploader="gofile",
                )
                try:
                    # Datos actuales que NO deben perderse ni sobrescribirse
                    await db.set_setting("user_session_string", "LIVE_SESSION_KEEP")
                    await db.set_setting("futbol_tz", "America/Caracas")
                    await db.add_user(99, 42, "amigo_actual")
                    await db.add_futbol_favorite(
                        user_id=42,
                        chat_id=42,
                        keyword="Real Madrid",
                        keyword_norm="real madrid",
                    )

                    now_ts = 1_800_000_000
                    backup_payload = {
                        "schema_version": 1,
                        "exported_at": "2026-12-19T00:00:00Z",
                        "settings": {
                            "user_session_string": "HIJACK_SESSION",
                            "futbol_rtmp_key": "HIJACK_RTMP",
                            "custom_token": "HIJACK_TOK",
                            "futbol_tz": "Europe/Madrid",  # ya existe -> se conserva America/Caracas
                            "futbol_domain": "https://futbollibrehoy.org/?token=secret_q",
                        },
                        "users": [
                            {"user_id": 99, "username": "otro_nombre", "added_by": 42, "added_at": 1000},
                            {"user_id": 101, "username": "nuevo_amigo", "added_by": 42, "added_at": 1000, "auto_mode": True},
                        ],
                        "watched_channels": [
                            {
                                "user_id": 42,
                                "chat_id": 42,
                                "channel_url": "https://example.com/live/ch_new?token=leak_ch",
                                "channel_name": "Canal Nuevo",
                                "post_action": "raw",
                                "enabled": True,
                            }
                        ],
                        "futbol_favorites": [
                            {"user_id": 42, "chat_id": 42, "keyword": "Real Madrid", "keyword_norm": "real madrid"},
                            {"user_id": 42, "chat_id": 42, "keyword": "Lakers", "keyword_norm": "lakers", "action": "dvr"},
                        ],
                        "futbol_schedules": [
                            {
                                "schedule_id": "old1",
                                "user_id": 42,
                                "chat_id": 42,
                                "event_key": "ev_past",
                                "match_title": "Pasado",
                                "start_ts": now_ts - 7200,
                                "status": "pending",
                            },
                            {
                                "schedule_id": "fut1",
                                "user_id": 42,
                                "chat_id": 42,
                                "event_key": "ev_future",
                                "match_title": "Lakers vs Celtics",
                                "sport": "NBA",
                                "time_str": "21:00",
                                "start_ts": now_ts + 7200,
                                "lead_minutes": 10,
                                "action": "alert",
                                "status": "pending",
                                "source": "manual",
                            },
                        ],
                    }

                    # Primero verificamos flujo completo vía handler /restore con documento adjunto
                    client = _FakeClient()
                    admin_handlers.register_admin_handlers(
                        app=client,  # type: ignore[arg-type]
                        config=cfg,  # type: ignore[arg-type]
                        db=db,
                        queue_mgr=types.SimpleNamespace(concurrency_limit=1),  # type: ignore[arg-type]
                        user_session=types.SimpleNamespace(status_label=lambda: "OFF", login_in_progress=False),  # type: ignore[arg-type]
                    )
                    cmd_restore = client.commands[("restore", "restaurar")]

                    # No dueño denegado
                    stranger_r = _FakeMessage(99, "/restore")
                    await cmd_restore(client, stranger_r)  # type: ignore[operator]
                    self.assertTrue(any("Solo el dueño" in r for r in stranger_r.replies))

                    # Dueño ejecuta validate_and_merge_backup_payload con reloj fijo para validar schedule futuro
                    rep = await health_backup.validate_and_merge_backup_payload(db, backup_payload, now_ts=now_ts)
                    self.assertEqual(rep.skipped_sensitive_or_unknown, 3)
                    self.assertEqual(rep.settings_added, 1)
                    self.assertEqual(rep.settings_skipped_existing, 1)
                    self.assertEqual(rep.users_added, 1)
                    self.assertEqual(rep.users_skipped_existing, 1)
                    self.assertEqual(rep.channels_added, 1)
                    self.assertEqual(rep.favorites_added, 1)
                    self.assertEqual(rep.favorites_skipped_existing, 1)
                    self.assertEqual(rep.schedules_added, 1)
                    self.assertEqual(rep.skipped_invalid_or_expired, 1)

                    # Verifica que secretos y datos actuales no fueron alterados
                    self.assertEqual(await db.get_setting("user_session_string", ""), "LIVE_SESSION_KEEP")
                    self.assertEqual(await db.get_setting("futbol_rtmp_key", ""), "")
                    self.assertEqual(await db.get_setting("futbol_tz", ""), "America/Caracas")
                    self.assertEqual(await db.get_setting("futbol_domain", ""), "https://futbollibrehoy.org")
                    amigo = await db.get_user(99)
                    self.assertIsNotNone(amigo)
                    assert amigo is not None
                    self.assertEqual(amigo.username, "amigo_actual")
                    nuevo = await db.get_user(101)
                    self.assertIsNotNone(nuevo)
                    assert nuevo is not None
                    self.assertTrue(nuevo.auto_mode)

                    # Verifica también /restore respondiendo a un .json y limpieza del temporal en work_dir
                    doc_msg = _FakeMessage(
                        42,
                        "",
                        document=types.SimpleNamespace(file_name="backup.json", file_size=512),
                    )
                    doc_msg._payload_bytes = json.dumps(backup_payload).encode("utf-8")
                    restore_reply = _FakeMessage(42, "/restore", reply_to_message=doc_msg)
                    await cmd_restore(client, restore_reply)  # type: ignore[operator]
                    self.assertTrue(any("Restauración Segura Completada" in r for r in restore_reply.replies))
                    self.assertEqual(list(cfg.work_dir.glob("restore_*.json")), [])
                finally:
                    await db.close()

        asyncio.run(_run())

    def test_domain_fail_threshold_and_user_rtmp_excluded_from_backup(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = _FakeConfig(root)
                db = database.Database(cfg.db_path)
                await db.init(
                    owner_id=42,
                    default_access_mode="private",
                    default_concurrent_jobs=1,
                    default_max_threads=2,
                    default_uploader="gofile",
                )
                try:
                    await db.add_user(77, 42, "socio")
                    await db.set_user_futbol_rtmp(77, "rtmps://dc1-1.rtmp.t.me/s", "SECRET_USER_RTMP_KEY_77")
                    payload = await health_backup.build_safe_backup_payload(db)
                    dumped = json.dumps(payload)
                    self.assertNotIn("SECRET_USER_RTMP_KEY_77", dumped)
                    self.assertNotIn("futbol_rtmp_key", dumped)

                    client = _FakeClient()
                    state = {"status": "fail"}

                    async def _probe(url: str):
                        if state["status"] == "fail":
                            return ("fail", f"Timeout ({url})", 8100.0)
                        return ("ok", f"HTTP 200 ({url})", 120.0)

                    def _telem(_path: Path, _ram_mb: int) -> OwnerTelemetry:
                        return OwnerTelemetry(
                            disk_free_bytes=40 * 1024**3,
                            disk_total_bytes=100 * 1024**3,
                            ram_used_bytes=2 * 1024**3,
                            ram_total_bytes=8 * 1024**3,
                        )

                    monitor = health_backup.HealthMonitor(
                        client=client,
                        config=cfg,
                        db=db,
                        domain_probe_fn=_probe,
                        telemetry_fn=_telem,
                        proxy_summary_fn=lambda: {"enabled": False, "count": 0, "active_masked": "", "proxies": []},
                        domain_fail_threshold=2,
                    )
                    # Tick 1: single transient blip should NOT trigger owner alert
                    await monitor.run_checks(include_system=False, include_network=True, notify=True)
                    self.assertEqual(len(client.sent), 0)

                    # Tick 2: consecutive failure confirms outage -> alerts owner
                    await monitor.run_checks(include_system=False, include_network=True, notify=True)
                    self.assertEqual(len(client.sent), 1)
                finally:
                    await db.close()

        asyncio.run(_run())

    def test_sqlite_malformed_auto_recovery_and_wal_snapshot(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = _FakeConfig(root)
                db = database.Database(cfg.db_path)
                await db.init(
                    owner_id=42,
                    default_access_mode="private",
                    default_concurrent_jobs=1,
                    default_max_threads=2,
                    default_uploader="gofile",
                )
                try:
                    await db.add_user(88, 42, "socio88")
                    await db.set_setting("custom_marker", "persist_ok")
                    await db.checkpoint(backup=True)
                finally:
                    await db.close()

                bak_path = cfg.db_path.with_name(f"{cfg.db_path.name}.bak")
                self.assertTrue(bak_path.is_file())

                # Case 1: Malformed -wal sidecar triggers recovery cleanly
                wal_path = cfg.db_path.with_name(f"{cfg.db_path.name}-wal")
                wal_path.write_bytes(b"GARBAGE_WAL_HEADER" * 200)
                db_wal = database.Database(cfg.db_path)
                await db_wal.init(42, "private", 1, 2, "gofile")
                try:
                    self.assertEqual(await db_wal.get_setting("custom_marker", ""), "persist_ok")
                    self.assertIsNotNone(await db_wal.get_user(88))
                finally:
                    await db_wal.close()

                # Case 2: Main bot.db file overwritten with corrupt bytes (database disk image is malformed)
                cfg.db_path.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
                db_rec = database.Database(cfg.db_path)
                await db_rec.init(42, "private", 1, 2, "gofile")
                try:
                    self.assertTrue(bool(db_rec.last_recovery_note))
                    self.assertEqual(await db_rec.get_setting("custom_marker", ""), "persist_ok")
                    self.assertIsNotNone(await db_rec.get_user(88))
                finally:
                    await db_rec.close()

                # Case 3: Corrupt bot.db WITHOUT any .bak snapshot still self-recovers cleanly
                for f in cfg.db_path.parent.glob(f"{cfg.db_path.name}*"):
                    f.unlink(missing_ok=True)
                cfg.db_path.write_bytes(b"NOT_A_VALID_SQLITE_DB_AT_ALL")
                db_fresh = database.Database(cfg.db_path)
                await db_fresh.init(42, "private", 1, 2, "gofile")
                try:
                    self.assertTrue(bool(db_fresh.last_recovery_note))
                    await db_fresh.set_setting("post_wipe", "ok")
                    self.assertEqual(await db_fresh.get_setting("post_wipe", ""), "ok")
                finally:
                    await db_fresh.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
