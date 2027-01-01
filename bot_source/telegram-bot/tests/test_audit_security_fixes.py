"""Regression tests for critical/high/medium audit fixes."""
from __future__ import annotations

import asyncio
import importlib
import importlib.abc
import importlib.machinery
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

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
        asql.__spec__ = importlib.machinery.ModuleSpec("aiosqlite", loader=None)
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
        for bad in (True, False, 101.9, 101.0, float("nan"), float("inf"), "101", " 101 ", "1_0_1", "101.9"):
            self.assertIsNone(qm._validated_owner_id(bad), f"Expected None for {bad!r}")
        qm._active["j_bool"] = types.SimpleNamespace(job_id="j_bool", user_id=True)
        qm._active["j_float"] = types.SimpleNamespace(job_id="j_float", user_id=101.9)
        qm._active["j_str"] = types.SimpleNamespace(job_id="j_str", user_id="101")
        self.assertIsNone(qm.get_job_owner_id("j_bool"))
        self.assertIsNone(qm.get_job_owner_id("j_float"))
        self.assertIsNone(qm.get_job_owner_id("j_str"))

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
        self.assertIn("from handlers.callback_auth import authorize_callback_owner", soc_src)
        soc_start = soc_src.index("async def cb_social(")
        soc_chunk = soc_src[soc_start : soc_start + 1500]
        self.assertIn("authorize_callback_owner(", soc_chunk)
        self.assertIn("bot_owner_id=config.owner_id", soc_chunk)

    def test_temporary_callbacks_runtime_fail_closed(self) -> None:
        class _FilterExpr:
            def __or__(self, _other): return self
            def __ror__(self, _other): return self
            def __and__(self, _other): return self
            def __rand__(self, _other): return self
            def __invert__(self): return self
            def __call__(self, *_a, **_kw): return self

        class _Filters:
            def __getattr__(self, _name):
                return _FilterExpr()

        class _StubMod(types.ModuleType):
            def __init__(self, name: str) -> None:
                super().__init__(name)
                self.__path__ = []
                self.__spec__ = importlib.machinery.ModuleSpec(name, loader=None, is_package=True)

            def __getattr__(self, _name: str):
                return types.SimpleNamespace

        stub_roots = {
            "aiofiles", "cloudscraper", "bs4", "lxml", "py7zr", "rarfile",
            "playwright", "curl_cffi", "cryptg", "tgcrypto", "mutagen", "PIL", "yt_dlp",
        }
        orig_hydro = sys.modules.get("hydrogram")
        orig_filters = getattr(orig_hydro, "filters", None)
        orig_meta = list(sys.meta_path)
        added_mods: list[str] = []

        class _TempFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
            def find_spec(self, fullname, path, target=None):
                root = fullname.split(".", 1)[0]
                if root in stub_roots or fullname.startswith("hydrogram.file_id") or fullname.startswith("hydrogram.raw"):
                    return importlib.machinery.ModuleSpec(fullname, self, is_package=True)
                return None

            def create_module(self, spec):
                added_mods.append(spec.name)
                return _StubMod(spec.name)

            def exec_module(self, _module):
                pass

        sys.meta_path.append(_TempFinder())
        try:
            h = sys.modules["hydrogram"]
            h.filters = _Filters()
            h_types = sys.modules["hydrogram.types"]
            for attr in ("BotCommand", "InputMediaPhoto", "InlineQueryResultArticle", "InputTextMessageContent"):
                if not hasattr(h_types, attr):
                    setattr(h_types, attr, object)
            aio = sys.modules["aiohttp"]
            for attr in ("ClientError", "ClientResponseError"):
                if not hasattr(aio, attr):
                    setattr(aio, attr, Exception)

            user_handlers = importlib.import_module("handlers.user_handlers")
            social_handlers = importlib.import_module("handlers.social_handlers")

            class _DummyApp:
                def __init__(self) -> None:
                    self.callbacks: dict[str, object] = {}

                def on_message(self, *_a, **_kw):
                    return lambda fn: fn

                def on_inline_query(self, *_a, **_kw):
                    return lambda fn: fn

                def on_callback_query(self, *_a, **_kw):
                    def dec(fn):
                        self.callbacks[fn.__name__] = fn
                        return fn
                    return dec

            class _FakeMsg:
                def __init__(self) -> None:
                    self.chat = types.SimpleNamespace(id=50, type="private")
                    self.id = 10
                    self.deleted = False
                    self.edited: list[str] = []
                    self.markup_edits: list[object] = []

                async def delete(self) -> None:
                    self.deleted = True

                async def edit_text(self, text: str, **_kw) -> None:
                    self.edited.append(text)

                async def edit_media(self, *_a, **_kw) -> None:
                    self.edited.append("media")

                async def edit_reply_markup(self, markup=None) -> None:
                    self.markup_edits.append(markup)

            class _FakeQuery:
                def __init__(self, uid, data: str) -> None:
                    self.from_user = types.SimpleNamespace(id=uid) if uid is not None else None
                    self.data = data
                    self.message = _FakeMsg()
                    self.answers: list[tuple[str, bool]] = []

                async def answer(self, text: str = "", show_alert: bool = False) -> None:
                    self.answers.append((text, show_alert))

            cfg = types.SimpleNamespace(owner_id=900, bin_dir=Path("."), work_dir=Path("."), data_dir=Path("."))
            db = types.SimpleNamespace(
                is_authorized=AsyncMock(return_value=True),
                get_user=AsyncMock(return_value=None),
                get_default_options=AsyncMock(return_value={}),
            )
            qm = types.SimpleNamespace(pending_retry_jobs={}, enqueue=AsyncMock(return_value=1))
            u_app = _DummyApp()
            user_handlers.register_user_handlers(u_app, cfg, db, qm, types.SimpleNamespace())
            s_app = _DummyApp()
            social_handlers.register_social_handlers(s_app, cfg, db, qm)

            cb_est = u_app.callbacks["cb_estrenos"]
            cb_comp = u_app.callbacks["cb_compucali_search"]
            cb_ytb = u_app.callbacks["cb_youtube_search"]
            cb_srvr = u_app.callbacks["cb_server_retry"]
            cb_soc = s_app.callbacks["cb_social"]

            def _closure_dict(fn, name: str):
                return dict(zip(fn.__code__.co_freevars, (c.cell_contents for c in fn.__closure__ or ())))[name]

            pending_catalogs = _closure_dict(
                _closure_dict(cb_est, "_handle_catalog_callback"),
                "pending_catalogs",
            )
            pending_searches = _closure_dict(cb_comp, "pending_searches")
            pending_ytb = _closure_dict(cb_ytb, "pending_youtube_searches")
            pending_soc = social_handlers.pending_social_items

            # Reset stores safely after test.
            self.addCleanup(pending_catalogs.clear)
            self.addCleanup(pending_searches.clear)
            self.addCleanup(pending_ytb.clear)
            self.addCleanup(pending_soc.clear)

            async def _exercise() -> None:
                # 1) _handle_catalog_callback (via cb_estrenos): cancel/noop/pg/pick
                cat_item = types.SimpleNamespace(title="Demo", url="https://example.com/item")
                pending_catalogs["c1"] = {
                    "user_id": 101, "user_label": "u1", "chat_id": 50,
                    "site": "compucalitv", "route_type": "estrenos", "period": "week",
                    "items": [cat_item], "page": 0,
                }
                pending_catalogs["c_bad"] = {
                    "user_id": "bad", "user_label": "u1", "chat_id": 50,
                    "site": "compucalitv", "route_type": "estrenos", "period": "week",
                    "items": [cat_item], "page": 0,
                }
                pending_catalogs["c_bool"] = {
                    "user_id": True, "user_label": "u1", "chat_id": 50,
                    "site": "compucalitv", "route_type": "estrenos", "period": "week",
                    "items": [cat_item], "page": 0,
                }
                with patch.object(user_handlers, "probe_url_info", new=AsyncMock()) as probe_mock:
                    for uid, data, tok in (
                        (202, "est:cancel:c1", "c1"),
                        (202, "est:noop:c1", "c1"),
                        (202, "est:pg:c1:2", "c1"),
                        (202, "est:pick:c1:0", "c1"),
                        (101, "est:cancel:c_missing", "c_missing"),
                        (101, "est:cancel:c_bad", "c_bad"),
                        (1, "est:cancel:c_bool", "c_bool"),
                        (None, "est:cancel:c1", "c1"),
                    ):
                        q = _FakeQuery(uid, data)
                        await cb_est(u_app, q)
                        self.assertEqual(len(q.answers), 1)
                        self.assertTrue(q.answers[0][1])
                        self.assertFalse(q.message.deleted)
                        self.assertEqual(q.message.edited, [])
                        if tok != "c_missing":
                            self.assertIn(tok, pending_catalogs)
                    self.assertEqual(pending_catalogs["c1"]["page"], 0)
                    probe_mock.assert_not_awaited()
                    # Owner & bot_owner can cancel
                    q_owner = _FakeQuery(101, "est:cancel:c1")
                    await cb_est(u_app, q_owner)
                    self.assertNotIn("c1", pending_catalogs)
                    self.assertTrue(q_owner.message.deleted)
                    pending_catalogs["c2"] = {
                        "user_id": 101, "user_label": "u1", "chat_id": 50,
                        "site": "compucalitv", "route_type": "estrenos", "period": "week",
                        "items": [cat_item], "page": 0,
                    }
                    q_admin = _FakeQuery(900, "est:cancel:c2")
                    await cb_est(u_app, q_admin)
                    self.assertNotIn("c2", pending_catalogs)

                # 2) cb_social: close & download denied on stranger/missing/null/bool/invalid
                fake_soc_item = types.SimpleNamespace(platform_label="TikTok")
                pending_soc["s1"] = {"uid": 101, "item": fake_soc_item, "ts": 1.0}
                pending_soc["s_none"] = {"uid": None, "item": fake_soc_item, "ts": 1.0}
                pending_soc["s_bool"] = {"uid": True, "item": fake_soc_item, "ts": 1.0}
                with patch.object(social_handlers, "download_social_video", new=AsyncMock()) as dl_mock:
                    for uid, data, tok in (
                        (202, "soc:close:s1", "s1"),
                        (202, "soc:vid:s1", "s1"),
                        (101, "soc:close:s_missing", "s_missing"),
                        (101, "soc:close:s_none", "s_none"),
                        (1, "soc:close:s_bool", "s_bool"),
                        (None, "soc:vid:s1", "s1"),
                    ):
                        q = _FakeQuery(uid, data)
                        await cb_soc(s_app, q)
                        self.assertEqual(len(q.answers), 1)
                        self.assertTrue(q.answers[0][1])
                        self.assertFalse(q.message.deleted)
                        if tok != "s_missing":
                            self.assertIn(tok, pending_soc)
                    dl_mock.assert_not_awaited()
                    q_soc_ok = _FakeQuery(101, "soc:close:s1")
                    await cb_soc(s_app, q_soc_ok)
                    self.assertNotIn("s1", pending_soc)
                    self.assertTrue(q_soc_ok.message.deleted)

                # 3) cb_compucali_search
                pending_searches["q1"] = {
                    "user_id": 101, "user_label": "u1", "chat_id": 50,
                    "query": "test", "results": [], "filter": "all", "page": 0,
                }
                for uid, data in (
                    (202, "srch:cancel:q1"),
                    (202, "srch:noop:q1"),
                    (202, "srch:flt:q1:movies"),
                    (101, "srch:cancel:missing"),
                    (None, "srch:cancel:q1"),
                ):
                    q = _FakeQuery(uid, data)
                    await cb_comp(u_app, q)
                    self.assertTrue(q.answers[0][1])
                    self.assertIn("q1", pending_searches)
                    self.assertEqual(q.message.edited, [])
                self.assertEqual(pending_searches["q1"]["filter"], "all")
                q_comp_admin = _FakeQuery(900, "srch:cancel:q1")
                await cb_comp(u_app, q_comp_admin)
                self.assertNotIn("q1", pending_searches)

                # 4) cb_youtube_search
                pending_ytb["y1"] = {
                    "user_id": 101, "user_label": "u1", "chat_id": 50,
                    "query": "demo", "results": [types.SimpleNamespace(title="V", url="https://youtube.com/watch?v=abc")],
                    "exclude_shorts": True, "page": 0,
                }
                pending_ytb["y_bool"] = {
                    "user_id": True, "user_label": "u1", "chat_id": 50,
                    "query": "demo", "results": [], "exclude_shorts": True, "page": 0,
                }
                with patch.object(user_handlers, "probe_url_info", new=AsyncMock()) as yt_probe_mock:
                    for uid, data in (
                        (202, "ytb:cancel:y1"),
                        (202, "ytb:noop:y1"),
                        (202, "ytb:pg:y1:1"),
                        (202, "ytb:pick:y1:0"),
                        (1, "ytb:cancel:y_bool"),
                        (101, "ytb:cancel:missing"),
                    ):
                        q = _FakeQuery(uid, data)
                        await cb_ytb(u_app, q)
                        self.assertTrue(q.answers[0][1])
                        self.assertIn("y1", pending_ytb)
                        self.assertEqual(q.message.edited, [])
                    yt_probe_mock.assert_not_awaited()
                self.assertIn("y_bool", pending_ytb)
                q_yt_ok = _FakeQuery(101, "ytb:cancel:y1")
                await cb_ytb(u_app, q_yt_ok)
                self.assertNotIn("y1", pending_ytb)

                # 5) cb_server_retry (owner lives on rctx["job"].user_id; qm lacks get_job_owner_id)
                fake_job = types.SimpleNamespace(
                    user_id=101, user_label="u1", chat_id=50, filename="ep.mp4",
                    preserve_filename=False, options=types.SimpleNamespace(
                        to_dict=lambda: {}, watermark_text="", watermark_pos="br", send_as_document=False
                    ),
                    source_url="https://example.com/ep", download_max_height=1080,
                    download_headers={}, download_cookies=[], download_audio_lang="",
                    action_kind="leech", expect_video=True, save_to_server=False,
                    try_dvr=False, dedup_key="", poster_url="", media_meta={}, strict_resolution=False,
                )
                qm.pending_retry_jobs["r1"] = {"job": fake_job, "candidates": [], "tried_urls": []}
                qm.pending_retry_jobs["r_bad"] = {"job": types.SimpleNamespace(user_id=None), "candidates": [], "tried_urls": []}
                for uid, data in (
                    (202, "srvr:cancel:r1"),
                    (202, "srvr:auto:r1"),
                    (101, "srvr:cancel:r_bad"),
                    (101, "srvr:cancel:missing"),
                    (None, "srvr:auto:r1"),
                ):
                    q = _FakeQuery(uid, data)
                    await cb_srvr(u_app, q)
                    self.assertTrue(q.answers[0][1])
                    self.assertEqual(q.message.markup_edits, [])
                    self.assertIn("r1", qm.pending_retry_jobs)
                self.assertIn("r_bad", qm.pending_retry_jobs)
                qm.enqueue.assert_not_awaited()
                q_r_ok = _FakeQuery(101, "srvr:cancel:r1")
                await cb_srvr(u_app, q_r_ok)
                self.assertNotIn("r1", qm.pending_retry_jobs)

            asyncio.run(_exercise())
        finally:
            sys.meta_path[:] = orig_meta
            for mod_name in added_mods:
                sys.modules.pop(mod_name, None)
            if orig_hydro is not None and orig_filters is not None:
                orig_hydro.filters = orig_filters
            elif orig_hydro is not None and hasattr(orig_hydro, "filters"):
                delattr(orig_hydro, "filters")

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
