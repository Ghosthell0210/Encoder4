from __future__ import annotations

import asyncio
import importlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()


class _FakeBadRequest(Exception):
    pass


def _ensure_ui_and_handler_stubs() -> None:
    import hydrogram
    from hydrogram import enums, errors, types as h_types

    for type_name in ("CallbackQuery", "InlineKeyboardButton", "InlineKeyboardMarkup", "Message"):
        if not hasattr(h_types, type_name):
            setattr(h_types, type_name, type(type_name, (), {}))

    if not hasattr(errors, "BadRequest"):
        errors.BadRequest = _FakeBadRequest  # type: ignore[attr-defined]
    if not hasattr(errors, "FloodWait"):
        class _FloodWait(Exception):
            def __init__(self, value: int = 1) -> None:
                self.value = value
        errors.FloodWait = _FloodWait  # type: ignore[attr-defined]
    if not hasattr(errors, "MessageNotModified"):
        class _MessageNotModified(Exception):
            pass
        errors.MessageNotModified = _MessageNotModified  # type: ignore[attr-defined]
    for err_name in (
        "PasswordHashInvalid",
        "PhoneCodeExpired",
        "PhoneCodeInvalid",
        "PhoneNumberInvalid",
        "SessionPasswordNeeded",
        "RPCError",
    ):
        if not hasattr(errors, err_name):
            setattr(errors, err_name, type(err_name, (Exception,), {}))
    if not hasattr(enums, "ChatType"):
        class _ChatType:
            PRIVATE = "private"
            GROUP = "group"
            SUPERGROUP = "supergroup"
            CHANNEL = "channel"
        enums.ChatType = _ChatType  # type: ignore[attr-defined]
    if not hasattr(enums, "ParseMode"):
        class _ParseMode:
            MARKDOWN = "PARSE_MODE_MARKDOWN"
            HTML = "PARSE_MODE_HTML"
            DISABLED = "PARSE_MODE_DISABLED"
        enums.ParseMode = _ParseMode  # type: ignore[attr-defined]
    if not hasattr(hydrogram, "filters"):
        class _FilterExpr:
            def __and__(self, _other):
                return self

            def __invert__(self):
                return self

            def __or__(self, _other):
                return self

        class _Filters:
            private = _FilterExpr()
            text = _FilterExpr()
            video = _FilterExpr()
            document = _FilterExpr()
            animation = _FilterExpr()
            photo = _FilterExpr()

            @staticmethod
            def command(cmds):
                fe = _FilterExpr()
                fe.commands = list(cmds) if isinstance(cmds, (list, tuple, set)) else [cmds]  # type: ignore[attr-defined]
                return fe

            @staticmethod
            def regex(pat):
                fe = _FilterExpr()
                fe.pattern = pat  # type: ignore[attr-defined]
                return fe

        hydrogram.filters = _Filters()  # type: ignore[attr-defined]
    if "aiosqlite" not in sys.modules:
        try:
            importlib.import_module("aiosqlite")
        except ImportError:
            import types
            aio_mod = types.ModuleType("aiosqlite")
            aio_mod.Connection = object  # type: ignore[attr-defined]
            aio_mod.Row = dict  # type: ignore[attr-defined]
            aio_mod.connect = AsyncMock()  # type: ignore[attr-defined]
            sys.modules["aiosqlite"] = aio_mod


_ensure_ui_and_handler_stubs()

from config import BotConfig  # noqa: E402
from core import archive_tools, donghua_search, git_updater, ui_helpers, unified_search, uploader  # noqa: E402
from core.compucalitv import CompucaliCatalogItem  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from core.host_extractors import BrowserDownloadRequiredError, ExtractedHostLink  # noqa: E402
from core.queue_manager import CompressionJob, QueueManager  # noqa: E402
from handlers import user_handlers  # noqa: E402


class TestPhase2UIAndHydrogramFixes(unittest.IsolatedAsyncioTestCase):
    async def test_safe_send_photo_card_never_passes_markdown_string_and_falls_back(self) -> None:
        from hydrogram.enums import ParseMode

        seen_modes: list[object] = []

        class _PhotoMsg:
            async def reply_photo(self, **kwargs):
                pm = kwargs.get("parse_mode")
                seen_modes.append(pm)
                if len(seen_modes) == 1:
                    raise ui_helpers.BadRequest("ENTITY_BOUNDS_INVALID")
                return SimpleNamespace(caption=kwargs.get("caption"), reply_markup=kwargs.get("reply_markup"))

            async def reply_text(self, text: str, **kwargs):
                return SimpleNamespace(text=text, reply_markup=kwargs.get("reply_markup"))

        msg = _PhotoMsg()
        res = await ui_helpers.safe_send_photo_card(
            msg,
            "https://example.com/poster.jpg",
            "🎬 **Película** (`2026`)",
        )
        self.assertEqual(seen_modes, [None, ParseMode.DISABLED])
        self.assertNotIn("Markdown", seen_modes)
        self.assertNotIn("**", res.caption)
        self.assertIn("Película", res.caption)

    async def test_safe_edit_panel_uses_enum_and_strips_markdown_on_bad_request(self) -> None:
        from hydrogram.enums import ParseMode

        seen_modes: list[object] = []

        class _EditableMsg:
            photo = None
            caption = None

            async def edit_text(self, text: str, **kwargs):
                pm = kwargs.get("parse_mode")
                seen_modes.append(pm)
                if pm is None:
                    raise ui_helpers.BadRequest("ENTITY_BOUNDS_INVALID")
                return SimpleNamespace(text=text)

        await ui_helpers.safe_edit_panel(_EditableMsg(), "🔥 **Ranking**\n`abc`")
        self.assertEqual(seen_modes, [None, ParseMode.DISABLED])
        self.assertNotIn("Markdown", seen_modes)


class TestPhase2CompucaliCatalogAndSaveFlow(unittest.IsolatedAsyncioTestCase):
    def _build_env(self, tmp_dir: Path):
        class _FakeApp:
            def __init__(self) -> None:
                self.handlers: list[tuple[str, object, object]] = []

            def on_message(self, flt):
                def _dec(fn):
                    self.handlers.append(("message", flt, fn))
                    return fn
                return _dec

            def on_callback_query(self, flt):
                def _dec(fn):
                    self.handlers.append(("callback", flt, fn))
                    return fn
                return _dec

        class _FakeMsg:
            def __init__(self, text: str = "", uid: int = 100, chat_type: str = "supergroup", has_photo: bool = False) -> None:
                self.text = text
                self.caption = ""
                self.photo = object() if has_photo else None
                self.chat = SimpleNamespace(id=-100999 if chat_type != "private" else uid, type=chat_type)
                self.from_user = SimpleNamespace(id=uid, username="tester", first_name="Tester")
                self.reply_markup = None
                self.replies: list[_FakeMsg] = []
                self.photo_replies: list[_FakeMsg] = []
                self.deleted = False

            async def reply_text(self, text: str, **kwargs):
                m = _FakeMsg(text, self.from_user.id, chat_type="private")
                m.reply_markup = kwargs.get("reply_markup")
                self.replies.append(m)
                return m

            async def reply_photo(self, photo: str, **kwargs):
                m = _FakeMsg("", self.from_user.id, chat_type="private", has_photo=True)
                m.caption = kwargs.get("caption", "")
                m.reply_markup = kwargs.get("reply_markup")
                self.photo_replies.append(m)
                return m

            async def edit_text(self, text: str, **kwargs):
                self.text = text
                self.reply_markup = kwargs.get("reply_markup")
                return self

            async def edit_caption(self, caption: str, **kwargs):
                self.caption = caption
                self.reply_markup = kwargs.get("reply_markup")
                return self

            async def edit_reply_markup(self, reply_markup=None):
                self.reply_markup = reply_markup
                return self

            async def delete(self):
                self.deleted = True

        class _FakeDB:
            async def is_authorized(self, _uid: int, _owner_id: int = 0) -> bool:
                return True

            async def get_user(self, _uid: int):
                return SimpleNamespace(watermark_text="", watermark_pos="br", send_as_document=False, auto_mode=False)

            async def get_default_options(self, _uid: int) -> dict:
                return {}

        class _FakeQM:
            def __init__(self) -> None:
                self.enqueued: list[CompressionJob] = []

            async def enqueue(self, job: CompressionJob) -> int:
                self.enqueued.append(job)
                return len(self.enqueued)

        cfg = BotConfig(
            api_id=1,
            api_hash="h",
            bot_token="1:t",
            owner_id=100,
            data_dir=tmp_dir,
            work_dir=tmp_dir / "w",
            links_dir=tmp_dir / "l",
            workspace_dir=tmp_dir / "ws",
            bin_dir=tmp_dir / "b",
            db_path=tmp_dir / "bot.db",
        )
        fake_app = _FakeApp()
        fake_qm = _FakeQM()
        user_handlers.register_user_handlers(
            fake_app, cfg, _FakeDB(), fake_qm, SimpleNamespace(), CompressionOptions()
        )
        return fake_app, fake_qm, _FakeMsg

    async def test_estrenos_ranking_work_in_group_and_homepage_url_and_photo_ficha_enqueue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_app, fake_qm, FakeMsg = self._build_env(Path(tmp))

            cmd_estrenos = next(fn for k, _f, fn in fake_app.handlers if k == "message" and fn.__name__ == "cmd_estrenos")
            cmd_ranking = next(fn for k, _f, fn in fake_app.handlers if k == "message" and fn.__name__ == "cmd_ranking")
            cb_estrenos = next(fn for k, _f, fn in fake_app.handlers if k == "callback" and fn.__name__ == "cb_estrenos")
            on_text = [fn for k, _f, fn in fake_app.handlers if k == "message"][-1]
            cb_url_q = next(fn for k, _f, fn in fake_app.handlers if k == "callback" and fn.__name__ == "cb_url_quality")

            # Verify /estrenos & /ranking filters do not restrict to private chat only
            est_flt = next(flt for k, flt, fn in fake_app.handlers if k == "message" and fn.__name__ == "cmd_estrenos")
            rnk_flt = next(flt for k, flt, fn in fake_app.handlers if k == "message" and fn.__name__ == "cmd_ranking")
            self.assertEqual(set(getattr(est_flt, "commands", [])), {"estrenos", "novedades"})
            self.assertEqual(set(getattr(rnk_flt, "commands", [])), {"ranking", "top"})

            sample_items = [
                CompucaliCatalogItem(
                    post_id=i + 1,
                    title=f"Estreno {i + 1}",
                    original_title=f"Estreno {i + 1}",
                    slug=f"estreno-{i + 1}",
                    url=f"https://compucalitv.tv/peliculas/estreno-{i + 1}",
                    post_type="movies" if i % 2 == 0 else "tvshows",
                    year="2026",
                    rating="8.7",
                    poster_url="https://compucalitv.tv/poster.jpg",
                )
                for i in range(8)
            ]

            with (
                patch.object(user_handlers, "fetch_compucalitv_estrenos", AsyncMock(return_value=sample_items)),
                patch.object(user_handlers, "fetch_compucalitv_ranking", AsyncMock(return_value=sample_items)),
            ):
                m_est = FakeMsg("/estrenos", chat_type="supergroup")
                await cmd_estrenos(fake_app, m_est)
                self.assertEqual(len(m_est.photo_replies), 1)
                est_panel = m_est.photo_replies[0]
                self.assertIn("Estrenos Recientes", est_panel.caption)
                self.assertTrue(est_panel.caption.find("parse_mode") == -1)

                # Test pagination callback est:pg
                cbs = [b.callback_data for row in est_panel.reply_markup.inline_keyboard for b in row]
                pg2_cb = next(c for c in cbs if ":pg:" in c)
                await cb_estrenos(
                    fake_app,
                    SimpleNamespace(data=pg2_cb, from_user=m_est.from_user, message=est_panel, answer=AsyncMock()),
                )
                self.assertIn("Estreno 7", est_panel.caption)

                m_rnk = FakeMsg("/ranking", chat_type="supergroup")
                await cmd_ranking(fake_app, m_rnk)
                self.assertEqual(len(m_rnk.photo_replies), 1)
                self.assertIn("Ranking CompucaliTV", m_rnk.photo_replies[0].caption)

                # Homepage URL routes into catalog instead of probing media
                m_home = FakeMsg("https://compucalitv.tv/", chat_type="private")
                with patch.object(user_handlers, "probe_url_info", side_effect=AssertionError("Should not probe homepage")):
                    await on_text(fake_app, m_home)
                self.assertEqual(len(m_home.photo_replies), 1)
                self.assertIn("Estrenos Recientes", m_home.photo_replies[0].caption)

            # Movie URL produces rich photo ficha and enqueueing creates a fresh text status_message with save_to_server=True
            movie_probe = uploader.UrlProbeResult(
                url="https://compucalitv.tv/peliculas/pacific-2026",
                title="Pacífico (2026)",
                original_title="Pacifico",
                filename="Pacifico (2026).mp4",
                poster_url="https://compucalitv.tv/pacifico.jpg",
                overview="Una historia épica.",
                year="2026",
                rating="8.4",
                duration=7200.0,
                genres=["Acción", "Ciencia Ficción"],
                languages=["Latino", "Subtitulado"],
                servers=["Pixeldrain", "GoFile"],
                qualities=[uploader.UrlQualityOption(label="1080p", format_id="1080p", height=1080)],
            )
            m_mov = FakeMsg("https://compucalitv.tv/peliculas/pacific-2026", chat_type="private")
            with patch.object(user_handlers, "probe_url_info", AsyncMock(return_value=movie_probe)):
                await on_text(fake_app, m_mov)
            self.assertEqual(len(m_mov.photo_replies), 1)
            ficha_msg = m_mov.photo_replies[0]
            self.assertIn("Idioma(s):", ficha_msg.caption)
            self.assertIn("Latino, Subtitulado", ficha_msg.caption)
            self.assertIn("Servidores:", ficha_msg.caption)

            cbs_mov = [b.callback_data for row in ficha_msg.reply_markup.inline_keyboard for b in row]
            dest_cb = next(c for c in cbs_mov if c.startswith("urlq:dest:"))
            await cb_url_q(
                fake_app,
                SimpleNamespace(data=dest_cb, from_user=m_mov.from_user, message=ficha_msg, answer=AsyncMock()),
            )
            self.assertIn("Servidor", json.dumps([[b.text for b in r] for r in ficha_msg.reply_markup.inline_keyboard]))

            leech_cb = next(c for c in cbs_mov if c.startswith("urlq:raw:"))
            await cb_url_q(
                fake_app,
                SimpleNamespace(data=leech_cb, from_user=m_mov.from_user, message=ficha_msg, answer=AsyncMock()),
            )
            self.assertEqual(len(fake_qm.enqueued), 1)
            job = fake_qm.enqueued[0]
            self.assertTrue(job.save_to_server)
            # status_message must be a text message, NOT the photo card!
            self.assertIsNone(job.status_message.photo)
            self.assertIn("Encolado", job.status_message.text)


class TestPhase2DownloadersUploadersAndTTL(unittest.IsolatedAsyncioTestCase):
    async def test_gofile_429_recovers_via_browser_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            bin_dir = dest / "bin"
            gf_url = "https://gofile.io/d/yRuI9gq9"
            extracted = ExtractedHostLink(
                host="gofile",
                direct_url="https://store1.gofile.io/download/web/abc/video.mp4",
                filename="video.mp4",
                headers={"Cookie": "accountToken=tok", "Referer": gf_url},
            )

            async def fake_browser_dl(_gf_url: str, out_path: Path, **_kw) -> Path:
                out_path.write_bytes(b"BROWSER_OK")
                return out_path

            with (
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                patch.object(uploader, "resolve_host_link", AsyncMock(return_value=extracted)),
                patch.object(
                    uploader,
                    "_head_direct_url",
                    AsyncMock(return_value=(False, 1024, "video.mp4")),
                ),
                patch.object(
                    uploader,
                    "_stream_direct_http_or_curl",
                    AsyncMock(side_effect=RuntimeError("Download falló con error HTTP 429 Too Many Requests")),
                ),
                patch.object(uploader, "invalidate_gofile_cache") as inv_mock,
                patch("core.gofile_browser.download_gofile_via_browser", side_effect=fake_browser_dl) as br_mock,
                patch("asyncio.sleep", AsyncMock()),
            ):
                out = await uploader.download_from_url(
                    gf_url,
                    dest,
                    bin_dir,
                    asyncio.Event(),
                )
            self.assertTrue(inv_mock.called)
            self.assertTrue(br_mock.called)
            self.assertEqual(out.read_bytes(), b"BROWSER_OK")

    async def test_megaup_browser_download_required_triggers_browser_click(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            mu_url = "https://megaup.net/folder/abc/file.mp4"

            async def fake_click(_url: str, out_dir: Path, **_kw) -> Path:
                p = out_dir / "megaup_ok.mp4"
                p.write_bytes(b"MEGAUP_OK")
                return p

            with (
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                patch.object(
                    uploader,
                    "resolve_host_link",
                    AsyncMock(side_effect=BrowserDownloadRequiredError("Necesita navegador")),
                ),
                patch("core.gofile_browser.download_via_browser_click", side_effect=fake_click) as click_mock,
            ):
                out = await uploader.download_from_url(
                    mu_url,
                    dest,
                    dest / "bin",
                    asyncio.Event(),
                )
            self.assertTrue(click_mock.called)
            self.assertEqual(out.read_bytes(), b"MEGAUP_OK")

    async def test_buzzheavier_upload_reports_real_time_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "Movie (2026).mkv"
            fp.write_bytes(b"X" * 65536)
            prog_events: list[tuple[int, int, float]] = []

            class _FakeResp:
                status = 201

                async def text(self, errors="replace"):
                    return json.dumps({"code": 200, "data": {"id": "bh12345"}})

                async def json(self, **_kw):
                    return {"code": 200, "data": {"id": "bh12345"}}

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a):
                    return False

            class _FakeSess:
                def __init__(self, *a, **kw):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a):
                    return False

                def put(self, _url, data=None, headers=None):
                    async def _drain():
                        async for _chunk in data:
                            pass
                    # Store coroutine so __aenter__ drains it or drain synchronously via helper
                    self._drain_gen = data
                    return _FakeResp()

            orig_put = _FakeSess.put

            class _DrainingResp(_FakeResp):
                def __init__(self, gen):
                    self._gen = gen

                async def __aenter__(self):
                    if self._gen is not None:
                        async for _c in self._gen:
                            pass
                    return self

            def _put(self, _url, data=None, headers=None):
                return _DrainingResp(data)

            _FakeSess.put = _put  # type: ignore[method-assign]

            async def _on_prog(sent: int, total: int, speed: float) -> None:
                prog_events.append((sent, total, speed))

            with patch.object(uploader.aiohttp, "ClientSession", _FakeSess):
                url = await uploader.upload_to_buzzheavier(fp, on_progress=_on_prog)

            self.assertEqual(url, "https://buzzheavier.com/bh12345")
            self.assertTrue(len(prog_events) >= 1)
            self.assertEqual(prog_events[-1][0], 65536)
            self.assertEqual(prog_events[-1][1], 65536)

    async def test_workspace_48h_ttl_registration_listing_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            ws_dir = root / "ws"
            data_dir.mkdir()
            ws_dir.mkdir()

            fresh = ws_dir / "fresh.mkv"
            expired = ws_dir / "expired.mkv"
            fresh.write_bytes(b"123")
            expired.write_bytes(b"456")

            archive_tools.register_workspace_ttl(ws_dir, data_dir, fresh, ttl_hours=48.0)
            archive_tools.register_workspace_ttl(ws_dir, data_dir, expired, ttl_hours=48.0)
            ttl_data = archive_tools.load_workspace_ttl(data_dir)
            ttl_data["expired.mkv"] = time.time() - 60.0
            archive_tools._save_workspace_ttl(data_dir, ttl_data)

            entries = archive_tools.list_workspace_dir(ws_dir, "", data_dir=data_dir)
            fresh_entry = next(e for e in entries if e.name == "fresh.mkv")
            self.assertGreater(fresh_entry.ttl_remaining_sec, 47 * 3600)

            removed = archive_tools.cleanup_expired_workspace_files(ws_dir, data_dir)
            self.assertEqual(removed, 1)
            self.assertFalse(expired.exists())
            self.assertTrue(fresh.exists())

    async def test_queue_manager_save_to_server_moves_file_and_registers_ttl(self) -> None:
        from core import queue_manager as qm_mod
        from core.media_probe import MediaInfo

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_dir = root / "ws"
            data_dir = root / "data"
            work_dir = root / "work"
            ws_dir.mkdir()
            data_dir.mkdir()
            work_dir.mkdir()

            src_file = work_dir / "Movie (2026).mkv"
            src_file.write_bytes(b"VIDEO_BYTES")

            cfg = BotConfig(
                api_id=1,
                api_hash="h",
                bot_token="1:t",
                owner_id=100,
                data_dir=data_dir,
                work_dir=work_dir,
                links_dir=root / "links",
                workspace_dir=ws_dir,
                bin_dir=root / "bin",
                db_path=root / "bot.db",
            )
            fake_db = MagicMock()
            fake_db.get_setting = AsyncMock(return_value="pixeldrain")
            fake_db.get_effective_output_channel = AsyncMock(return_value=None)
            fake_db.record_job_completion = AsyncMock()
            fake_db.record_job_metrics = AsyncMock()
            fake_db.get_custom_thumb = AsyncMock(return_value="")
            fake_db.delete_persisted_job = AsyncMock()
            qm = QueueManager(
                SimpleNamespace(),
                cfg,
                fake_db,
                SimpleNamespace(),
                SimpleNamespace(is_connected=False, is_premium=False),
            )
            qm._resolve_destination_chat = AsyncMock(return_value=(100, "Privado"))  # type: ignore[method-assign]
            qm._send_text_safe = AsyncMock()  # type: ignore[method-assign]

            st_msg = SimpleNamespace(chat=SimpleNamespace(id=100), edit_text=AsyncMock(), delete=AsyncMock())
            job = CompressionJob(
                job_id="save01",
                user_id=100,
                user_label="tester",
                chat_id=100,
                status_message=st_msg,
                filename="Movie (2026).mkv",
                local_input_path=src_file,
                options=CompressionOptions(),
                action_kind="leech",
                save_to_server=True,
            )
            fake_info = MediaInfo(
                path=src_file,
                file_size=src_file.stat().st_size,
                duration=60.0,
                width=1920,
                height=1080,
                video_codec="h264",
                audio_codec="aac",
            )
            with (
                patch.object(qm_mod, "probe_media", AsyncMock(return_value=fake_info)),
                patch.object(qm_mod, "is_non_video_file", return_value=False),
            ):
                await qm._execute_job(job)

            saved = ws_dir / "Movie (2026).mkv"
            self.assertTrue(saved.is_file())
            ttl_map = archive_tools.load_workspace_ttl(data_dir)
            self.assertIn("Movie (2026).mkv", ttl_map)
            st_msg.edit_text.assert_awaited()
            edited_txt = str(st_msg.edit_text.await_args.args[0])
            self.assertIn("Guardado en Servidor", edited_txt)
            self.assertIn("/ls", edited_txt)
            qm._send_text_safe.assert_not_awaited()
            st_msg.delete.assert_not_awaited()
            fake_db.record_job_completion.assert_awaited()

    async def test_queue_manager_save_to_server_fallbacks_when_edit_fails(self) -> None:
        from core import queue_manager as qm_mod
        from core.media_probe import MediaInfo

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir = root / "work"
            ws_dir = root / "workspace"
            data_dir = root / "data"
            work_dir.mkdir(parents=True, exist_ok=True)
            ws_dir.mkdir(parents=True, exist_ok=True)
            data_dir.mkdir(parents=True, exist_ok=True)

            src_file = work_dir / "Backup.zip"
            src_file.write_bytes(b"zipbytes" * 16)

            cfg = BotConfig(
                api_id=1,
                api_hash="x",
                bot_token="1:x",
                owner_id=100,
                work_dir=work_dir,
                workspace_dir=ws_dir,
                data_dir=data_dir,
                links_dir=root / "links",
                bin_dir=root / "bin",
                db_path=root / "bot.db",
            )
            fake_db = MagicMock()
            fake_db.get_setting = AsyncMock(return_value="pixeldrain")
            fake_db.get_effective_output_channel = AsyncMock(return_value=None)
            fake_db.record_job_completion = AsyncMock()
            fake_db.record_job_metrics = AsyncMock()
            fake_db.get_custom_thumb = AsyncMock(return_value="")
            fake_db.delete_persisted_job = AsyncMock()
            qm = QueueManager(
                SimpleNamespace(),
                cfg,
                fake_db,
                SimpleNamespace(),
                SimpleNamespace(is_connected=False, is_premium=False),
            )
            qm._resolve_destination_chat = AsyncMock(return_value=(100, "Privado"))  # type: ignore[method-assign]
            qm._send_text_safe = AsyncMock()  # type: ignore[method-assign]

            st_msg = SimpleNamespace(
                chat=SimpleNamespace(id=100),
                edit_text=AsyncMock(side_effect=RuntimeError("Message can't be edited")),
                delete=AsyncMock(),
            )
            job = CompressionJob(
                job_id="save02",
                user_id=100,
                user_label="tester",
                chat_id=100,
                status_message=st_msg,
                filename="Backup.zip",
                local_input_path=src_file,
                options=CompressionOptions(),
                action_kind="leech",
                save_to_server=True,
            )
            fake_info = MediaInfo(
                path=src_file,
                file_size=src_file.stat().st_size,
                duration=0.0,
                width=0,
                height=0,
                video_codec="unknown",
                audio_codec="unknown",
            )
            with (
                patch.object(qm_mod, "probe_media", AsyncMock(return_value=fake_info)),
                patch.object(qm_mod, "is_non_video_file", return_value=True),
            ):
                await qm._execute_job(job)

            self.assertTrue((ws_dir / "Backup.zip").is_file())
            qm._send_text_safe.assert_awaited()
            st_msg.delete.assert_awaited()
            fake_db.record_job_completion.assert_awaited()


class TestPhase2GitUpdaterSpecificity(unittest.TestCase):
    def test_git_updater_produces_concrete_notes_and_filters_noise_commits(self) -> None:
        summary = git_updater.summarize_update_changes(
            commit_subjects=[
                "Update",
                "Añade fichas con póster en CompucaliTV y progreso en Buzzheavier",
            ],
            changed_files=[
                "core/uploader.py",
                "core/donghua_search.py",
                "handlers/user_handlers.py",
            ],
            diff_added_text=(
                "async def upload_to_buzzheavier(fp, on_progress=None):\n"
                "async def search_donghuas():\n"
                "@app.on_message(filters.command(['estrenos', 'ranking']))\n"
                "save_to_server = True\n"
                "register_workspace_ttl()\n"
            ),
            commit_sha="abcdef1234567890",
        )
        msg = git_updater.format_update_channel_announcement(summary)
        self.assertNotIn("Update", msg.splitlines())
        self.assertIn("Añade fichas con póster en CompucaliTV y progreso en Buzzheavier", msg)
        self.assertIn("Buzzheavier", msg)
        self.assertIn("/estrenos", msg)
        self.assertIn("48h", msg)
        self.assertIn("Comandos actualizados", msg)
        self.assertIn("abcdef1", msg)
        self.assertIn("📁 Cambios:", msg)


class TestPhase2ThreeDonghuaWebSearch(unittest.IsolatedAsyncioTestCase):
    async def test_three_donghua_site_parsers_and_unified_search(self) -> None:
        sdh_html = """
        <section><div class="donghua-grid">
          <article class="donghua-card">
            <a href="/doupo-cangqiong-7/" title="Ver Doupo Cangqiong 7 Sub Español">
              <div class="card-poster-wrap">
                <img src="/imagenes-serie/2026/09/serie.webp" alt="Doupo">
                <span class="badge-tag badge-status-emision">EN EMISIÓN</span>
              </div>
              <div class="card-body">
                <h3 class="card-title">Doupo Cangqiong 7</h3>
                <div class="card-meta"><span>Donghua 2026</span></div>
              </div>
            </a>
          </article>
        </div></section>
        """
        dhl_old_html = """
        <div class="view view-search view-id-search view-display-id-page_1">
          <div class="view-content row">
            <div class="views-row"><div class="serie">
              <div class="imagen"><a href="/series/doupo-cangqiong"><img src="/sites/default/files/dou.jpg" /></a></div>
              <div class="titulo">DouPo Cangqiong</div>
              <div class="fecha">2025</div>
            </div></div>
            <div class="views-row"><div class="serie">
              <div class="imagen"><a href="/movie/doupo-emperadores"><img src="/sites/default/files/mov.jpg" /></a></div>
              <div class="titulo">Doupo: Dos Emperadores</div>
            </div></div>
          </div>
        </div>
        <aside><div class="view-content"><div class="views-row"><a href="/series/sidebar-noise">Noise</a></div></div></aside>
        """
        xian_html = """
        <ul><li><div>
          <a class="xs-poster-card group" href="/serie/doupo-cangqiong-4">
            <img aria-hidden="true" src="/event/invierno-2026/adornos/rubi.webp" />
            <img src="https://base.xiansear.net/assets/poster4.webp" />
            <span class="rounded-full uppercase">Finalizada</span>
            <p>Doupo Cangqiong 4</p>
            <p>serie</p>
          </a>
        </div></li></ul>
        """

        async def fake_donghua_http(url: str, *, referer: str = "", timeout_sec: float = 12.0) -> str:
            if "seriesdonghua.com" in url:
                return sdh_html
            if "old.donghualife.com" in url:
                return dhl_old_html
            if "xiansear.net" in url:
                return xian_html
            return ""

        donghua_search.clear_donghua_search_cache()
        with (
            patch.object(donghua_search, "_fetch_text_http", side_effect=fake_donghua_http),
            patch.object(unified_search, "search_compucalitv", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_animeyt", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_olympus", AsyncMock(return_value=[])),
        ):
            items = await unified_search.search_unified("Doupo Cangqiong", source="all", limit=30)

        sites_found = {it.source_site for it in items}
        self.assertEqual(sites_found, {"seriesdonghua", "donghualife", "xiansear"})
        titles = [it.title for it in items]
        self.assertNotIn("Noise", titles)
        self.assertIn("Doupo Cangqiong 7", titles)
        self.assertIn("DouPo Cangqiong", titles)
        self.assertIn("Doupo Cangqiong 4", titles)

        dhl_mov = next(it for it in items if "doupo-emperadores" in it.url)
        self.assertEqual(dhl_mov.post_type, "pelicula")
        sdh_it = next(it for it in items if it.source_site == "seriesdonghua")
        self.assertEqual(sdh_it.poster_url, "https://seriesdonghua.com/imagenes-serie/2026/09/serie.webp")

        # Keyboard exposes Donghuas filter and per-site subfilters when active
        kb_all = ui_helpers.build_unified_search_keyboard("s1", items, active_source="all")
        all_cbs = [b.callback_data for r in kb_all.inline_keyboard for b in r]
        self.assertIn("uni:flt:s1:donghuas", all_cbs)

        kb_dgh = ui_helpers.build_unified_search_keyboard("s1", items, active_source="donghuas")
        dgh_cbs = [b.callback_data for r in kb_dgh.inline_keyboard for b in r]
        self.assertIn("uni:flt:s1:seriesdonghua", dgh_cbs)
        self.assertIn("uni:flt:s1:donghualife", dgh_cbs)
        self.assertIn("uni:flt:s1:xiansear", dgh_cbs)


if __name__ == "__main__":
    unittest.main()
