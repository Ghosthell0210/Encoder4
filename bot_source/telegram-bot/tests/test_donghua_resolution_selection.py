"""Tests unitarios para selección real de 1080p panorámico entre espejos y aviso de máxima del sitio."""

from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_external_stubs() -> None:
    if "aiohttp" not in sys.modules:
        try:
            importlib.import_module("aiohttp")
        except ImportError:
            aio = types.ModuleType("aiohttp")
            aio.web = types.SimpleNamespace()
            aio.ClientTimeout = lambda **kw: types.SimpleNamespace(**kw)
            aio.TCPConnector = lambda **kw: types.SimpleNamespace(**kw)
            aio.ClientSession = object
            sys.modules["aiohttp"] = aio

    if "aiosqlite" not in sys.modules:
        try:
            importlib.import_module("aiosqlite")
        except ImportError:
            asql = types.ModuleType("aiosqlite")
            asql.Connection = object
            asql.Row = object
            sys.modules["aiosqlite"] = asql

    if "dotenv" not in sys.modules:
        try:
            importlib.import_module("dotenv")
        except ImportError:
            d = types.ModuleType("dotenv")
            d.load_dotenv = lambda *a, **kw: None
            sys.modules["dotenv"] = d

    if "psutil" not in sys.modules:
        try:
            importlib.import_module("psutil")
        except ImportError:
            ps = types.ModuleType("psutil")
            ps.Error = Exception
            ps.NoSuchProcess = Exception
            ps.AccessDenied = Exception
            ps.ZombieProcess = Exception
            ps.cpu_percent = lambda interval=None: 10.0
            ps.virtual_memory = lambda: types.SimpleNamespace(used=2 * 1024**3, total=8 * 1024**3)
            ps.Process = lambda: types.SimpleNamespace(
                pid=1,
                memory_info=lambda: types.SimpleNamespace(rss=128 * 1024**2),
                children=lambda recursive=True: [],
                cpu_percent=lambda interval=None: 5.0,
            )
            sys.modules["psutil"] = ps

    if "hydrogram" not in sys.modules:
        try:
            importlib.import_module("hydrogram")
        except ImportError:
            h = types.ModuleType("hydrogram")
            h.__path__ = []
            h.Client = object
            sys.modules["hydrogram"] = h

            h_enums = types.ModuleType("hydrogram.enums")
            h_enums.ParseMode = types.SimpleNamespace(MARKDOWN="markdown", HTML="html", DISABLED="disabled")
            h_enums.ChatType = types.SimpleNamespace(
                PRIVATE="private", BOT="bot", GROUP="group", SUPERGROUP="supergroup", CHANNEL="channel"
            )
            sys.modules["hydrogram.enums"] = h_enums

            h_err = types.ModuleType("hydrogram.errors")
            h_err.FloodWait = type("FloodWait", (Exception,), {})
            h_err.BadRequest = type("BadRequest", (Exception,), {})
            h_err.MessageNotModified = type("MessageNotModified", (Exception,), {})
            h_err.PasswordHashInvalid = type("PasswordHashInvalid", (Exception,), {})
            h_err.PhoneCodeExpired = type("PhoneCodeExpired", (Exception,), {})
            h_err.PhoneCodeInvalid = type("PhoneCodeInvalid", (Exception,), {})
            h_err.PhoneNumberInvalid = type("PhoneNumberInvalid", (Exception,), {})
            h_err.SessionPasswordNeeded = type("SessionPasswordNeeded", (Exception,), {})
            sys.modules["hydrogram.errors"] = h_err

            h_types = types.ModuleType("hydrogram.types")
            h_types.InlineKeyboardButton = lambda *a, **kw: types.SimpleNamespace(
                text=a[0] if a else kw.get("text", ""),
                callback_data=kw.get("callback_data", ""),
            )
            h_types.InlineKeyboardMarkup = lambda rows, *a, **kw: types.SimpleNamespace(inline_keyboard=rows)
            h_types.Message = object
            h_types.CallbackQuery = object
            sys.modules["hydrogram.types"] = h_types

            h_fid = types.ModuleType("hydrogram.file_id")
            h_fid.FileId = object
            h_fid.FileType = object
            sys.modules["hydrogram.file_id"] = h_fid

            h_raw = types.ModuleType("hydrogram.raw")
            h_raw.__path__ = []
            h_raw_fn = types.ModuleType("hydrogram.raw.functions")
            h_raw_fn.__path__ = []
            h_raw_up = types.ModuleType("hydrogram.raw.functions.upload")
            for cls_name in ("GetFile", "SaveBigFilePart", "SaveFilePart"):
                setattr(
                    h_raw_up,
                    cls_name,
                    type(cls_name, (), {"__init__": lambda self, **kw: self.__dict__.update(kw)}),
                )
            h_raw_ty = types.ModuleType("hydrogram.raw.types")

            class _InputFileBase:
                def __init__(self, **kw) -> None:
                    self.__dict__.update(kw)

            h_raw_ty.InputDocumentFileLocation = _InputFileBase
            h_raw_ty.InputFileBig = type("InputFileBig", (_InputFileBase,), {})
            h_raw_ty.InputFile = type("InputFile", (_InputFileBase,), {})

            h_sess = types.ModuleType("hydrogram.session")
            h_sess.Session = object

            sys.modules["hydrogram.raw"] = h_raw
            sys.modules["hydrogram.raw.functions"] = h_raw_fn
            sys.modules["hydrogram.raw.functions.upload"] = h_raw_up
            sys.modules["hydrogram.raw.types"] = h_raw_ty
            sys.modules["hydrogram.session"] = h_sess


_ensure_external_stubs()

from core import queue_manager, uploader  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from sites import base as sites_base  # noqa: E402


class _DummyHandler(sites_base.SiteHandler):
    name = "seriesdonghua"

    def matches(self, url: str) -> bool:
        return True

    async def get_options(self, url: str, bin_dir: Path | None = None):
        return []


class TestDonghuaResolutionSelection(unittest.TestCase):
    def test_equiv_16_9_height_and_ytdlp_json_ultrawide_extraction(self) -> None:
        self.assertEqual(uploader.equiv_16_9_height(1920, 1080), 1080)
        self.assertEqual(uploader.equiv_16_9_height(1920, 816), 1080)
        self.assertEqual(uploader.equiv_16_9_height(1920, 822), 1080)
        self.assertEqual(uploader.equiv_16_9_height(1280, 544), 720)
        self.assertEqual(uploader.equiv_16_9_height(1280, 548), 720)
        self.assertEqual(uploader.equiv_16_9_height(854, 364), 480)
        self.assertEqual(uploader.equiv_16_9_height(1080, 1920), 1080)

        rumble_data = {
            "formats": [
                {"format_id": "tar-360", "width": 640, "height": 272, "vcodec": "avc1"},
                {"format_id": "tar-720", "width": 1280, "height": 544, "vcodec": "avc1"},
                {"format_id": "audio-192", "vcodec": "none", "acodec": "aac"},
            ]
        }
        dm_data = {
            "formats": [
                {"format_id": "hls-720", "width": 1280, "height": 544, "vcodec": "avc1"},
                {"format_id": "hls-1080", "width": 1920, "height": 816, "vcodec": "avc1"},
            ]
        }
        ok_data = {
            "extractor_key": "ok",
            "formats": [
                {"format_id": "hd", "width": 0, "height": 0, "vcodec": "h264"},
                {"format_id": "full", "width": 0, "height": 0, "vcodec": "h264"},
            ],
        }
        self.assertEqual(uploader._extract_max_equiv_height_from_ytdlp_data(rumble_data), 720)
        self.assertEqual(uploader._extract_max_equiv_height_from_ytdlp_data(dm_data), 1080)
        self.assertEqual(
            uploader._extract_max_equiv_height_from_ytdlp_data(ok_data, "https://ok.ru/videoembed/123"),
            1080,
        )

    def test_site_handler_skips_544p_rumble_and_downloads_1920x816_dailymotion(self) -> None:
        rumble_u = "https://rumble.com/embed/v78kq9y/?pub=3qe03r"
        dm_u = "https://geo.dailymotion.com/player/x19frc.html?video=k59m2EgQofjCudGo780"
        ok_u = "https://ok.ru/videoembed/15209606744703"

        async def _run(req_height: int | None) -> tuple[Path, list[str], list[str], dict]:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                out_file = td_path / "shrouding_165.mp4"
                out_file.write_bytes(b"mp4_1920x816")

                probed: list[str] = []
                downloaded: list[str] = []
                report: dict = {}

                async def _fake_probe(_ytdlp, url, impersonate=False, headers=None, cookies_file=None):
                    probed.append(url)
                    if url == rumble_u:
                        return 0, {"formats": [{"format_id": "tar-720", "width": 1280, "height": 544, "vcodec": "avc1"}]}, ""
                    if url == dm_u:
                        return 0, {"formats": [{"format_id": "hls-1080", "width": 1920, "height": 816, "vcodec": "avc1"}]}, ""
                    return 0, {"formats": [{"format_id": "full", "width": 1920, "height": 816, "vcodec": "avc1"}]}, ""

                async def _fake_dl(
                    _ytdlp,
                    url,
                    _dest_dir,
                    _cancel,
                    _max_h,
                    _hdrs,
                    cookies_file=None,
                    impersonate=False,
                    on_progress=None,
                    audio_lang=None,
                ):
                    downloaded.append(url)
                    return 0, out_file, ""

                opts = [
                    sites_base.SiteOption(url=rumble_u, height=1080, label="Rumble Sub ES 1080p"),
                    sites_base.SiteOption(url=dm_u, height=1080, label="Dailymotion Sub ES 1080p"),
                    sites_base.SiteOption(url=ok_u, height=1080, label="OK.ru Sub ES 1080p"),
                ]

                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_json_probe", side_effect=_fake_probe),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_dl),
                ):
                    res = await uploader._download_with_site_handler(
                        _DummyHandler(),
                        opts,
                        td_path,
                        td_path,
                        asyncio.Event(),
                        req_height,
                        "Shrouding165.mp4",
                        {},
                        None,
                        None,
                        resolution_report=report,
                    )
                return res, probed, downloaded, report

        for max_h in (1080, None):
            _res, probed, downloaded, report = asyncio.run(_run(max_h))
            self.assertEqual(probed, [rumble_u, dm_u])
            self.assertEqual(downloaded, [dm_u])
            self.assertFalse(report.get("probed_all"))
            self.assertEqual(report.get("max_site_equiv_height"), 1080)

    def test_site_handler_keeps_rumble_first_when_1080p_is_available(self) -> None:
        rumble_u = "https://rumble.com/embed/v7hnyb6/?pub=3qe03r"
        dm_u = "https://geo.dailymotion.com/player/x19frc.html?video=k5mtDIzRb9bqcmNFSwq"

        async def _run() -> tuple[list[str], list[str]]:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                out_file = td_path / "tales_113.mp4"
                out_file.write_bytes(b"mp4_1920x1080")
                probed: list[str] = []
                downloaded: list[str] = []

                async def _fake_probe(_ytdlp, url, impersonate=False, headers=None, cookies_file=None):
                    probed.append(url)
                    return 0, {"formats": [{"format_id": "tar-1080", "width": 1920, "height": 1080, "vcodec": "avc1"}]}, ""

                async def _fake_dl(*args, **kwargs):
                    downloaded.append(args[1])
                    return 0, out_file, ""

                opts = [
                    sites_base.SiteOption(url=rumble_u, height=1080, label="Rumble Sub ES 1080p"),
                    sites_base.SiteOption(url=dm_u, height=1080, label="Dailymotion Sub ES 1080p"),
                ]

                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_json_probe", side_effect=_fake_probe),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_dl),
                ):
                    await uploader._download_with_site_handler(
                        _DummyHandler(),
                        opts,
                        td_path,
                        td_path,
                        asyncio.Event(),
                        1080,
                        "Tales113.mp4",
                        {},
                        None,
                        None,
                    )
                return probed, downloaded

        probed, downloaded = asyncio.run(_run())
        self.assertEqual(probed, [rumble_u])
        self.assertEqual(downloaded, [rumble_u])

    def test_all_mirrors_capped_below_1080_picks_highest_and_reports_site_max(self) -> None:
        rumble_u = "https://rumble.com/embed/v123/"
        dm_u = "https://www.dailymotion.com/video/abc"
        ok_u = "https://ok.ru/videoembed/999"

        async def _run() -> tuple[list[str], list[str], dict]:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                out_file = td_path / "btg_52.mp4"
                out_file.write_bytes(b"mp4_1280x548")
                probed: list[str] = []
                downloaded: list[str] = []
                report: dict = {}

                async def _fake_probe(_ytdlp, url, impersonate=False, headers=None, cookies_file=None):
                    probed.append(url)
                    if url == rumble_u:
                        return 0, {"formats": [{"format_id": "tar-720", "width": 1280, "height": 548, "vcodec": "avc1"}]}, ""
                    if url == dm_u:
                        return 0, {"formats": [{"format_id": "hls-480", "width": 854, "height": 364, "vcodec": "avc1"}]}, ""
                    return 0, {"formats": [{"format_id": "sd", "width": 0, "height": 0, "vcodec": "h264"}]}, ""

                async def _fake_dl(*args, **kwargs):
                    downloaded.append(args[1])
                    return 0, out_file, ""

                opts = [
                    sites_base.SiteOption(url=rumble_u, height=1080),
                    sites_base.SiteOption(url=dm_u, height=1080),
                    sites_base.SiteOption(url=ok_u, height=1080),
                ]

                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_json_probe", side_effect=_fake_probe),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_dl),
                ):
                    await uploader._download_with_site_handler(
                        _DummyHandler(),
                        opts,
                        td_path,
                        td_path,
                        asyncio.Event(),
                        None,
                        "BTG52.mp4",
                        {},
                        None,
                        None,
                        resolution_report=report,
                    )
                return probed, downloaded, report

        probed, downloaded, report = asyncio.run(_run())
        self.assertEqual(probed, [rumble_u, dm_u, ok_u])
        self.assertEqual(downloaded, [rumble_u])
        self.assertTrue(report.get("probed_all"))
        self.assertEqual(report.get("servers_checked"), 3)
        self.assertEqual(report.get("max_site_equiv_height"), 720)

    def test_delivery_caption_includes_site_max_note_only_when_marked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "ep.mp4"
            out_p.write_bytes(b"x")
            job_capped = queue_manager.CompressionJob(
                job_id="j1",
                user_id=1,
                user_label="u",
                chat_id=1,
                status_message=None,
                filename="ep.mp4",
                options=CompressionOptions(),
                action_kind="leech",
                media_meta={
                    "title": "Beyond Time's Gaze",
                    "season": 1,
                    "episode": 52,
                    "site_max_res_note": "máxima del sitio",
                },
            )
            cap_capped = queue_manager._build_delivery_caption(
                job_capped,
                action_label="Leech (Sin recodificar)",
                res_lbl="1280×548",
                in_size=335 * 1024 * 1024,
                out_size=335 * 1024 * 1024,
                elapsed=60.0,
                output_path=out_p,
            )
            self.assertIn("`1280×548` (máxima del sitio)", cap_capped)

            job_hd = queue_manager.CompressionJob(
                job_id="j2",
                user_id=1,
                user_label="u",
                chat_id=1,
                status_message=None,
                filename="ep.mp4",
                options=CompressionOptions(),
                action_kind="leech",
                media_meta={
                    "title": "Shrouding the Heavens",
                    "season": 1,
                    "episode": 165,
                },
            )
            cap_hd = queue_manager._build_delivery_caption(
                job_hd,
                action_label="Leech (Sin recodificar)",
                res_lbl="1920×816",
                in_size=450 * 1024 * 1024,
                out_size=450 * 1024 * 1024,
                elapsed=60.0,
                output_path=out_p,
            )
            self.assertIn("`1920×816`", cap_hd)
            self.assertNotIn("máxima del sitio", cap_hd)

    def test_download_from_url_embed_urls_prefers_real_1080_mirror(self) -> None:
        from core.web_sniffer import WebSniffResult

        emb_low = "https://rumble.com/embed/vlow/"
        emb_hd = "https://geo.dailymotion.com/player/xhd.html?video=khd"
        page_u = "https://www.xiansear.net/ver/donghua/beyond-time-s-gaze/temporada-1-episodio-52"

        async def _run() -> tuple[list[str], list[str], dict]:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                out_file = td_path / "btg_52_hd.mp4"
                out_file.write_bytes(b"mp4_1920x822")
                probed: list[str] = []
                downloaded: list[str] = []
                report: dict = {}

                async def _fake_probe(_ytdlp, u, impersonate=False, headers=None, cookies_file=None):
                    probed.append(u)
                    if u == emb_low:
                        return 0, {"formats": [{"format_id": "tar-720", "width": 1280, "height": 548, "vcodec": "avc1"}]}, ""
                    return 0, {"formats": [{"format_id": "hls-1080", "width": 1920, "height": 822, "vcodec": "avc1"}]}, ""

                async def _fake_dl(_ytdlp, u, *_a, **_kw):
                    if u == page_u:
                        return 1, None, "unsupported"
                    downloaded.append(u)
                    return 0, out_file, ""

                sniff_obj = WebSniffResult(page_url=page_u, title="BTG", embed_urls=[emb_low, emb_hd])

                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "identify_file_host", return_value=None),
                    mock.patch.object(uploader, "_head_direct_url", return_value=(False, 0, "")),
                    mock.patch.object(uploader, "get_site_handler", return_value=None),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "ensure_curl_cffi", return_value=False),
                    mock.patch.object(uploader, "sniff_web_media", return_value=sniff_obj),
                    mock.patch.object(uploader, "_run_ytdlp_json_probe", side_effect=_fake_probe),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_dl),
                ):
                    await uploader.download_from_url(
                        page_u,
                        td_path,
                        td_path,
                        asyncio.Event(),
                        max_height=1080,
                        filename_hint="BTG52.mp4",
                        resolution_report=report,
                    )
                return probed, downloaded, report

        probed, downloaded, report = asyncio.run(_run())
        self.assertEqual(probed, [emb_low, emb_hd])
        self.assertEqual(downloaded, [emb_hd])
        self.assertTrue(report.get("probed_all"))
        self.assertEqual(report.get("max_site_equiv_height"), 1080)

    def test_run_ytdlp_download_uses_256k_buffer_preserving_existing_flags(self) -> None:
        recorded_cmds: list[list[str]] = []

        class _FakeStdout:
            async def readline(self) -> bytes:
                return b""

        class _FakeProc:
            returncode = 0
            stdout = _FakeStdout()

            async def wait(self) -> int:
                return 0

        async def _fake_exec(*cmd, **_kw):
            recorded_cmds.append([str(x) for x in cmd])
            return _FakeProc()

        async def _run_case(target_url: str) -> list[str]:
            recorded_cmds.clear()
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                out_f = td_path / "video.mp4"
                out_f.write_bytes(b"ok")
                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_exec),
                ):
                    rc, f_out, _err = await uploader._run_ytdlp_download(
                        "yt-dlp",
                        target_url,
                        td_path,
                        asyncio.Event(),
                        1080,
                        {"Referer": "https://seriesdonghua.com/"},
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(f_out, out_f)
                return recorded_cmds[0]

        dm_cmd = asyncio.run(_run_case("https://geo.dailymotion.com/player/x19frc.html?video=k1"))
        self.assertIn("--concurrent-fragments", dm_cmd)
        self.assertEqual(dm_cmd[dm_cmd.index("--concurrent-fragments") + 1], "8")
        self.assertIn("--buffer-size", dm_cmd)
        self.assertEqual(dm_cmd[dm_cmd.index("--buffer-size") + 1], "256K")
        self.assertIn("res,fps,vcodec:vp9", dm_cmd)
        self.assertIn("webm/mp4", dm_cmd)

    def test_site_handler_accelerates_probed_progressive_mp4_via_multirange(self) -> None:
        rumble_u = "https://rumble.com/embed/vlow/"
        ok_u = "https://ok.ru/videoembed/15209606744703"
        direct_cdn = "https://cdn-ok.example.net/stream_1080.mp4"

        async def _run() -> tuple[Path, list[dict], bool]:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                out_file = td_path / "Shrouding_165.mp4"
                mr_calls: list[dict] = []
                ytdlp_dl_called = False

                async def _fake_probe(_ytdlp, url, impersonate=False, headers=None, cookies_file=None):
                    if url == rumble_u:
                        return 0, {"formats": [{"format_id": "tar-720", "width": 1280, "height": 544, "vcodec": "avc1"}]}, ""
                    return 0, {
                        "formats": [
                            {
                                "format_id": "hd",
                                "width": 1280,
                                "height": 544,
                                "vcodec": "avc1",
                                "acodec": "mp4a.40.2",
                                "ext": "mp4",
                                "protocol": "https",
                                "url": "https://cdn-ok.example.net/stream_720.mp4",
                            },
                            {
                                "format_id": "full",
                                "width": 1920,
                                "height": 816,
                                "vcodec": "avc1",
                                "acodec": "mp4a.40.2",
                                "ext": "mp4",
                                "protocol": "https",
                                "filesize": 678 * 1024 * 1024,
                                "http_headers": {"Referer": "https://ok.ru/"},
                                "url": direct_cdn,
                            },
                        ]
                    }, ""

                async def _fake_mr(url, out_path, headers, cancel_event, expected_size=0, on_progress=None, workers=6):
                    mr_calls.append({"url": url, "headers": dict(headers), "expected_size": expected_size, "workers": workers})
                    out_path.write_bytes(b"fast_multirange_1080")
                    return out_path

                async def _fake_dl(*_a, **_kw):
                    nonlocal ytdlp_dl_called
                    ytdlp_dl_called = True
                    return 0, out_file, ""

                opts = [
                    sites_base.SiteOption(url=rumble_u, height=1080, headers={"Referer": "https://seriesdonghua.com/"}),
                    sites_base.SiteOption(url=ok_u, height=1080, headers={"Referer": "https://seriesdonghua.com/"}),
                ]
                with (
                    mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                    mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                    mock.patch.object(uploader, "_run_ytdlp_json_probe", side_effect=_fake_probe),
                    mock.patch.object(uploader, "_try_multirange_aiohttp", side_effect=_fake_mr),
                    mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_dl),
                ):
                    res = await uploader._download_with_site_handler(
                        _DummyHandler(),
                        opts,
                        td_path,
                        td_path,
                        asyncio.Event(),
                        1080,
                        "Shrouding_165.mp4",
                        {"Referer": "https://seriesdonghua.com/"},
                        None,
                        None,
                    )
                    self.assertTrue(res.is_file())
                return res, mr_calls, ytdlp_dl_called

        _res, mr_calls, ytdlp_dl_called = asyncio.run(_run())
        self.assertFalse(ytdlp_dl_called)
        self.assertEqual(len(mr_calls), 1)
        self.assertEqual(mr_calls[0]["url"], direct_cdn)
        self.assertEqual(mr_calls[0]["workers"], 8)
        self.assertEqual(mr_calls[0]["headers"].get("Referer"), "https://ok.ru/")

    def test_progressive_multirange_extractor_skips_hls_and_keeps_vp9_tiebreak(self) -> None:
        with mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u):
            hls_only = {
                "formats": [
                    {
                        "format_id": "hls-1080",
                        "width": 1920,
                        "height": 816,
                        "vcodec": "avc1",
                        "acodec": "mp4a.40.2",
                        "ext": "mp4",
                        "protocol": "m3u8_native",
                        "url": "https://cdn.example.net/master.m3u8",
                    }
                ]
            }
            self.assertIsNone(uploader._extract_progressive_multirange_candidate(hls_only, 1080))

            vp9_vs_h264 = {
                "formats": [
                    {
                        "format_id": "mp4-1080",
                        "width": 1920,
                        "height": 1080,
                        "fps": 30,
                        "vcodec": "avc1.640028",
                        "acodec": "mp4a.40.2",
                        "ext": "mp4",
                        "protocol": "https",
                        "url": "https://cdn.example.net/h264.mp4",
                    },
                    {
                        "format_id": "webm-1080",
                        "width": 1920,
                        "height": 1080,
                        "fps": 30,
                        "vcodec": "vp9",
                        "acodec": "opus",
                        "ext": "webm",
                        "protocol": "https",
                        "url": "https://cdn.example.net/vp9.webm",
                    },
                ]
            }
            picked = uploader._extract_progressive_multirange_candidate(vp9_vs_h264, 1080)
            self.assertIsNotNone(picked)
            assert picked is not None
            self.assertEqual(picked[0], "https://cdn.example.net/vp9.webm")
            self.assertEqual(picked[3], "webm")


if __name__ == "__main__":
    unittest.main()
