from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import importlib
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()


class _SqliteAsyncConn:
    """Adaptador async mínimo sobre sqlite3 real para verificar tablas e índices SQL."""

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


if "aiosqlite" not in sys.modules:
    try:
        importlib.import_module("aiosqlite")
    except ImportError:
        _asql = types.ModuleType("aiosqlite")
        _asql.Connection = _SqliteAsyncConn  # type: ignore[attr-defined]
        _asql.Row = sqlite3.Row  # type: ignore[attr-defined]
        _asql.connect = _fake_aiosqlite_connect  # type: ignore[attr-defined]
        sys.modules["aiosqlite"] = _asql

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

from core import database, futbol_scheduler, futbollibre  # noqa: E402
from handlers import futbol_handlers  # noqa: E402


class TestFutbolScheduler(unittest.TestCase):
    def test_keyword_normalization_filter_and_time_parsing(self) -> None:
        m1 = futbollibre.FutbolMatch(
            match_id="1",
            sport="Champions League",
            title="Atlético Madrid vs Real Madrid",
            time_str="16:00",
            channels=[futbollibre.FutbolChannelOption(name="ESPN 1")],
        )
        m2 = futbollibre.FutbolMatch(
            match_id="2",
            sport="NHL",
            title="Flyers vs Red Wings",
            time_str="19:30",
            channels=[futbollibre.FutbolChannelOption(name="Disney+ OP1")],
        )
        self.assertEqual(futbol_scheduler.normalize_futbol_keyword("Atlético-Madrid!"), "atletico madrid")
        self.assertTrue(futbol_scheduler.match_favorite_keyword(m1, "atletico"))
        self.assertTrue(futbol_scheduler.match_favorite_keyword(m1, "champions real"))
        self.assertFalse(futbol_scheduler.match_favorite_keyword(m2, "real madrid"))
        self.assertEqual(len(futbol_scheduler.filter_futbol_matches([m1, m2], "flyers")), 1)
        self.assertEqual(futbol_scheduler.filter_futbol_matches([m1, m2], "flyers")[0].match_id, "2")

        tz = ZoneInfo("America/Caracas")
        base_now = datetime(2026, 12, 19, 14, 0, tzinfo=tz).timestamp()
        ts_today = futbol_scheduler.parse_match_start_ts("16:00", tz_name="America/Caracas", now_ts=base_now)
        self.assertIsNotNone(ts_today)
        assert ts_today is not None
        self.assertEqual(datetime.fromtimestamp(ts_today, tz=tz).day, 19)
        self.assertEqual(datetime.fromtimestamp(ts_today, tz=tz).hour, 16)

        # Hora ya pasada hace >3h debe pasar al día siguiente
        ts_next = futbol_scheduler.parse_match_start_ts("09:00", tz_name="America/Caracas", now_ts=base_now)
        self.assertIsNotNone(ts_next)
        assert ts_next is not None
        self.assertEqual(datetime.fromtimestamp(ts_next, tz=tz).day, 20)

        ev1 = futbol_scheduler.build_event_key(m1, ts_today, "America/Caracas")
        ev2 = futbol_scheduler.build_event_key(m1, ts_today, "America/Caracas")
        self.assertEqual(ev1, ev2)
        self.assertEqual(futbol_scheduler.cycle_lead_minutes(10), 15)
        self.assertEqual(futbol_scheduler.cycle_lead_minutes(30), 5)
        self.assertEqual(futbol_scheduler.cycle_action("dvr", is_owner=False), "alert")
        self.assertEqual(futbol_scheduler.cycle_action("dvr", is_owner=True), "live")
        self.assertEqual(futbol_scheduler.cycle_action("livedvr", is_owner=True), "alert")

    def test_sqlite_favorites_schedules_reminder_conflict_and_owner_guard(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                db = database.Database(Path(td) / "bot.db")
                fake_mod = MagicMock(Row=sqlite3.Row, connect=_fake_aiosqlite_connect)
                with patch.object(database, "aiosqlite", fake_mod):
                    await db.init(
                        owner_id=42,
                        default_access_mode="whitelist",
                        default_concurrent_jobs=1,
                        default_max_threads=4,
                        default_uploader="gofile",
                    )

                    # 1) Favorito de un amigo (no dueño) nunca debe auto-disparar live RTMP
                    fav_friend = await db.add_futbol_favorite(
                        user_id=99,
                        chat_id=99,
                        keyword="Flyers",
                        keyword_norm="flyers",
                        lead_minutes=10,
                        action="live",  # intenta live sin ser dueño -> degradado a alert en sync
                    )
                    fav_owner = await db.add_futbol_favorite(
                        user_id=42,
                        chat_id=42,
                        keyword="Real Madrid",
                        keyword_norm="real madrid",
                        lead_minutes=10,
                        action="live",
                    )
                    self.assertEqual(len(await db.list_futbol_favorites(enabled_only=True)), 2)

                    tz = ZoneInfo("America/Caracas")
                    now_dt = datetime(2026, 12, 19, 15, 52, tzinfo=tz)
                    matches = [
                        futbollibre.FutbolMatch(
                            match_id="m_nhl",
                            sport="NHL",
                            title="Flyers vs Red Wings",
                            time_str="16:00",
                            channels=[futbollibre.FutbolChannelOption(name="Disney+ OP1")],
                        ),
                        futbollibre.FutbolMatch(
                            match_id="m_rm",
                            sport="LaLiga",
                            title="Real Madrid vs Sevilla",
                            time_str="16:00",
                            channels=[futbollibre.FutbolChannelOption(name="ESPN 1")],
                        ),
                    ]

                    sent_msgs: list[tuple[int, str, object]] = []

                    class _FakeClient:
                        async def send_message(self, chat_id: int, text: str, **kw):
                            sent_msgs.append((chat_id, text, kw.get("reply_markup")))

                    class _ActiveRtmp:
                        def is_active(self) -> bool:
                            return True

                        def get_status(self):
                            return MagicMock(match_title="Otro Partido En Vivo")

                    runner_calls: list[tuple[str, str]] = []

                    async def _fake_runner(sched, matched_ev, force_replace):
                        runner_calls.append((sched.schedule_id, sched.action))
                        return True, "ok"

                    cfg = MagicMock(owner_id=42)
                    sched = futbol_scheduler.FutbolScheduler(
                        client=_FakeClient(),
                        config=cfg,
                        db=db,
                        rtmp_manager=_ActiveRtmp(),
                    )
                    sched.set_runner(_fake_runner)
                    sched.update_cached_agenda("https://futbollibretvhd.org", matches, "America/Caracas")

                    with patch.object(
                        futbol_scheduler,
                        "fetch_futbol_agenda",
                        AsyncMock(return_value=("https://futbollibretvhd.org", matches, [])),
                    ):
                        # Tick 1 (15:52 — 8 min antes): crea programaciones desde favoritos y envía 2 alertas previas
                        c1 = await sched.tick(now_ts=now_dt.timestamp())
                        self.assertEqual(c1["matched"], 2)
                        self.assertEqual(c1["reminded"], 2)
                        self.assertEqual(len(sent_msgs), 2)

                        # Amigo fue degradado a "alert" (estado final "done"), dueño quedó en "reminded"
                        friend_sc = await db.list_futbol_schedules(user_id=99)
                        owner_sc = await db.list_futbol_schedules(user_id=42)
                        self.assertEqual(friend_sc[0].action, "alert")
                        self.assertEqual(friend_sc[0].status, "done")
                        self.assertEqual(owner_sc[0].action, "live")
                        self.assertEqual(owner_sc[0].status, "reminded")

                        # Tick 2 (15:54): idempotente, NO duplica alertas
                        c2 = await sched.tick(now_ts=(now_dt + timedelta(minutes=2)).timestamp())
                        self.assertEqual(c2["reminded"], 0)

                        # Tick 3 (16:01): hay otro RTMP activo -> conflicto seguro, NO llama runner
                        c3 = await sched.tick(now_ts=(now_dt + timedelta(minutes=9)).timestamp())
                        self.assertEqual(c3["conflicts"], 1)
                        self.assertEqual(runner_calls, [])
                        self.assertTrue(any("Conflicto de horario RTMP" in m[1] for m in sent_msgs))

                    # Confirmar borrado limpio
                    self.assertTrue(await db.delete_futbol_favorite(fav_friend.id, user_id=99))
                    self.assertTrue(await db.delete_futbol_favorite(fav_owner.id, user_id=42))
                    await db.close()

        asyncio.run(_run())

    def test_futbol_ui_callbacks_for_search_favorites_and_schedule(self) -> None:
        registered_msgs: list = []
        registered_cbs: list = []

        class _FakeApp:
            def on_message(self, flt, group=0):
                def _dec(fn):
                    registered_msgs.append(fn)
                    return fn
                return _dec

            def on_callback_query(self, flt):
                def _dec(fn):
                    registered_cbs.append(fn)
                    return fn
                return _dec

            async def send_message(self, chat_id: int, text: str, **kw):
                return MagicMock(chat=MagicMock(id=chat_id))

        class _FakeMsg:
            def __init__(self, text: str, uid: int = 42) -> None:
                self.text = text
                self.from_user = MagicMock(id=uid, username="u")
                self.chat = MagicMock(id=uid)
                self.edits: list[str] = []

            async def reply_text(self, txt: str, **kw):
                self.edits.append(txt)
                return self

            async def edit_text(self, txt: str, **kw):
                self.edits.append(txt)
                return self

            async def stop_propagation(self) -> None:
                return None

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                db = database.Database(Path(td) / "bot.db")
                fake_mod = MagicMock(Row=sqlite3.Row, connect=_fake_aiosqlite_connect)
                with patch.object(database, "aiosqlite", fake_mod):
                    await db.init(
                        owner_id=42,
                        default_access_mode="whitelist",
                        default_concurrent_jobs=1,
                        default_max_threads=4,
                        default_uploader="gofile",
                    )
                    await db.add_user(99, 42, "amigo")

                    fake_app = _FakeApp()
                    fake_cfg = MagicMock(owner_id=42, bin_dir=Path(td))
                    fake_rtmp = MagicMock(is_active=lambda: False, get_status=lambda: None)
                    sched = futbol_scheduler.FutbolScheduler(
                        client=fake_app,
                        config=fake_cfg,
                        db=db,
                        rtmp_manager=fake_rtmp,
                    )
                    futbol_handlers.register_futbol_handlers(
                        fake_app, fake_cfg, db, MagicMock(), fake_rtmp, futbol_scheduler=sched
                    )
                    cmd_fn = registered_msgs[0]
                    text_fn = registered_msgs[1]
                    cb_fn = registered_cbs[0]

                    matches = [
                        futbollibre.FutbolMatch(
                            match_id="m1",
                            sport="NHL",
                            title="Flyers vs Red Wings",
                            time_str="20:00",
                            channels=[futbollibre.FutbolChannelOption(name="Disney+ OP1")],
                        ),
                        futbollibre.FutbolMatch(
                            match_id="m2",
                            sport="NBA",
                            title="Lakers vs Celtics",
                            time_str="21:00",
                            channels=[futbollibre.FutbolChannelOption(name="ESPN 1")],
                        ),
                    ]
                    futbol_handlers.pending_futbol_agendas.clear()
                    msg = _FakeMsg("/futbol", uid=42)
                    with patch.object(
                        futbol_handlers,
                        "fetch_futbol_agenda",
                        AsyncMock(return_value=("https://futbollibrehoy.org", matches, [])),
                    ):
                        await cmd_fn(fake_app, msg)
                    agenda_id = next(iter(futbol_handlers.pending_futbol_agendas.keys()))

                    def _cq(data: str, uid: int = 42):
                        q = MagicMock()
                        q.data = data
                        q.from_user = MagicMock(id=uid, username="u")
                        q.message = msg
                        q.answer = AsyncMock()
                        return q

                    # Buscar en la agenda via texto
                    await cb_fn(fake_app, _cq(f"fut:search:{agenda_id}"))
                    q_msg = _FakeMsg("Lakers", uid=42)
                    await text_fn(fake_app, q_msg)
                    self.assertIn("Lakers vs Celtics", q_msg.edits[-1])
                    self.assertNotIn("Flyers vs Red Wings", q_msg.edits[-1])

                    # Limpiar filtro
                    await cb_fn(fake_app, _cq(f"fut:clearf:{agenda_id}"))
                    self.assertIn("Flyers vs Red Wings", msg.edits[-1])

                    # Amigo NO puede programar Auto-Live RTMP
                    q_deny = _cq(f"fut:schedset:{agenda_id}:0:live:10", uid=99)
                    await cb_fn(fake_app, q_deny)
                    self.assertEqual(await db.list_futbol_schedules(user_id=99), [])

                    # Dueño programa Auto-Live+DVR y luego lo ve y cancela
                    await cb_fn(fake_app, _cq(f"fut:schedm:{agenda_id}:0", uid=42))
                    await cb_fn(fake_app, _cq(f"fut:schedset:{agenda_id}:0:livedvr:10", uid=42))
                    owner_sc = await db.list_futbol_schedules(user_id=42)
                    self.assertEqual(len(owner_sc), 1)
                    self.assertEqual(owner_sc[0].action, "livedvr")

                    await cb_fn(fake_app, _cq(f"fut:scheds:{agenda_id}", uid=42))
                    self.assertIn("Flyers vs Red Wings", msg.edits[-1])

                    await cb_fn(fake_app, _cq(f"fut:scheddel:{agenda_id}:{owner_sc[0].schedule_id}", uid=42))
                    self.assertEqual(await db.list_futbol_schedules(user_id=42), [])

                    # Añadir favorito desde botón + texto y alternar
                    await cb_fn(fake_app, _cq(f"fut:favadd:{agenda_id}", uid=42))
                    await text_fn(fake_app, _FakeMsg("Real Madrid", uid=42))
                    favs = await db.list_futbol_favorites(user_id=42)
                    self.assertEqual(len(favs), 1)
                    await cb_fn(fake_app, _cq(f"fut:favlead:{agenda_id}:{favs[0].id}", uid=42))
                    self.assertEqual((await db.get_futbol_favorite(favs[0].id)).lead_minutes, 15)
                    await cb_fn(fake_app, _cq(f"fut:favdel:{agenda_id}:{favs[0].id}", uid=42))
                    self.assertEqual(await db.list_futbol_favorites(user_id=42), [])
                    await db.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
