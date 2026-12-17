"""Pruebas unitarias reales para corrección de CompressionJob, Cuevana3w y Fútbol Libre (/futbol RTMP)."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()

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
if not hasattr(_ht, "InlineQuery"):
    class _StubInlineQuery:
        pass
    _ht.InlineQuery = _StubInlineQuery  # type: ignore[attr-defined]
if not hasattr(_ht, "InputTextMessageContent"):
    class _StubInputTextMessageContent:
        def __init__(self, message_text: str = "", **kwargs) -> None:
            self.message_text = message_text
            for k, v in kwargs.items():
                setattr(self, k, v)
    _ht.InputTextMessageContent = _StubInputTextMessageContent  # type: ignore[attr-defined]
if not hasattr(_ht, "InlineQueryResultArticle"):
    class _StubInlineQueryResultArticle:
        def __init__(self, **kwargs) -> None:
            for k, v in kwargs.items():
                setattr(self, k, v)
    _ht.InlineQueryResultArticle = _StubInlineQueryResultArticle  # type: ignore[attr-defined]
if not hasattr(_ht, "InputMediaPhoto"):
    class _StubInputMediaPhoto:
        def __init__(self, media: str = "", caption: str = "", **kwargs) -> None:
            self.media = media
            self.caption = caption
            for k, v in kwargs.items():
                setattr(self, k, v)
    _ht.InputMediaPhoto = _StubInputMediaPhoto  # type: ignore[attr-defined]

from test_phase2_fixes_and_features import _ensure_ui_and_handler_stubs  # noqa: E402

_ensure_ui_and_handler_stubs()

from config import BotConfig  # noqa: E402
from core import cuevana3w, futbollibre, host_extractors, rtmp_streamer, ui_helpers, unified_search, uploader  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from core.queue_manager import CompressionJob, QueueManager  # noqa: E402
from core.uploader import DirectLinkStore  # noqa: E402
from handlers import futbol_handlers  # noqa: E402
from sites.cuevana3w import Cuevana3wHandler  # noqa: E402


class TestCuevana3wAndFutbolLibre(unittest.TestCase):
    def setUp(self) -> None:
        cuevana3w.clear_cuevana3w_cache()
        futbol_handlers.pending_futbol_agendas.clear()

    def test_compression_job_has_poster_card_slot(self) -> None:
        job = CompressionJob(
            job_id="j1234",
            user_id=100,
            user_label="tester",
            chat_id=100,
            status_message=MagicMock(),
            filename="test.zip",
            options=CompressionOptions(),
        )
        p = Path("/tmp/poster_card.jpg")
        job._poster_card_path = p
        self.assertEqual(job._poster_card_path, p)

    def test_cuevana3w_url_classification(self) -> None:
        self.assertTrue(cuevana3w.is_cuevana3w_url("https://cuevana3w.lat/peliculas/vengadores-doomsday"))
        self.assertTrue(cuevana3w.is_cuevana3w_url("https://cuevana3w.lat/peliculas/vengadores-doomsday#cv-player"))
        self.assertTrue(cuevana3w.is_cuevana3w_series_url("https://cuevana3w.lat/series/severancia"))
        self.assertTrue(cuevana3w.is_cuevana3w_episode_url("https://cuevana3w.lat/episodios/severancia-temporada-1-episodio-2"))
        self.assertFalse(cuevana3w.is_cuevana3w_url("https://example.com/peliculas/vengadores-doomsday"))

    def test_cuevana3w_search_and_post_parsing(self) -> None:
        search_html = """
        <html><body>
          <article class="TPost">
            <a href="/peliculas/vengadores-doomsday">
              <img data-src="https://image.tmdb.org/t/p/w300/doomsday.jpg" alt="Vengadores: Doomsday">
              <h2>Vengadores: Doomsday</h2>
            </a>
            <span>2026</span>
          </article>
        </body></html>
        """
        results = cuevana3w.parse_cuevana3w_search_html(search_html, query="doomsday")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "Vengadores: Doomsday")
        self.assertEqual(results[0].url, "https://cuevana3w.lat/peliculas/vengadores-doomsday")

        movie_html = """
        <html><head>
          <meta property="og:image" content="https://image.tmdb.org/t/p/w500/doomsday.jpg">
          <meta property="og:description" content="Los héroes enfrentan una nueva amenaza multiversal.">
        </head><body>
          <h1>Vengadores: Doomsday (2026)</h1>
          <div id="cv-player">
            <ul class="TPlayerNv">
              <li data-tplayernv="opt1">Latino - Vidhide 1080p</li>
              <li data-tplayernv="opt2">Subtitulado - Streamwish 720p</li>
            </ul>
            <div class="TPlayer">
              <div id="opt1" data-lang="latino"><iframe src="https://vidhidevip.com/v/abc123"></iframe></div>
              <div id="opt2" data-lang="subtitulado"><iframe data-src="https://streamwish.to/e/xyz789"></iframe></div>
            </div>
          </div>
        </body></html>
        """
        post = cuevana3w.parse_cuevana3w_post_html(
            movie_html, "https://cuevana3w.lat/peliculas/vengadores-doomsday#cv-player"
        )
        self.assertEqual(post.year, "2026")
        self.assertEqual(len(post.player_sources), 2)
        self.assertIn("Latino", post.languages)
        self.assertIn("Subtitulado", post.languages)

        cands = cuevana3w.list_cuevana3w_server_candidates(post, audio_lang="sub")
        self.assertEqual(cands[0].url, "https://streamwish.to/e/xyz789")

    def test_cuevana3w_probe_and_handler(self) -> None:
        movie_html = """
        <html><head>
          <meta property="og:image" content="https://image.tmdb.org/t/p/w500/doomsday.jpg">
        </head><body>
          <h1>Vengadores Doomsday (2026)</h1>
          <div id="cv-player">
            <ul class="TPlayerNv">
              <li data-tplayernv="opt1">Latino - Vidhide 1080p</li>
            </ul>
            <div class="TPlayer">
              <div id="opt1" data-lang="latino"><iframe src="https://vidhidevip.com/v/abc123"></iframe></div>
            </div>
          </div>
        </body></html>
        """

        async def _run() -> None:
            handler = Cuevana3wHandler()
            self.assertTrue(handler.matches("https://cuevana3w.lat/peliculas/vengadores-doomsday#cv-player"))
            with patch.object(cuevana3w, "_fetch_cuevana3w_html", AsyncMock(return_value=(movie_html, []))):
                opts = await handler.get_options("https://cuevana3w.lat/peliculas/vengadores-doomsday")
                self.assertEqual(len(opts), 1)
                self.assertEqual(opts[0].height, 1080)

                probe = await uploader.probe_url_info(
                    "https://cuevana3w.lat/peliculas/vengadores-doomsday#cv-player",
                    Path("/tmp"),
                )
                self.assertEqual(probe.extractor_key, "cuevana3w")
                self.assertEqual(probe.title, "Vengadores Doomsday")
                self.assertTrue(probe.server_candidates)
                self.assertEqual(probe.server_candidates[0].url, "https://vidhidevip.com/v/abc123")

        asyncio.run(_run())

    def test_cuevana3w_access_denied_detection_and_no_cache(self) -> None:
        blocked_html = (
            "<html><head><title>Access denied</title></head>"
            "<body><h1>Error 1020</h1><p>You do not have access to cuevana3w.lat. "
            "The site owner may have set restrictions that prevent you from accessing the site.</p>"
            "<p>Cloudflare Ray ID: abc123</p></body></html>"
        )
        self.assertTrue(cuevana3w.is_cuevana3w_blocked_html(403, blocked_html))
        self.assertTrue(cuevana3w.is_cuevana3w_blocked_html(200, blocked_html))

        async def _run() -> None:
            url = "https://cuevana3w.lat/peliculas/vengadores-doomsday"
            with patch.object(cuevana3w, "_fetch_cuevana3w_html", AsyncMock(return_value=(blocked_html, []))):
                with self.assertRaises(cuevana3w.Cuevana3wBlockedError):
                    await cuevana3w.fetch_cuevana3w_post(url)
                with self.assertRaises(cuevana3w.Cuevana3wBlockedError):
                    await uploader.probe_url_info(url, Path("/tmp"))
            self.assertEqual(len(cuevana3w._POST_CACHE), 0)

            with patch.object(cuevana3w, "is_patchright_available", return_value=True), \
                 patch.object(cuevana3w, "_fetch_via_patchright_cuevana", AsyncMock(return_value=("", []))):
                with self.assertRaises(cuevana3w.Cuevana3wBlockedError):
                    await cuevana3w._fetch_cuevana3w_html(url)

        asyncio.run(_run())

    def test_cuevana3w_unified_search_and_keyboard(self) -> None:
        cv_item = cuevana3w.CuevanaSearchResult(
            post_id="1234",
            title="Vengadores Doomsday",
            slug="vengadores-doomsday",
            url="https://cuevana3w.lat/peliculas/vengadores-doomsday",
            post_type="movies",
            year="2026",
        )

        async def _run() -> None:
            with patch.object(unified_search, "search_compucalitv", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_mega_mkv", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_cuevana3w", AsyncMock(return_value=[cv_item])), \
                 patch.object(unified_search, "search_animeyt", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_animeflv", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_donghuas", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_submanhwa", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_olympus", AsyncMock(return_value=[])):
                items = await unified_search.search_unified("doomsday", source="all")
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0].source_site, "cuevana3w")
                kb = ui_helpers.build_unified_search_keyboard("s1", items)
                cb_datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
                self.assertIn("uni:flt:s1:cuevana3w", cb_datas)

        asyncio.run(_run())

    def test_futbollibre_agenda_and_base64_decoding(self) -> None:
        enc_espn = base64.urlsafe_b64encode(b"https://streamtp99a.sbs/global1.php?stream=espn").decode()
        enc_drm = base64.urlsafe_b64encode(b"https://futbol-libre.tv/return/drm-tyc.html").decode()
        js_sample = f"""
        const EVENTOS_DATA = [
          {{
            clase: "FUT",
            titulo: "Real Madrid vs Barcelona",
            hora: "16:00",
            vivo: true,
            canales: [
              {{ nombre: "ESPN", calidad: "HD", url: "/eventos.html?r={enc_espn}" }},
              {{ nombre: "TyC DRM", calidad: "FullHD", url: "/eventos.html?r={enc_drm}" }}
            ]
          }}
        ];
        """
        matches = futbollibre.parse_futbol_eventos_js(js_sample, base_url="https://futbol-libre.tv")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].title, "Real Madrid vs Barcelona")
        self.assertEqual(matches[0].channels[0].target_url, "https://streamtp99a.sbs/global1.php?stream=espn")
        self.assertFalse(matches[0].channels[0].is_drm)
        self.assertTrue(matches[0].channels[1].is_drm)

        # SSRF guard on private IP target inside base64 param
        enc_local = base64.urlsafe_b64encode(b"http://127.0.0.1:8080/internal").decode()
        with self.assertRaises(ValueError):
            futbollibre.decode_futbol_target_url(f"/eventos.html?r={enc_local}")

    def test_rtmp_security_and_ffmpeg_args(self) -> None:
        self.assertEqual(rtmp_streamer.mask_stream_key("123456-super-secret-9999"), "1234…9999")
        masked_u = rtmp_streamer.mask_url_credentials(
            "https://cdn.example.com/live/master.m3u8?token=SECRET123&sig=abc"
        )
        self.assertNotIn("SECRET123", masked_u)
        self.assertIn("[redacted]", masked_u)

        with self.assertRaises(ValueError):
            rtmp_streamer.sanitize_rtmp_credentials("http://rtmp.telegram.org/s", "secretkey1234")
        with self.assertRaises(ValueError):
            rtmp_streamer.sanitize_rtmp_credentials("rtmps://127.0.0.1:443/s", "secretkey1234")

        args = rtmp_streamer.build_rtmp_ffmpeg_args(
            "/usr/bin/ffmpeg",
            "https://cdn.example.com/live/index.m3u8",
            "rtmps://dc4-1.rtmp.t.me/s/",
            "99887766:secretStreamKey",
            headers={"Referer": "https://streamtp99a.sbs/", "User-Agent": "Mozilla/5.0"},
            transcode=False,
        )
        self.assertEqual(args[0], "/usr/bin/ffmpeg")
        self.assertIn("-re", args)
        self.assertIn("-f", args)
        self.assertEqual(args[-3:], ["-f", "flv", "rtmps://dc4-1.rtmp.t.me/s/99887766:secretStreamKey"])

        args_tx = rtmp_streamer.build_rtmp_ffmpeg_args(
            "/usr/bin/ffmpeg",
            "https://cdn.example.com/live/index.m3u8",
            "rtmps://dc4-1.rtmp.t.me/s/",
            "99887766:secretStreamKey",
            transcode=True,
        )
        self.assertIn("libx264", args_tx)
        self.assertIn("aac", args_tx)

    def test_futbol_handlers_agenda_and_rtmp_masking(self) -> None:
        registered_msgs: list[tuple[Any, Any]] = []
        registered_cbs: list[tuple[Any, Any]] = []

        class _FakeApp:
            def on_message(self, flt):
                def _dec(fn):
                    registered_msgs.append((flt, fn))
                    return fn
                return _dec

            def on_callback_query(self, flt):
                def _dec(fn):
                    registered_cbs.append((flt, fn))
                    return fn
                return _dec

        class _FakeDB:
            def __init__(self) -> None:
                self.settings: dict[str, str] = {}

            async def is_authorized(self, uid: int, owner_id: int) -> bool:
                return uid == owner_id

            async def get_setting(self, key: str, default: str = "") -> str:
                return self.settings.get(key, default)

            async def set_setting(self, key: str, value: str) -> None:
                self.settings[key] = str(value)

        fake_app = _FakeApp()
        fake_db = _FakeDB()
        fake_cfg = MagicMock(owner_id=42, bin_dir=Path(tempfile.gettempdir()))
        fake_queue = MagicMock()
        rtmp_mgr = rtmp_streamer.RtmpLiveManager(fake_cfg.bin_dir)

        futbol_handlers.register_futbol_handlers(fake_app, fake_cfg, fake_db, fake_queue, rtmp_mgr)
        self.assertEqual(len(registered_msgs), 1)
        self.assertEqual(len(registered_cbs), 1)
        cmd_futbol_fn = registered_msgs[0][1]
        cb_futbol_fn = registered_cbs[0][1]

        replies: list[str] = []
        deleted = False

        class _FakeMsg:
            def __init__(self, text: str, uid: int = 42) -> None:
                self.text = text
                self.from_user = MagicMock(id=uid, username="owner")
                self.chat = MagicMock(id=42)

            async def reply_text(self, txt: str, **kwargs) -> "_FakeMsg":
                replies.append(txt)
                return self

            async def edit_text(self, txt: str, **kwargs) -> "_FakeMsg":
                replies.append(txt)
                return self

            async def delete(self) -> None:
                nonlocal deleted
                deleted = True

        async def _run() -> None:
            secret = "99887766:VERYSECRETKEY1234"
            msg = _FakeMsg(f"/futbol rtmp rtmps://dc4-1.rtmp.t.me/s/ {secret}")
            await cmd_futbol_fn(fake_app, msg)
            self.assertTrue(deleted)
            self.assertEqual(fake_db.settings["futbol_rtmp_key"], secret)
            self.assertNotIn(secret, replies[-1])
            self.assertIn("9988…1234", replies[-1])

            enc_espn = base64.urlsafe_b64encode(b"https://streamtp99a.sbs/espn.php").decode()
            enc_drm = base64.urlsafe_b64encode(b"https://futbol-libre.tv/drm.html").decode()
            home_html = '<html><body><script src="/eventos.js"></script></body></html>'
            eventos_js = f"""
            const EVENTOS_DATA = [
              {{
                clase: "FUT",
                titulo: "Arsenal vs Chelsea",
                hora: "14:30",
                vivo: true,
                canales: [
                  {{ nombre: "ESPN", calidad: "HD", url: "/eventos.html?r={enc_espn}" }},
                  {{ nombre: "TyC DRM", calidad: "HD", url: "/eventos.html?r={enc_drm}" }}
                ]
              }}
            ];
            """

            async def _fake_futbol_text(url: str, referer: str = "") -> str:
                if "eventos.js" in url:
                    return eventos_js
                return home_html

            with patch.object(futbollibre, "_fetch_futbol_text", side_effect=_fake_futbol_text):
                agenda_msg = _FakeMsg("/partidos")
                await cmd_futbol_fn(fake_app, agenda_msg)
                self.assertIn("Agenda", replies[-1])
                agenda_id = next(iter(futbol_handlers.pending_futbol_agendas.keys()))

            cb_answers: list[str] = []

            class _FakeCQ:
                def __init__(self, data: str) -> None:
                    self.data = data
                    self.from_user = MagicMock(id=42, username="owner")
                    self.message = _FakeMsg("")

                async def answer(self, txt: str = "", **kwargs) -> None:
                    cb_answers.append(txt)

            # Canal DRM rechaza/advierte sin lanzar FFmpeg RTMP
            await cb_futbol_fn(fake_app, _FakeCQ(f"fut:play:{agenda_id}:0:1"))
            self.assertTrue(any("DRM" in a for a in cb_answers))

            # Canal HLS válido inicia FFmpeg RTMP real (con subproceso simulado) y enmascara secretos
            live_stream = futbollibre.FutbolLiveStream(
                channel_name="ESPN",
                match_title="Arsenal vs Chelsea",
                page_url="https://streamtp99a.sbs/espn.php",
                embed_url="https://streamtp99a.sbs/embed.php",
                stream_url="https://cdn.example.com/live/master.m3u8?token=HIDDEN_TOK",
                headers={"Referer": "https://streamtp99a.sbs/"},
            )

            class _FakeProc:
                def __init__(self) -> None:
                    self.pid = 42424
                    self.returncode: int | None = None
                    self._done = asyncio.Event()
                    self.stderr = MagicMock()
                    self.stderr.read = AsyncMock(side_effect=self._read_stderr)

                async def _read_stderr(self) -> bytes:
                    await self._done.wait()
                    return b""

                def terminate(self) -> None:
                    self.returncode = 0
                    self._done.set()

                def kill(self) -> None:
                    self.returncode = -9
                    self._done.set()

                async def wait(self) -> int:
                    await self._done.wait()
                    return int(self.returncode or 0)

            spawned_cmds: list[tuple[Any, ...]] = []

            async def _fake_exec(*argv: Any, **kwargs: Any) -> _FakeProc:
                spawned_cmds.append(argv)
                return _FakeProc()

            with patch.object(futbol_handlers, "resolve_futbol_stream", AsyncMock(return_value=live_stream)), \
                 patch.object(rtmp_streamer, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", "")), \
                 patch.object(asyncio, "create_subprocess_exec", side_effect=_fake_exec):
                await cb_futbol_fn(fake_app, _FakeCQ(f"fut:play:{agenda_id}:0:0"))
                self.assertIn("EN VIVO EN TELEGRAM (RTMP)", replies[-1])
                self.assertNotIn(secret, replies[-1])
                self.assertNotIn("HIDDEN_TOK", replies[-1])
                self.assertIn("9988…1234", replies[-1])
                self.assertTrue(rtmp_mgr.is_active())
                self.assertEqual(spawned_cmds[0][-1], f"rtmps://dc4-1.rtmp.t.me/s/{secret}")

                # Detener live vía botón interactivo fut:stop limpia el proceso FFmpeg
                await cb_futbol_fn(fake_app, _FakeCQ(f"fut:stop:{agenda_id}"))
                self.assertFalse(rtmp_mgr.is_active())
                self.assertIn("Finalizada", replies[-1])
                if futbol_handlers._ACTIVE_LIVE_WATCHER is not None:
                    futbol_handlers._ACTIVE_LIVE_WATCHER.cancel()
                    try:
                        await futbol_handlers._ACTIVE_LIVE_WATCHER
                    except asyncio.CancelledError:
                        pass

        asyncio.run(_run())

    def test_buzzheavier_dual_links_resolve_and_deliver(self) -> None:
        async def _run() -> None:
            # 1) Direct /dl/ resolution via _extract_buzzheavier + _http_get_text stub
            with patch.object(
                host_extractors,
                "_http_get_text",
                new=AsyncMock(
                    return_value=(
                        200,
                        "",
                        {"hx-redirect": "https://dl.buzzheavier.com/dl/bh99/Pack.zip"},
                        "https://buzzheavier.com/bh99/download",
                    )
                ),
            ):
                dl_direct = await uploader.resolve_buzzheavier_download_url("https://buzzheavier.com/bh99")
            self.assertEqual(dl_direct, "https://dl.buzzheavier.com/dl/bh99/Pack.zip")

            # 2) Fallback to /download if extraction raises (403/timeout/challenge)
            with patch.object(
                host_extractors,
                "_http_get_text",
                new=AsyncMock(return_value=(403, "cf", {}, "https://buzzheavier.com/bh99/download")),
            ):
                dl_fallback = await uploader.resolve_buzzheavier_download_url("https://buzzheavier.com/bh99")
            self.assertEqual(dl_fallback, "https://buzzheavier.com/bh99/download")

            # 3) Non-video keyboard & channel release card include both page and download links
            kb_zip = ui_helpers.build_channel_download_keyboard(
                download_url="https://dl.buzzheavier.com/dl/bh99/Pack.zip",
                page_url="https://buzzheavier.com/bh99",
                package_type="ZIP",
                size_bytes=2048,
                is_video=False,
            )
            self.assertIsNotNone(kb_zip)
            assert kb_zip is not None
            btns_zip = kb_zip.inline_keyboard[0]
            self.assertEqual(len(btns_zip), 2)
            self.assertEqual(btns_zip[0].url, "https://buzzheavier.com/bh99")
            self.assertEqual(btns_zip[1].url, "https://dl.buzzheavier.com/dl/bh99/Pack.zip")

            card_nobtn = ui_helpers.format_channel_release_card(
                caption="Pack",
                filename="Pack.zip",
                size_bytes=2048,
                download_url="https://dl.buzzheavier.com/dl/bh99/Pack.zip",
                page_url="https://buzzheavier.com/bh99",
                package_type="ZIP",
                is_video=False,
                has_button=False,
            )
            self.assertIn("https://buzzheavier.com/bh99", card_nobtn)
            self.assertIn("https://dl.buzzheavier.com/dl/bh99/Pack.zip", card_nobtn)

            # 4) End-to-end QueueManager._deliver_raw_stream_parts for private chat & channel
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg = BotConfig(
                    api_id=1,
                    api_hash="h",
                    bot_token="123:abc",
                    owner_id=101,
                    work_dir=root / "work",
                    data_dir=root / "data",
                    bin_dir=root / "bin",
                    links_dir=root / "links",
                    workspace_dir=root / "ws",
                    large_file_uploader="buzzheavier",
                )
                for p in (cfg.work_dir, cfg.data_dir, cfg.bin_dir, cfg.links_dir, cfg.workspace_dir):
                    p.mkdir(parents=True, exist_ok=True)

                zip_file = root / "work" / "Pack.zip"
                zip_file.write_bytes(b"PK\x03\x04" + b"\x00" * 2048)
                vid_file = root / "work" / "Movie.mp4"
                vid_file.write_bytes(b"\x00" * 2048)

                client = MagicMock()
                client.send_message = AsyncMock()
                db = MagicMock()
                db.get_setting = AsyncMock(return_value="buzzheavier")
                db.get_effective_output_channel = AsyncMock(return_value=(101, ""))

                qm = QueueManager(
                    client=client,
                    db=db,
                    config=cfg,
                    user_session=MagicMock(is_connected=False, is_premium=False, client=None),
                    direct_store=DirectLinkStore(cfg),
                )
                updater = MagicMock()
                updater.update = AsyncMock()

                job_priv = CompressionJob(
                    job_id="bhpriv",
                    user_id=101,
                    user_label="@tester",
                    chat_id=101,
                    status_message=None,
                    filename="Pack.zip",
                    options=CompressionOptions(send_as_document=True),
                )

                with patch("core.queue_manager.TELEGRAM_MAX_UPLOAD_BYTES", 512), \
                     patch("core.queue_manager.upload_to_buzzheavier", new=AsyncMock(return_value="https://buzzheavier.com/bh99")), \
                     patch.object(
                         host_extractors,
                         "_http_get_text",
                         new=AsyncMock(
                             return_value=(
                                 200,
                                 "",
                                 {"hx-redirect": "https://dl.buzzheavier.com/dl/bh99/Pack.zip"},
                                 "https://buzzheavier.com/bh99/download",
                             )
                         ),
                     ):
                    await qm._deliver_raw_stream_parts(job_priv, [zip_file], "Pack", None, 0, 0, 0, updater)

                priv_kwargs = client.send_message.await_args.kwargs
                priv_text = client.send_message.await_args.args[1] if len(client.send_message.await_args.args) > 1 else priv_kwargs.get("text", "")
                self.assertIn("https://buzzheavier.com/bh99", priv_text)
                self.assertIn("https://dl.buzzheavier.com/dl/bh99/Pack.zip", priv_text)
                priv_kb = priv_kwargs.get("reply_markup")
                self.assertIsNotNone(priv_kb)
                self.assertEqual([b.url for b in priv_kb.inline_keyboard[0]], [
                    "https://buzzheavier.com/bh99",
                    "https://dl.buzzheavier.com/dl/bh99/Pack.zip",
                ])

                # Canal destino con video
                client.send_message.reset_mock()
                db.get_effective_output_channel = AsyncMock(return_value=(-100999888777, "Canal"))
                job_chan = CompressionJob(
                    job_id="bhchan",
                    user_id=101,
                    user_label="@tester",
                    chat_id=101,
                    status_message=None,
                    filename="Movie.mp4",
                    options=CompressionOptions(),
                )
                with patch("core.queue_manager.TELEGRAM_MAX_UPLOAD_BYTES", 512), \
                     patch("core.queue_manager.upload_to_buzzheavier", new=AsyncMock(return_value="https://buzzheavier.com/bhvid")), \
                     patch.object(
                         host_extractors,
                         "_http_get_text",
                         new=AsyncMock(
                             return_value=(
                                 200,
                                 "",
                                 {"hx-redirect": "https://dl.buzzheavier.com/dl/bhvid/Movie.mp4"},
                                 "https://buzzheavier.com/bhvid/download",
                             )
                         ),
                     ):
                    await qm._deliver_raw_stream_parts(job_chan, [vid_file], "Movie", None, 60, 1280, 720, updater)

                chan_calls = [
                    c for c in client.send_message.await_args_list
                    if (c.kwargs.get("chat_id") if "chat_id" in c.kwargs else (c.args[0] if c.args else None)) == -100999888777
                ]
                self.assertTrue(chan_calls)
                chan_kb = chan_calls[-1].kwargs.get("reply_markup")
                self.assertIsNotNone(chan_kb)
                self.assertEqual([b.url for b in chan_kb.inline_keyboard[0]], [
                    "https://buzzheavier.com/bhvid",
                    "https://dl.buzzheavier.com/dl/bhvid/Movie.mp4",
                ])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
