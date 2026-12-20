"""Pruebas unitarias reales para corrección de CompressionJob, Cuevana3w y Fútbol Libre (/futbol RTMP)."""

from __future__ import annotations

import asyncio
import base64
import gc
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import warnings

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
from core import ffmpeg_bootstrap, futbollibre, gatonplayseries, host_extractors, rtmp_streamer, ui_helpers, unified_search, uploader  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from core.queue_manager import CompressionJob, QueueManager  # noqa: E402
from core.uploader import DirectLinkStore  # noqa: E402
from handlers import futbol_handlers  # noqa: E402
from sites.gatonplayseries import GatonplayseriesHandler  # noqa: E402


class TestCuevana3wAndFutbolLibre(unittest.TestCase):
    def setUp(self) -> None:
        gatonplayseries.clear_gatonplay_cache()
        futbol_handlers.pending_futbol_agendas.clear()

    def tearDown(self) -> None:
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

    def test_gatonplay_url_classification(self) -> None:
        self.assertTrue(gatonplayseries.is_gatonplay_url("https://www.gatonplayseries.com/peliculas/batman-inicia-2005-latino-ingles/"))
        self.assertTrue(gatonplayseries.is_gatonplay_series_url("https://www.gatonplayseries.com/series/tulsa-king-temporadas-del-1-al-4-latino/"))
        self.assertTrue(gatonplayseries.is_gatonplay_paste_url("https://pastes.gatonplayseries.com/?v=1j1wcg-6307elf6o"))
        self.assertTrue(gatonplayseries.is_gatonplay_shortener_url("https://zflexlink.com/drHi"))
        self.assertTrue(gatonplayseries.is_gatonplay_shortener_url("https://r2short.com/E16Vw"))
        self.assertEqual(
            gatonplayseries.parse_gatonplay_url("https://www.gatonplayseries.com/series/hollow-knight-2017-pc-full-espanol-mediafire/")[0],
            "games",
        )
        self.assertFalse(gatonplayseries.is_gatonplay_url("https://cuevana3w.lat/peliculas/matrix"))

    def test_gatonplay_search_and_post_parsing_real_markup(self) -> None:
        search_html = """
        <div class="result-item">
          <article>
            <div class="image"><div class="thumbnail animation-2">
              <a href="https://www.gatonplayseries.com/peliculas/batman-inicia-2005-latino-ingles/">
                <img src="https://image.tmdb.org/t/p/original/zBVNawbcB9z3cQw3uOvQ6dTLBS2.jpg" alt="Batman inicia 2005 [Latino &#8211; Ingles] MEDIAFIRE" />
                <span class="movies">Película</span>
              </a>
            </div></div>
            <div class="details">
              <div class="title"><a href="https://www.gatonplayseries.com/peliculas/batman-inicia-2005-latino-ingles/">Batman inicia 2005 [Latino &#8211; Ingles] MEDIAFIRE</a></div>
              <div class="meta"><span class="rating">IMDb 8.2</span></div>
              <div class="contenido"><p>Bruce Wayne se transforma en Batman.</p></div>
            </div>
          </article>
        </div>
        """
        results = gatonplayseries.parse_gatonplay_search_html(search_html, query="batman")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "Batman inicia 2005 [Latino – Ingles]")
        self.assertEqual(results[0].year, "2005")
        self.assertEqual(results[0].rating, "8.2")

        movie_html = """
        <html><head>
          <meta property='og:image' content='https://image.tmdb.org/t/p/w780/9IIBboV7MCT0bTxzXHmWK1Hq558.jpg' />
        </head><body>
          <h1>gatonplayseries</h1>
          <div class="data">
            <h1>Batman inicia 2005 [Latino &#8211; Ingles] MEDIAFIRE</h1>
            <div class="extra">
              <span class='date' itemprop='dateCreated'>Jun. 10, 2005</span>
              <span itemprop='duration' class='runtime'>140 Min.</span>
            </div>
            <span class="dt_rating_vgs" itemprop="ratingValue">8.5</span>
          </div>
          <div class="sgeneros">
            <a href="https://www.gatonplayseries.com/categoria/recientes/">♥</a>
            <a href="https://www.gatonplayseries.com/categoria/accion/">Acción</a>
            <a href="https://www.gatonplayseries.com/categoria/peliculas/">Películas</a>
          </div>
          <div itemprop="description" class="wp-content">
            <p>Después de entrenar con su mentor, Batman comienza su lucha para liberar a Ciudad Gótica de la corrupción.</p>
            <p><strong>Titulo Original:</strong> Batman Begins</p>
            <p><strong>Peso:</strong> 4.7 GB</p>
            <p><a href="https://pastes.gatonplayseries.com/?v=1j1wcg-6307elf6o">VIP</a></p>
            <p><a href="https://zflexlink.com/drHi">PUBLICO</a></p>
            <p><strong>Contraseña:</strong> <strong>gatonplayseries</strong></p>
          </div>
        </body></html>
        """
        post = gatonplayseries.parse_gatonplay_post_html(
            movie_html, "https://www.gatonplayseries.com/peliculas/batman-inicia-2005-latino-ingles/"
        )
        self.assertEqual(post.title, "Batman inicia 2005 [Latino – Ingles]")
        self.assertEqual(post.original_title, "Batman Begins")
        self.assertEqual(post.year, "2005")
        self.assertEqual(post.runtime_min, 140)
        self.assertEqual(post.size_text, "4.7 GB")
        self.assertEqual(post.password, "gatonplayseries")
        self.assertEqual(post.genres, ["Acción"])
        self.assertIn("Latino", post.languages)
        self.assertEqual(post.vip_paste_urls, ["https://pastes.gatonplayseries.com/?v=1j1wcg-6307elf6o"])
        self.assertEqual(post.public_shortener_urls, ["https://zflexlink.com/drHi"])

        cands = gatonplayseries.list_gatonplay_server_candidates(post)
        self.assertEqual(cands[0].url, "https://zflexlink.com/drHi")

    def test_gatonplay_probe_handler_and_vip_error(self) -> None:
        movie_html = """
        <html><head><meta property='og:image' content='https://image.tmdb.org/t/p/w780/poster.jpg'></head>
        <body>
          <div class="data"><h1>Batman Inicia 2005 [Latino] MEDIAFIRE</h1></div>
          <div class="wp-content">
            <p><strong>Peso:</strong> 4.7 GB</p>
            <p><a href="https://zflexlink.com/drHi">PUBLICO</a></p>
            <p><strong>Contraseña:</strong> gatonplayseries</p>
          </div>
        </body></html>
        """

        async def _run() -> None:
            handler = GatonplayseriesHandler()
            url = "https://www.gatonplayseries.com/peliculas/batman-inicia-2005-latino-ingles/"
            self.assertTrue(handler.matches(url))
            with patch.object(gatonplayseries, "_fetch_gatonplay_html", AsyncMock(return_value=movie_html)):
                opts = await handler.get_options(url)
                self.assertEqual(len(opts), 1)
                self.assertEqual(opts[0].url, "https://zflexlink.com/drHi")

                probe = await uploader.probe_url_info(url, Path("/tmp"))
                self.assertEqual(probe.extractor_key, "gatonplay")
                self.assertEqual(probe.extra_meta.get("archive_password"), "gatonplayseries")
                self.assertEqual(probe.extra_meta.get("size_text"), "4.7 GB")

            with self.assertRaises(gatonplayseries.GatonplayVipRequiredError):
                await gatonplayseries.fetch_gatonplay_post("https://pastes.gatonplayseries.com/?v=1j1wcg-6307elf6o")

            self.assertTrue(
                gatonplayseries.is_gatonplay_vip_paste_html(
                    "<p>Este contenido es exclusivo. Inicia sesión con tu cuenta vip</p>"
                )
            )

        asyncio.run(_run())

    def test_gatonplay_star_wars_iv_xl_gl_and_enlaces_publicos_fallback(self) -> None:
        sw_html = """
        <html><head><meta property='og:image' content='https://image.tmdb.org/t/p/w780/sw4.jpg'></head>
        <body>
          <div class="data"><h1>Star Wars: Episodio IV – Una nueva esperanza 1977 [Latino &#8211; Ingles]</h1></div>
          <div class="wp-content">
            <p style="text-align: center;"><span style="color: #ffffff;"><strong>Peso:</strong></span> 4.37 GB</p>
            <p><a href="https://pastes.gatonplayseries.com/?v=sb9j4-49voucle8" target="_blank" rel="noopener"><img loading="lazy" src="https://gatonplayseries.com/wp-content/uploads/2020/09/EV7.png" alt="" width="250" height="80" /></a></p>
            <p><a href="https://xl.gl/J18tv" target="_blank" rel="noopener"><img loading="lazy" src="https://www.gatonplayseries.com/wp-content/uploads/2020/10/ENLACES-PUBLICOS.png" alt="" width="250" height="80" /></a></p>
            <p class="ql-align-center"><span style="color: #ffffff;"><strong>Contraseña:</strong></span> <span style="color: #00ffff;"><strong>*St@°£3#°D¡/°W¿#(“°&amp;)£[“@$4R¬&lt;%}?*</strong></span></p>
          </div>
        </body></html>
        """
        post = gatonplayseries.parse_gatonplay_post_html(
            sw_html,
            "https://www.gatonplayseries.com/peliculas/star-wars-episodio-iv-una-nueva-esperanza-1977-latino-dual/",
        )
        self.assertEqual(post.size_text, "4.37 GB")
        self.assertEqual(post.password, "*St@°£3#°D¡/°W¿#(“°&)£[“@$4R¬<%}?*")
        self.assertEqual(post.public_shortener_urls, ["https://xl.gl/J18tv"])
        self.assertEqual(post.vip_paste_urls, ["https://pastes.gatonplayseries.com/?v=sb9j4-49voucle8"])
        hint = gatonplayseries.format_gatonplay_manual_hint(post)
        self.assertIn("https://xl.gl/J18tv", hint)
        self.assertNotIn("requiere cuenta VIP", hint)
        cands = gatonplayseries.list_gatonplay_server_candidates(post)
        self.assertEqual(cands[0].url, "https://xl.gl/J18tv")

        # Dominio acortador futuro desconocido envuelto en ENLACES-PUBLICOS.png
        future_html = """
        <html><body>
          <div class="data"><h1>Demo 2026 [Latino]</h1></div>
          <div class="wp-content">
            <p><a href="https://pastes.gatonplayseries.com/?v=vip999"><img src="https://gatonplayseries.com/EV7.png" /></a></p>
            <p><a href="https://newshort.example/abc12"><img src="https://www.gatonplayseries.com/wp-content/uploads/2020/10/ENLACES-PUBLICOS.png" /></a></p>
          </div>
        </body></html>
        """
        future_post = gatonplayseries.parse_gatonplay_post_html(
            future_html, "https://www.gatonplayseries.com/peliculas/demo-2026-latino/"
        )
        self.assertEqual(future_post.public_shortener_urls, ["https://newshort.example/abc12"])

    def test_gatonplay_free_paste_pastepel_and_gate_detection(self) -> None:
        fp_url = "https://pastepel.gatonplayseries.com/?v=sw1977free"
        self.assertTrue(gatonplayseries.is_gatonplay_free_paste_url(fp_url))
        self.assertFalse(gatonplayseries.is_gatonplay_paste_url(fp_url))

        fp_html = """
        <html><head><title>Paste Free - Gatonplayseries</title></head><body>
          <h3>STAR WARS: EPISODIO IV - UNA NUEVA ESPERANZA 1977</h3>
          <a href="https://www.mediafire.com/file/abc123def456/SW4.rar/file">Mediafire.com</a>
          <div data-url="https://mega.nz/file/ZZZ#secretkey">Mega</div>
          <a href="https://www.facebook.com/gatonplayseries">FB</a>
        </body></html>
        """
        links = gatonplayseries.parse_gatonplay_free_paste_html(fp_html, fp_url)
        self.assertIn("https://www.mediafire.com/file/abc123def456/SW4.rar/file", links)
        self.assertIn("https://mega.nz/file/ZZZ#secretkey", links)
        self.assertFalse(any("facebook.com" in u for u in links))

        self.assertEqual(
            gatonplayseries._detect_gatonplay_shortener_gate(
                "<div>Click Any Ad/s wait 10 Sec. &amp; Back, Then Scroll Down fore Next Step</div>"
            ),
            "ad_click",
        )
        self.assertEqual(
            gatonplayseries._detect_gatonplay_shortener_gate('<div class="cf-turnstile"></div>'),
            "turnstile",
        )
        self.assertEqual(
            gatonplayseries._detect_gatonplay_shortener_gate('<div class="g-recaptcha"></div>'),
            "captcha",
        )
        self.assertEqual(
            gatonplayseries._detect_gatonplay_shortener_gate('<button id="startImg">I\'M NOT ROBOT</button>'),
            "",
        )

        async def _run() -> None:
            handler = GatonplayseriesHandler()
            self.assertTrue(handler.matches(fp_url))
            with patch.object(gatonplayseries, "_fetch_gatonplay_html", AsyncMock(return_value=fp_html)):
                opts = await handler.get_options(fp_url)
                self.assertEqual(len(opts), 2)
                self.assertTrue(all(o.is_direct_file for o in opts))

                probe = await uploader.probe_url_info(fp_url, Path("/tmp"))
                self.assertEqual(probe.extractor_key, "gatonplay")
                self.assertEqual(len(probe.server_candidates), 2)

            # Fast-fail sin clic en anuncios dentro de resolve_gatonplay_shortener_via_browser
            fake_locator = MagicMock()
            fake_locator.first = fake_locator
            fake_locator.count = AsyncMock(return_value=1)
            fake_locator.is_visible = AsyncMock(return_value=True)
            fake_locator.click = AsyncMock()

            fake_page = MagicMock()
            fake_page.url = "https://ai.jobars2.com/2026/09/post.html"
            fake_page.goto = AsyncMock()
            fake_page.content = AsyncMock(
                return_value="<div>Click Any Ad/s wait 10 Sec. & Back, Then Scroll Down fore Next Step</div>"
            )
            fake_page.locator = MagicMock(return_value=fake_locator)

            fake_ctx = MagicMock()
            fake_ctx.pages = [fake_page]
            fake_ctx.add_init_script = AsyncMock()
            fake_ctx.close = AsyncMock()

            fake_pw = MagicMock()
            fake_pw.chromium.launch_persistent_context = AsyncMock(return_value=fake_ctx)
            fake_cm = MagicMock()
            fake_cm.__aenter__ = AsyncMock(return_value=fake_pw)
            fake_cm.__aexit__ = AsyncMock(return_value=False)

            fake_pr_mod = MagicMock(async_playwright=MagicMock(return_value=fake_cm))
            with patch.dict(sys.modules, {"patchright": MagicMock(), "patchright.async_api": fake_pr_mod}), \
                 patch.object(gatonplayseries, "_ensure_patchright_ready_once", AsyncMock()), \
                 patch.object(gatonplayseries, "_select_browser_engine", return_value=("patchright", None, False)):
                with self.assertRaises(gatonplayseries.GatonplayShortenerError) as err_ctx:
                    await gatonplayseries.resolve_gatonplay_shortener_via_browser(
                        "https://zflexlink.com/drHi", timeout_sec=30.0
                    )
            self.assertIn("anuncio", str(err_ctx.exception).lower())
            fake_locator.click.assert_not_awaited()

        asyncio.run(_run())

    def test_gatonplay_unified_search_and_keyboard(self) -> None:
        gp_item = gatonplayseries.GatonplaySearchResult(
            post_id="gp12",
            title="Batman Inicia",
            slug="batman-inicia-2005-latino-ingles",
            url="https://www.gatonplayseries.com/peliculas/batman-inicia-2005-latino-ingles/",
            post_type="movies",
            year="2005",
        )

        async def _run() -> None:
            with patch.object(unified_search, "search_compucalitv", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_mega_mkv", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_gatonplay", AsyncMock(return_value=[gp_item])), \
                 patch.object(unified_search, "search_animeyt", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_animeflv", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_donghuas", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_submanhwa", AsyncMock(return_value=[])), \
                 patch.object(unified_search, "search_olympus", AsyncMock(return_value=[])):
                items = await unified_search.search_unified("batman", source="all")
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0].source_site, "gatonplay")
                kb = ui_helpers.build_unified_search_keyboard("s1", items)
                cb_datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
                self.assertIn("uni:flt:s1:gatonplay", cb_datas)
                self.assertNotIn("uni:flt:s1:cuevana3w", cb_datas)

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

    def test_futbol_diaries_json_venezuela_time_and_http_hops(self) -> None:
        self.assertEqual(futbollibre.DEFAULT_FUTBOL_BASE, "https://futbollibretvhd.org")
        cfg_url = futbollibre.parse_futbol_config_js('export const AGENDA_URL = "https://api.wqxag.com/diaries.json";')
        self.assertEqual(cfg_url, "https://api.wqxag.com/diaries.json")

        enc_op1 = base64.urlsafe_b64encode(b"https://tvf90.com/1.php?stream=espn5").decode()
        enc_op2 = base64.urlsafe_b64encode(b"https://tvf90.com/2.php?stream=espn5").decode()
        diaries_payload = {
            "data": [
                {
                    "id": 9001,
                    "attributes": {
                        "diary_description": "Championship:\nWest Bromwich vs Sheffield",
                        "diary_hour": "15:00:00",
                        "date_diary": "2026-12-18",
                        "country": {"data": {"attributes": {"name": "Inglaterra"}}},
                        "embeds": {
                            "data": [
                                {"id": 1, "attributes": {"embed_name": "ESPN 5", "embed_iframe": f"/embed/eventos.html?r={enc_op1}"}},
                                {"id": 2, "attributes": {"embed_name": "ESPN 5 | OP2", "embed_iframe": f"/embed/eventos.html?r={enc_op2}"}},
                            ]
                        },
                    },
                }
            ]
        }
        matches = futbollibre.parse_futbol_diaries_json(
            json.dumps(diaries_payload),
            base_url="https://futbollibrehoy.org",
            target_tz="America/Caracas",
        )
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].time_str, "16:00")
        self.assertEqual(matches[0].sport, "INGLATERRA")
        self.assertEqual(matches[0].channels[0].target_url, "https://tvf90.com/1.php?stream=espn5")
        self.assertEqual(matches[0].channels[1].name, "ESPN 5 | OP2")

        async def _fake_fetch(url: str, referer: str = "") -> str:
            if "1.php" in url:
                return '<html><body><iframe id="player-frame" src="/5.php?stream=espn5"></iframe></body></html>'
            if "5.php" in url:
                return '<script>var cfg = {"src":"https://stream-cdn.example.net/espn5/mono.m3u8"};</script>'
            return ""

        async def _run() -> None:
            with patch.object(futbollibre, "_fetch_futbol_text", side_effect=_fake_fetch), \
                 patch.object(futbollibre, "sniff_web_media", new=AsyncMock(side_effect=AssertionError("No debe abrir navegador"))):
                res = await futbollibre.resolve_futbol_stream(
                    matches[0].channels[0],
                    match_title=matches[0].title,
                    base_url="https://futbollibrehoy.org",
                )
            self.assertEqual(res.stream_url, "https://stream-cdn.example.net/espn5/mono.m3u8")
            self.assertEqual(res.headers.get("Referer"), "https://tvf90.com/5.php?stream=espn5")
            self.assertEqual(res.headers.get("Origin"), "https://tvf90.com")

        asyncio.run(_run())

    def test_futbol_auto_live_canal_op2_fallback_and_always_transcode(self) -> None:
        default_args = rtmp_streamer.build_rtmp_ffmpeg_args(
            "/usr/bin/ffmpeg",
            "https://stream-cdn.example.net/live/mono.m3u8",
            "rtmps://dc4-1.rtmp.t.me/s/",
            "demo_key_998877",
        )
        self.assertIn("libx264", default_args)
        self.assertIn("aac", default_args)
        self.assertIn("yuv420p", default_args)
        self.assertIn("scale=trunc(iw/2)*2:trunc(ih/2)*2", default_args)

        registered_msgs: list[Any] = []
        registered_cbs: list[Any] = []

        class _FakeApp:
            def on_message(self, flt):
                def _dec(fn):
                    registered_msgs.append(fn)
                    return fn
                return _dec

            def on_callback_query(self, flt):
                def _dec(fn):
                    registered_cbs.append(fn)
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

            async def get_effective_output_channel(self, uid: int, cfg: Any) -> tuple[int, str]:
                return -100777888999, "Mi Canal Fútbol"

        invoked_calls: list[str] = []

        class _FakeRawNS:
            class functions:
                class phone:
                    class CreateGroupCall:
                        def __init__(self, **kw: Any) -> None:
                            self.kw = kw

                    class GetGroupCallStreamRtmpUrl:
                        def __init__(self, **kw: Any) -> None:
                            self.kw = kw

                    class DiscardGroupCall:
                        def __init__(self, **kw: Any) -> None:
                            self.kw = kw

                class channels:
                    class GetFullChannel:
                        def __init__(self, **kw: Any) -> None:
                            self.kw = kw

        class _FakeUserClient:
            async def resolve_peer(self, cid: int) -> str:
                return f"peer:{cid}"

            async def invoke(self, fn_obj: Any) -> Any:
                cls_name = type(fn_obj).__name__
                invoked_calls.append(cls_name)
                if cls_name == "GetGroupCallStreamRtmpUrl":
                    return MagicMock(url="rtmps://dc4-1.rtmp.t.me/s/", key="auto_key_123456")
                if cls_name == "GetFullChannel":
                    return MagicMock(full_chat=MagicMock(call="active_call_obj"))
                return True

        fake_user_session = MagicMock(is_connected=True, client=_FakeUserClient())
        fake_app = _FakeApp()
        fake_db = _FakeDB()
        fake_cfg = MagicMock(owner_id=42, bin_dir=Path(tempfile.gettempdir()))
        rtmp_mgr = rtmp_streamer.RtmpLiveManager(fake_cfg.bin_dir)

        futbol_handlers.register_futbol_handlers(
            fake_app, fake_cfg, fake_db, MagicMock(), rtmp_mgr, user_session=fake_user_session
        )
        cmd_fn = registered_msgs[0]
        cb_fn = registered_cbs[0]

        replies: list[str] = []

        class _FakeMsg:
            def __init__(self, text: str) -> None:
                self.text = text
                self.from_user = MagicMock(id=42, username="owner")
                self.chat = MagicMock(id=42)

            async def reply_text(self, txt: str, **kwargs: Any) -> "_FakeMsg":
                replies.append(txt)
                return self

            async def edit_text(self, txt: str, **kwargs: Any) -> "_FakeMsg":
                replies.append(txt)
                return self

        match_obj = futbollibre.FutbolMatch(
            match_id="m1",
            sport="INGLATERRA",
            title="Team A vs Team B",
            time_str="16:00",
            channels=[
                futbollibre.FutbolChannelOption(name="ESPN 5", target_url="https://tvf90.com/1.php?stream=espn5"),
                futbollibre.FutbolChannelOption(name="ESPN 5 | OP2", target_url="https://tvf90.com/2.php?stream=espn5"),
            ],
            is_live=True,
        )

        class _FakeProc:
            def __init__(self) -> None:
                self.pid = 7771
                self.returncode: int | None = None
                self._done = asyncio.Event()
                self.stderr = MagicMock()
                self.stderr.read = AsyncMock(side_effect=self._read_err)

            async def _read_err(self) -> bytes:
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

        async def _fake_resolve(ch: futbollibre.FutbolChannelOption, **kwargs: Any) -> futbollibre.FutbolLiveStream:
            if ch.name == "ESPN 5":
                raise RuntimeError("OP1 caído")
            return futbollibre.FutbolLiveStream(
                channel_name=ch.name,
                match_title=match_obj.title,
                page_url="https://futbollibretvhd.org",
                embed_url="https://tvf90.com/5.php?stream=espn5",
                stream_url="https://stream-cdn.example.net/op2/mono.m3u8",
                headers={"Referer": "https://tvf90.com/5.php?stream=espn5"},
            )

        async def _fake_exec(*argv: Any, **kwargs: Any) -> _FakeProc:
            return _FakeProc()

        async def _run() -> None:
            with patch.object(futbol_handlers, "fetch_futbol_agenda", AsyncMock(return_value=("https://futbollibrehoy.org", [match_obj], []))):
                await cmd_fn(fake_app, _FakeMsg("/futbol"))
            self.assertIn("Hora Venezuela", replies[-1])
            agenda_id = next(iter(futbol_handlers.pending_futbol_agendas.keys()))

            cq = MagicMock()
            cq.data = f"fut:play:{agenda_id}:0:0"
            cq.from_user = MagicMock(id=42, username="owner")
            cq.message = _FakeMsg("")
            cq.answer = AsyncMock()

            fake_hydro = sys.modules["hydrogram"]
            orig_raw = getattr(fake_hydro, "raw", None)
            fake_hydro.raw = _FakeRawNS
            try:
                with patch.object(futbol_handlers, "resolve_futbol_stream", side_effect=_fake_resolve), \
                     patch.object(rtmp_streamer, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", "")), \
                     patch.object(asyncio, "create_subprocess_exec", side_effect=_fake_exec):
                    await cb_fn(fake_app, cq)
                    st = rtmp_mgr.get_status()
                    self.assertIsNotNone(st)
                    assert st is not None
                    self.assertEqual(st.channel_name, "ESPN 5 | OP2")
                    self.assertEqual(st.mode, "transcode")
                    self.assertIn("Mi Canal Fútbol", replies[-1])
                    self.assertIn("CreateGroupCall", invoked_calls)
                    self.assertIn("GetGroupCallStreamRtmpUrl", invoked_calls)

                    await cmd_fn(fake_app, _FakeMsg("/futbol stop"))
                    self.assertIn("DiscardGroupCall", invoked_calls)
            finally:
                if futbol_handlers._ACTIVE_LIVE_WATCHER is not None:
                    futbol_handlers._ACTIVE_LIVE_WATCHER.cancel()
                    try:
                        await futbol_handlers._ACTIVE_LIVE_WATCHER
                    except asyncio.CancelledError:
                        pass
                if orig_raw is None:
                    delattr(fake_hydro, "raw")
                else:
                    fake_hydro.raw = orig_raw

        asyncio.run(_run())

    def test_ffmpeg_bootstrap_run_streamed_cmd_closes_pipe_no_resource_warning(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            rc, out = ffmpeg_bootstrap._run_streamed_cmd(
                [sys.executable, "-c", "print('hello-stream')"],
                env={},
                label="test-ok",
                timeout=5,
            )
            self.assertEqual(rc, 0)
            self.assertIn("hello-stream", out)
            rc_to, _ = ffmpeg_bootstrap._run_streamed_cmd(
                [sys.executable, "-c", "import time; print('tick', flush=True); time.sleep(2)"],
                env={},
                label="test-timeout",
                timeout=0,
            )
            self.assertEqual(rc_to, 124)
            gc.collect()
        pipe_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(pipe_warnings, [])

    def test_hls_master_playlist_parsing_and_hybrid_quality_options(self) -> None:
        master_m3u8 = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=4800000,RESOLUTION=1920x1080,FRAME-RATE=60.000,CODECS="avc1.64002a,mp4a.40.2"
streams/1080p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,FRAME-RATE=30.000,CODECS="avc1.4d401f,mp4a.40.2"
streams/720p.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"
audio/only.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=854x480,FRAME-RATE=30.000
http://127.0.0.1:8080/ssrf.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=854x480,FRAME-RATE=30.000
https://cdn.example.net/live/480p.m3u8
"""
        variants = futbollibre.parse_hls_master_playlist(
            master_m3u8, "https://cdn.example.net/live/master.m3u8"
        )
        self.assertEqual(len(variants), 3)
        self.assertEqual([v.height for v in variants], [1080, 720, 480])
        self.assertEqual(variants[0].url, "https://cdn.example.net/live/streams/1080p.m3u8")
        self.assertIn("1080p · 60fps", variants[0].label)
        self.assertFalse(any("127.0.0.1" in v.url for v in variants))
        self.assertFalse(any("audio/only" in v.url for v in variants))

        master_probe = futbollibre.SignalProbeInfo(
            stream_url="https://cdn.example.net/live/master.m3u8",
            is_master=True,
            native_width=1920,
            native_height=1080,
            native_fps=60.0,
            variants=variants,
        )
        self.assertEqual(master_probe.badge(), "1080p · 60fps")
        q_master = futbollibre.build_signal_quality_options(master_probe)
        self.assertEqual(q_master[0].key, "auto")
        self.assertEqual([q.source for q in q_master[1:]], ["hls_real", "hls_real", "hls_real"])

        fixed_probe = futbollibre.SignalProbeInfo(
            stream_url="https://cdn.example.net/live/mono.m3u8",
            is_master=False,
            native_width=960,
            native_height=540,
            native_fps=29.97,
        )
        self.assertEqual(fixed_probe.badge(), "540p · 30fps")
        q_fixed = futbollibre.build_signal_quality_options(fixed_probe)
        keys = [q.key for q in q_fixed]
        self.assertEqual(keys[0], "auto")
        self.assertEqual(keys[1], "orig")
        self.assertNotIn("h540", keys)
        lbl_1080 = next(q.label for q in q_fixed if q.key == "h1080")
        self.assertIn("reescalado", lbl_1080)

    def test_rtmp_profiles_hot_swap_and_auto_failover(self) -> None:
        self.assertEqual(
            rtmp_streamer.resolve_rtmp_video_profile(None),
            ("scale=trunc(iw/2)*2:trunc(ih/2)*2", "2500k", "2500k", "5000k", "128k"),
        )
        self.assertEqual(
            rtmp_streamer.resolve_rtmp_video_profile(1080)[1],
            "4500k",
        )
        self.assertEqual(
            rtmp_streamer.resolve_rtmp_video_profile(540)[:2],
            ("scale=-2:540", "1600k"),
        )
        self.assertEqual(
            rtmp_streamer.resolve_rtmp_video_profile(360)[4],
            "96k",
        )

        args_540 = rtmp_streamer.build_rtmp_ffmpeg_args(
            "/usr/bin/ffmpeg",
            "https://cdn.example.net/live/mono.m3u8",
            "rtmps://dc4-1.rtmp.t.me/s/",
            "key12345678",
            target_height=540,
        )
        self.assertIn("scale=-2:540", args_540)
        self.assertIn("1600k", args_540)

        class _FakeProc:
            def __init__(self, pid: int, auto_crash: bool = False) -> None:
                self.pid = pid
                self.returncode: int | None = None
                self._done = asyncio.Event()
                self._auto_crash = auto_crash
                self.stderr = MagicMock()
                self.stderr.read = AsyncMock(side_effect=self._read_err)
                self.terminated = False

            async def _read_err(self) -> bytes:
                if self._auto_crash:
                    self.returncode = 1
                    self._done.set()
                    return b"connection reset by peer"
                await self._done.wait()
                return b""

            def terminate(self) -> None:
                self.terminated = True
                self.returncode = 0
                self._done.set()

            def kill(self) -> None:
                self.terminated = True
                self.returncode = -9
                self._done.set()

            async def wait(self) -> int:
                await self._done.wait()
                return int(self.returncode or 0)

        spawned_cmds: list[tuple[Any, ...]] = []
        created_procs: list[_FakeProc] = []

        async def _fake_exec(*argv: Any, **kwargs: Any) -> _FakeProc:
            spawned_cmds.append(argv)
            idx = len(created_procs)
            # Proceso 0 (OP1 inicial), Proceso 1 (switch 540p), Proceso 2-3 (retries crash), Proceso 4 (failover OP2 vivo)
            proc = _FakeProc(pid=5000 + idx, auto_crash=(idx in {1, 2, 3}))
            created_procs.append(proc)
            return proc

        async def _fake_failover(failed_ch: str, _err: str) -> dict[str, Any] | None:
            if failed_ch == "ESPN OP1":
                return {
                    "channel_name": "ESPN OP2",
                    "hls_url": "https://cdn.example.net/op2/mono.m3u8",
                    "headers": {"Referer": "https://op2.example.net/"},
                    "target_height": 720,
                    "quality_label": "720p",
                }
            return None

        real_sleep = asyncio.sleep

        async def _fast_sleep(_sec: float = 0.0) -> None:
            await real_sleep(0)

        async def _run() -> None:
            mgr = rtmp_streamer.RtmpLiveManager(Path(tempfile.gettempdir()))
            with patch.object(rtmp_streamer, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", "")), \
                 patch.object(asyncio, "create_subprocess_exec", side_effect=_fake_exec), \
                 patch.object(asyncio, "sleep", side_effect=_fast_sleep):
                st = await mgr.start_stream(
                    match_title="NHL: Flyers vs Red Wings",
                    channel_name="ESPN OP1",
                    hls_url="https://cdn.example.net/op1/mono.m3u8",
                    rtmp_url="rtmps://dc4-1.rtmp.t.me/s/",
                    stream_key="key12345678",
                    startup_verify_sec=0.0,
                    failover_cb=_fake_failover,
                )
                self.assertTrue(st.active)
                self.assertEqual(st.video_bitrate, "2500k")

                # Hot-swap de calidad en caliente
                st2 = await mgr.switch_stream(
                    hls_url="https://cdn.example.net/op1/mono.m3u8",
                    target_height=540,
                    quality_label="540p",
                    startup_verify_sec=0.0,
                )
                self.assertTrue(created_procs[0].terminated)
                self.assertEqual(st2.target_height, 540)
                self.assertEqual(st2.video_bitrate, "1600k")
                self.assertIn("scale=-2:540", spawned_cmds[1])
                self.assertGreaterEqual(st2.switches, 1)

                # Esperar a que el monitor agote retries y ejecute auto-failover a OP2 (incluye startup_verify_sec=3.0)
                for _ in range(100):
                    cur = mgr.get_status()
                    if cur and cur.channel_name == "ESPN OP2":
                        break
                    await real_sleep(0.05)
                cur = mgr.get_status()
                self.assertIsNotNone(cur)
                assert cur is not None
                self.assertEqual(cur.channel_name, "ESPN OP2")
                self.assertTrue(cur.active)
                self.assertIn("ESPN OP1 → ESPN OP2", cur.last_switch_note)
                await mgr.stop()

        asyncio.run(_run())

    def test_record_livestream_forwards_sanitized_headers_and_live_dvr_callbacks(self) -> None:
        from core import external_transfer

        captured_cmds: list[tuple[Any, ...]] = []

        class _DoneProc:
            returncode: int | None = 0

            def terminate(self) -> None:
                self.returncode = 0

            async def wait(self) -> int:
                return 0

        async def _fake_exec_dvr(*argv: Any, **kwargs: Any) -> _DoneProc:
            captured_cmds.append(argv)
            out_idx = argv.index("-o") + 1
            Path(argv[out_idx]).write_bytes(b"ts-data")
            return _DoneProc()

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                await external_transfer.record_livestream(
                    "https://cdn.example.net/live/mono.m3u8",
                    Path(td),
                    Path(td),
                    asyncio.Event(),
                    max_height=720,
                    headers={
                        "Referer": "https://player.example.net/embed.php",
                        "Origin": "https://player.example.net",
                        "User-Agent": "Mozilla/5.0\r\nX-Injected: evil",
                        "X-Disallowed": "ignored",
                    },
                    ensure_ytdlp_fn=lambda _b: "/usr/bin/yt-dlp",
                    split_cmd_fn=lambda s: [s],
                )
            cmd = list(captured_cmds[0])
            self.assertIn("--add-header", cmd)
            hdr_vals = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--add-header"]
            self.assertIn("Referer:https://player.example.net/embed.php", hdr_vals)
            self.assertIn("Origin:https://player.example.net", hdr_vals)
            self.assertFalse(any("X-Disallowed" in h for h in hdr_vals))
            self.assertFalse(any("\r" in h or "\n" in h for h in hdr_vals))

        with patch.object(asyncio, "create_subprocess_exec", side_effect=_fake_exec_dvr):
            asyncio.run(_run())

    def test_futbol_quality_selector_hot_swap_and_livedvr_callbacks(self) -> None:
        registered_msgs: list[Any] = []
        registered_cbs: list[Any] = []

        class _FakeApp:
            def on_message(self, flt):
                def _dec(fn):
                    registered_msgs.append(fn)
                    return fn
                return _dec

            def on_callback_query(self, flt):
                def _dec(fn):
                    registered_cbs.append(fn)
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

            async def get_effective_output_channel(self, uid: int, cfg: Any) -> tuple[int, str]:
                return -100777888999, "Mi Canal Fútbol"

            async def get_user(self, uid: int) -> Any:
                return MagicMock(watermark_text="", watermark_pos="br", send_as_document=False)

            async def get_default_options(self, uid: int) -> dict[str, Any]:
                return {}

        invoked_calls: list[str] = []

        class _FakeRawNS:
            class functions:
                class phone:
                    class CreateGroupCall:
                        def __init__(self, **kw: Any) -> None:
                            self.kw = kw

                    class GetGroupCallStreamRtmpUrl:
                        def __init__(self, **kw: Any) -> None:
                            self.kw = kw

                    class DiscardGroupCall:
                        def __init__(self, **kw: Any) -> None:
                            self.kw = kw

                class channels:
                    class GetFullChannel:
                        def __init__(self, **kw: Any) -> None:
                            self.kw = kw

        class _FakeUserClient:
            async def resolve_peer(self, cid: int) -> str:
                return f"peer:{cid}"

            async def invoke(self, fn_obj: Any) -> Any:
                cls_name = type(fn_obj).__name__
                invoked_calls.append(cls_name)
                if cls_name == "GetGroupCallStreamRtmpUrl":
                    return MagicMock(url="rtmps://dc4-1.rtmp.t.me/s/", key="auto_key_654321")
                if cls_name == "GetFullChannel":
                    return MagicMock(full_chat=MagicMock(call="active_call_obj"))
                return True

        enqueued_jobs: list[Any] = []
        stopped_dvr_ids: list[str] = []

        class _FakeQueueMgr:
            async def enqueue(self, job: Any) -> int:
                enqueued_jobs.append(job)
                return len(enqueued_jobs)

            def stop_dvr_job(self, job_id: str) -> bool:
                stopped_dvr_ids.append(job_id)
                return True

        class _FakeProc:
            def __init__(self, pid: int) -> None:
                self.pid = pid
                self.returncode: int | None = None
                self._done = asyncio.Event()
                self.stderr = MagicMock()
                self.stderr.read = AsyncMock(side_effect=self._read_err)

            async def _read_err(self) -> bytes:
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

        fake_user_session = MagicMock(is_connected=True, client=_FakeUserClient())
        fake_app = _FakeApp()
        fake_db = _FakeDB()
        fake_qm = _FakeQueueMgr()
        fake_cfg = MagicMock(owner_id=42, bin_dir=Path(tempfile.gettempdir()))
        rtmp_mgr = rtmp_streamer.RtmpLiveManager(fake_cfg.bin_dir)

        futbol_handlers.register_futbol_handlers(
            fake_app, fake_cfg, fake_db, fake_qm, rtmp_mgr, user_session=fake_user_session
        )
        cmd_fn = registered_msgs[0]
        cb_fn = registered_cbs[0]

        edited_texts: list[str] = []
        edited_markups: list[Any] = []

        class _FakeMsg:
            def __init__(self, text: str) -> None:
                self.text = text
                self.from_user = MagicMock(id=42, username="owner")
                self.chat = MagicMock(id=42)

            async def reply_text(self, txt: str, **kwargs: Any) -> "_FakeMsg":
                edited_texts.append(txt)
                edited_markups.append(kwargs.get("reply_markup"))
                return self

            async def edit_text(self, txt: str, **kwargs: Any) -> "_FakeMsg":
                edited_texts.append(txt)
                edited_markups.append(kwargs.get("reply_markup"))
                return self

        def _make_cq(data: str, msg: _FakeMsg) -> MagicMock:
            cq = MagicMock()
            cq.data = data
            cq.from_user = MagicMock(id=42, username="owner")
            cq.message = msg
            cq.answer = AsyncMock()
            return cq

        match_obj = futbollibre.FutbolMatch(
            match_id="m1",
            sport="NHL",
            title="Flyers vs Red Wings",
            time_str="19:00",
            channels=[
                futbollibre.FutbolChannelOption(name="Disney+ OP1", target_url="https://tvf90.com/1.php?stream=nhl"),
                futbollibre.FutbolChannelOption(name="Disney+ OP2", target_url="https://tvf90.com/2.php?stream=nhl"),
            ],
            is_live=True,
        )

        async def _fake_resolve(ch: futbollibre.FutbolChannelOption, **kwargs: Any) -> futbollibre.FutbolLiveStream:
            tag = "op1" if "OP1" in ch.name else "op2"
            return futbollibre.FutbolLiveStream(
                channel_name=ch.name,
                match_title=match_obj.title,
                page_url="https://futbollibretvhd.org",
                embed_url=f"https://tvf90.com/{tag}.php",
                stream_url=f"https://cdn.example.net/{tag}/mono.m3u8",
                headers={"Referer": f"https://tvf90.com/{tag}.php"},
            )

        async def _fake_probe(st_obj: futbollibre.FutbolLiveStream, **kwargs: Any) -> futbollibre.SignalProbeInfo:
            if "op1" in st_obj.stream_url:
                return futbollibre.SignalProbeInfo(
                    stream_url=st_obj.stream_url,
                    is_master=False,
                    native_width=1280,
                    native_height=720,
                    native_fps=60.0,
                )
            return futbollibre.SignalProbeInfo(
                stream_url=st_obj.stream_url,
                is_master=False,
                native_width=960,
                native_height=540,
                native_fps=30.0,
            )

        proc_counter = {"n": 8000}

        async def _fake_exec(*argv: Any, **kwargs: Any) -> _FakeProc:
            proc_counter["n"] += 1
            return _FakeProc(proc_counter["n"])

        async def _run() -> None:
            msg = _FakeMsg("/futbol")
            with patch.object(
                futbol_handlers,
                "fetch_futbol_agenda",
                AsyncMock(return_value=("https://futbollibrehoy.org", [match_obj], [])),
            ):
                await cmd_fn(fake_app, msg)
            agenda_id = next(iter(futbol_handlers.pending_futbol_agendas.keys()))

            fake_hydro = sys.modules["hydrogram"]
            orig_raw = getattr(fake_hydro, "raw", None)
            fake_hydro.raw = _FakeRawNS
            try:
                with patch.object(futbol_handlers, "resolve_futbol_stream", side_effect=_fake_resolve), \
                     patch.object(futbol_handlers, "probe_futbol_stream_signal", side_effect=_fake_probe), \
                     patch.object(rtmp_streamer, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", "")), \
                     patch.object(asyncio, "create_subprocess_exec", side_effect=_fake_exec):
                    await cb_fn(fake_app, _make_cq(f"fut:probe:{agenda_id}:0", msg))
                    ctx = futbol_handlers.pending_futbol_agendas[agenda_id]
                    self.assertEqual(ctx["probes"]["0:0"].badge(), "720p · 60fps")
                    self.assertEqual(ctx["probes"]["0:1"].badge(), "540p · 30fps")

                    await cb_fn(fake_app, _make_cq(f"fut:qsel:{agenda_id}:0:0", msg))
                    await cb_fn(fake_app, _make_cq(f"fut:qset:{agenda_id}:0:0:h540", msg))
                    self.assertEqual(ctx["qual_choice"]["0:0"].height, 540)

                    await cb_fn(fake_app, _make_cq(f"fut:livedvr:{agenda_id}:0:0", msg))
                    st = rtmp_mgr.get_status()
                    self.assertIsNotNone(st)
                    assert st is not None
                    self.assertTrue(st.active)
                    self.assertEqual(st.target_height, 540)
                    self.assertEqual(st.video_bitrate, "1600k")
                    self.assertEqual(len(enqueued_jobs), 1)
                    self.assertEqual(enqueued_jobs[0].download_max_height, 540)
                    self.assertEqual(
                        enqueued_jobs[0].download_headers.get("Referer"),
                        "https://tvf90.com/op1.php",
                    )

                    # Resetear discards después del cierre previo al arranque inicial
                    invoked_calls.clear()

                    # Cambiar calidad en caliente de 540p de vuelta a "auto" (debe resetear target_height=None y bitrate=2500k)
                    await cb_fn(fake_app, _make_cq(f"fut:lqsel:{agenda_id}", msg))
                    await cb_fn(fake_app, _make_cq(f"fut:lqset:{agenda_id}:auto", msg))
                    st_auto = rtmp_mgr.get_status()
                    assert st_auto is not None
                    self.assertTrue(st_auto.active)
                    self.assertIsNone(st_auto.target_height)
                    self.assertEqual(st_auto.video_bitrate, "2500k")
                    self.assertNotIn("DiscardGroupCall", invoked_calls)

                    # Cambiar servidor en caliente a OP2 sin cerrar la llamada de Telegram
                    await cb_fn(fake_app, _make_cq(f"fut:lsrv:{agenda_id}", msg))
                    await cb_fn(fake_app, _make_cq(f"fut:lsrvgo:{agenda_id}:1", msg))
                    st_op2 = rtmp_mgr.get_status()
                    assert st_op2 is not None
                    self.assertTrue(st_op2.active)
                    self.assertEqual(st_op2.channel_name, "Disney+ OP2")
                    self.assertNotIn("DiscardGroupCall", invoked_calls)

                    # Detener DVR paralelo sin detener live
                    dvr_job_id = enqueued_jobs[0].job_id
                    await cb_fn(fake_app, _make_cq(f"fut:ldvrstop:{agenda_id}", msg))
                    self.assertEqual(stopped_dvr_ids, [dvr_job_id])
                    self.assertTrue(rtmp_mgr.is_active())

                    # Ahora sí detener el live y verificar DiscardGroupCall
                    await cb_fn(fake_app, _make_cq(f"fut:stop:{agenda_id}", msg))
                    self.assertIn("DiscardGroupCall", invoked_calls)
            finally:
                if futbol_handlers._ACTIVE_LIVE_WATCHER is not None:
                    futbol_handlers._ACTIVE_LIVE_WATCHER.cancel()
                    try:
                        await futbol_handlers._ACTIVE_LIVE_WATCHER
                    except asyncio.CancelledError:
                        pass
                if orig_raw is None:
                    delattr(fake_hydro, "raw")
                else:
                    fake_hydro.raw = orig_raw

        asyncio.run(_run())

    def test_multi_user_rtmp_concurrent_cap_threads_and_per_user_config(self) -> None:
        from types import SimpleNamespace
        from typing import Any
        from core import database, rtmp_streamer
        from handlers import futbol_handlers

        args = rtmp_streamer.build_rtmp_ffmpeg_args(
            "/usr/bin/ffmpeg",
            "https://edge.example.com/live/index.m3u8",
            "rtmps://dc1-1.rtmp.t.me/s",
            "111:secretkey",
        )
        self.assertIn("-threads", args)
        self.assertEqual(args[args.index("-threads") + 1], "2")
        self.assertIn("-reconnect_at_eof", args)
        self.assertIn("-reconnect_on_network_error", args)

        class _LiveProc:
            def __init__(self, pid: int) -> None:
                self.pid = pid
                self.returncode: int | None = None
                self.stderr = None
                self._wait_evt = asyncio.Event()

            async def wait(self) -> int:
                await self._wait_evt.wait()
                return 0 if self.returncode is None else self.returncode

            def terminate(self) -> None:
                self.returncode = 0
                self._wait_evt.set()

            def kill(self) -> None:
                self.returncode = -9
                self._wait_evt.set()

        async def _run() -> None:
            mgr = rtmp_streamer.RtmpLiveManager(Path("/tmp"), max_concurrent=3)
            procs: list[_LiveProc] = []

            async def _fake_exec(*_a, **_kw):
                p = _LiveProc(len(procs) + 5000)
                procs.append(p)
                return p

            with (
                patch.object(rtmp_streamer, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", "")),
                patch.object(asyncio, "create_subprocess_exec", side_effect=_fake_exec),
            ):
                s1 = await mgr.start_stream(
                    match_title="Match 1",
                    channel_name="OP1",
                    hls_url="https://edge.example.com/m1.m3u8",
                    rtmp_url="rtmps://dc1-1.rtmp.t.me/s",
                    stream_key="user1_key_aaaa",
                    user_id=101,
                    startup_verify_sec=0.05,
                )
                s2 = await mgr.start_stream(
                    match_title="Match 2",
                    channel_name="OP2",
                    hls_url="https://edge.example.com/m2.m3u8",
                    rtmp_url="rtmps://dc1-1.rtmp.t.me/s",
                    stream_key="user2_key_bbbb",
                    user_id=102,
                    startup_verify_sec=0.05,
                )
                # Same destination conflict rejected before hitting 3-stream cap
                with self.assertRaises(RuntimeError):
                    await mgr.start_stream(
                        match_title="Same Dest Conflict",
                        channel_name="OP1",
                        hls_url="https://edge.example.com/m4.m3u8",
                        rtmp_url="rtmps://dc1-1.rtmp.t.me/s",
                        stream_key="user1_key_aaaa",
                        user_id=105,
                        startup_verify_sec=0.05,
                    )
                s3 = await mgr.start_stream(
                    match_title="Match 3",
                    channel_name="OP3",
                    hls_url="https://edge.example.com/m3.m3u8",
                    rtmp_url="rtmps://dc1-1.rtmp.t.me/s",
                    stream_key="user3_key_cccc",
                    user_id=103,
                    startup_verify_sec=0.05,
                )
                self.assertEqual(mgr.active_count(), 3)

                # 4th distinct stream hits server capacity cap (3)
                with self.assertRaises(RuntimeError):
                    await mgr.start_stream(
                        match_title="Over Capacity",
                        channel_name="OP1",
                        hls_url="https://edge.example.com/m4.m3u8",
                        rtmp_url="rtmps://dc1-1.rtmp.t.me/s",
                        stream_key="user4_key_dddd",
                        user_id=104,
                        startup_verify_sec=0.05,
                    )

                await mgr.stop(stream_id=s1.stream_id)
                self.assertEqual(mgr.active_count(), 2)
                self.assertFalse(mgr.is_active(s1.stream_id))
                self.assertTrue(mgr.is_active(s2.stream_id))
                self.assertTrue(mgr.is_active(s3.stream_id))
                await mgr.stop()
                self.assertEqual(mgr.active_count(), 0)

            # Verify non-owner /futbol rtmp sets per-user RTMP & /futbol rtmp off clears it
            from test_health_backup import _LOCAL_ASQL

            with tempfile.TemporaryDirectory() as tmp:
                cfg = BotConfig(
                    api_id=1,
                    api_hash="x",
                    bot_token="1:x",
                    owner_id=42,
                    work_dir=Path(tmp) / "work",
                    workspace_dir=Path(tmp) / "ws",
                    data_dir=Path(tmp) / "data",
                    bin_dir=Path(tmp) / "bin",
                )
                cfg.work_dir.mkdir(parents=True, exist_ok=True)
                cfg.data_dir.mkdir(parents=True, exist_ok=True)
                db = database.Database(cfg.db_path)
                with patch.object(database, "aiosqlite", _LOCAL_ASQL):
                    await db.init(
                        owner_id=42,
                        default_access_mode="public",
                        default_concurrent_jobs=1,
                        default_max_threads=2,
                        default_uploader="gofile",
                    )
                    try:
                        await db.add_user(99, 42, "member")
                        from hydrogram import filters

                        registered: list[Any] = []

                        class _App:
                            def on_message(self, *a, **kw):
                                def _dec(fn):
                                    registered.append((a[0] if a else None, fn))
                                    return fn
                                return _dec

                            def on_callback_query(self, *a, **kw):
                                return lambda fn: fn

                        futbol_handlers.register_futbol_handlers(_App(), cfg, db, SimpleNamespace(), mgr)
                        cmd_fn = next(
                            fn for flt, fn in registered if hasattr(flt, "commands") and "futbol" in flt.commands
                        )
                        replies: list[str] = []

                        class _Msg:
                            def __init__(self, text: str) -> None:
                                self.text = text
                                self.from_user = SimpleNamespace(id=99, username="member", first_name="Member")
                                self.chat = SimpleNamespace(id=99, type="private")

                            async def reply_text(self, text: str, **_kw):
                                replies.append(text)
                                return SimpleNamespace(edit_text=AsyncMock())

                        await cmd_fn(None, _Msg("/futbol rtmp rtmps://dc4-1.rtmp.t.me/s 9999:USERSECRETKEY9"))
                        u_url, u_key = await db.get_user_futbol_rtmp(99)
                        self.assertEqual(u_url, "rtmps://dc4-1.rtmp.t.me/s")
                        self.assertEqual(u_key, "9999:USERSECRETKEY9")
                        self.assertTrue(any("Destino RTMP personal" in r and "guardado" in r for r in replies))
                        self.assertEqual(await db.get_setting("futbol_rtmp_key", ""), "")

                        await cmd_fn(None, _Msg("/futbol rtmp off"))
                        self.assertEqual(await db.get_user_futbol_rtmp(99), ("", ""))
                    finally:
                        await db.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
