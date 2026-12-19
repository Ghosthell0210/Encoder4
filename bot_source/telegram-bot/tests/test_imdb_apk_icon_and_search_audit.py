"""Pruebas para ficha IMDb sin API key, envío fiable al canal, iconos reales de APK y auditoría de buscadores."""

from __future__ import annotations

import asyncio
import json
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

from config import BotConfig  # noqa: E402
from core import animeflv, animeyt, apk_stores, gatonplayseries, imdb_meta, mega_mkv, queue_manager, unified_search  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from core.queue_manager import CompressionJob, QueueManager  # noqa: E402


class TestImdbMetadataAndChannelFicha(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        imdb_meta.clear_imdb_cache()

    def test_clean_title_and_jsonp_and_jsonld_parsing(self) -> None:
        t, y = imdb_meta.clean_lookup_title("Descargar.The.Matrix.1999.1080p.Latino.Dual.MKV")
        self.assertEqual(t, "The Matrix")
        self.assertEqual(y, "1999")

        raw_jsonp = 'imdb$the_matrix({"d":[{"id":"nm0000206","l":"Keanu Reeves","q":"actor"},{"id":"tt0133093","l":"The Matrix","y":1999,"qid":"movie","i":["https://m.media-amazon.com/images/M/abc._V1_.jpg",1000,1500]}]})'
        payload = imdb_meta.parse_imdb_jsonp(raw_jsonp)
        self.assertEqual(len(payload["d"]), 2)
        self.assertLess(imdb_meta.score_imdb_suggestion(payload["d"][0], "The Matrix", "1999"), 0)
        self.assertGreater(imdb_meta.score_imdb_suggestion(payload["d"][1], "The Matrix", "1999"), 100)

        html_doc = """
        <html><head>
        <script type="application/ld+json">
        {"@type":"Movie","name":"The Matrix","alternateName":"Matrix","datePublished":"1999-03-31",
         "description":"Un programador descubre la verdad sobre su realidad.",
         "image":"https://m.media-amazon.com/images/M/xyz._V1_.jpg",
         "aggregateRating":{"ratingValue":8.7},"genre":["Sci-Fi","Action"]}
        </script>
        </head><body></body></html>
        """
        parsed = imdb_meta.parse_imdb_jsonld_html(html_doc)
        self.assertEqual(parsed["title"], "Matrix")
        self.assertEqual(parsed["rating"], "8.7")
        self.assertEqual(parsed["year"], "1999")
        self.assertIn("programador", parsed["overview"])
        self.assertIn("_V1_QL80_UX800_.jpg", parsed["poster_url"])

    async def test_fetch_imdb_metadata_uses_spanish_first_and_caches(self) -> None:
        calls: list[str] = []

        async def _fake_get(url: str, **_kw) -> str:
            calls.append(url)
            if "sg.media-imdb.com" in url:
                return 'imdb$matrix({"d":[{"id":"tt0133093","l":"The Matrix","y":1999,"qid":"movie","i":["https://m.media-amazon.com/images/M/s1._V1_.jpg",100,150]}]})'
            if "/es-es/title/tt0133093/" in url:
                return '<script type="application/ld+json">{"@type":"Movie","name":"Matrix","description":"Sinopsis oficial en español.","image":"https://m.media-amazon.com/images/M/p1._V1_.jpg","aggregateRating":{"ratingValue":8.7},"datePublished":"1999-03-31"}</script>'
            return ""

        with patch.object(imdb_meta, "_http_get_text", side_effect=_fake_get):
            m1 = await imdb_meta.fetch_imdb_metadata("Matrix (1999) 1080p Latino")
            m2 = await imdb_meta.fetch_imdb_metadata("Matrix (1999) 1080p Latino")

        self.assertIsNotNone(m1)
        self.assertEqual(m1.imdb_id, "tt0133093")
        self.assertEqual(m1.overview, "Sinopsis oficial en español.")
        self.assertEqual(m1.rating, "8.7")
        self.assertEqual(m1.imdb_id, m2.imdb_id)
        self.assertEqual(len(calls), 2)

    async def test_enrich_job_with_imdb_sets_fallback_and_skips_apk(self) -> None:
        fake_imdb = imdb_meta.ImdbMetadata(
            imdb_id="tt0133093",
            title="Matrix",
            year="1999",
            poster_url="https://m.media-amazon.com/images/M/p1._V1_QL80_UX800_.jpg",
            overview="Sinopsis IMDb.",
            rating="8.7",
        )
        job_movie = CompressionJob(
            job_id="mv1",
            user_id=1,
            user_label="@u",
            chat_id=1,
            status_message=None,
            filename="Matrix.1999.1080p.mkv",
            preserve_filename=True,
            options=CompressionOptions(),
            action_kind="leech",
            poster_url="https://origen.example/old.jpg",
            media_meta={"title": "Matrix", "year": "1999"},
        )
        job_apk = CompressionJob(
            job_id="apk1",
            user_id=1,
            user_label="@u",
            chat_id=1,
            status_message=None,
            filename="App.apk",
            preserve_filename=True,
            options=CompressionOptions(send_as_document=True),
            action_kind="leech",
            poster_url="https://play-lh.googleusercontent.com/icon",
            media_meta={"title": "App", "apk_package": "com.example.app"},
        )
        with patch.object(queue_manager, "fetch_imdb_metadata", AsyncMock(return_value=fake_imdb)) as m_fetch:
            await queue_manager._enrich_job_with_imdb(job_movie, Path("Matrix.1999.1080p.mkv"))
            await queue_manager._enrich_job_with_imdb(job_apk, Path("App.apk"))

        self.assertEqual(m_fetch.await_count, 1)
        self.assertEqual(job_movie.poster_url, fake_imdb.poster_url)
        self.assertEqual(job_movie.media_meta["_fallback_poster_url"], "https://origen.example/old.jpg")
        self.assertEqual(job_movie.media_meta["overview"], "Sinopsis IMDb.")
        self.assertEqual(job_apk.poster_url, "https://play-lh.googleusercontent.com/icon")

    async def test_failed_photo_keeps_full_ficha_in_video_caption_and_uses_bot_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = BotConfig(api_id=1, api_hash="x", bot_token="y", owner_id=1, bin_dir=BOT_ROOT / "bin", work_dir=root / "w", workspace_dir=root / "ws", data_dir=root / "d")
            poster_file = root / "poster_card.jpg"
            poster_file.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 300)
            video_file = root / "Matrix.mkv"
            video_file.write_bytes(b"\x00" * 2048)

            bot_client = MagicMock()
            bot_client.send_photo = AsyncMock(side_effect=RuntimeError("CHAT_WRITE_FORBIDDEN"))
            bot_client.send_video = AsyncMock()
            bot_client.send_message = AsyncMock()

            user_client = MagicMock()
            user_client.send_photo = AsyncMock(side_effect=RuntimeError("PEER_ID_INVALID"))

            db = MagicMock()
            db.get_effective_output_channel = AsyncMock(return_value=(-1001234567890, "Canal Resultados"))
            db.get_setting = AsyncMock(return_value="split")

            qm = QueueManager(
                client=bot_client,
                db=db,
                config=cfg,
                user_session=MagicMock(is_connected=True, is_premium=False, client=user_client),
                direct_store=None,
            )
            job = CompressionJob(
                job_id="j_ficha",
                user_id=10,
                user_label="@t",
                chat_id=10,
                status_message=None,
                filename="Matrix.mkv",
                preserve_filename=True,
                options=CompressionOptions(),
                action_kind="leech",
                poster_url="https://m.media-amazon.com/images/M/p1.jpg",
                media_meta={"title": "Matrix", "overview": "Sinopsis completa IMDb."},
            )
            full_cap = "🎬 **Matrix (1999)**\n• **Resolución:** `1920×1080`\n• **Peso:** `1.5 GB`\n• **Sinopsis:** Sinopsis completa IMDb."
            updater = MagicMock()
            updater.update = AsyncMock()

            with patch.object(queue_manager, "_download_poster_thumb", AsyncMock(return_value=poster_file)), self.assertLogs("hydrocompress.queue", level="WARNING"):
                await qm._deliver_raw_stream_parts(job, [video_file], full_cap, None, 120, 1920, 1080, updater)

            # Bot se intentó primero (antes que user_session)
            self.assertEqual(bot_client.send_photo.await_count, 1)
            self.assertEqual(user_client.send_photo.await_count, 1)
            # Como falló el envío de foto, el video CONSERVA la ficha completa
            sent_cap = bot_client.send_video.await_args.kwargs["caption"]
            self.assertIn("Sinopsis completa IMDb.", sent_cap)
            self.assertIn("1920×1080", sent_cap)


class TestApkIconsAndOfficialFallback(unittest.IsolatedAsyncioTestCase):
    def test_uptodown_parser_does_not_overwrite_detail_icon_with_chrome_icon(self) -> None:
        html_doc = """
        <html><body>
          <h1 id="detail-app-name">Spotify</h1>
          <img id="detail-app-icon" src="https://img.utdstc.com/icon/real_spotify_app.png" />
          <div class="related">
            <img src="https://img.utdstc.com/icons/chrome-icon.png" />
            <img src="https://img.utdstc.com/icon/other_related_app.png" />
          </div>
        </body></html>
        """
        parser = apk_stores._UptodownAppParser("https://spotify.en.uptodown.com/android")
        parser.feed(html_doc)
        self.assertEqual(parser.icon_url, "https://img.utdstc.com/icon/real_spotify_app.png")
        self.assertTrue(apk_stores._is_generic_ui_icon_url("https://example.com/icons/chrome-icon.png"))
        self.assertTrue(apk_stores._is_generic_ui_icon_url("https://example.com/logo.svg"))

    async def test_official_app_icon_fallback_play_store_then_itunes(self) -> None:
        apk_stores._APP_ICON_FALLBACK_CACHE.clear()
        play_html = '<meta property="og:image" content="https://play-lh.googleusercontent.com/spotify_official=s512">'
        with patch.object(apk_stores, "_fetch_store_html", AsyncMock(return_value=play_html)):
            u_play = await apk_stores.resolve_official_app_icon("com.spotify.music", "Spotify")
        self.assertEqual(u_play, "https://play-lh.googleusercontent.com/spotify_official=s512")

        apk_stores._APP_ICON_FALLBACK_CACHE.clear()
        itunes_json = json.dumps(
            {"results": [{"trackName": "Telegram Messenger", "artworkUrl512": "https://is1-ssl.mzstatic.com/image/thumb/tg512.jpg"}]}
        )
        with patch.object(apk_stores, "_fetch_store_html", AsyncMock(side_effect=["", itunes_json])):
            u_ios = await apk_stores.resolve_official_app_icon("org.telegram.messenger", "Telegram Messenger")
        self.assertEqual(u_ios, "https://is1-ssl.mzstatic.com/image/thumb/tg512.jpg")

    async def test_apkpure_zapya_ignores_chrome_promo_and_prefers_play_store_icon(self) -> None:
        apk_stores._APP_ICON_FALLBACK_CACHE.clear()
        apk_stores._DETAILS_CACHE.clear()
        apkpure_html = """
        <html>
        <head>
          <meta property="og:image" content="https://image.winudf.com/v2/image1/zapya_og_icon.png" />
        </head>
        <body>
          <div class="icon"><img src="https://image.winudf.com/v2/image1/com.android.chrome_icon.png" alt="Google Chrome" /></div>
          <h1>Zapya</h1>
          <div class="details_sdk"><span>7.1.1</span></div>
          <div class="developer">Dewmobile USA, Inc.</div>
        </body></html>
        """
        play_html = '<meta property="og:image" content="https://play-lh.googleusercontent.com/zapya_real_512">'

        parser = apk_stores._APKPureAppParser("https://apkpure.com/zapya/com.dewmobile.kuaiya.play")
        parser.feed(apkpure_html)
        self.assertNotIn("chrome", parser.icon_url.lower())

        async def _fake_fetch(url: str, **_kw):
            if "play.google.com" in url:
                return play_html
            if url.endswith("/versions"):
                return ""
            return apkpure_html

        with patch.object(apk_stores, "_fetch_store_html", side_effect=_fake_fetch):
            det = await apk_stores.fetch_apkpure_details("https://apkpure.com/zapya/com.dewmobile.kuaiya.play")
        self.assertIsNotNone(det)
        assert det is not None
        self.assertEqual(det.icon_url, "https://play-lh.googleusercontent.com/zapya_real_512")

        # Si el mismo icono viene en una búsqueda de Google Chrome real, sí se permite
        self.assertFalse(
            apk_stores._is_mismatched_chrome_icon(
                "https://image.winudf.com/v2/image1/com.android.chrome_icon.png",
                alt="Google Chrome",
                app_title="Google Chrome",
                package_id="com.android.chrome",
            )
        )
        self.assertTrue(
            apk_stores._is_mismatched_chrome_icon(
                "https://image.winudf.com/v2/image1/com.android.chrome_icon.png",
                alt="Google Chrome",
                app_title="Zapya",
                package_id="com.dewmobile.kuaiya.play",
            )
        )


class TestSearchAuditStopwordsAndFiltering(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        mega_mkv.clear_mega_mkv_cache()
        animeyt.clear_animeyt_cache()
        animeflv.clear_animeflv_cache()

    async def test_mega_mkv_filters_stopwords_and_strips_sidebar_estrenos(self) -> None:
        wp_posts = [
            {
                "id": 1,
                "slug": "la-guerra-de-ayer-2025-1080p-latino",
                "link": "https://mega-mkv.com/la-guerra-de-ayer-2025-1080p-latino/",
                "title": {"rendered": "La Guerra de Ayer 2025 1080p Latino"},
                "content": {"rendered": ""},
            },
            {
                "id": 2,
                "slug": "la-casa-de-papel-temporada-1-1080p-latino-mkv",
                "link": "https://mega-mkv.com/la-casa-de-papel-temporada-1-1080p-latino-mkv/",
                "title": {"rendered": "La Casa de Papel Temporada 1 1080p Latino MKV"},
                "content": {"rendered": ""},
            },
        ]
        with patch.object(mega_mkv, "_fetch_wp_json", AsyncMock(side_effect=[wp_posts, []])):
            res = await mega_mkv.search_mega_mkv("la casa de papel")
        self.assertEqual(len(res), 1)
        self.assertIn("Casa de Papel", res[0].title)

        html_page = """
        <html><body>
          <aside><a href="https://mega-mkv.com/estreno-ajeno-2026-1080p/">Estreno Ajeno 2026</a></aside>
          <main><a href="https://mega-mkv.com/la-casa-de-papel-2021-1080p/">La Casa de Papel 2021</a></main>
        </body></html>
        """
        with patch.object(mega_mkv, "_fetch_text", AsyncMock(return_value=html_page)):
            fb = await mega_mkv._search_html_fallback("la casa de papel")
        self.assertEqual([x.slug for x in fb], ["la-casa-de-papel-2021-1080p"])

    def test_gatonplay_filters_unrelated_estrenos_with_query(self) -> None:
        html_doc = """
        <html><body>
          <article><a href="https://www.gatonplayseries.com/peliculas/matrix-1999-latino/"><h2>Matrix</h2></a></article>
          <article><a href="https://www.gatonplayseries.com/peliculas/estreno-random-2026-latino/"><h2>Estreno Random</h2></a></article>
        </body></html>
        """
        res = gatonplayseries.parse_gatonplay_search_html(html_doc, query="matrix")
        self.assertEqual([x.title for x in res], ["Matrix"])

    async def test_animeyt_and_animeflv_filter_unrelated_results(self) -> None:
        ayt_json = json.dumps(
            {
                "results": [
                    {"id": 1, "title": "Solo Leveling", "url": "https://animeyt.cc/tv/solo-leveling/"},
                    {"id": 2, "title": "Estreno Nada Que Ver", "url": "https://animeyt.cc/tv/estreno-random/"},
                ]
            }
        )
        afv_json = json.dumps(
            {
                "items": [
                    {"id": 1, "title": "Solo Leveling", "url": f"{animeflv.ANIMEFLV_BASE}/anime/solo-leveling/"},
                    {"id": 2, "title": "Otro Anime Cualquiera", "url": f"{animeflv.ANIMEFLV_BASE}/anime/otro-anime/"},
                ]
            }
        )
        with patch.object(animeyt, "_fetch_text_http", AsyncMock(side_effect=[ayt_json, ""])):
            r_ayt = await animeyt.search_animeyt("solo leveling")
        with patch.object(animeflv, "_fetch_text_http", AsyncMock(side_effect=[afv_json, ""])):
            r_afv = await animeflv.search_animeflv("solo leveling")
        self.assertEqual([x.title for x in r_ayt], ["Solo Leveling"])
        self.assertEqual([x.title for x in r_afv], ["Solo Leveling"])

    def test_unified_search_ignores_stopwords(self) -> None:
        s_exact = unified_search._relevance_score("la casa de papel", "La Casa de Papel", "mega_mkv")
        s_noise = unified_search._relevance_score("la casa de papel", "La Guerra de Ayer", "mega_mkv")
        self.assertGreater(s_exact, s_noise * 3)


if __name__ == "__main__":
    unittest.main()
