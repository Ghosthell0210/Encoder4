from __future__ import annotations

import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()


def _ensure_missing_session_stubs() -> None:
    h_err = sys.modules.get("hydrogram.errors")
    if h_err is not None:
        for err_cls in (
            "PasswordHashInvalid",
            "PhoneCodeExpired",
            "PhoneCodeInvalid",
            "PhoneNumberInvalid",
            "SessionPasswordNeeded",
        ):
            if not hasattr(h_err, err_cls):
                setattr(h_err, err_cls, type(err_cls, (Exception,), {}))
    h_types = sys.modules.get("hydrogram.types")
    if h_types is not None:
        for t_name in ("Message", "CallbackQuery"):
            if not hasattr(h_types, t_name):
                setattr(h_types, t_name, object)
    if "hydrogram.file_id" not in sys.modules:
        m_fid = types.ModuleType("hydrogram.file_id")
        m_fid.FileId = object  # type: ignore[attr-defined]
        m_fid.FileType = object  # type: ignore[attr-defined]
        sys.modules["hydrogram.file_id"] = m_fid
    for submod, attrs in (
        ("hydrogram.raw", {"__path__": []}),
        ("hydrogram.raw.functions", {"__path__": []}),
        ("hydrogram.session", {"Session": object}),
    ):
        if submod not in sys.modules:
            mod = types.ModuleType(submod)
            for k, v in attrs.items():
                setattr(mod, k, v)
            sys.modules[submod] = mod
    if "hydrogram.raw.functions.upload" not in sys.modules:
        up_m = types.ModuleType("hydrogram.raw.functions.upload")
        for cname in ("GetFile", "SaveBigFilePart", "SaveFilePart"):
            setattr(up_m, cname, type(cname, (), {"__init__": lambda self, **kw: self.__dict__.update(kw)}))
        sys.modules["hydrogram.raw.functions.upload"] = up_m
    if "hydrogram.raw.types" not in sys.modules:
        ty_m = types.ModuleType("hydrogram.raw.types")

        class _InputFileBase:
            def __init__(self, **kw) -> None:
                self.__dict__.update(kw)

        ty_m.InputDocumentFileLocation = _InputFileBase  # type: ignore[attr-defined]
        ty_m.InputFileBig = type("InputFileBig", (_InputFileBase,), {})  # type: ignore[attr-defined]
        ty_m.InputFile = type("InputFile", (_InputFileBase,), {})  # type: ignore[attr-defined]
        sys.modules["hydrogram.raw.types"] = ty_m


_ensure_missing_session_stubs()

from test_phase2_fixes_and_features import _ensure_ui_and_handler_stubs  # noqa: E402

_ensure_ui_and_handler_stubs()

from config import BotConfig, normalize_public_base_url, resolve_direct_link_port  # noqa: E402
from core import compucalitv, queue_manager, ui_helpers, uploader  # noqa: E402
from core.compucalitv import (  # noqa: E402
    CompucaliDownloadSource,
    CompucaliPlayerSource,
    CompucaliPost,
    list_compucalitv_server_candidates,
    sort_compucalitv_hosts_by_health,
)
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from core.host_extractors import (  # noqa: E402
    _HOST_HEALTH,
    record_host_result,
)
from core.media_probe import MediaInfo  # noqa: E402
from core.queue_manager import CompressionJob, QueueManager  # noqa: E402
from core.series_extractor import SeasonInfo, SeriesCatalog, SeriesEpisode  # noqa: E402
from handlers import user_handlers  # noqa: E402


class _FakeApp:
    def __init__(self) -> None:
        self.messages: list[tuple[object, object]] = []
        self.callbacks: list[tuple[str, object]] = []

    def on_message(self, flt=None):
        def _dec(fn):
            self.messages.append((flt, fn))
            return fn
        return _dec

    def on_callback_query(self, flt=None):
        def _dec(fn):
            self.callbacks.append((getattr(flt, "pattern", ""), fn))
            return fn
        return _dec

    def cb(self, prefix: str):
        return next(fn for pat, fn in self.callbacks if prefix in str(pat))

    def text_handler(self):
        return self.messages[-1][1]


class _FakeMsg:
    def __init__(self, text: str = "", *, chat_id: int = 100, user_id: int = 100) -> None:
        self.id = 1
        self.text = text
        self.caption: str | None = None
        self.photo = None
        self.video = None
        self.document = None
        self.animation = None
        self.deleted = False
        self.reply_markup = None
        self.replies: list[_FakeMsg] = []
        self.photo_replies: list[_FakeMsg] = []
        self.chat = SimpleNamespace(id=chat_id, type="private")
        self.from_user = SimpleNamespace(id=user_id, username="owner", first_name="Owner")

    async def reply_text(self, text: str, **kwargs):
        m = _FakeMsg(text, chat_id=self.chat.id, user_id=self.from_user.id)
        m.reply_markup = kwargs.get("reply_markup")
        self.replies.append(m)
        return m

    async def reply_photo(self, photo=None, caption: str = "", **kwargs):
        m = _FakeMsg("", chat_id=self.chat.id, user_id=self.from_user.id)
        m.photo = photo
        m.caption = caption
        m.reply_markup = kwargs.get("reply_markup")
        self.photo_replies.append(m)
        return m

    async def edit_text(self, text: str, **kwargs):
        self.text = text
        if "reply_markup" in kwargs:
            self.reply_markup = kwargs["reply_markup"]
        return self

    async def edit_caption(self, caption: str = "", **kwargs):
        self.caption = caption
        if "reply_markup" in kwargs:
            self.reply_markup = kwargs["reply_markup"]
        return self

    async def edit_reply_markup(self, reply_markup=None):
        self.reply_markup = reply_markup
        return self

    async def delete(self):
        self.deleted = True


class _FakeDB:
    def __init__(self) -> None:
        self.settings: dict[str, str] = {"access_mode": "public", "error_alerts": "0"}

    async def get_setting(self, key: str, default: str = "") -> str:
        return self.settings.get(key, default)

    async def set_setting(self, key: str, val: str) -> None:
        self.settings[key] = str(val)

    async def get_user(self, uid: int):
        return SimpleNamespace(
            user_id=uid,
            options_json="{}",
            watermark_text="",
            watermark_pos="bottom_right",
            send_as_document=False,
            auto_mode=False,
            is_authorized=True,
        )

    async def is_authorized(self, uid: int, _owner_id: int = 0) -> bool:
        return True

    async def get_default_options(self, _uid: int) -> dict[str, object]:
        return {}

    async def upsert_user(self, **_kw):
        return None

    async def upsert_queued_job(self, *_a, **_kw):
        return None

    async def delete_queued_job(self, *_a, **_kw):
        return None

    async def record_job_stat(self, **_kw):
        return None

    async def record_processed_item(self, **_kw):
        return None

    async def record_job_completion(self, *_a, **_kw):
        return None

    async def record_job_metrics(self, *_a, **_kw):
        return None

    async def get_custom_thumb(self, *_a, **_kw):
        return None

    async def get_effective_output_channel(self, *_a, **_kw):
        return None

    async def get_output_channel(self, *_a, **_kw):
        return None

    async def list_queued_jobs(self, *_a, **_kw):
        return []

    async def mark_queued_job_status(self, *_a, **_kw):
        return None


def _sample_post() -> CompucaliPost:
    return CompucaliPost(
        post_id=999,
        title="Iron Man 2 (2010)",
        original_title="Iron Man 2",
        slug="iron-man-2-2010",
        post_type="movies",
        url="https://compucalitv.tv/peliculas/iron-man-2-2010",
        poster_url="https://compucalitv.tv/ironman2.jpg",
        overview="Tony Stark enfrenta nuevos rivales.",
        year="2010",
        rating="7.1",
        languages=["Latino", "Inglés"],
        servers=["Mega", "MediaFire", "Pixeldrain"],
        downloads=[
            CompucaliDownloadSource(
                url="https://pixeldrain.com/u/pd720",
                quality="720p",
                resolution="720p",
                size_label="1.2 GB",
                size_bytes=int(1.2 * 1024**3),
                provider="pixeldrain",
                height=720,
            ),
            CompucaliDownloadSource(
                url="https://mega.nz/file/mega1080#key",
                quality="1080p",
                resolution="1080p",
                size_label="2.6 GB",
                size_bytes=int(2.6 * 1024**3),
                provider="mega",
                height=1080,
            ),
            CompucaliDownloadSource(
                url="https://www.mediafire.com/file/mf1080/im2.mkv/file",
                quality="1080p",
                resolution="1080p",
                size_label="2.5 GB",
                size_bytes=int(2.5 * 1024**3),
                provider="mediafire",
                height=1080,
            ),
            CompucaliDownloadSource(
                url="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=IronMan2",
                quality="1080p",
                resolution="1080p",
                provider="magnet",
                height=1080,
            ),
        ],
        player_sources=[
            CompucaliPlayerSource(url="https://streamtape.com/e/xyz", lang="LAT", quality="HD", height=0),
        ],
    )


class TestCompucaliStrictResolutionAndServers(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        _HOST_HEALTH.clear()

    def test_strict_resolution_ranking_keeps_1080p_before_720p_despite_host_cooldown(self) -> None:
        post = _sample_post()
        for _ in range(3):
            record_host_result("mediafire", False, "fail")
            record_host_result("mega", False, "fail")

        cands = list_compucalitv_server_candidates(post, max_height=1080, sort_health=True)
        host_heights = [c.height for c in cands if c.kind == "host"]
        self.assertEqual(host_heights, [1080, 1080, 720])
        self.assertTrue(cands[0].matches_height)
        self.assertTrue(cands[1].matches_height)
        self.assertFalse(next(c for c in cands if c.height == 720).matches_height)

        ranked_hosts = sort_compucalitv_hosts_by_health(
            [
                "https://pixeldrain.com/u/pd720",
                "https://www.mediafire.com/file/mf1080/im2.mkv/file",
            ],
            post,
            max_height=1080,
        )
        self.assertEqual(ranked_hosts[0], "https://www.mediafire.com/file/mf1080/im2.mkv/file")

    async def test_strict_1080p_does_not_silent_downgrade_to_720p_and_preserves_host_error_over_magnet(self) -> None:
        post = CompucaliPost(
            post_id=77,
            title="Iron Man 2 (2010)",
            original_title="Iron Man 2",
            slug="iron-man-2-2010",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/iron-man-2-2010",
            downloads=[
                CompucaliDownloadSource(
                    url="https://pixeldrain.com/u/pd1080",
                    quality="1080p",
                    resolution="1080p",
                    provider="pixeldrain",
                    height=1080,
                ),
                CompucaliDownloadSource(
                    url="https://www.mediafire.com/file/mf720/im2_720.mp4/file",
                    quality="720p",
                    resolution="720p",
                    provider="mediafire",
                    height=720,
                ),
                CompucaliDownloadSource(
                    url="magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    quality="1080p",
                    resolution="1080p",
                    provider="magnet",
                    height=1080,
                ),
            ],
        )

        attempted_urls: list[str] = []

        async def _fake_resolve(u, *_a, **_kw):
            attempted_urls.append(u)
            if "pd1080" in u:
                raise uploader.HostLinkError("HTTP 502 Bad Gateway en Pixeldrain")
            return SimpleNamespace(
                direct_url="https://cdn.mediafire.example/im2_720.mp4",
                filename="im2_720.mp4",
                size_bytes=5,
                headers={},
            )

        async def _fake_stream(_u, out_p, *_a, **_kw):
            out_p = Path(out_p)
            out_p.write_bytes(b"video")
            return out_p

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            bin_d = dest / "bin"
            bin_d.mkdir()
            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=post)),
                patch.object(uploader, "resolve_host_link", side_effect=_fake_resolve),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    await uploader.download_from_url(
                        post.url,
                        dest,
                        bin_d,
                        cancel_event=asyncio.Event(),
                        max_height=1080,
                        strict_resolution=True,
                    )
                err_txt = str(ctx.exception)
                self.assertIn("502 Bad Gateway", err_txt)
                self.assertNotIn("magnet sin semillas", err_txt)
                self.assertNotIn("https://www.mediafire.com/file/mf720/im2_720.mp4/file", attempted_urls)

                attempted_urls.clear()
                chosen_720 = await uploader.download_from_url(
                    post.url,
                    dest,
                    bin_d,
                    cancel_event=asyncio.Event(),
                    max_height=1080,
                    preferred_source_url="https://www.mediafire.com/file/mf720/im2_720.mp4/file",
                )
                self.assertEqual(attempted_urls, ["https://www.mediafire.com/file/mf720/im2_720.mp4/file"])
                chosen_720.unlink(missing_ok=True)


class TestGuidedServerUIAndRetryFlow(unittest.IsolatedAsyncioTestCase):
    async def test_guided_quality_to_server_flow_back_and_pick(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BotConfig(
                api_id=1,
                api_hash="h",
                bot_token="1:t",
                owner_id=100,
                work_dir=root / "work",
                bin_dir=root / "bin",
                data_dir=root / "data",
                workspace_dir=root / "ls",
                links_dir=root / "links",
            )
            fake_app = _FakeApp()
            db = _FakeDB()
            enqueued: list[CompressionJob] = []
            qm = SimpleNamespace(
                enqueue=AsyncMock(side_effect=lambda j: enqueued.append(j) or len(enqueued)),
                pending_retry_jobs={},
            )
            dstore = uploader.DirectLinkStore(cfg)
            user_handlers.register_user_handlers(
                fake_app,
                cfg,
                db,
                qm,
                user_session=SimpleNamespace(is_authorized=lambda uid: True),
                live_monitor=None,
                direct_store=dstore,
            )

            post = _sample_post()
            cands = list_compucalitv_server_candidates(post, max_height=1080)
            probe = uploader.UrlProbeResult(
                url=post.url,
                title=post.title,
                filename="Iron Man 2 (2010).mp4",
                poster_url=post.poster_url,
                overview=post.overview,
                year="2010",
                rating="7.1",
                genres=["Acción"],
                languages=["Latino"],
                servers=["Mega", "MediaFire", "Pixeldrain"],
                extractor_key="compucalitv",
                qualities=[
                    uploader.UrlQualityOption(label="1080p", format_id="1080p", height=1080),
                    uploader.UrlQualityOption(label="720p", format_id="720p", height=720),
                ],
                server_candidates=cands,
                ccv_post=post,
            )

            msg = _FakeMsg(post.url)
            on_text = fake_app.text_handler()
            with patch.object(user_handlers, "probe_url_info", AsyncMock(return_value=probe)):
                await on_text(fake_app, msg)

            self.assertEqual(len(msg.photo_replies), 1)
            card = msg.photo_replies[0]
            cbs1 = [b.callback_data for r in card.reply_markup.inline_keyboard for b in r]
            cb_1080_comp = next(c for c in cbs1 if c.startswith("urlq:comp:") and c.endswith(":1080"))

            cb_urlq = fake_app.cb("^urlq:")
            cb_srv = fake_app.cb("^srv:")
            await cb_urlq(fake_app, SimpleNamespace(data=cb_1080_comp, from_user=msg.from_user, message=card, answer=AsyncMock()))
            self.assertEqual(len(enqueued), 0)
            cbs2 = [b.callback_data for r in card.reply_markup.inline_keyboard for b in r]
            self.assertTrue(any(c.startswith("srv:auto:") for c in cbs2))
            self.assertTrue(any(c.startswith("srv:pick:") for c in cbs2))
            self.assertIn("Selecciona el servidor", card.caption)

            cb_back = next(c for c in cbs2 if c.startswith("srv:back:"))
            await cb_srv(fake_app, SimpleNamespace(data=cb_back, from_user=msg.from_user, message=card, answer=AsyncMock()))
            cbs_restored = [b.callback_data for r in card.reply_markup.inline_keyboard for b in r]
            self.assertIn(cb_1080_comp, cbs_restored)

            await cb_urlq(fake_app, SimpleNamespace(data=cb_1080_comp, from_user=msg.from_user, message=card, answer=AsyncMock()))
            pick_mega = next(
                b.callback_data
                for r in card.reply_markup.inline_keyboard
                for b in r
                if b.callback_data.startswith("srv:pick:") and "Mega" in b.text
            )
            await cb_srv(fake_app, SimpleNamespace(data=pick_mega, from_user=msg.from_user, message=card, answer=AsyncMock()))
            self.assertEqual(len(enqueued), 1)
            job = enqueued[0]
            self.assertEqual(job.preferred_source_url, "https://mega.nz/file/mega1080#key")
            self.assertEqual(job.preferred_provider, "mega")
            self.assertEqual(job.action_kind, "compress")
            self.assertIsNone(job.status_message.photo)

    async def test_secondary_server_retry_chain_and_series_provider_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BotConfig(
                api_id=1,
                api_hash="h",
                bot_token="1:t",
                owner_id=100,
                work_dir=root / "work",
                bin_dir=root / "bin",
                data_dir=root / "data",
                workspace_dir=root / "ls",
                links_dir=root / "links",
            )
            cfg.work_dir.mkdir(parents=True)
            cfg.bin_dir.mkdir(parents=True)
            cfg.data_dir.mkdir(parents=True)
            cfg.workspace_dir.mkdir(parents=True)
            cfg.links_dir.mkdir(parents=True)
            db = _FakeDB()
            dstore = uploader.DirectLinkStore(cfg)
            qm = QueueManager(
                SimpleNamespace(send_document=AsyncMock(), send_message=AsyncMock()),
                cfg,
                db,
                dstore,
                SimpleNamespace(active=False, is_connected=False, is_premium=False),
            )
            fake_app = _FakeApp()
            user_handlers.register_user_handlers(
                fake_app,
                cfg,
                db,
                qm,
                user_session=SimpleNamespace(is_authorized=lambda uid: True),
                live_monitor=None,
                direct_store=dstore,
            )

            post = _sample_post()

            async def _dl_side_effect(url, dest_dir, bin_dir, **kwargs):
                pref = kwargs.get("preferred_source_url", "")
                if "mega.nz" in pref:
                    raise RuntimeError("Cuota de Mega agotada")
                if "mediafire.com" in pref:
                    raise RuntimeError("HTTP 404 en MediaFire")
                out = Path(dest_dir) / "Iron_Man_2_720p.mp4"
                out.write_bytes(b"mp4bytes")
                return out

            status_1 = _FakeMsg("wait")
            job1 = CompressionJob(
                job_id="fail1",
                user_id=100,
                user_label="@owner",
                chat_id=100,
                status_message=status_1,
                filename="Iron Man 2 (2010).mp4",
                options=CompressionOptions(),
                source_url=post.url,
                download_max_height=1080,
                action_kind="leech",
                preferred_source_url="https://mega.nz/file/mega1080#key",
                preferred_source_label="Mega",
                preferred_provider="mega",
            )

            fake_info = MediaInfo(path=root / "x.mp4", file_size=8, duration=120.0, width=1280, height=720)
            with (
                patch.object(queue_manager, "fetch_compucalitv_post", AsyncMock(return_value=post)),
                patch.object(queue_manager, "download_from_url", side_effect=_dl_side_effect),
                patch.object(queue_manager, "probe_media", AsyncMock(return_value=fake_info)),
                patch.object(queue_manager, "generate_thumbnail_frame", AsyncMock(return_value=None)),
                patch.object(qm, "_deliver_raw_stream_parts", AsyncMock(return_value=False)) as deliver_mock,
            ):
                await qm._execute_job(job1)
                self.assertIn("Servidor fallido", status_1.text)
                self.assertIsNotNone(status_1.reply_markup)
                btns_1 = [b for r in status_1.reply_markup.inline_keyboard for b in r]
                self.assertFalse(any("Mega" in b.text for b in btns_1))
                mf_btn = next(b for b in btns_1 if "MediaFire" in b.text)

                cb_srvr = fake_app.cb("^srvr:")
                with patch.object(qm, "enqueue", side_effect=AsyncMock(side_effect=lambda j: j.job_id and setattr(qm, "_last_j", j) or 1)):
                    await cb_srvr(fake_app, SimpleNamespace(data=mf_btn.callback_data, from_user=status_1.from_user, message=status_1, answer=AsyncMock()))
                    job2: CompressionJob = qm._last_j
                self.assertEqual(job2.preferred_source_url, "https://www.mediafire.com/file/mf1080/im2.mkv/file")
                self.assertIn("https://mega.nz/file/mega1080#key", job2.excluded_source_urls)

                await qm._execute_job(job2)
                btns_2 = [b for r in job2.status_message.reply_markup.inline_keyboard for b in r]
                self.assertFalse(any("Mega" in b.text for b in btns_2))
                self.assertFalse(any("MediaFire" in b.text for b in btns_2))
                pd_btn = next(b for b in btns_2 if "Pixeldrain" in b.text)

                with patch.object(qm, "enqueue", side_effect=AsyncMock(side_effect=lambda j: j.job_id and setattr(qm, "_last_j", j) or 1)):
                    await cb_srvr(fake_app, SimpleNamespace(data=pd_btn.callback_data, from_user=status_1.from_user, message=job2.status_message, answer=AsyncMock()))
                    job3: CompressionJob = qm._last_j
                await qm._execute_job(job3)
                deliver_mock.assert_awaited_once()

            ep1 = SeriesEpisode(
                series_title="Mi Serie",
                season=1,
                episode=1,
                episode_label="1",
                title="Cap 1",
                url="https://compucalitv.tv/episodios/s01e01",
            )
            cat = SeriesCatalog(
                series_url="https://compucalitv.tv/series/mi-serie",
                series_title="Mi Serie",
                seasons=[SeasonInfo(season_number=1, label="Temporada 1", episodes=[ep1])],
            )
            app2 = _FakeApp()
            enq2: list[CompressionJob] = []
            qm2 = SimpleNamespace(enqueue=AsyncMock(side_effect=lambda j: enq2.append(j) or 1), pending_retry_jobs={})
            user_handlers.register_user_handlers(
                app2,
                cfg,
                db,
                qm2,
                user_session=SimpleNamespace(is_authorized=lambda uid: True),
                live_monitor=None,
                direct_store=dstore,
            )
            m_ser = _FakeMsg("https://compucalitv.tv/series/mi-serie")
            with (
                patch.object(user_handlers, "extract_series_catalog", AsyncMock(return_value=cat)),
                patch.object(user_handlers, "fetch_compucalitv_post", AsyncMock(return_value=None)),
            ):
                await app2.text_handler()(app2, m_ser)

            ser_panel = m_ser.replies[0]
            cb_ser = app2.cb("^ser:")
            srv_ser_btn = next(b for r in ser_panel.reply_markup.inline_keyboard for b in r if b.callback_data.startswith("ser:srv:"))
            self.assertIn("Auto", srv_ser_btn.text)

            await cb_ser(app2, SimpleNamespace(data=srv_ser_btn.callback_data, from_user=m_ser.from_user, message=ser_panel, answer=AsyncMock()))
            await cb_ser(app2, SimpleNamespace(data=srv_ser_btn.callback_data, from_user=m_ser.from_user, message=ser_panel, answer=AsyncMock()))
            srv_ser_btn2 = next(b for r in ser_panel.reply_markup.inline_keyboard for b in r if b.callback_data.startswith("ser:srv:"))
            self.assertIn("GoFile", srv_ser_btn2.text)

            s1_btn = next(b for r in ser_panel.reply_markup.inline_keyboard for b in r if b.callback_data.startswith("ser:s:"))
            await cb_ser(app2, SimpleNamespace(data=s1_btn.callback_data, from_user=m_ser.from_user, message=ser_panel, answer=AsyncMock()))
            ep_btn = next(b for r in ser_panel.reply_markup.inline_keyboard for b in r if b.callback_data.startswith("ser:ep:"))
            await cb_ser(app2, SimpleNamespace(data=ep_btn.callback_data, from_user=m_ser.from_user, message=ser_panel, answer=AsyncMock()))
            self.assertEqual(len(enq2), 1)
            self.assertEqual(enq2[0].preferred_provider, "gofile")


class TestGoFileSingleStreamAndDirectLinks(unittest.IsolatedAsyncioTestCase):
    async def test_gofile_disables_multirange_and_recovers_cdn_html_via_browser(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            bin_d = dest / "bin"
            bin_d.mkdir()
            cdn_url = "https://store-eu-par-21.gofile.io/download/web/838fd511-cbec-4577-8054-c7bfc673a212/Coloros16%40shreym09.zip"

            mr_res = await uploader._try_multirange_aiohttp(
                cdn_url,
                dest / "Coloros16.zip",
                headers={},
                cancel_event=asyncio.Event(),
                expected_size=50_000_000,
            )
            self.assertIsNone(mr_res)

            fake_zip = dest / "Coloros16@shreym09.zip"

            async def _fake_stream(_u, *_a, **_kw):
                raise uploader.HtmlInsteadOfFileError("HTML page returned")

            async def _fake_gf_browser(u, d, **_kw):
                fake_zip.write_bytes(b"PK\x03\x04zipdata")
                return fake_zip

            fake_res = SimpleNamespace(
                direct_url=cdn_url,
                filename="Coloros16@shreym09.zip",
                size_bytes=12,
                headers={"Cookie": "accountToken=tok"},
            )
            with (
                patch.object(uploader, "resolve_host_link", AsyncMock(return_value=fake_res)),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream),
                patch("core.gofile_browser.download_gofile_via_browser", side_effect=_fake_gf_browser) as gf_mock,
            ):
                out = await uploader.download_from_url(
                    cdn_url,
                    dest,
                    bin_d,
                    cancel_event=asyncio.Event(),
                )
            self.assertEqual(out, fake_zip)
            gf_mock.assert_awaited_once()

    async def test_direct_link_store_persistence_range_download_and_revoke(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_dir = root / "ls"
            data_dir = root / "data"
            links_dir = root / "links"
            ws_dir.mkdir()
            data_dir.mkdir()
            links_dir.mkdir()
            sample_vid = ws_dir / "Demo_Video.mp4"
            sample_vid.write_bytes(b"0123456789ABCDEF")

            cfg = BotConfig(
                api_id=1,
                api_hash="h",
                bot_token="1:t",
                owner_id=100,
                data_dir=data_dir,
                workspace_dir=ws_dir,
                links_dir=links_dir,
                public_download_base_url="https://files.example.org:25565",
            )
            store = uploader.DirectLinkStore(cfg)
            tok, stream_url, dl_url, _exp = store.register_workspace_file("Demo_Video.mp4", owner_id=100)
            self.assertTrue((data_dir / "workspace_links.json").is_file())
            self.assertIn(f"/dl/{tok}/Demo_Video.mp4", stream_url)
            self.assertEqual(dl_url, f"{stream_url}?dl=1")

            reloaded = uploader.DirectLinkStore(cfg)
            self.assertIsNotNone(reloaded.get_workspace_entry_by_token(tok))

            captured: list[tuple[object, dict[str, str]]] = []
            with (
                patch.object(uploader.web, "FileResponse", side_effect=lambda p, headers=None: captured.append((p, dict(headers or {}))) or SimpleNamespace(status=200, path=p, headers=headers), create=True),
                patch.object(uploader.web, "Response", side_effect=lambda **kw: SimpleNamespace(**kw), create=True),
            ):
                req_inline = SimpleNamespace(match_info={"token": tok}, query={})
                res_inline = await reloaded._handle_download(req_inline)
                self.assertEqual(res_inline.headers.get("Accept-Ranges"), "bytes")
                self.assertEqual(res_inline.headers.get("Content-Type"), "video/mp4")
                self.assertTrue(res_inline.headers.get("Content-Disposition", "").startswith("inline;"))

                req_dl = SimpleNamespace(match_info={"token": tok}, query={"dl": "1"})
                res_dl = await reloaded._handle_download(req_dl)
                self.assertTrue(res_dl.headers.get("Content-Disposition", "").startswith("attachment;"))

                self.assertTrue(reloaded.revoke_token(tok))
                res_gone = await reloaded._handle_download(req_inline)
                self.assertEqual(getattr(res_gone, "status", 0), 404)

    def test_public_url_normalization_and_server_port_resolution(self) -> None:
        self.assertEqual(normalize_public_base_url("https://demo.midominio.com:25565/"), "https://demo.midominio.com:25565")
        self.assertEqual(normalize_public_base_url("http://198.51.100.10:8080/abc/"), "http://198.51.100.10:8080/abc")
        with self.assertRaises(ValueError):
            normalize_public_base_url("demo.midominio.com:25565/")
        with self.assertRaises(ValueError):
            normalize_public_base_url("ftp://bad.host")
        with patch.dict("os.environ", {"DIRECT_LINK_PORT": "9090", "SERVER_PORT": "25565"}, clear=True):
            self.assertEqual(resolve_direct_link_port()[0], 9090)
        with patch.dict("os.environ", {"SERVER_PORT": "25565"}, clear=True):
            self.assertEqual(resolve_direct_link_port()[0], 25565)

    def test_concise_channel_update_summary_states_added_and_fixed_without_bloat(self) -> None:
        from core import git_updater

        summary = git_updater.summarize_update_changes(
            commit_subjects=[
                "fix: descarga GoFile en stream único sin error 429",
                "feat: selector Calidad → Servidor y respaldo en CompucaliTV",
            ],
            commit_bodies=[
                "- detalle interno largo 1\n- refactor helper\n- Signed-off-by: dev",
            ],
            changed_files=[
                "core/compucalitv.py",
                "core/uploader.py",
                "core/ui_helpers.py",
                "core/queue_manager.py",
                "handlers/user_handlers.py",
            ],
            commit_sha="1234567890",
        )
        lines = [ln for ln in summary.splitlines() if ln.strip()]
        self.assertLessEqual(len(lines), 4)
        self.assertIn("Corregido:", summary)
        self.assertIn("Añadido:", summary)
        self.assertNotIn("detalle interno largo", summary)
        self.assertNotIn("/ranking", summary)

    async def test_mediafire_403_triggers_browser_fallback_and_404_fails_fast(self) -> None:
        from core import host_extractors

        with patch.object(host_extractors, "_http_get_text", AsyncMock(return_value=(403, "Forbidden", {}, "https://www.mediafire.com/file/abc/x.mkv/file"))):
            with self.assertRaises(host_extractors.BrowserDownloadRequiredError):
                await host_extractors.resolve_host_link("https://www.mediafire.com/file/abc/x.mkv/file")

        with patch.object(host_extractors, "_http_get_text", AsyncMock(return_value=(404, "Not Found", {}, "https://www.mediafire.com/file/abc/x.mkv/file"))):
            with self.assertRaises(host_extractors.HostLinkError) as ctx_404:
                await host_extractors.resolve_host_link("https://www.mediafire.com/file/abc/x.mkv/file")
            self.assertNotIsInstance(ctx_404.exception, host_extractors.BrowserDownloadRequiredError)

    async def test_hls_cdn_family_dedup_and_header_preservation_on_embed(self) -> None:
        u_master = "https://s14.vimeos.net/hls2/pg/03/00009/yciunsz11zkc_,n,h,.urlset/master.m3u8?t=1"
        u_var_n = "https://s14.vimeos.net/hls2/pg/03/00009/yciunsz11zkc_n/index-v1-a1.m3u8?t=1"
        u_aud = "https://s14.vimeos.net/hls2/pg/03/00009/yciunsz11zkc_n/index-a1.m3u8?t=1"
        self.assertTrue(uploader._is_audio_only_hls_url(u_aud))
        self.assertFalse(uploader._is_audio_only_hls_url(u_var_n))
        self.assertEqual(uploader._hls_cdn_family_key(u_master), "s14.vimeos.net|yciunsz11zkc")
        self.assertEqual(uploader._hls_cdn_family_key(u_master), uploader._hls_cdn_family_key(u_var_n))

        post = CompucaliPost(
            post_id=88,
            title="Batman Test (2023)",
            original_title="Batman Test",
            slug="batman-test",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/batman-test",
            player_sources=[CompucaliPlayerSource(url="https://vimeos.net/embed-xyz.html", lang="LAT", quality="HD")],
        )
        seen_hls_hdrs: list[dict[str, str]] = []
        attempted_ff: list[str] = []

        async def _fake_sniff(_u, **_kw):
            return SimpleNamespace(
                media_urls=[u_master, u_var_n, u_aud],
                headers={"Referer": "https://player.vimeos.net/e/real_ref", "Origin": "https://player.vimeos.net"},
                cookies=[],
            )

        async def _fake_ff(url, _out, hdrs, *_a, **_kw):
            attempted_ff.append(url)
            seen_hls_hdrs.append(dict(hdrs))
            return None

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            bin_d = dest / "bin"
            bin_d.mkdir()
            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=post)),
                patch.object(uploader, "sniff_web_media", side_effect=_fake_sniff),
                patch.object(uploader, "ensure_ytdlp", return_value=None),
                patch.object(uploader, "_resolve_hls_variant_for_height", side_effect=lambda u, *_a: u),
                patch.object(uploader, "_ffmpeg_stream_copy_download", side_effect=_fake_ff),
                patch.object(uploader, "_curl_cffi_hls_download", AsyncMock(return_value=None)),
            ):
                with self.assertRaises(RuntimeError):
                    await uploader.download_from_url(post.url, dest, bin_d, cancel_event=asyncio.Event(), max_height=1080)
        self.assertEqual(len(attempted_ff), 1)
        self.assertEqual(seen_hls_hdrs[0].get("Referer"), "https://player.vimeos.net/e/real_ref")
        self.assertEqual(seen_hls_hdrs[0].get("Origin"), "https://player.vimeos.net")

    async def test_exhausted_compucalitv_error_does_not_repeat_three_times(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BotConfig(
                api_id=1, api_hash="h", bot_token="1:t", owner_id=100,
                work_dir=root / "w", bin_dir=root / "b", data_dir=root / "d",
                workspace_dir=root / "ls", links_dir=root / "links",
            )
            for p in (cfg.work_dir, cfg.bin_dir, cfg.data_dir, cfg.workspace_dir, cfg.links_dir):
                p.mkdir(parents=True)
            qm = QueueManager(
                SimpleNamespace(send_document=AsyncMock(), send_message=AsyncMock()),
                cfg, _FakeDB(), uploader.DirectLinkStore(cfg),
                SimpleNamespace(active=False, is_connected=False, is_premium=False),
            )
            calls = 0

            async def _fail_ccv(*_a, **_kw):
                nonlocal calls
                calls += 1
                raise RuntimeError("No se pudo descargar 'Batman' desde CompucaliTV (MediaFire: MediaFire devolvió HTTP 403.).")

            job = CompressionJob(
                job_id="ccv403", user_id=100, user_label="@o", chat_id=100,
                status_message=_FakeMsg("w"), filename="Batman.mp4",
                options=CompressionOptions(), source_url="https://compucalitv.tv/peliculas/batman",
                download_max_height=1080, action_kind="leech",
            )
            with (
                patch.object(queue_manager, "download_from_url", side_effect=_fail_ccv),
                patch.object(queue_manager, "fetch_compucalitv_post", AsyncMock(return_value=None)),
            ):
                await qm._execute_job(job)
            self.assertEqual(calls, 1)


class TestCompucaliDeepFixes(unittest.IsolatedAsyncioTestCase):
    def test_multipart_grouping_excludes_entire_group_and_formats_label(self) -> None:
        post = CompucaliPost(
            post_id=301,
            title="Pelicula Split (2024)",
            original_title="Pelicula Split",
            slug="pelicula-split-2024",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/pelicula-split-2024",
            downloads=[
                CompucaliDownloadSource(
                    url="https://www.mediafire.com/file/id2/Pelicula.1080p.part2.rar/file",
                    quality="1080p",
                    resolution="1080p",
                    provider="mediafire",
                    height=1080,
                ),
                CompucaliDownloadSource(
                    url="https://www.mediafire.com/file/id1/Pelicula.1080p.part1.rar/file",
                    quality="1080p",
                    resolution="1080p",
                    provider="mediafire",
                    height=1080,
                ),
                CompucaliDownloadSource(
                    url="https://pixeldrain.com/u/pd720solo",
                    quality="720p",
                    resolution="720p",
                    provider="pixeldrain",
                    height=720,
                ),
            ],
        )
        cands = list_compucalitv_server_candidates(post, max_height=1080, sort_health=False)
        mf_cands = [c for c in cands if c.provider == "mediafire"]
        self.assertEqual(len(mf_cands), 1)
        self.assertEqual(mf_cands[0].total_parts, 2)
        self.assertEqual(
            mf_cands[0].part_urls,
            (
                "https://www.mediafire.com/file/id1/Pelicula.1080p.part1.rar/file",
                "https://www.mediafire.com/file/id2/Pelicula.1080p.part2.rar/file",
            ),
        )
        self.assertIn("2 partes", mf_cands[0].button_label)

        filtered = list_compucalitv_server_candidates(
            post,
            max_height=1080,
            exclude_urls={"https://www.mediafire.com/file/id1/Pelicula.1080p.part1.rar/file"},
            sort_health=False,
        )
        self.assertFalse(any(c.provider == "mediafire" for c in filtered))
        self.assertEqual([c.provider for c in filtered], ["pixeldrain"])

    async def test_probe_url_info_does_not_fabricate_1080p_or_480p_and_shows_parent_series_btn(self) -> None:
        post = CompucaliPost(
            post_id=302,
            title="Serie 1x01",
            original_title="Serie",
            slug="serie-1x01",
            post_type="episodes",
            url="https://compucalitv.tv/episodios/serie-1x01",
            series_slug="mi-serie",
            series_url="https://compucalitv.tv/series/mi-serie",
            downloads=[],
            player_sources=[
                CompucaliPlayerSource(url="https://vimeos.net/embed-a.html", lang="LAT", quality="HD", height=0),
            ],
        )
        with tempfile.TemporaryDirectory() as td:
            with patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=post)):
                probe = await uploader.probe_url_info(post.url, Path(td))
        self.assertEqual(probe.qualities, [])
        self.assertTrue(probe.rescued_by_playwright)

        kb = ui_helpers.build_url_quality_keyboard(
            "jobxyz",
            probe.qualities,
            has_parent_series=bool(post.series_url),
        )
        all_cbs = [b.callback_data for r in kb.inline_keyboard for b in r]
        self.assertIn("urlq:series:jobxyz", all_cbs)

    async def test_multipart_host_download_extracts_video_and_mega_movie_folder_skips_sample(self) -> None:
        post_mp = CompucaliPost(
            post_id=303,
            title="Batman Multipart (2023)",
            original_title="Batman Multipart",
            slug="batman-multipart",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/batman-multipart",
            downloads=[
                CompucaliDownloadSource(
                    url="https://www.mediafire.com/file/p1/Batman.part1.rar/file",
                    quality="1080p",
                    resolution="1080p",
                    provider="mediafire",
                    height=1080,
                ),
                CompucaliDownloadSource(
                    url="https://www.mediafire.com/file/p2/Batman.part2.rar/file",
                    quality="1080p",
                    resolution="1080p",
                    provider="mediafire",
                    height=1080,
                ),
            ],
        )
        dl_order: list[str] = []
        stages: list[str] = []

        async def _fake_resolve(u, *_a, **_kw):
            dl_order.append(u)
            fname = "Batman.part1.rar" if "part1" in u else "Batman.part2.rar"
            return SimpleNamespace(direct_url=f"https://cdn.example/{fname}", filename=fname, size_bytes=10, headers={})

        async def _fake_stream(_u, out_p, *_a, **_kw):
            out_p = Path(out_p)
            out_p.write_bytes(b"Rar!\x1a\x07\x01\x00partdata")
            return out_p

        async def _fake_extract(arc_path, ext_dir, _bin_dir, password=None):
            ext_dir = Path(ext_dir)
            (ext_dir / "Batman_1080p.mkv").write_bytes(b"\x1a\x45\xdf\xa3realmkv")

        async def _on_stage(txt: str):
            stages.append(txt)

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            bin_d = dest / "bin"
            bin_d.mkdir()
            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=post_mp)),
                patch.object(uploader, "resolve_host_link", side_effect=_fake_resolve),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream),
                patch.object(uploader, "extract_archive", side_effect=_fake_extract),
            ):
                out_vid = await uploader.download_from_url(
                    post_mp.url,
                    dest,
                    bin_d,
                    cancel_event=asyncio.Event(),
                    max_height=1080,
                    on_stage=_on_stage,
                )
            self.assertTrue(out_vid.is_file())
            self.assertEqual(len(dl_order), 2)
            self.assertIn("part1", dl_order[0])
            self.assertIn("part2", dl_order[1])
            self.assertTrue(any("Parte 1/2" in s for s in stages))
            self.assertTrue(any("Parte 2/2" in s for s in stages))

        from core.mega_dl import MegaListing, MegaNode

        sample_nd = MegaNode(handle="s1", name="sample.mkv", size=2_000_000, key=b"\x00" * 16, nonce=b"\x00" * 8)
        sub_nd = MegaNode(handle="s2", name="subs.srt", size=50_000, key=b"\x00" * 16, nonce=b"\x00" * 8)
        main_nd = MegaNode(handle="m1", name="Pelicula.1080p.mkv", size=2_500_000_000, key=b"\x00" * 16, nonce=b"\x00" * 8)
        movie_post = CompucaliPost(
            post_id=304,
            title="Movie (2024)",
            original_title="Movie",
            slug="movie",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/movie",
            downloads=[
                CompucaliDownloadSource(
                    url="https://mega.nz/folder/AbCd1234#AAAAAAAAAAAAAAAAAAAAAA",
                    quality="1080p",
                    resolution="1080p",
                    provider="mega",
                    height=1080,
                )
            ],
        )
        picked_nodes: list[str] = []

        class _FakeMegaCli:
            def __init__(self, **_kw) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def download_node(self, node, out_p, *_a):
                picked_nodes.append(node.name)
                out_p = Path(out_p)
                out_p.write_bytes(b"\x1a\x45\xdf\xa3megamkv")
                return out_p

        with tempfile.TemporaryDirectory() as td2:
            dest2 = Path(td2)
            bin2 = dest2 / "bin"
            bin2.mkdir()
            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=movie_post)),
                patch.object(
                    uploader,
                    "probe_mega",
                    AsyncMock(return_value=MegaListing(kind="folder", name="Movie", nodes=[sample_nd, sub_nd, main_nd])),
                ),
                patch.object(uploader, "MegaClient", _FakeMegaCli),
            ):
                mega_vid = await uploader.download_from_url(
                    movie_post.url,
                    dest2,
                    bin2,
                    cancel_event=asyncio.Event(),
                    max_height=1080,
                )
            self.assertEqual(picked_nodes, ["Pelicula.1080p.mkv"])
            self.assertTrue(mega_vid.is_file())

    async def test_buzzheavier_and_1fichier_escalate_to_browser_instead_of_returning_html(self) -> None:
        from core import host_extractors

        with patch.object(
            host_extractors,
            "_http_get_text",
            AsyncMock(return_value=(200, "<html><body><div id='dl'>Wait</div></body></html>", {}, "https://buzzheavier.com/abc123")),
        ):
            with self.assertRaises(host_extractors.BrowserDownloadRequiredError):
                await host_extractors.resolve_host_link("https://buzzheavier.com/abc123")

        with (
            patch.object(
                host_extractors,
                "_http_get_text",
                AsyncMock(return_value=(200, "<html><form method='post'><input name='adz' value='x'></form></html>", {}, "https://1fichier.com/?abc")),
            ),
            patch.object(
                host_extractors,
                "_http_post_form_text",
                AsyncMock(return_value=(200, "<html><body>Still waiting countdown</body></html>", {}, "https://1fichier.com/?abc")),
            ),
        ):
            with self.assertRaises(host_extractors.BrowserDownloadRequiredError):
                await host_extractors.resolve_host_link("https://1fichier.com/?abc")

    async def test_hls_aes128_iv_parsing_and_stream_segment_decryption(self) -> None:
        self.assertEqual(
            uploader._parse_hls_iv("0x00000000000000000000000000000005", 1),
            b"\x00" * 15 + b"\x05",
        )
        self.assertEqual(uploader._parse_hls_iv("", 7), b"\x00" * 15 + b"\x07")

        master_m3u8 = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example/key.bin",IV=0x00000000000000000000000000000001\n'
            "#EXTINF:4.0,\n"
            "https://cdn.example/seg1.ts\n"
            "#EXT-X-ENDLIST\n"
        ).encode("utf-8")

        class _Resp:
            def __init__(self, status_code: int, content: bytes) -> None:
                self.status_code = status_code
                self.content = content

        class _FakeSession:
            def __init__(self, **_kw) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def get(self, url: str, **_kw):
                if url.endswith("master.m3u8"):
                    return _Resp(200, master_m3u8)
                if url.endswith("key.bin"):
                    return _Resp(200, b"0123456789abcdef")
                if url.endswith("seg1.ts"):
                    return _Resp(200, b"ENCRYPTED_SEGMENT_DATA_16")
                return _Resp(404, b"")

        fake_curl_mod = types.ModuleType("curl_cffi")
        fake_curl_req = types.ModuleType("curl_cffi.requests")
        fake_curl_req.AsyncSession = _FakeSession  # type: ignore[attr-defined]
        fake_curl_mod.requests = fake_curl_req  # type: ignore[attr-defined]

        async def _fake_exec(*cmd, **_kw):
            in_p = Path(cmd[cmd.index("-i") + 1])
            out_p = Path(cmd[-1])
            out_p.write_bytes(in_p.read_bytes())

            class _Proc:
                returncode = 0

                async def communicate(self):
                    return (b"", b"")

            return _Proc()

        with tempfile.TemporaryDirectory() as td:
            out_ts = Path(td) / "out.mp4"
            with (
                patch.dict(sys.modules, {"curl_cffi": fake_curl_mod, "curl_cffi.requests": fake_curl_req}),
                patch.object(uploader, "has_curl_cffi", return_value=True),
                patch.object(uploader, "_fetch_text_resilient", AsyncMock(return_value=master_m3u8.decode("utf-8"))),
                patch.object(uploader, "_decrypt_hls_aes128", return_value=b"DECRYPTED_TS_OK") as dec_mock,
                patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_exec),
            ):
                res_p = await uploader._curl_cffi_hls_download(
                    "https://cdn.example/master.m3u8",
                    out_ts,
                    {"Referer": "https://player.example/"},
                    asyncio.Event(),
                )
            self.assertEqual(res_p, out_ts)
            self.assertEqual(out_ts.read_bytes(), b"DECRYPTED_TS_OK")
            dec_mock.assert_called_once()

    async def test_queue_manager_excludes_all_auto_attempted_urls_even_without_non_match(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BotConfig(
                api_id=1, api_hash="h", bot_token="1:t", owner_id=100,
                work_dir=root / "w", bin_dir=root / "b", data_dir=root / "d",
                workspace_dir=root / "ls", links_dir=root / "links",
            )
            for p in (cfg.work_dir, cfg.bin_dir, cfg.data_dir, cfg.workspace_dir, cfg.links_dir):
                p.mkdir(parents=True)
            qm = QueueManager(
                SimpleNamespace(send_document=AsyncMock(), send_message=AsyncMock()),
                cfg, _FakeDB(), uploader.DirectLinkStore(cfg),
                SimpleNamespace(active=False, is_connected=False, is_premium=False),
            )
            post = CompucaliPost(
                post_id=305,
                title="Batman Test (2023)",
                original_title="Batman Test",
                slug="batman-test",
                post_type="movies",
                url="https://compucalitv.tv/peliculas/batman-test",
                downloads=[
                    CompucaliDownloadSource(
                        url="https://www.mediafire.com/file/m1/bat1080.mkv/file",
                        quality="1080p",
                        resolution="1080p",
                        provider="mediafire",
                        height=1080,
                    ),
                    CompucaliDownloadSource(
                        url="https://pixeldrain.com/u/bat720",
                        quality="720p",
                        resolution="720p",
                        provider="pixeldrain",
                        height=720,
                    ),
                ],
                player_sources=[
                    CompucaliPlayerSource(url="https://vimeos.net/e/1", lang="LAT", quality="HD", height=0),
                ],
            )

            async def _fail_auto(*_a, **_kw):
                exc = RuntimeError("No se pudo descargar 'Batman Test' desde CompucaliTV (MediaFire: HTTP 403 · Vimeos (Embed): HTTP 403).")
                exc.attempted_urls = [
                    "https://www.mediafire.com/file/m1/bat1080.mkv/file",
                    "https://vimeos.net/e/1",
                ]
                raise exc

            status_m = _FakeMsg("wait")
            job = CompressionJob(
                job_id="autoex", user_id=100, user_label="@o", chat_id=100,
                status_message=status_m, filename="Batman.mp4",
                options=CompressionOptions(), source_url=post.url,
                download_max_height=1080, action_kind="leech",
            )
            with (
                patch.object(queue_manager, "download_from_url", side_effect=_fail_auto),
                patch.object(queue_manager, "fetch_compucalitv_post", AsyncMock(return_value=post)),
            ):
                await qm._execute_job(job)

            self.assertIsNotNone(status_m.reply_markup)
            btns = [b for r in status_m.reply_markup.inline_keyboard for b in r]
            self.assertFalse(any("MediaFire" in b.text for b in btns))
            self.assertFalse(any("Vimeos" in b.text for b in btns))
            self.assertTrue(any("Pixeldrain" in b.text for b in btns))


class TestPerformanceOptimizations(unittest.IsolatedAsyncioTestCase):
    async def test_compucalitv_parallel_single_resolution_without_type_prefix(self) -> None:
        compucalitv.clear_compucalitv_cache()
        calls: list[tuple[str, dict]] = []

        async def _fake_api(path: str, params=None, session=None):
            calls.append((path, dict(params or {})))
            if path == "/single" and (params or {}).get("post_type") == "tvshows":
                return {
                    "error": False,
                    "data": {
                        "_id": 909,
                        "title": "Serie Sin Prefijo",
                        "slug": "serie-sin-prefijo",
                        "type": "tvshows",
                    },
                }
            if path == "/episodes":
                return {"error": False, "data": []}
            if path == "/downloads":
                return {"error": False, "data": []}
            return {"error": True}

        with patch.object(compucalitv, "_fetch_api_json", side_effect=_fake_api):
            post = await compucalitv.fetch_compucalitv_post("https://compucalitv.tv/serie-sin-prefijo")
        self.assertIsNotNone(post)
        self.assertEqual(post.post_type, "tvshows")
        single_types = [p.get("post_type") for path, p in calls if path == "/single"]
        self.assertEqual(set(single_types), {"movies", "tvshows", "animes", "episodes"})

    async def test_shared_aiohttp_session_guards_against_test_mocks_and_reuses_real_pool(self) -> None:
        from core import host_extractors

        with patch.object(host_extractors.aiohttp, "ClientSession", SimpleNamespace):
            self.assertIsNone(await host_extractors._get_shared_aiohttp_session())

        class _FakeRealSess:
            __module__ = "aiohttp.client"

            def __init__(self, **_kw) -> None:
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        with patch.object(host_extractors.aiohttp, "ClientSession", _FakeRealSess):
            s1 = await host_extractors._get_shared_aiohttp_session()
            s2 = await host_extractors._get_shared_aiohttp_session()
            self.assertIsNotNone(s1)
            self.assertIs(s1, s2)
            await host_extractors.close_shared_host_sessions()

    async def test_ccv_embed_skips_impersonate_retry_on_unsupported_url(self) -> None:
        post = CompucaliPost(
            post_id=401,
            title="Opt Test (2024)",
            original_title="Opt Test",
            slug="opt-test",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/opt-test",
            player_sources=[CompucaliPlayerSource(url="https://vimeos.net/embed-opt.html", lang="LAT", quality="HD")],
        )
        yt_calls: list[bool] = []

        async def _fake_ytdlp(_yt, u, _dest, _ev, _mh, _hdrs, impersonate=False, **_kw):
            yt_calls.append(bool(impersonate))
            if "embed-opt" in u:
                return 1, None, "ERROR: Unsupported URL: https://vimeos.net/embed-opt.html"
            out = Path(_dest) / "ok.mp4"
            out.write_bytes(b"mp4")
            return 0, out, ""

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            bin_d = dest / "bin"
            bin_d.mkdir()
            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=post)),
                patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                patch.object(uploader, "has_curl_cffi", return_value=True),
                patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                patch.object(
                    uploader,
                    "sniff_web_media",
                    AsyncMock(return_value=SimpleNamespace(media_urls=["https://cdn.example/v.m3u8"], headers={}, cookies=[])),
                ),
            ):
                res = await uploader.download_from_url(post.url, dest, bin_d, cancel_event=asyncio.Event(), max_height=1080)
            self.assertTrue(res.is_file())
            self.assertEqual(yt_calls, [False, False])

    async def test_mediafire_direct_cdn_recovery_and_expanded_download_hosts(self) -> None:
        import json
        from core import host_extractors

        cdn_url = (
            "https://download2290.mediafire.com/"
            "6k889w8ndnmgjCT3Xk9kIhyZO1m0wASVmTbe/n8eououirfemg0y/Latino+fifa+19.rar"
        )
        self.assertEqual(host_extractors.identify_file_host(cdn_url), "mediafire")

        # 1) Direct CDN valid (probe returns binary 200) -> returns immediately without scraping HTML
        with patch.object(
            host_extractors,
            "_probe_direct_binary",
            AsyncMock(return_value=(True, 200, cdn_url, 1315520225, "Latino fifa 19.rar")),
        ):
            res_ok = await host_extractors.resolve_host_link(cdn_url)
            self.assertIsNotNone(res_ok)
            assert res_ok is not None
            self.assertEqual(res_ok.direct_url, cdn_url)
            self.assertEqual(res_ok.filename, "Latino fifa 19.rar")
            self.assertEqual(res_ok.size_bytes, 1315520225)

        # 2) Direct CDN expired/IP-locked (probe 403) -> canonicalizes quickkey n8eououirfemg0y & resolves fresh link
        api_json = json.dumps({
            "response": {
                "result": "Success",
                "file_info": {
                    "quickkey": "n8eououirfemg0y",
                    "filename": "Latino fifa 19.rar",
                    "size": "1315520225",
                    "password_protected": "no",
                    "links": {"normal_download": "https://www.mediafire.com/file/n8eououirfemg0y/Latino_fifa_19.rar/file"},
                },
            }
        })
        fresh_html = '<a id="downloadButton" href="https://download9999.mediafire.com/NEWTOK/n8eououirfemg0y/Latino+fifa+19.rar">DL</a>'

        async def _fake_get(u: str, headers=None):
            if "get_info.php" in u:
                return (200, api_json, {}, u)
            return (200, fresh_html, {}, u)

        with (
            patch.object(host_extractors, "_probe_direct_binary", AsyncMock(return_value=(False, 403, cdn_url, 0, ""))),
            patch.object(host_extractors, "_http_get_text", side_effect=_fake_get),
        ):
            res_refreshed = await host_extractors.resolve_host_link(cdn_url)
            assert res_refreshed is not None
            self.assertIn("download9999.mediafire.com/NEWTOK", res_refreshed.direct_url)
            self.assertEqual(res_refreshed.filename, "Latino fifa 19.rar")
            self.assertEqual(res_refreshed.size_bytes, 1315520225)

        # 3) CDN expired + page returns Cloudflare 403 -> BrowserDownloadRequiredError carries canonical target_url
        with (
            patch.object(host_extractors, "_probe_direct_binary", AsyncMock(return_value=(False, 403, cdn_url, 0, ""))),
            patch.object(
                host_extractors,
                "_http_get_text",
                side_effect=lambda u, headers=None: (200, api_json, {}, u) if "get_info.php" in u else (403, "cf", {}, u),
            ),
        ):
            with self.assertRaises(host_extractors.BrowserDownloadRequiredError) as bd_ctx:
                await host_extractors.resolve_host_link(cdn_url)
            self.assertEqual(
                bd_ctx.exception.target_url,
                "https://www.mediafire.com/file/n8eououirfemg0y/Latino_fifa_19.rar/file",
            )

        # 4) Verify identification of newly added hosts + API/direct extractors
        expected_hosts = {
            "https://www.terabox.com/s/1AbCdEfGh": "terabox",
            "https://1024tera.com/s/1AbCdEfGh": "terabox",
            "https://disk.yandex.com/d/xyz123": "yandex",
            "https://yadi.sk/d/xyz123": "yandex",
            "https://archive.org/details/sample_item": "archive",
            "https://send.cm/abc123def": "sendcm",
            "https://workupload.com/file/abcd1234": "workupload",
            "https://modsfire.com/abc123": "modsfire",
            "https://akirabox.com/abc123/file": "akirabox",
            "https://ranoz.gg/file/abc123": "ranoz",
            "https://www.rootz.so/d/short1": "rootz",
            "https://1cloudfile.com/abc": "1cloudfile",
            "https://hexload.com/abc123": "hexload",
            "https://usersdrive.com/abc123.html": "usersdrive",
            "https://www.swisstransfer.com/d/1111-2222": "swisstransfer",
            "https://uploadhaven.com/download/abc": "uploadhaven",
            "https://files.catbox.moe/abcdef.mp4": "catbox",
            "https://tmpfiles.org/12345/rom.zip": "tmpfiles",
            "https://filebin.net/bin123/patch.7z": "filebin",
            "https://qiwi.gg/file/test123": "qiwi",
            "https://streamtape.com/v/abc123": "streamtape",
            "https://mixdrop.co/f/abc123": "mixdrop",
            "https://voe.sx/abc123": "voe",
            "https://filemoon.sx/d/abc123": "filemoon",
        }
        for sample_u, expected_h in expected_hosts.items():
            self.assertEqual(host_extractors.identify_file_host(sample_u), expected_h, msg=sample_u)

        tmp_res = await host_extractors.resolve_host_link("https://tmpfiles.org/12345/rom.zip")
        assert tmp_res is not None
        self.assertEqual(tmp_res.direct_url, "https://tmpfiles.org/dl/12345/rom.zip")

        with patch.object(
            host_extractors,
            "_http_get_text",
            AsyncMock(return_value=(200, json.dumps({"href": "https://downloader.disk.yandex.ru/disk/real.rar", "name": "Game.rar", "size": 5000}), {}, "")),
        ):
            yd_res = await host_extractors.resolve_host_link("https://disk.yandex.com/d/xyz123")
            assert yd_res is not None
            self.assertEqual(yd_res.direct_url, "https://downloader.disk.yandex.ru/disk/real.rar")
            self.assertEqual(yd_res.size_bytes, 5000)

    async def test_new_wave_download_hosts_and_extractor_fixes(self) -> None:
        import json
        from core import host_extractors, ui_helpers

        expected_hosts = {
            "https://1drv.ms/u/s!AbCdEfGh": "onedrive",
            "https://onedrive.live.com/download?resid=123": "onedrive",
            "https://www.filemail.com/d/abc123def": "filemail",
            "https://wetransfer.com/downloads/abc/def": "wetransfer",
            "https://we.tl/t-abcd1234": "wetransfer",
            "https://files.fm/u/abc123": "filesfm",
            "https://fileditchfiles.me/file.php?f=/abc/game.rar": "fileditch",
            "https://www.fireload.com/abc123/game.rar": "fireload",
            "https://www.sendspace.com/file/abc123": "sendspace",
            "https://filetransfer.io/data-package/abc123": "filetransfer",
            "https://fastupload.io/abc123/file.zip": "fastupload",
            "https://ufile.io/abc123": "ufile",
            "https://uploadfiles.io/abc123": "ufile",
            "https://10.gigafile.nu/1234-abcde": "gigafile",
            "https://sharemods.com/abc123/mod.zip.html": "sharemods",
            "https://uploadrar.com/abc123": "uploadrar",
            "https://dailyuploads.net/abc123": "dailyuploads",
            "https://drop.download/abc123": "dropdownload",
            "https://devuploads.com/abc123": "devuploads",
            "https://racaty.io/abc123": "racaty",
            "https://douploads.net/abc123": "douploads",
            "https://www.file-upload.net/download-123/a.zip.html": "fileupload",
            "https://upfiles.com/abc123": "upfiles",
            "https://0x0.st/abc.bin": "directbin",
            "https://uguu.se/abc.mp4": "directbin",
            "https://pomf2.lain.la/f/abc.mkv": "directbin",
            "https://raw.githubusercontent.com/user/repo/main/app.apk": "directbin",
            "https://sourceforge.net/projects/demo/files/app.zip/download": "sourceforge",
            "https://downloads.sourceforge.net/project/demo/app.zip": "sourceforge",
            "https://huggingface.co/org/model/blob/main/weights.bin": "huggingface",
            "https://huggingface.co/org/model/resolve/main/weights.bin": "huggingface",
            "https://doodstream.com/d/abc123": "doodstream",
            "https://d0000d.com/e/abc123": "doodstream",
            "https://streamwish.to/f/abc123": "streamwish",
            "https://vidhidepro.com/v/abc123": "vidhide",
            "https://vidoza.net/abc123.html": "vidoza",
            "https://lulustream.com/d/abc123": "lulustream",
            "https://1024terabox.com/s/1AbCdEf": "terabox",
            "https://mixdrop.bz/f/abc123": "mixdrop",
            "https://streamtape.xyz/v/abc123": "streamtape",
            "https://filemoon.in/e/abc123": "filemoon",
        }
        for sample_u, exp_h in expected_hosts.items():
            self.assertEqual(host_extractors.identify_file_host(sample_u), exp_h, msg=sample_u)

        # Path guards: non-file pages on SourceForge and HuggingFace return None
        self.assertIsNone(host_extractors.identify_file_host("https://sourceforge.net/projects/demo/"))
        self.assertIsNone(host_extractors.identify_file_host("https://huggingface.co/org/model"))

        # HuggingFace /blob/ -> /resolve/
        hf_res = await host_extractors.resolve_host_link("https://huggingface.co/org/model/blob/main/weights.bin")
        assert hf_res is not None
        self.assertEqual(hf_res.direct_url, "https://huggingface.co/org/model/resolve/main/weights.bin")
        self.assertEqual(hf_res.filename, "weights.bin")

        # SourceForge appends /download and resolves redirected binary
        with patch.object(
            host_extractors,
            "_probe_direct_binary",
            AsyncMock(return_value=(True, 200, "https://altushost.dl.sourceforge.net/project/demo/app.zip", 4096, "app.zip")),
        ):
            sf_res = await host_extractors.resolve_host_link("https://sourceforge.net/projects/demo/files/app.zip")
            assert sf_res is not None
            self.assertEqual(sf_res.size_bytes, 4096)
            self.assertEqual(sf_res.filename, "app.zip")

        # Filemail single + multi-file folder expansion
        fm_json = json.dumps({
            "subject": "Pack Demo",
            "files": [
                {"name": "part1.rar", "size": 1000, "downloadurl": "https://cdn.filemail.com/f1"},
                {"name": "part2.rar", "size": 2000, "downloadurl": "https://cdn.filemail.com/f2"},
            ],
        })
        with patch.object(host_extractors, "_http_get_text", AsyncMock(return_value=(200, fm_json, {}, ""))):
            fm_res = await host_extractors.resolve_host_link("https://www.filemail.com/d/abc123def")
            assert fm_res is not None
            self.assertEqual(fm_res.filename, "part2.rar")
            self.assertEqual(fm_res.direct_url, "https://cdn.filemail.com/f2")
            fm_folder = await host_extractors.expand_host_folder("https://www.filemail.com/d/abc123def")
            assert fm_folder is not None
            self.assertEqual(len(fm_folder.items), 2)
            self.assertEqual(fm_folder.title, "Pack Demo")

        # OneDrive direct binary share API
        with patch.object(
            host_extractors,
            "_probe_direct_binary",
            AsyncMock(return_value=(True, 200, "https://public.dm.files.1drv.com/file.iso", 99999, "file.iso")),
        ):
            od_res = await host_extractors.resolve_host_link("https://1drv.ms/u/s!AbCdEfGh")
            assert od_res is not None
            self.assertEqual(od_res.filename, "file.iso")
            self.assertEqual(od_res.size_bytes, 99999)

        # Sendspace button extraction
        ss_html = '<a id="download_button" href="https://fs05.sendspace.com/dl/tok123/game.zip">DL</a>'
        with patch.object(host_extractors, "_http_get_text", AsyncMock(return_value=(200, ss_html, {}, "https://www.sendspace.com/file/abc123"))):
            ss_res = await host_extractors.resolve_host_link("https://www.sendspace.com/file/abc123")
            assert ss_res is not None
            self.assertEqual(ss_res.direct_url, "https://fs05.sendspace.com/dl/tok123/game.zip")
            self.assertEqual(ss_res.filename, "game.zip")

        # XFSS form action bug fix: must use action from POST form, not an earlier /search form
        xfss_html = (
            '<form action="/search" method="get"><input name="q" value=""></form>'
            '<form method="post" action="/real-dl">'
            '<input type="hidden" name="op" value="download1">'
            '<input type="hidden" name="id" value="abc123">'
            '</form>'
        )
        posted_urls: list[str] = []

        async def _fake_post(u: str, data: dict[str, str], headers=None, allow_redirects=False):
            posted_urls.append(u)
            return (302, "", {"location": "https://dl.sharemods.com/abc123/mod.zip"}, u)

        with (
            patch.object(host_extractors, "_http_get_text", AsyncMock(return_value=(200, xfss_html, {}, "https://sharemods.com/abc123/mod.zip.html"))),
            patch.object(host_extractors, "_http_post_form_text", side_effect=_fake_post),
        ):
            xm_res = await host_extractors.resolve_host_link("https://sharemods.com/abc123/mod.zip.html")
            assert xm_res is not None
            self.assertEqual(posted_urls, ["https://sharemods.com/real-dl"])
            self.assertEqual(xm_res.direct_url, "https://dl.sharemods.com/abc123/mod.zip")

        # Filebin skips /archive and /zip links when picking a single file
        fb_html = '<a href="/bin123/archive">zip all</a><a href="/bin123/patch.7z">patch.7z</a>'
        with patch.object(host_extractors, "_http_get_text", AsyncMock(return_value=(200, fb_html, {}, "https://filebin.net/bin123"))):
            fb_res = await host_extractors.resolve_host_link("https://filebin.net/bin123")
            assert fb_res is not None
            self.assertEqual(fb_res.filename, "patch.7z")

        # Verify /help sites card stays under Telegram limit and lists new hosts
        help_sites = ui_helpers.format_help_card("sites", is_owner=False)
        self.assertLess(len(help_sites), 4000)
        for kw in ("OneDrive", "WeTransfer", "Filemail", "ShareMods", "SourceForge", "HuggingFace", "Doodstream", "Fireload"):
            self.assertIn(kw, help_sites)


if __name__ == "__main__":
    unittest.main()
