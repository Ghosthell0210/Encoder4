"""Pruebas reales para búsqueda YouTube (/youtube, inline @bot), filtro de Shorts y Audio MP3."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()

import hydrogram.errors as _herr  # noqa: E402
for _err_cls in (
    "PasswordHashInvalid",
    "PhoneCodeExpired",
    "PhoneCodeInvalid",
    "PhoneNumberInvalid",
    "SessionPasswordNeeded",
):
    if not hasattr(_herr, _err_cls):
        setattr(_herr, _err_cls, type(_err_cls, (Exception,), {}))

import hydrogram.types as _ht  # noqa: E402

for _t_name in ("Message", "CallbackQuery"):
    if not hasattr(_ht, _t_name):
        setattr(_ht, _t_name, object)

if not hasattr(_ht, "InlineQuery"):
    class _StubInlineQuery:
        pass
    _ht.InlineQuery = _StubInlineQuery

if not hasattr(_ht, "InputTextMessageContent"):
    class _StubInputTextMessageContent:
        def __init__(self, message_text: str, **kwargs) -> None:
            self.message_text = message_text
            for k, v in kwargs.items():
                setattr(self, k, v)
    _ht.InputTextMessageContent = _StubInputTextMessageContent

if not hasattr(_ht, "InlineQueryResultArticle"):
    class _StubInlineQueryResultArticle:
        def __init__(self, **kwargs) -> None:
            for k, v in kwargs.items():
                setattr(self, k, v)
    _ht.InlineQueryResultArticle = _StubInlineQueryResultArticle

if not hasattr(_ht, "InputMediaPhoto"):
    class _StubInputMediaPhoto:
        def __init__(self, media: str, caption: str = "", **kwargs) -> None:
            self.media = media
            self.caption = caption
            for k, v in kwargs.items():
                setattr(self, k, v)
    _ht.InputMediaPhoto = _StubInputMediaPhoto

from test_phase2_fixes_and_features import _ensure_ui_and_handler_stubs  # noqa: E402

_ensure_ui_and_handler_stubs()

from core import ui_helpers, uploader, youtube_search  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from handlers import user_handlers  # noqa: E402


def _make_sample_yt_html(num_normal: int = 8) -> str:
    contents: list[dict] = []
    for idx in range(1, num_normal + 1):
        vid = f"vidNormal{idx:02d}"
        contents.append(
            {
                "videoRenderer": {
                    "videoId": vid,
                    "title": {"runs": [{"text": f"Concierto Acústico {idx}"}]},
                    "lengthText": {"simpleText": f"{idx}:25"},
                    "ownerText": {"runs": [{"text": f"Canal {idx}"}]},
                    "shortViewCountText": {"simpleText": f"{idx * 10}K vistas"},
                    "thumbnail": {
                        "thumbnails": [
                            {"url": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg", "width": 320, "height": 180},
                            {"url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg", "width": 480, "height": 360},
                        ]
                    },
                    "navigationEndpoint": {
                        "commandMetadata": {"webCommandMetadata": {"url": f"/watch?v={vid}"}}
                    },
                }
            }
        )

    # Añadir Short en videoRenderer (/shorts/ y badge SHORTS), reelItemRenderer y shortsLockupViewModel
    contents.append(
        {
            "videoRenderer": {
                "videoId": "shortVid001",
                "title": {"runs": [{"text": "Clip rápido #shorts"}]},
                "lengthText": {"simpleText": "0:42"},
                "thumbnailOverlays": [
                    {"thumbnailOverlayTimeStatusRenderer": {"style": "SHORTS", "text": {"simpleText": "SHORTS"}}}
                ],
                "navigationEndpoint": {
                    "commandMetadata": {"webCommandMetadata": {"url": "/shorts/shortVid001"}}
                },
            }
        }
    )
    contents.append(
        {
            "reelItemRenderer": {
                "videoId": "reelVid0002",
                "headline": {"simpleText": "Reel Vertical"},
                "viewCountText": {"simpleText": "1.2M vistas"},
            }
        }
    )
    contents.append(
        {
            "shortsLockupViewModel": {
                "onTap": {"innertubeCommand": {"reelWatchEndpoint": {"videoId": "lockShort03"}}},
                "overlayMetadata": {"primaryText": {"content": "Short Lockup"}, "secondaryText": {"content": "500K"}},
            }
        }
    )

    payload = {
        "contents": {
            "twoColumnSearchResultsRenderer": {
                "primaryContents": {
                    "sectionListRenderer": {
                        "contents": [{"itemSectionRenderer": {"contents": contents}}]
                    }
                }
            }
        }
    }
    return f"<html><script>var ytInitialData = {json.dumps(payload)};</script></html>"


class TestYouTubeSearch(unittest.TestCase):
    def setUp(self) -> None:
        youtube_search.clear_youtube_search_cache()

    def test_parse_youtube_search_html_excludes_shorts_by_default(self) -> None:
        html_doc = _make_sample_yt_html(num_normal=8)
        normal_only = youtube_search.parse_youtube_search_html(html_doc, exclude_shorts=True, limit=24)
        self.assertEqual(len(normal_only), 8)
        self.assertTrue(all(not r.is_short for r in normal_only))
        self.assertEqual(normal_only[0].video_id, "vidNormal01")
        self.assertEqual(normal_only[0].duration_text, "1:25")
        self.assertEqual(normal_only[0].duration_sec, 85)
        self.assertEqual(normal_only[0].channel, "Canal 1")
        self.assertEqual(normal_only[0].thumbnail_url, "https://i.ytimg.com/vi/vidNormal01/hqdefault.jpg")

        with_shorts = youtube_search.parse_youtube_search_html(html_doc, exclude_shorts=False, limit=24)
        self.assertEqual(len(with_shorts), 11)
        short_ids = {r.video_id for r in with_shorts if r.is_short}
        self.assertEqual(short_ids, {"shortVid001", "reelVid0002", "lockShort03"})

    def test_youtube_keyboard_and_summary_paginate_six_per_page(self) -> None:
        items = [
            youtube_search.YouTubeSearchResult(
                video_id=f"ytVideo{i:04d}",
                title=f"Tutorial Python {i}",
                url=f"https://www.youtube.com/watch?v=ytVideo{i:04d}",
                channel=f"Dev {i}",
                duration_sec=60 * i,
                duration_text=f"{i}:00",
                views_text=f"{i}K",
                thumbnail_url=f"https://i.ytimg.com/vi/ytVideo{i:04d}/hqdefault.jpg",
            )
            for i in range(1, 11)
        ]
        summary_p0 = ui_helpers.format_youtube_search_summary("python", items, page=0, per_page=6, exclude_shorts=True)
        kb_p0 = ui_helpers.build_youtube_search_keyboard("sid1", items, page=0, per_page=6, exclude_shorts=True)
        pick_rows_p0 = [r for r in kb_p0.inline_keyboard if r[0].callback_data.startswith("ytb:pick:")]
        self.assertEqual(len(pick_rows_p0), 6)
        self.assertIn("[1:00]", pick_rows_p0[0][0].text)
        self.assertIn("⏱️ 1:00", summary_p0)
        nav_cbs_p0 = [b.callback_data for b in kb_p0.inline_keyboard[-2]]
        self.assertIn("ytb:pg:sid1:1", nav_cbs_p0)

        kb_p1 = ui_helpers.build_youtube_search_keyboard("sid1", items, page=1, per_page=6, exclude_shorts=True)
        pick_rows_p1 = [r for r in kb_p1.inline_keyboard if r[0].callback_data.startswith("ytb:pick:")]
        self.assertEqual(len(pick_rows_p1), 4)
        self.assertEqual(kb_p1.inline_keyboard[-1][0].callback_data, "ytb:shorts:sid1")

    def test_format_youtube_search_summary_never_truncates_sixth_item(self) -> None:
        long_items = [
            youtube_search.YouTubeSearchResult(
                video_id=f"ytLong{i:04d}",
                title=f"Concierto Sinfónico Completo Remasterizado Parte {i} En Vivo HD",
                url=f"https://www.youtube.com/watch?v=ytLong{i:04d}",
                channel=f"Orquesta Filarmónica Oficial {i}",
                duration_sec=3600 + i * 15,
                duration_text=f"1:{i:02d}:15",
                views_text="2.4M vistas",
            )
            for i in range(1, 7)
        ]
        summary = ui_helpers.format_youtube_search_summary(
            "concierto sinfonico completo en vivo",
            long_items,
            page=0,
            per_page=6,
            exclude_shorts=True,
        )
        self.assertLessEqual(len(summary), 1015)
        for idx in range(1, 7):
            self.assertIn(f"`{idx}.`", summary)

    def test_parse_youtube_search_html_includes_lockup_and_grid_renderers(self) -> None:
        contents = [
            {
                "gridVideoRenderer": {
                    "videoId": "gridVid0001",
                    "title": {"runs": [{"text": "Grid Video Uno"}]},
                    "lengthText": {"simpleText": "3:15"},
                    "shortBylineText": {"runs": [{"text": "Canal Grid"}]},
                }
            },
            {
                "compactVideoRenderer": {
                    "videoId": "compVid0002",
                    "title": {"simpleText": "Compact Video Dos"},
                    "lengthText": {"simpleText": "5:40"},
                    "longBylineText": {"runs": [{"text": "Canal Compact"}]},
                }
            },
            {
                "lockupViewModel": {
                    "contentId": "lockVid0003",
                    "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                    "metadata": {"lockupMetadataViewModel": {"title": {"content": "Lockup Video Tres"}}},
                    "contentImage": {
                        "thumbnailViewModel": {
                            "overlays": [
                                {
                                    "thumbnailOverlayBadgeViewModel": {
                                        "thumbnailBadges": [{"thumbnailBadgeViewModel": {"text": "8:02"}}]
                                    }
                                }
                            ],
                            "image": {"sources": [{"url": "https://i.ytimg.com/vi/lockVid0003/hqdefault.jpg"}]},
                        }
                    },
                }
            },
            {
                "lockupViewModel": {
                    "contentId": "PLplaylist01",
                    "contentType": "LOCKUP_CONTENT_TYPE_PLAYLIST",
                    "metadata": {"lockupMetadataViewModel": {"title": {"content": "Playlist Ignorada"}}},
                }
            },
        ]
        payload = {
            "contents": {
                "twoColumnSearchResultsRenderer": {
                    "primaryContents": {"sectionListRenderer": {"contents": [{"itemSectionRenderer": {"contents": contents}}]}}
                }
            }
        }
        html_doc = f"<html><script>var ytInitialData = {json.dumps(payload)};</script></html>"
        parsed = youtube_search.parse_youtube_search_html(html_doc, exclude_shorts=True, limit=60)
        self.assertEqual([r.video_id for r in parsed], ["gridVid0001", "compVid0002", "lockVid0003"])
        self.assertEqual(parsed[2].duration_text, "8:02")
        self.assertEqual(parsed[2].duration_sec, 482)

    def test_search_youtube_merges_html_and_ytdlp_beyond_24(self) -> None:
        html_doc = _make_sample_yt_html(num_normal=15)

        async def _fake_html(_q: str, *, exclude_shorts: bool = True) -> str:
            return html_doc

        async def _fake_ytdlp(
            _q: str,
            *,
            limit: int = 60,
            exclude_shorts: bool = True,
            bin_dir=None,
        ):
            extra: list[youtube_search.YouTubeSearchResult] = []
            # Incluye 10 duplicados de HTML + 25 resultados nuevos adicionales
            for idx in range(6, 16):
                vid = f"vidNormal{idx:02d}"
                extra.append(
                    youtube_search.YouTubeSearchResult(
                        video_id=vid,
                        title=f"Concierto Acústico {idx}",
                        url=f"https://www.youtube.com/watch?v={vid}",
                        duration_sec=85,
                        duration_text="1:25",
                    )
                )
            for idx in range(1, 26):
                vid = f"ytExtra{idx:04d}"
                extra.append(
                    youtube_search.YouTubeSearchResult(
                        video_id=vid,
                        title=f"Resultado Extra {idx}",
                        url=f"https://www.youtube.com/watch?v={vid}",
                        duration_sec=120 + idx,
                        duration_text="2:10",
                    )
                )
            return extra[:limit]

        orig_html = youtube_search._fetch_youtube_search_html
        orig_ytdlp = youtube_search._ytdlp_search_fallback
        youtube_search._fetch_youtube_search_html = _fake_html
        youtube_search._ytdlp_search_fallback = _fake_ytdlp
        try:
            res = asyncio.run(youtube_search.search_youtube("concierto acustico", exclude_shorts=True, prefer_fast=False))
        finally:
            youtube_search._fetch_youtube_search_html = orig_html
            youtube_search._ytdlp_search_fallback = orig_ytdlp

        self.assertEqual(len(res), 40)
        self.assertGreater(len(res), 24)
        self.assertEqual(res[0].video_id, "vidNormal01")
        self.assertEqual(res[15].video_id, "ytExtra0001")
        self.assertEqual(len({r.video_id for r in res}), 40)

    def test_build_url_quality_keyboard_includes_audio_mp3(self) -> None:
        qualities = [
            uploader.UrlQualityOption(format_id="f1080", height=1080, label="1080p", estimated_bytes=120_000_000),
            uploader.UrlQualityOption(format_id="f720", height=720, label="720p", estimated_bytes=60_000_000),
        ]
        kb = ui_helpers.build_url_quality_keyboard("jobyt1", qualities, show_save_option=True)
        all_cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn("urlq:mp3:jobyt1:0", all_cbs)
        self.assertIn("urlq:comp:jobyt1:1080", all_cbs)
        self.assertIn("urlq:raw:jobyt1:720", all_cbs)

    def test_probe_sets_poster_url_and_audio_only_ytdlp_flags(self) -> None:
        yt_json = {
            "id": "dQw4w9WgXcQ",
            "title": "Test Track",
            "duration": 212.0,
            "extractor_key": "Youtube",
            "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg",
            "formats": [
                {"format_id": "251", "vcodec": "none", "acodec": "opus", "ext": "webm"},
                {"format_id": "137", "vcodec": "avc1", "ext": "mp4", "height": 1080, "filesize": 40_000_000},
            ],
        }
        probe = uploader._probe_from_ytdlp_json("https://www.youtube.com/watch?v=dQw4w9WgXcQ", yt_json)
        self.assertEqual(probe.poster_url, "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg")

        captured_cmds: list[list[str]] = []

        async def _fake_exec(*cmd, **_kw):
            captured_cmds.append([str(c) for c in cmd])

            class _FakeStdout:
                async def readline(self):
                    return b""

            class _FakeProc:
                returncode = 0
                stdout = _FakeStdout()

                async def wait(self):
                    return 0

            # Crear archivo de audio resultante en dest_dir
            out_arg_idx = cmd.index("-o") + 1
            dest_parent = Path(str(cmd[out_arg_idx])).parent
            (dest_parent / "track.m4a").write_bytes(b"M4A_AUDIO_BYTES")
            return _FakeProc()

        orig_exec = uploader.asyncio.create_subprocess_exec
        uploader.asyncio.create_subprocess_exec = _fake_exec
        try:
            with tempfile.TemporaryDirectory() as td:
                rc, out_p, _ = asyncio.run(
                    uploader._run_ytdlp_download(
                        "yt-dlp",
                        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                        Path(td),
                        asyncio.Event(),
                        max_height=1080,
                        extra_headers={},
                        audio_only=True,
                    )
                )
        finally:
            uploader.asyncio.create_subprocess_exec = orig_exec

        self.assertEqual(rc, 0)
        self.assertIsNotNone(out_p)
        self.assertEqual(out_p.suffix, ".m4a")
        cmd_used = captured_cmds[0]
        fmt_val = cmd_used[cmd_used.index("-f") + 1]
        self.assertTrue(fmt_val.startswith("ba/bestaudio/"))
        self.assertNotIn("--merge-output-format", cmd_used)
        self.assertNotIn("-S", cmd_used)

    def test_inline_and_youtube_command_and_deeplink_and_mp3_enqueue(self) -> None:
        html_doc = _make_sample_yt_html(num_normal=8)
        handlers_map: dict[str, object] = {}
        inline_handlers: list[object] = []

        class _FakeApp:
            me = SimpleNamespace(username="TestHydraBot")

            def on_message(self, _flt, **_kw):
                def _dec(fn):
                    handlers_map[fn.__name__] = fn
                    return fn
                return _dec

            def on_callback_query(self, _flt, **_kw):
                def _dec(fn):
                    handlers_map[fn.__name__] = fn
                    return fn
                return _dec

            def on_inline_query(self, *_a, **_kw):
                def _dec(fn):
                    inline_handlers.append(fn)
                    return fn
                return _dec

        class _FakeDb:
            async def is_authorized(self, uid: int, owner_id: int) -> bool:
                return uid in {100, owner_id}

            async def ensure_user_profile(self, *_a) -> None:
                return None

            async def get_user(self, _uid: int):
                return SimpleNamespace(auto_mode=False, watermark_text="", watermark_pos="br", send_as_document=False)

            async def get_default_options(self, _uid: int) -> dict:
                return {}

            async def get_output_channel(self, _uid: int):
                return (0, "")

            async def get_effective_output_channel(self, _uid: int, default_channel_id: int = 0):
                return (0, "")

        enqueued_jobs: list = []

        class _FakeQM:
            def threads_per_job(self) -> int:
                return 4

            concurrency_limit = 1

            def get_queue_snapshot(self):
                return ([], [])

            def has_pending_password_prompt(self, _uid: int) -> bool:
                return False

            async def enqueue(self, job) -> int:
                enqueued_jobs.append(job)
                return len(enqueued_jobs)

        with tempfile.TemporaryDirectory() as td:
            cfg = SimpleNamespace(
                owner_id=100,
                bin_dir=Path(td),
                work_dir=Path(td),
                data_dir=Path(td),
                max_extract_gb=10.0,
                default_output_channel_id=0,
            )
            user_handlers.register_user_handlers(_FakeApp(), cfg, _FakeDb(), _FakeQM(), SimpleNamespace(status_label=lambda: "No"))

        self.assertEqual(len(inline_handlers), 1)
        inline_fn = inline_handlers[0]

        cmd_youtube = handlers_map["cmd_youtube"]
        cmd_start = handlers_map["cmd_start"]
        cb_ytb = handlers_map["cb_youtube_search"]
        cb_urlq = handlers_map["cb_url_quality"]

        async def _fake_fetch_yt_html(_q: str, *, exclude_shorts: bool = True) -> str:
            return html_doc

        async def _fake_probe_url(url: str, _bin_dir: Path):
            return uploader.UrlProbeResult(
                url=url,
                title="Concierto Acústico 1",
                duration=85.0,
                extractor_key="youtube",
                media_id="vidNormal01",
                poster_url="https://i.ytimg.com/vi/vidNormal01/hqdefault.jpg",
                qualities=[
                    uploader.UrlQualityOption(format_id="f1080", height=1080, label="1080p", estimated_bytes=50_000_000),
                    uploader.UrlQualityOption(format_id="f720", height=720, label="720p", estimated_bytes=25_000_000),
                ],
            )

        async def _fake_ytdlp_empty(*_a, **_kw):
            return []

        orig_fetch = youtube_search._fetch_youtube_search_html
        orig_ytdlp = youtube_search._ytdlp_search_fallback
        orig_probe = user_handlers.probe_url_info
        youtube_search._fetch_youtube_search_html = _fake_fetch_yt_html
        youtube_search._ytdlp_search_fallback = _fake_ytdlp_empty
        user_handlers.probe_url_info = _fake_probe_url
        try:
            # 1) Inline query: usuario no autorizado
            inline_answers: list[tuple[list, dict]] = []

            class _FakeInlineQuery:
                def __init__(self, uid: int, query: str, offset: str = "") -> None:
                    self.from_user = SimpleNamespace(id=uid, username="u")
                    self.query = query
                    self.offset = offset

                async def answer(self, results, **kw) -> None:
                    inline_answers.append((list(results), kw))

            asyncio.run(inline_fn(_FakeApp(), _FakeInlineQuery(999, "concierto")))
            self.assertEqual(inline_answers[-1][0], [])
            self.assertEqual(inline_answers[-1][1].get("switch_pm_parameter"), "auth")

            # 2) Inline query: paginación de 6 en 6 con miniatura, duración y botón deep-link
            asyncio.run(inline_fn(_FakeApp(), _FakeInlineQuery(100, "concierto", offset="")))
            res_p0, kw_p0 = inline_answers[-1]
            self.assertEqual(len(res_p0), 6)
            self.assertEqual(kw_p0.get("next_offset"), "6")
            self.assertIn("1:25", res_p0[0].description)
            self.assertEqual(res_p0[0].thumb_url, "https://i.ytimg.com/vi/vidNormal01/hqdefault.jpg")
            dl_btn_url = res_p0[0].reply_markup.inline_keyboard[0][0].url
            self.assertEqual(dl_btn_url, "https://t.me/TestHydraBot?start=yt_vidNormal01")

            asyncio.run(inline_fn(_FakeApp(), _FakeInlineQuery(100, "concierto", offset="6")))
            res_p1, kw_p1 = inline_answers[-1]
            self.assertEqual(len(res_p1), 2)
            self.assertEqual(kw_p1.get("next_offset"), "")

            # 3) Comando /youtube -> tarjeta con miniatura + 6 botones -> pick -> urlq:mp3 -> encolado audio_mp3
            sent_panels: list[dict] = []

            class _FakeMsg:
                def __init__(self, text: str = "", uid: int = 100) -> None:
                    self.text = text
                    self.from_user = SimpleNamespace(id=uid, username="owner", first_name="Owner")
                    self.chat = SimpleNamespace(id=100, type="private")
                    self.photo = None
                    self.caption = None
                    self.reply_markup = None

                async def reply_text(self, txt: str, reply_markup=None, **_kw):
                    m = _FakeMsg(txt)
                    m.reply_markup = reply_markup
                    sent_panels.append({"kind": "text", "text": txt, "markup": reply_markup, "msg": m})
                    return m

                async def reply_photo(self, photo: str, caption: str = "", reply_markup=None, **_kw):
                    m = _FakeMsg("")
                    m.photo = photo
                    m.caption = caption
                    m.reply_markup = reply_markup
                    sent_panels.append({"kind": "photo", "photo": photo, "caption": caption, "markup": reply_markup, "msg": m})
                    return m

                async def edit_text(self, txt: str, reply_markup=None, **_kw):
                    self.text = txt
                    self.reply_markup = reply_markup
                    sent_panels.append({"kind": "edit_text", "text": txt, "markup": reply_markup, "msg": self})
                    return self

                async def edit_caption(self, caption: str = "", reply_markup=None, **_kw):
                    self.caption = caption
                    self.reply_markup = reply_markup
                    sent_panels.append({"kind": "edit_caption", "caption": caption, "markup": reply_markup, "msg": self})
                    return self

                async def edit_media(self, media, reply_markup=None, **_kw):
                    self.photo = media.media
                    self.caption = media.caption
                    self.reply_markup = reply_markup
                    sent_panels.append({"kind": "edit_media", "photo": media.media, "caption": media.caption, "markup": reply_markup, "msg": self})
                    return self

                async def edit_reply_markup(self, markup=None):
                    self.reply_markup = markup

                async def delete(self):
                    return None

            asyncio.run(cmd_youtube(_FakeApp(), _FakeMsg("/youtube concierto")))
            yt_photo_cards = [p for p in sent_panels if p["kind"] == "photo"]
            self.assertTrue(yt_photo_cards)
            yt_kb = yt_photo_cards[-1]["markup"]
            yt_pick_cb = yt_kb.inline_keyboard[0][0].callback_data
            self.assertTrue(yt_pick_cb.startswith("ytb:pick:"))

            class _FakeCbQuery:
                def __init__(self, data: str, message) -> None:
                    self.data = data
                    self.message = message
                    self.from_user = SimpleNamespace(id=100, username="owner", first_name="Owner")
                    self.answers: list[str] = []

                async def answer(self, text: str = "", **_kw) -> None:
                    self.answers.append(text)

            pick_q = _FakeCbQuery(yt_pick_cb, yt_photo_cards[-1]["msg"])
            asyncio.run(cb_ytb(_FakeApp(), pick_q))

            url_cards = [p for p in sent_panels if p["markup"] is not None and any("urlq:mp3:" in b.callback_data for row in p["markup"].inline_keyboard for b in row)]
            self.assertTrue(url_cards)
            mp3_cb = next(
                b.callback_data
                for row in url_cards[-1]["markup"].inline_keyboard
                for b in row
                if b.callback_data.startswith("urlq:mp3:")
            )
            mp3_q = _FakeCbQuery(mp3_cb, url_cards[-1]["msg"])
            asyncio.run(cb_urlq(_FakeApp(), mp3_q))

            self.assertEqual(len(enqueued_jobs), 1)
            self.assertEqual(enqueued_jobs[0].action_kind, "audio_mp3")
            self.assertTrue(enqueued_jobs[0].filename.endswith(".mp3"))
            self.assertIsNone(enqueued_jobs[0].download_max_height)

            # 4) Deep-link /start yt_<video_id>
            sent_panels.clear()
            asyncio.run(cmd_start(_FakeApp(), _FakeMsg("/start yt_vidNormal01")))
            dl_cards = [p for p in sent_panels if p["markup"] is not None and any("urlq:mp3:" in b.callback_data for row in p["markup"].inline_keyboard for b in row)]
            self.assertTrue(dl_cards)
        finally:
            youtube_search._fetch_youtube_search_html = orig_fetch
            youtube_search._ytdlp_search_fallback = orig_ytdlp
            user_handlers.probe_url_info = orig_probe


if __name__ == "__main__":
    unittest.main()
