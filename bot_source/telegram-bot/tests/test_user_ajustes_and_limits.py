"""Pruebas para /ajustes, límites estrictos por usuario y techos asignados en /users."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

_BOT_ROOT = Path(__file__).resolve().parent.parent
if str(_BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(_BOT_ROOT))
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

import importlib.util  # noqa: E402
import types  # noqa: E402

_ensure_external_stubs()

if importlib.util.find_spec("aiosqlite") is None:
    _aiosql_stub = types.ModuleType("aiosqlite")
    _aiosql_stub.Connection = object  # type: ignore[attr-defined]
    _aiosql_stub.Row = object  # type: ignore[attr-defined]
    sys.modules["aiosqlite"] = _aiosql_stub

import hydrogram.errors as _herr  # noqa: E402
for _err_name in ("PasswordHashInvalid", "PhoneCodeExpired", "PhoneCodeInvalid", "PhoneNumberInvalid", "SessionPasswordNeeded"):
    if not hasattr(_herr, _err_name):
        setattr(_herr, _err_name, type(_err_name, (Exception,), {}))

from core import database as db_mod  # noqa: E402
from core import ui_helpers  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from core.queue_manager import CompressionJob, QueueManager  # noqa: E402


class _MemorySettingsDB:
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.settings: dict[str, str] = dict(initial or {})

    async def get_setting(self, key: str, default: str = "") -> str:
        return self.settings.get(key, default)

    async def set_setting(self, key: str, value: str) -> None:
        self.settings[key] = value

    async def get_all_settings(self) -> dict[str, str]:
        return dict(self.settings)


def _make_queue_manager(
    *,
    global_jobs: int = 3,
    global_user_cap: int = 3,
    settings: dict[str, str] | None = None,
) -> tuple[QueueManager, _MemorySettingsDB]:
    td = Path(tempfile.gettempdir())
    cfg = SimpleNamespace(
        max_concurrent_jobs=global_jobs,
        max_user_concurrent_jobs=global_user_cap,
        max_cpu_threads=6,
        fast_transfer_workers=1,
        fast_transfer_sockets=1,
        work_dir=td,
        disk_reserve_gb=0.0,
        owner_id=100,
    )
    mem_db = _MemorySettingsDB(settings)
    qm = QueueManager(
        client=SimpleNamespace(),  # type: ignore[arg-type]
        config=cfg,  # type: ignore[arg-type]
        db=mem_db,  # type: ignore[arg-type]
        direct_store=SimpleNamespace(),  # type: ignore[arg-type]
        user_session=SimpleNamespace(),  # type: ignore[arg-type]
    )
    return qm, mem_db


def _make_job(job_id: str, user_id: int, filename: str = "cap.mp4") -> CompressionJob:
    return CompressionJob(
        job_id=job_id,
        user_id=user_id,
        user_label=f"User{user_id}",
        chat_id=user_id,
        status_message=None,
        filename=filename,
        options=CompressionOptions(),
    )


class TestUserAjustesAndLimits(unittest.TestCase):
    def test_backup_mirror_whitelists_per_user_concurrency_keys(self) -> None:
        self.assertTrue(db_mod.is_safe_backup_setting_key("user_max_jobs:12345"))
        self.assertTrue(db_mod.is_safe_backup_setting_key("user_pref_jobs:987654"))
        self.assertFalse(db_mod.is_safe_backup_setting_key("user_max_jobs:abc"))
        self.assertFalse(db_mod.is_safe_backup_setting_key("user_pref_jobs:"))
        self.assertFalse(db_mod.is_safe_backup_setting_key("user_max_jobs:12token3"))

    def test_strict_per_user_limit_runs_single_user_fifo_in_order(self) -> None:
        async def _run() -> None:
            qm, mem_db = _make_queue_manager(global_jobs=3, global_user_cap=3)
            applied = await qm.set_user_pref_cap(1001, 1)
            self.assertEqual(applied, 1)
            self.assertEqual(mem_db.settings["user_pref_jobs:1001"], "1")

            j1 = _make_job("ep1", 1001, "ep01.mp4")
            j2 = _make_job("ep2", 1001, "ep02.mp4")
            j3 = _make_job("ep3", 1001, "ep03.mp4")
            qm._pending = {j1.job_id: j1, j2.job_id: j2, j3.job_id: j3}

            first = qm._select_next_fair_job_locked()
            self.assertIsNotNone(first)
            assert first is not None
            self.assertEqual(first.job_id, "ep1")
            qm._active[first.job_id] = first

            # Con workers libres, NO debe iniciar ep2 mientras ep1 siga activo (estricto 1/1)
            blocked = qm._select_next_fair_job_locked()
            self.assertIsNone(blocked)
            self.assertEqual(qm.get_user_job_counts(1001), (1, 2))

            # Al terminar ep1 debe salir ep2 y luego ep3 en orden exacto FIFO
            qm._active.pop("ep1")
            second = qm._select_next_fair_job_locked()
            self.assertIsNotNone(second)
            assert second is not None
            self.assertEqual(second.job_id, "ep2")
            qm._active[second.job_id] = second
            self.assertIsNone(qm._select_next_fair_job_locked())

            qm._active.pop("ep2")
            third = qm._select_next_fair_job_locked()
            self.assertIsNotNone(third)
            assert third is not None
            self.assertEqual(third.job_id, "ep3")

        asyncio.run(_run())

    def test_other_user_not_blocked_by_throttled_user(self) -> None:
        async def _run() -> None:
            qm, _mem_db = _make_queue_manager(global_jobs=3, global_user_cap=3)
            await qm.set_user_pref_cap(1001, 1)

            a1 = _make_job("a1", 1001)
            a2 = _make_job("a2", 1001)
            b1 = _make_job("b1", 2002)
            b2 = _make_job("b2", 2002)
            qm._pending = {a1.job_id: a1, a2.job_id: a2, b1.job_id: b1, b2.job_id: b2}

            pick1 = qm._select_next_fair_job_locked()
            self.assertIsNotNone(pick1)
            assert pick1 is not None
            self.assertEqual(pick1.job_id, "a1")
            qm._active[pick1.job_id] = pick1

            # Usuario B sí puede usar workers libres aunque Usuario A esté en su tope 1/1
            pick2 = qm._select_next_fair_job_locked()
            self.assertIsNotNone(pick2)
            assert pick2 is not None
            self.assertEqual(pick2.user_id, 2002)
            qm._active[pick2.job_id] = pick2

            pick3 = qm._select_next_fair_job_locked()
            self.assertIsNotNone(pick3)
            assert pick3 is not None
            self.assertEqual(pick3.user_id, 2002)
            qm._active[pick3.job_id] = pick3
            self.assertEqual(qm.get_user_job_counts(1001), (1, 1))
            self.assertEqual(qm.get_user_job_counts(2002), (2, 0))

        asyncio.run(_run())

    def test_owner_ceiling_clamps_user_preference_and_reloads_from_db(self) -> None:
        async def _run() -> None:
            qm, mem_db = _make_queue_manager(
                global_jobs=6,
                global_user_cap=4,
                settings={
                    "user_max_jobs:77": "2",
                    "user_pref_jobs:77": "4",
                    "user_max_jobs:88": "invalido",
                    "user_pref_jobs:abc": "2",
                },
            )
            await qm.load_user_concurrency_overrides()
            self.assertEqual(qm.get_user_effective_ceiling(77), 2)
            self.assertEqual(qm.get_user_effective_concurrency(77), 2)
            self.assertEqual(qm.get_user_effective_ceiling(88), 4)

            # Usuario no puede superar su techo asignado (2)
            applied = await qm.set_user_pref_cap(77, 5)
            self.assertEqual(applied, 2)
            self.assertEqual(mem_db.settings["user_pref_jobs:77"], "2")

            # Dueño baja techo a 1 -> efectivo baja a 1 automáticamente
            await qm.set_user_max_cap(77, 1)
            self.assertEqual(qm.get_user_effective_ceiling(77), 1)
            self.assertEqual(qm.get_user_effective_concurrency(77), 1)

            # Dueño vuelve a global (None) -> recupera el valor global (4) y se respeta pref guardada (2)
            await qm.set_user_max_cap(77, None)
            self.assertEqual(qm.get_user_effective_ceiling(77), 4)
            self.assertEqual(qm.get_user_effective_concurrency(77), 2)
            self.assertEqual(mem_db.settings["user_max_jobs:77"], "")

        asyncio.run(_run())

    def test_settings_card_and_keyboard_expose_all_safe_user_controls(self) -> None:
        card = ui_helpers.format_user_settings_card(
            auto_mode=True,
            canal_label="Mi Canal",
            has_thumb=True,
            watermark_text="@Test",
            watermark_pos="tr",
            watched_count=2,
            eff_conc=1,
            user_ceiling=3,
            global_user_cap=3,
            has_custom_cap=False,
            active_jobs=1,
            pending_jobs=4,
            send_as_document=True,
            ls_capture_mode=True,
            has_personal_channel=True,
        )
        self.assertIn("1 / 3", card)
        self.assertIn("estricto en orden", card)
        self.assertIn("1 activo(s) · 4 en cola", card)
        self.assertIn("Documento", card)
        self.assertIn("Captura `/ls`", card)
        self.assertIn("(propio)", card)
        self.assertNotIn("global · global", card)

        kb = ui_helpers.build_user_settings_keyboard(
            auto_mode=True,
            has_thumb=True,
            has_watermark=True,
            eff_conc=1,
            user_ceiling=3,
            send_as_document=True,
            ls_capture_mode=True,
            has_personal_channel=True,
            watermark_pos="tr",
        )
        cbs = [
            getattr(btn, "callback_data", "")
            for row in kb.inline_keyboard
            for btn in row
        ]
        for expected_cb in (
            "menu:ujobs:1",
            "menu:ujobs:2",
            "menu:ujobs:3",
            "menu:toggle_doc",
            "menu:toggle_auto_cfg",
            "menu:toggle_lscapture",
            "menu:cycle_wm_pos",
            "menu:del_wm",
            "menu:del_thumb",
            "menu:clear_canal",
        ):
            self.assertIn(expected_cb, cbs)
        self.assertNotIn("menu:ujobs:4", cbs)

        # Techo > 6 usa selector compacto (- / actual/techo / +)
        kb_hi = ui_helpers.build_user_settings_keyboard(
            auto_mode=False,
            has_thumb=False,
            has_watermark=False,
            eff_conc=4,
            user_ceiling=8,
        )
        hi_cbs = [
            getattr(btn, "callback_data", "")
            for row in kb_hi.inline_keyboard
            for btn in row
        ]
        self.assertIn("menu:ujobs:3", hi_cbs)
        self.assertIn("menu:ujobs:4", hi_cbs)
        self.assertIn("menu:ujobs:5", hi_cbs)


if __name__ == "__main__":
    unittest.main()
