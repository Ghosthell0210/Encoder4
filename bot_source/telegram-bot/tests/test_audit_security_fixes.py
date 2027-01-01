"""Regression tests for critical/high/medium audit fixes."""
from __future__ import annotations

import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_stubs() -> None:
    if str(BOT_ROOT / "tests") not in sys.path:
        sys.path.insert(0, str(BOT_ROOT / "tests"))
    import test_regression  # noqa: E402
    test_regression._ensure_external_stubs()
    h = sys.modules["hydrogram"]
    if not hasattr(h, "filters"):
        h.filters = types.SimpleNamespace(
            command=lambda *a, **kw: ("cmd", a),
            regex=lambda pat: ("regex", pat),
        )
    ht = sys.modules["hydrogram.types"]
    for attr in ("CallbackQuery", "Message", "InlineQuery"):
        if not hasattr(ht, attr):
            setattr(ht, attr, object)
    herr = sys.modules["hydrogram.errors"]
    for err_name in (
        "PasswordHashInvalid",
        "PhoneCodeExpired",
        "PhoneCodeInvalid",
        "PhoneNumberInvalid",
        "SessionPasswordNeeded",
    ):
        if not hasattr(herr, err_name):
            setattr(herr, err_name, type(err_name, (Exception,), {}))
    if "aiosqlite" not in sys.modules:
        asql = types.ModuleType("aiosqlite")
        asql.Connection = object
        asql.Row = object
        sys.modules["aiosqlite"] = asql


class TestAuditSecurityFixes(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_stubs()

    def test_manga_home_keyboard_exists_and_exposes_actions(self) -> None:
        from core import submanhwa
        from handlers import manga_handlers

        chaps = [
            submanhwa.SubmanhwaChapter(
                index=i,
                label=f"Capítulo {i}",
                url=f"https://submanhwa.com/serie/s/cap-{i}/",
                chapter_num=float(i),
            )
            for i in range(1, 5)
        ]
        manga = submanhwa.SubmanhwaManga(
            title="Solo Test",
            url="https://submanhwa.com/serie/solo-test/",
            chapters=chaps,
        )
        kb = manga_handlers.build_manga_home_keyboard(
            "mg1", manga, save_to_server=True, search_id="s1", direct_chapter_idx=2
        )
        cbs = [b.callback_data for r in kb.inline_keyboard for b in r]
        self.assertIn("manga:ep:mg1:2", cbs)
        self.assertIn("manga:ch:mg1:0", cbs)
        self.assertIn("manga:allzip:mg1", cbs)
        self.assertIn("manga:txt:mg1:0", cbs)
        self.assertIn("manga:dest:mg1:home:0", cbs)
        self.assertIn("manga:back_s:s1", cbs)
        self.assertIn("manga:close:mg1", cbs)

    def test_web_sniffer_does_not_disable_tls(self) -> None:
        src = (BOT_ROOT / "core" / "web_sniffer.py").read_text(encoding="utf-8")
        self.assertNotIn("ssl.CERT_NONE", src)
        self.assertNotIn("check_hostname = False", src)

    def test_git_updater_and_ffmpeg_bootstrap_validate_archive_members(self) -> None:
        git_src = (BOT_ROOT / "core" / "git_updater.py").read_text(encoding="utf-8")
        self.assertIn("is_relative_to(ext_root)", git_src)
        ff_src = (BOT_ROOT / "core" / "ffmpeg_bootstrap.py").read_text(encoding="utf-8")
        self.assertIn("is_relative_to(dest_root)", ff_src)
        self.assertIn("Enlace TAR inseguro bloqueado", ff_src)

    def test_sanitize_url_for_log_handles_bracketed_error_text(self) -> None:
        health_backup = importlib.import_module("core.health_backup")
        txt = "ERROR: [youtube] gqHR54zJwxc: Sign in to confirm you're not a bot"
        out = health_backup.sanitize_url_for_log(txt)
        self.assertNotEqual(out, "[url-invalida]")
        self.assertIn("[youtube]", out)

    def test_resolve_workspace_path_normalizes_backslashes(self) -> None:
        archive_tools = importlib.import_module("core.archive_tools")
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir()
            with self.assertRaises(PermissionError):
                archive_tools.resolve_workspace_path(ws, "a\\..\\..\\etc\\passwd")

    def test_queue_manager_get_job_owner_id(self) -> None:
        qm_mod = importlib.import_module("core.queue_manager")
        qm = object.__new__(qm_mod.QueueManager)
        qm._active = {"j1": types.SimpleNamespace(job_id="j1", user_id=101)}
        qm._pending = {"j2": types.SimpleNamespace(job_id="j2", user_id=202)}
        qm._batches = {"b1": types.SimpleNamespace(items={"x": types.SimpleNamespace(job=types.SimpleNamespace(job_id="j3", user_id=303))})}
        qm._password_prompts_by_job = {"j4": {"user_id": 404}}
        qm._low_disk_confirms_by_job = {"j5": {"user_id": 505}}
        self.assertEqual(qm.get_job_owner_id("j1"), 101)
        self.assertEqual(qm.get_job_owner_id("j2"), 202)
        self.assertEqual(qm.get_job_owner_id("j3"), 303)
        self.assertEqual(qm.get_job_owner_id("j4"), 404)
        self.assertEqual(qm.get_job_owner_id("j5"), 505)
        self.assertIsNone(qm.get_job_owner_id("missing"))

        qm._password_prompts_by_job["pw_active"] = {
            "user_id": 606, "future": types.SimpleNamespace(done=lambda: False)
        }
        qm._password_prompts_by_job["pw_missing_owner"] = {
            "user_id": None, "future": types.SimpleNamespace(done=lambda: False)
        }
        qm._password_prompts_by_job["pw_expired"] = {
            "user_id": 707, "future": types.SimpleNamespace(done=lambda: True)
        }
        qm._low_disk_confirms_by_job["ld_active"] = {
            "user_id": 808, "future": types.SimpleNamespace(done=lambda: False)
        }
        qm._low_disk_confirms_by_job["ld_missing_owner"] = {
            "user_id": None, "future": types.SimpleNamespace(done=lambda: False)
        }
        self.assertEqual(qm.get_password_prompt_owner_id("pw_active"), 606)
        self.assertIsNone(qm.get_password_prompt_owner_id("pw_missing_owner"))
        self.assertIsNone(qm.get_password_prompt_owner_id("pw_expired"))
        self.assertEqual(qm.get_low_disk_confirm_owner_id("ld_active"), 808)
        self.assertIsNone(qm.get_low_disk_confirm_owner_id("ld_missing_owner"))

    def test_user_callbacks_enforce_ownership_and_answer_unauthorized(self) -> None:
        src = (BOT_ROOT / "handlers" / "user_handlers.py").read_text(encoding="utf-8")
        # Each sensitive callback must delegate to the shared fail-closed guard.
        for fn_name in ("cb_host_folder", "cb_job", "cb_archive_password", "cb_low_disk_confirm"):
            start = src.index(f"async def {fn_name}(")
            next_handler = src.find("@app.on_callback_query", start + 1)
            chunk = src[start : next_handler if next_handler >= 0 else len(src)]
            self.assertIn("authorize_callback_owner(", chunk, f"Missing fail-closed guard in {fn_name}")
            self.assertIn("bot_owner_id=config.owner_id", chunk, f"Missing bot owner in {fn_name}")
            self.assertNotIn("if job_owner is not None and", chunk, f"Fail-open ownership check remains in {fn_name}")

        self.assertIn("get_password_prompt_owner_id(job_id)", src)
        self.assertIn("get_low_disk_confirm_owner_id(job_id)", src)
        self.assertIn("from handlers.callback_auth import authorize_callback_owner", src)

    def test_music_and_social_callbacks_enforce_ownership(self) -> None:
        mus_src = (BOT_ROOT / "handlers" / "music_handlers.py").read_text(encoding="utf-8")
        self.assertIn("def _owns_ctx(", mus_src)
        self.assertIn("callback_owner_matches", mus_src)
        self.assertIn("if not _owns_ctx(ctx_c):", mus_src)
        self.assertIn("if not _owns_ctx(tctx_c):", mus_src)
        owns_start = mus_src.index("def _owns_ctx(")
        owns_end = mus_src.index('if action == "close":', owns_start)
        self.assertNotIn("return True", mus_src[owns_start:owns_end])
        lyr_start = mus_src.index("async def cb_lyrics(")
        lyr_chunk = mus_src[lyr_start:]
        self.assertGreaterEqual(lyr_chunk.count("config.owner_id"), 2)

        soc_src = (BOT_ROOT / "handlers" / "social_handlers.py").read_text(encoding="utf-8")
        soc_start = soc_src.index("async def cb_social(")
        soc_chunk = soc_src[soc_start : soc_start + 1500]
        self.assertGreaterEqual(soc_chunk.count("config.owner_id"), 2)

    def test_pcgames_cache_cap_and_git_updater_precompiled_regexes(self) -> None:
        pc_src = (BOT_ROOT / "handlers" / "pcgames_handlers.py").read_text(encoding="utf-8")
        self.assertIn("_MAX_PCGAMES_SEARCHES", pc_src)
        self.assertIn("_MAX_PCGAMES_DETAILS", pc_src)
        self.assertIn("len(store) > limit", pc_src)

        gu_src = (BOT_ROOT / "core" / "git_updater.py").read_text(encoding="utf-8")
        for const in ("_TAG_NOVELTY_RE", "_TAG_REMOVAL_RE", "_TAG_FIX_RE", "_TAG_IMPROVEMENT_RE"):
            self.assertIn(f"{const} = re.compile(", gu_src)

        qm_src = (BOT_ROOT / "core" / "queue_manager.py").read_text(encoding="utf-8")
        self.assertIn("await asyncio.to_thread(shutil.rmtree, job_dir, True)", qm_src)
        arc_src = (BOT_ROOT / "core" / "archive_tools.py").read_text(encoding="utf-8")
        self.assertIn("await asyncio.to_thread(_dir_size_bytes, dest_dir)", arc_src)


if __name__ == "__main__":
    unittest.main()
