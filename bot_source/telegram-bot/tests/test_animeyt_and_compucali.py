from __future__ import annotations

import asyncio
import sys
import tempfile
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

from core import animeyt, uploader  # noqa: E402
from core.compucalitv import CompucaliDownloadSource, CompucaliPlayerSource, CompucaliPost  # noqa: E402
from core.host_extractors import ExtractedHostLink  # noqa: E402
from core.web_sniffer import WebSniffResult  # noqa: E402


SAMPLE_SEARCH_HTML = """
<main>
<article class="aniyt-anime-card">
    <a class="aniyt-anime-poster" href="https://animeyt.cc/pelicula/kimetsu-no-yaiba-movie-mugen-jou-hen/">
        <img src="https://i0.wp.com/animeyt.cc/poster1.jpg" alt="Kimetsu no Yaiba Movie 1: Mugenjou-hen &#8211; Akaza Sairai">
        <span class="aniyt-card-scan"></span><span class="aniyt-card-score">★ 8,9</span><span class="aniyt-anime-type">Película</span>
    </a>
    <div class="aniyt-anime-body">
        <h3><a href="https://animeyt.cc/pelicula/kimetsu-no-yaiba-movie-mugen-jou-hen/">Kimetsu no Yaiba Movie 1: Mugenjou-hen &#8211; Akaza Sairai</a></h3>
        <p>Finalizado · Verano 2025</p>
    </div>
</article>
<article class="aniyt-anime-card">
    <a class="aniyt-anime-poster" href="https://animeyt.cc/tv/kimetsu-no-yaiba-hashira-geiko-hen/">
        <img src="https://i0.wp.com/animeyt.cc/poster2.jpg" alt="Kimetsu no Yaiba: Hashira Geiko-hen">
        <span class="aniyt-card-scan"></span><span class="aniyt-card-score">★ 7,0</span>
    </a>
    <div class="aniyt-anime-body">
        <h3><a href="https://animeyt.cc/tv/kimetsu-no-yaiba-hashira-geiko-hen/">Kimetsu no Yaiba: Hashira Geiko-hen</a></h3>
        <p>Finalizado · Primavera 2024</p>
    </div>
</article>
</main>
"""

SAMPLE_MOVIE_LANDING_HTML = """
<html><head><title>Kimetsu no Yaiba Movie 1: Mugenjou-hen - Akaza Sairai (2025) Sub Español - AnimeYT</title></head>
<body><main>
<h1>Kimetsu no Yaiba Movie 1: Mugenjou-hen - Akaza Sairai (2025)</h1>
<iframe data-aniyt-trailer-frame src="https://www.youtube.com/embed/trailer123"></iframe>
<div class="aniyt-episode-grid">
  <article class="aniyt-episode-card" data-episode-id="112697" data-episode-search="Fortaleza Infinita">
    <a class="aniyt-episode-media" href="https://animeyt.cc/112697/anime/kimetsu-no-yaiba-movie-1-mugenjou-hen-akaza-sairai-2026/">
      <span class="aniyt-card-code">EP Movie | 4K</span>
    </a>
    <h3 class="aniyt-episode-card-title"><a href="https://animeyt.cc/112697/anime/kimetsu-no-yaiba-movie-1-mugenjou-hen-akaza-sairai-2026/">Fortaleza Infinita</a></h3>
  </article>
</div>
<aside><a href="https://animeyt.cc/tv/otro-anime-relacionado/">Otro Anime</a></aside>
</main></body></html>
"""

SAMPLE_WATCH_HTML = """
<html><head><title>Kimetsu no Yaiba Movie 1: Mugenjou-hen - Akaza Sairai (2025) Sub Español Pelicula Completa - AnimeYT</title></head>
<body><main>
<h1>Kimetsu no Yaiba Movie 1: Mugenjou-hen - Akaza Sairai (2025)</h1>
<iframe data-lazyloaded="1" src="about:blank" data-src="https://mytsumi.com/multiplayer/multi.php?server=multi
&amp;sub=sub111
&amp;lat=lat222
&amp;cast=cast333"></iframe>
<noscript><iframe src="https://mytsumi.com/multiplayer/multi.php?server=multi
&amp;sub=sub111
&amp;lat=lat222
&amp;cast=cast333"></iframe></noscript>
</main></body></html>
"""

SAMPLE_MULTI_HTML = """
<div class="buttons">
  <a href="https://mytsumi.com/multiplayer/contenedor.php?id=sub111"><button>Sub Español</button></a>
  <a href="https://mytsumi.com/multiplayer/contenedor.php?id=lat222"><button>Latino</button></a>
  <a href="https://mytsumi.com/multiplayer/contenedor.php?id=cast333"><button>Castellano</button></a>
</div>
"""

SAMPLE_CONTENEDOR_SUB = """
<script>
const videoTabs = [{"id":1,"tab_name":"OK","url":"https:\\/\\/ok.ru\\/videoembed\\/999111","status":"active","is_fake_player":false},{"id":2,"tab_name":"Moon","url":"https:\\/\\/bysesukior.com\\/e\\/abc123","status":"active","is_fake_player":false}];
const downloadsByQuality = {"720p":[{"download_url":"https:\\/\\/pixeldrain.com\\/u\\/sub720"}],"1080p":[{"download_url":"https:\\/\\/gofile.io\\/d\\/sub1080"}]};
</script>
"""

SAMPLE_CONTENEDOR_LAT = """
<script>
const videoTabs = [{"id":3,"tab_name":"OK","url":"https:\\/\\/ok.ru\\/videoembed\\/888222","status":"active","is_fake_player":false}];
const downloadsByQuality = {"1080p":[{"download_url":"https:\\/\\/pixeldrain.com\\/u\\/lat1080"}]};
</script>
"""

SAMPLE_SERIES_HTML = """
<html><head><title>Kimetsu no Yaiba: Hashira Geiko-hen (2024) Sub Español - AnimeYT</title></head>
<body><main>
<h1><span>Kimetsu no Yaiba: Hashira Geiko-hen</span></h1>
<div class="aniyt-episode-grid">
  <article class="aniyt-episode-card" data-episode-id="60172">
    <a class="aniyt-episode-media" href="https://animeyt.cc/60172/anime/kimetsu-no-yaiba-hashira-geiko-hen-capitulo-1-esp/"><span class="aniyt-card-code">EP 1</span></a>
    <h3><a href="https://animeyt.cc/60172/anime/kimetsu-no-yaiba-hashira-geiko-hen-capitulo-1-esp/">Episodio 1</a></h3>
  </article>
  <article class="aniyt-episode-card" data-episode-id="60859">
    <a class="aniyt-episode-media" href="https://animeyt.cc/60859/anime/kimetsu-no-yaiba-hashira-geiko-hen-capitulo-2-es/"><span class="aniyt-card-code">EP 2</span></a>
    <h3><a href="https://animeyt.cc/60859/anime/kimetsu-no-yaiba-hashira-geiko-hen-capitulo-2-es/">Episodio 2</a></h3>
  </article>
</div>
<aside><a href="https://animeyt.cc/tv/related-show/">Related Show</a></aside>
</main></body></html>
"""


class TestAnimeYTAndCompucaliTV(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        animeyt.clear_animeyt_cache()

    def test_search_parser_extracts_clean_titles_and_unique_ids(self) -> None:
        parser = animeyt._AnimeYTSearchHTMLParser()
        parser.feed(SAMPLE_SEARCH_HTML)
        parser.close()

        self.assertEqual(len(parser.results), 2)
        first, second = parser.results
        self.assertEqual(first.title, "Kimetsu no Yaiba Movie 1: Mugenjou-hen – Akaza Sairai")
        self.assertEqual(first.post_type, "pelicula")
        self.assertEqual(first.year, "2025")
        self.assertEqual(first.rating, "8,9")
        self.assertEqual(second.title, "Kimetsu no Yaiba: Hashira Geiko-hen")
        self.assertEqual(second.post_type, "tv")
        self.assertNotEqual(first.post_id, second.post_id)
        self.assertNotEqual(first.post_id, "0")

    async def test_fetch_animeyt_movie_resolves_to_watch_and_mytsumi_audio(self) -> None:
        async def fake_fetch(url: str, *, referer: str = "", timeout_sec: float = 18.0) -> str:
            if "/pelicula/" in url:
                return SAMPLE_MOVIE_LANDING_HTML
            if "/112697/anime/" in url:
                return SAMPLE_WATCH_HTML
            if "multi.php" in url:
                return SAMPLE_MULTI_HTML
            if "id=sub111" in url:
                return SAMPLE_CONTENEDOR_SUB
            if "id=lat222" in url:
                return SAMPLE_CONTENEDOR_LAT
            return ""

        with patch.object(animeyt, "_fetch_text_http", side_effect=fake_fetch):
            post = await animeyt.fetch_animeyt_post(
                "https://animeyt.cc/pelicula/kimetsu-no-yaiba-movie-mugen-jou-hen/"
            )

        assert post is not None
        self.assertEqual(
            post.url,
            "https://animeyt.cc/112697/anime/kimetsu-no-yaiba-movie-1-mugenjou-hen-akaza-sairai-2026/",
        )
        self.assertEqual([c for c, _ in post.audio_options], ["sub", "lat"])

        embeds_sub, dls_sub, _ = animeyt.rank_animeyt_sources(post, max_height=1080, audio_lang="sub")
        self.assertEqual(dls_sub[0], "https://gofile.io/d/sub1080")
        self.assertIn("https://pixeldrain.com/u/sub720", dls_sub)
        self.assertEqual(embeds_sub[0], "https://ok.ru/videoembed/999111")

        embeds_lat, dls_lat, _ = animeyt.rank_animeyt_sources(post, max_height=1080, audio_lang="lat")
        self.assertEqual(dls_lat[0], "https://pixeldrain.com/u/lat1080")
        self.assertEqual(embeds_lat[0], "https://ok.ru/videoembed/888222")

    async def test_fetch_animeyt_series_builds_catalog_without_sidebar_links(self) -> None:
        with patch.object(animeyt, "_fetch_text_http", AsyncMock(return_value=SAMPLE_SERIES_HTML)):
            post = await animeyt.fetch_animeyt_post(
                "https://animeyt.cc/tv/kimetsu-no-yaiba-hashira-geiko-hen/"
            )

        assert post is not None
        self.assertEqual(len(post.episodes), 2)
        self.assertEqual([ep.episode_number for ep in post.episodes], [1, 2])
        cat = animeyt.build_animeyt_series_catalog(post)
        assert cat is not None
        self.assertEqual(cat.series_title, "Kimetsu no Yaiba: Hashira Geiko-hen")
        self.assertEqual(len(cat.seasons[0].episodes), 2)

    async def test_probe_animeyt_empty_post_does_not_fabricate_fake_quality(self) -> None:
        empty_post = animeyt.AnimeYTPost(
            post_id="999",
            title="Empty Anime",
            slug="empty-anime",
            url="https://animeyt.cc/999/anime/empty-anime/",
        )
        with patch.object(uploader, "fetch_animeyt_post", AsyncMock(return_value=empty_post)):
            res = await uploader.probe_url_info(empty_post.url, Path("/tmp/bin"))

        self.assertEqual(res.qualities, [])
        self.assertFalse(res.rescued_by_playwright)

    async def test_download_animeyt_tries_host_then_chromium_page_fallback_with_clean_name(self) -> None:
        post = animeyt.AnimeYTPost(
            post_id="112697",
            title="Kimetsu no Yaiba: Castillo Infinito (2025)",
            slug="kimetsu",
            url="https://animeyt.cc/112697/anime/kimetsu/",
            player_sources=[],
            downloads=[],
        )
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            sniff_res = WebSniffResult(
                page_url=post.url,
                title=post.title,
                media_urls=["https://cdn.example.com/random_stream_8a9b.m3u8"],
                headers={"Referer": post.url},
            )

            async def fake_ff(stream_url, out_path, headers, cancel_event):
                out_path.write_bytes(b"mp4bytes")
                return out_path

            with (
                patch.object(uploader, "fetch_animeyt_post", AsyncMock(return_value=post)),
                patch.object(uploader, "ensure_ytdlp", return_value=None),
                patch.object(uploader, "sniff_web_media", AsyncMock(return_value=sniff_res)),
                patch.object(uploader, "_ffmpeg_stream_copy_download", side_effect=fake_ff),
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            ):
                out_file = await uploader.download_from_url(
                    post.url,
                    dest,
                    dest / "bin",
                    asyncio.Event(),
                )

            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.name, "Kimetsu no Yaiba - Castillo Infinito (2025).mp4")

    async def test_compucalitv_preserves_curated_title_over_obfuscated_host_or_embed_name(self) -> None:
        ccv_post = CompucaliPost(
            post_id=77,
            title="Deadpool & Wolverine (2024)",
            original_title="Deadpool & Wolverine",
            slug="deadpool-wolverine-2024",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/deadpool-wolverine-2024",
            downloads=[
                CompucaliDownloadSource(
                    url="https://pixeldrain.com/u/abc123",
                    quality="1080p",
                    provider="pixeldrain",
                    height=1080,
                )
            ],
            player_sources=[
                CompucaliPlayerSource(url="https://vimeos.net/embed-xyz.html", height=720)
            ],
        )

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)

            async def fake_stream_dl(direct_u, out_p, hdrs, cancel_ev, size_b, on_prog):
                out_p.write_bytes(b"mkvdata")
                return out_p

            resolved_host = ExtractedHostLink(
                host="pixeldrain",
                direct_url="https://pixeldrain.com/api/file/abc123?download",
                filename="C0mpU_8492_x265_LAT.mkv",
                size_bytes=1024,
            )

            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=ccv_post)),
                patch.object(uploader, "ensure_ytdlp", return_value=None),
                patch.object(uploader, "resolve_host_link", AsyncMock(return_value=resolved_host)),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=fake_stream_dl),
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            ):
                out_file = await uploader.download_from_url(
                    ccv_post.url,
                    dest,
                    dest / "bin",
                    asyncio.Event(),
                    max_height=2160,
                    filename_hint="",
                )

            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.name, "Deadpool _ Wolverine (2024).mkv")

    async def test_compucalitv_embed_renames_obfuscated_ytdlp_file_to_post_title(self) -> None:
        ccv_post = CompucaliPost(
            post_id=88,
            title="Dune: Part Two (2024)",
            original_title="Dune: Part Two",
            slug="dune-part-two-2024",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/dune-part-two-2024",
            player_sources=[
                CompucaliPlayerSource(url="https://vimeos.net/embed-xyz.html", height=1080)
            ],
        )

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)

            async def fake_ytdlp_dl(ytdlp, u, out_d, *a, **kw):
                f = out_d / "embed_video_98374 [vimeos].mp4"
                f.write_bytes(b"mp4data")
                return 0, f, ""

            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=ccv_post)),
                patch.object(uploader, "ensure_ytdlp", return_value=Path("/usr/bin/yt-dlp")),
                patch.object(uploader, "_run_ytdlp_download", side_effect=fake_ytdlp_dl),
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            ):
                out_file = await uploader.download_from_url(
                    ccv_post.url,
                    dest,
                    dest / "bin",
                    asyncio.Event(),
                    max_height=1080,
                    filename_hint="Dune - Part Two (2024).mp4",
                )

            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.name, "Dune - Part Two (2024).mp4")

    async def test_compucalitv_episode_post_unwraps_nested_episode_and_serie(self) -> None:
        from core import compucalitv

        compucalitv.clear_compucalitv_cache()

        async def fake_api(path: str, params=None, session=None):
            if path == "/single":
                return {
                    "error": False,
                    "data": {
                        "episode": {
                            "_id": 3461,
                            "title": "Breaking Bad: Temporada 5 Episodio 16",
                            "slug": "breaking-bad-temporada-5-episodio-16",
                            "type": "episodes",
                            "overview": "El final de la serie.",
                            "runtime": "56",
                            "season_number": 5,
                            "episode_number": 16,
                        },
                        "serie": {
                            "_id": 3459,
                            "title": "Breaking Bad (2008)",
                            "images": {"poster": "/thumbs/bb_hd.webp"},
                            "rating": "9.2",
                            "release_date": "2008-01-20",
                        },
                    },
                }
            if path == "/player":
                return {
                    "error": False,
                    "data": [{"lang": "latino", "quality": "Full HD", "url": "https://vimeos.net/embed-u7nuwba2i57o.html"}],
                }
            if path == "/downloads":
                return {
                    "error": False,
                    "data": [
                        {
                            "provider": "pixeldrain",
                            "quality": "WEB-DL 1080p",
                            "resolution": "1920 x 1080",
                            "size": "1.39 GB",
                            "url": "https://pixeldrain.com/u/ep516",
                        }
                    ],
                }
            return {"error": True}

        with (
            patch.object(compucalitv, "_fetch_api_json", side_effect=fake_api),
            patch.object(compucalitv, "_validate_external_url", side_effect=lambda u: u),
        ):
            post = await compucalitv.fetch_compucalitv_post(
                "https://compucalitv.tv/episodio/breaking-bad-temporada-5-episodio-16"
            )
            assert post is not None
            self.assertEqual(post.post_id, 3461)
            self.assertEqual(post.season_number, 5)
            self.assertEqual(post.episode_number, 16)
            self.assertEqual(post.series_title, "Breaking Bad (2008)")
            self.assertEqual(post.poster_url, "https://compucalitv.tv/wp-content/uploads/thumbs/bb_hd.webp")
            self.assertEqual(len(post.player_sources), 1)
            self.assertEqual(len(post.downloads), 1)

            probe = await uploader.probe_url_info(post.url, Path("/tmp/bin"))
            self.assertEqual(probe.qualities[0].height, 1080)
            self.assertGreater(probe.qualities[0].estimated_bytes, 1024**3)

    async def test_compucalitv_series_catalog_includes_seasons_resolutions_and_weights(self) -> None:
        from core import compucalitv, series_extractor

        compucalitv.clear_compucalitv_cache()

        async def fake_api(path: str, params=None, session=None):
            if path == "/single":
                return {
                    "error": False,
                    "data": {
                        "_id": 3459,
                        "title": "Breaking Bad (2008)",
                        "slug": "breaking-bad-2008",
                        "type": "tvshows",
                        "rating": "9.2",
                        "release_date": "2008-01-20",
                        "images": {"poster": "/thumbs/bb_hd.webp"},
                    },
                }
            if path == "/episodes":
                return {
                    "error": False,
                    "data": [
                        {"_id": 101, "title": "T1 E1", "slug": "bb-t1-e1", "season_number": 1, "episode_number": 1},
                        {"_id": 102, "title": "T1 E2", "slug": "bb-t1-e2", "season_number": 1, "episode_number": 2},
                        {"_id": 201, "title": "T2 E1", "slug": "bb-t2-e1", "season_number": 2, "episode_number": 1},
                        {"_id": 202, "title": "T2 E2", "slug": "bb-t2-e2", "season_number": 2, "episode_number": 2},
                    ],
                }
            if path == "/downloads":
                pid = (params or {}).get("post_id")
                if pid in {101, 202}:
                    return {
                        "error": False,
                        "data": [
                            {"quality": "WEB-DL 1080p", "resolution": "1920x1080", "size": "1.50 GB", "url": "https://pixeldrain.com/u/x1"},
                            {"quality": "WEB-DL 720p", "resolution": "1280x720", "size": "600 MB", "url": "https://pixeldrain.com/u/x2"},
                        ],
                    }
                return {"error": True, "message": "Wrong post type"}
            if path == "/player":
                pid = (params or {}).get("post_id")
                if pid in {101, 202}:
                    return {"error": False, "data": [{"quality": "Full HD", "url": "https://vimeos.net/embed-x.html"}]}
                return {"error": True, "message": "Wrong post type"}
            return {"error": True}

        with (
            patch.object(compucalitv, "_fetch_api_json", side_effect=fake_api),
            patch.object(compucalitv, "_validate_external_url", side_effect=lambda u: u),
        ):
            series_url = "https://compucalitv.tv/series/breaking-bad-2008"
            cat = await series_extractor.extract_series_catalog(series_url)
            assert cat is not None
            self.assertEqual(len(cat.seasons), 2)
            self.assertEqual(cat.total_episodes, 4)
            self.assertEqual(cat.available_resolutions, ["1080p", "720p"])
            self.assertGreater(cat.sample_episode_bytes, 1024**3)
            self.assertEqual(cat.estimated_total_bytes, cat.sample_episode_bytes * 4)
            self.assertEqual(cat.poster_url, "https://compucalitv.tv/wp-content/uploads/thumbs/bb_hd.webp")

            probe = await uploader.probe_url_info(series_url, Path("/tmp/bin"))
            self.assertEqual(probe.qualities, [])
            self.assertFalse(probe.rescued_by_playwright)

    def test_compucalitv_series_ui_flow_presents_catalog_and_handles_unindexed(self) -> None:
        from config import BotConfig
        from core import compucalitv
        from core.ffmpeg_engine import CompressionOptions
        from core.series_extractor import SeasonInfo, SeriesCatalog, SeriesEpisode
        from handlers import user_handlers

        compucalitv.clear_compucalitv_cache()

        class _FakeApp:
            def __init__(self) -> None:
                self.handlers = []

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
            def __init__(self, text: str, uid: int = 100) -> None:
                self.text = text
                self.caption = ""
                self.chat = SimpleNamespace(id=uid, type="private")
                self.from_user = SimpleNamespace(id=uid, username="tester", first_name="Tester")
                self.reply_markup = None
                self.replies: list[_FakeMsg] = []

            async def reply_text(self, text: str, **kwargs):
                m = _FakeMsg(text, self.from_user.id)
                m.reply_markup = kwargs.get("reply_markup")
                self.replies.append(m)
                return m

            async def edit_text(self, text: str, **kwargs):
                self.text = text
                self.reply_markup = kwargs.get("reply_markup")
                return self

        class _FakeDB:
            async def is_authorized(self, _uid: int, _owner_id: int = 0) -> bool:
                return True

            async def get_user(self, _uid: int):
                return SimpleNamespace(watermark_text="", watermark_pos="br", send_as_document=False)

            async def get_default_options(self, _uid: int) -> dict:
                return {}

            async def set_user_auto_mode(self, _uid: int, _mode: bool) -> None:
                return None

        class _FakeQM:
            def __init__(self) -> None:
                self.enqueued = []

            async def enqueue(self, job) -> int:
                self.enqueued.append(job)
                return len(self.enqueued)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cfg = BotConfig(
                api_id=1,
                api_hash="h",
                bot_token="1:t",
                owner_id=100,
                data_dir=tdir,
                work_dir=tdir / "w",
                links_dir=tdir / "l",
                workspace_dir=tdir / "ws",
                bin_dir=tdir / "b",
                db_path=tdir / "bot.db",
            )
            fake_app = _FakeApp()
            fake_qm = _FakeQM()
            user_handlers.register_user_handlers(
                fake_app, cfg, _FakeDB(), fake_qm, SimpleNamespace(), CompressionOptions()
            )
            on_text = [fn for kind, _f, fn in fake_app.handlers if kind == "message"][-1]
            cb_ser = next(fn for kind, _f, fn in fake_app.handlers if kind == "callback" and fn.__name__ == "cb_series")

            cat = SeriesCatalog(
                series_title="Breaking Bad (2008)",
                series_url="https://compucalitv.tv/series/breaking-bad-2008",
                seasons=[
                    SeasonInfo(
                        season_number=1,
                        label="Temporada 1",
                        episodes=[
                            SeriesEpisode(
                                series_title="Breaking Bad (2008)",
                                season=1,
                                episode=1,
                                episode_label="E01",
                                title="Piloto",
                                url="https://compucalitv.tv/episodio/bb-t1-e1",
                            )
                        ],
                    )
                ],
                available_resolutions=["1080p", "720p"],
                quality_notes=["1080p (~1.40 GB/cap)", "720p (~600 MB/cap)"],
                sample_episode_bytes=int(1.4 * 1024**3),
                estimated_total_bytes=int(1.4 * 1024**3),
                poster_url="https://compucalitv.tv/thumbs/bb.webp",
                year="2008",
                rating="9.2",
            )
            empty_series_post = CompucaliPost(
                post_id=555,
                title="Serie Pendiente (2026)",
                original_title="Pending Show",
                slug="serie-pendiente-2026",
                post_type="tvshows",
                url="https://compucalitv.tv/series/serie-pendiente-2026",
                year="2026",
                rating="8.1",
            )

            async def _run() -> None:
                m1 = _FakeMsg("https://compucalitv.tv/series/breaking-bad-2008")
                with patch.object(user_handlers, "extract_series_catalog", AsyncMock(return_value=cat)):
                    await on_text(fake_app, m1)
                panel = m1.replies[0]
                self.assertIn("Serie Detectada", panel.text)
                self.assertIn("1080p (~1.40 GB/cap)", panel.text)
                self.assertIn("Peso aprox.", panel.text)
                cbs = [getattr(b, "callback_data", "") for r in panel.reply_markup.inline_keyboard for b in r]
                s_job_id = next(c for c in cbs if c.startswith("ser:s:")).split(":")[2]

                q1 = SimpleNamespace(
                    data=f"ser:s:{s_job_id}:1",
                    from_user=m1.from_user,
                    message=panel,
                    answer=AsyncMock(),
                )
                await cb_ser(fake_app, q1)
                q_ep = SimpleNamespace(
                    data=f"ser:ep:{s_job_id}:1:0:0",
                    from_user=m1.from_user,
                    message=panel,
                    answer=AsyncMock(),
                )
                await cb_ser(fake_app, q_ep)

                m2 = _FakeMsg("https://compucalitv.tv/series/serie-pendiente-2026")
                with (
                    patch.object(user_handlers, "extract_series_catalog", AsyncMock(return_value=None)),
                    patch.object(user_handlers, "fetch_compucalitv_post", AsyncMock(return_value=empty_series_post)),
                ):
                    await on_text(fake_app, m2)
                self.assertIn("Serie sin capítulos ni enlaces en CompucaliTV", m2.replies[0].text)
                self.assertIsNone(m2.replies[0].reply_markup)

            asyncio.run(_run())
            self.assertEqual(len(fake_qm.enqueued), 1)
            self.assertEqual(fake_qm.enqueued[0].source_url, "https://compucalitv.tv/episodio/bb-t1-e1")
            self.assertEqual(fake_qm.enqueued[0].filename, "Breaking Bad (2008) - T01E01.mp4")

    async def test_compucalitv_episode_downloads_matching_node_from_mega_folder(self) -> None:
        ep_post = CompucaliPost(
            post_id=908,
            title="The Show: Temporada 2 Episodio 8",
            original_title="The Show",
            slug="the-show-temporada-2-episodio-8",
            post_type="episodes",
            url="https://compucalitv.tv/episodio/the-show-temporada-2-episodio-8",
            season_number=2,
            episode_number=8,
            downloads=[
                CompucaliDownloadSource(
                    url="https://mega.nz/folder/puYjjCwJ#AAAAAAAAAAAAAAAAAAAAAA",
                    quality="WEB-DL 1080p",
                    provider="mega",
                    height=1080,
                )
            ],
        )
        fake_nodes = [
            SimpleNamespace(name="The.Show.S02E07.1080p.mkv", rel_path="The.Show.S02E07.1080p.mkv", size=100, url="u7"),
            SimpleNamespace(name="The.Show.S02E08.1080p.mkv", rel_path="The.Show.S02E08.1080p.mkv", size=200, url="u8"),
        ]
        downloaded_nodes: list[str] = []

        class _FakeMegaClient:
            def __init__(self, bin_dir=None) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a) -> None:
                return None

            async def download_node(self, node, out_path: Path, cancel_ev, on_prog):
                downloaded_nodes.append(node.name)
                out_path.write_bytes(b"mkvdata")
                return out_path

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=ep_post)),
                patch.object(uploader, "ensure_ytdlp", return_value=None),
                patch.object(uploader, "probe_mega", AsyncMock(return_value=SimpleNamespace(nodes=fake_nodes))),
                patch.object(uploader, "MegaClient", _FakeMegaClient),
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            ):
                out_file = await uploader.download_from_url(
                    ep_post.url,
                    dest,
                    dest / "bin",
                    asyncio.Event(),
                    filename_hint="The Show (2026) - T02E08.mp4",
                )

            self.assertEqual(downloaded_nodes, ["The.Show.S02E08.1080p.mkv"])
            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.name, "The Show (2026) - T02E08.mkv")

    async def test_search_animeyt_uses_wp_json_and_unescapes_html(self) -> None:
        payload = (
            '{"items":[{"id":110290,"title":"Frieren &#8211; Beyond Journey&#8217;s End",'
            '"type":"TV","season":"Invierno 2026","rating":"9.1",'
            '"url":"https://animeyt.cc/tv/frieren-2026/","image":"https://animeyt.cc/frieren.jpg"}]}'
        )
        with patch.object(animeyt, "_fetch_text_http", AsyncMock(return_value=payload)):
            res = await animeyt.search_animeyt("Frieren", limit=5)

        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].title, "Frieren – Beyond Journey’s End")
        self.assertEqual(res[0].post_type, "tv")
        self.assertEqual(res[0].year, "2026")
        self.assertEqual(res[0].rating, "9.1")

    async def test_mytsumi_container_php_open_dom_and_direct_mp4_priority(self) -> None:
        watch_html = """
        <html><head><title>Episode 1 - AnimeYT</title></head><body><main>
        <h1>Jujutsu Kaisen Episodio 1</h1>
        <iframe data-src="https://mytsumi.com/container.php?id=abc999&amp;only=SUB"></iframe>
        <a href="https://animeyt.cc/110289/anime/previous-ep/">Capitulo anterior</a>
        <a href="https://animeyt.cc/110291/anime/next-ep/">Capitulo siguiente</a>
        </main></body></html>
        """
        container_intro_html = (
            '<div data-mode="intro">'
            '<a id="mytsumi-intro-play" href="https://mytsumi.com/container.php?id=abc999&only=SUB&open=1">Ver</a>'
            '</div>'
        )
        container_runtime_html = """
        <div class="mytsumi-tabs">
          <button type="button" class="mytsumi-tab" data-player-url="https://archive.org/download/ep1/ep1.mp4" data-player-kind="video" data-player-label="Omega" title="Omega · 720p">Omega</button>
          <button type="button" class="mytsumi-tab" data-player-url="https://ok.ru/videoembed/777111" data-player-kind="iframe" data-player-label="OK" title="OK · 1080p">OK</button>
        </div>
        <div class="mytsumi-download-panel" data-quality-panel="1080p">
          <a class="mytsumi-download-button" href="https://gofile.io/d/gf1080">GoFile</a>
        </div>
        <div class="mytsumi-download-panel" data-quality-panel="4K">
          <a class="mytsumi-download-button" href="https://pixeldrain.com/u/pd2160">Pixeldrain</a>
        </div>
        """

        async def fake_fetch(url: str, *, referer: str = "", timeout_sec: float = 18.0) -> str:
            if "/110290/anime/" in url:
                return watch_html
            if "container.php" in url and "open=1" in url:
                return container_runtime_html
            if "container.php" in url:
                return container_intro_html
            return ""

        with patch.object(animeyt, "_fetch_text_http", side_effect=fake_fetch):
            post = await animeyt.fetch_animeyt_post("https://animeyt.cc/110290/anime/jjk-cap-1/")

        assert post is not None
        self.assertEqual(post.episodes, [])
        self.assertEqual([c for c, _ in post.audio_options], ["sub"])
        self.assertEqual(len(post.player_sources), 2)
        direct_src = next(p for p in post.player_sources if "archive.org" in p.url)
        self.assertTrue(direct_src.is_direct)
        self.assertEqual(direct_src.height, 720)

        plan_720 = animeyt.plan_animeyt_download_candidates(post, max_height=720, audio_lang="sub")
        # 720p direct MP4 must precede oversized 1080p/4K hosts when 720p is requested
        self.assertEqual(plan_720[0], ("embed", "https://archive.org/download/ep1/ep1.mp4"))

    async def test_mytsumi_options_php_base64_and_old_mytsumi_unwrap(self) -> None:
        import base64

        watch_html = """
        <html><body><main><h1>Bleach Cap 1</h1>
        <iframe data-src="https://mytsumi.com/multiplayer/options.php?server=multi&amp;value=b1"></iframe>
        <iframe data-src="https://old.mytsumi.com/players/options.php?server=moon&amp;value=m1"></iframe>
        </main></body></html>
        """
        enc_target = base64.b64encode(b"https://mytsumi.com/multiplayer/contenedor.php?id=b1").decode("ascii")
        options_html = f'<script>const azakuEncodedURL = "{enc_target}";</script>'
        old_options_html = '<script>window.location.href = "https://filemoon.to/e/oldmoon123";</script>'

        async def fake_fetch(url: str, *, referer: str = "", timeout_sec: float = 18.0) -> str:
            if "/110116/anime/" in url:
                return watch_html
            if "mytsumi.com/multiplayer/options.php" in url:
                return options_html
            if "old.mytsumi.com/players/options.php" in url:
                return old_options_html
            if "contenedor.php?id=b1" in url:
                return SAMPLE_CONTENEDOR_SUB
            return ""

        with patch.object(animeyt, "_fetch_text_http", side_effect=fake_fetch):
            post = await animeyt.fetch_animeyt_post("https://animeyt.cc/110116/anime/bleach-cap-1/")

        assert post is not None
        urls = [p.url for p in post.player_sources]
        self.assertIn("https://ok.ru/videoembed/999111", urls)
        self.assertIn("https://filemoon.to/e/oldmoon123", urls)
        self.assertEqual(len(post.downloads), 2)

    async def test_template_sources_soraurlx_and_handler_get_options(self) -> None:
        from sites.animeyt import AnimeYTHandler

        tpl_watch_html = """
        <html><body><main>
        <h1>Solo Leveling Cap 1</h1>
        <button data-source-index="0" data-source-label="OK"><span>LAT</span><b>OK</b></button>
        <template data-source-template="0">
          <iframe src="https://ok.ru/videoembed/lat123"></iframe>
        </template>
        <div class="soraddlx">
          <h4>Sub Español</h4>
          <div class="soraurlx">
            <strong>4K</strong>
            <a href="/new/descarga.php?server=pixel&amp;value=broken">PixelBroken</a>
            <a href="https://mega.nz/file/sub4k#KEY">Mega 4K</a>
          </div>
          <div class="soraurlx">
            <strong>720p</strong>
            <a href="https://mediafire.com/file/sub720/ep1.mp4">MF 720p</a>
          </div>
        </div>
        </main></body></html>
        """
        with patch.object(animeyt, "_fetch_text_http", AsyncMock(return_value=tpl_watch_html)):
            handler = AnimeYTHandler()
            opts = await handler.get_options("https://animeyt.cc/93586/anime/solo-leveling-1/")
            post = await animeyt.fetch_animeyt_post("https://animeyt.cc/93586/anime/solo-leveling-1/")

        assert post is not None
        self.assertEqual(sorted(c for c, _ in post.audio_options), ["lat", "sub"])
        self.assertFalse(any("descarga.php" in d.url for d in post.downloads))
        self.assertEqual(sorted(d.height for d in post.downloads), [720, 2160])
        self.assertTrue(len(opts) >= 3)
        self.assertEqual({o.height for o in opts}, {720, 2160})

    async def test_extract_series_catalog_supports_animeyt_tv_and_ignores_watch_page(self) -> None:
        from core import series_extractor

        with patch.object(animeyt, "_fetch_text_http", AsyncMock(return_value=SAMPLE_SERIES_HTML)):
            tv_cat = await series_extractor.extract_series_catalog(
                "https://animeyt.cc/tv/kimetsu-no-yaiba-hashira-geiko-hen/"
            )
            watch_cat = await series_extractor.extract_series_catalog(
                "https://animeyt.cc/60172/anime/kimetsu-no-yaiba-hashira-geiko-hen-capitulo-1-esp/"
            )

        assert tv_cat is not None
        self.assertEqual(tv_cat.total_episodes, 2)
        self.assertIsNone(watch_cat)

    async def test_uploader_animeyt_preserves_sniffer_referer_and_streams_direct_mp4(self) -> None:
        # 1) Direct MP4 player streams via HTTP without calling yt-dlp or Playwright
        direct_post = animeyt.AnimeYTPost(
            post_id="501",
            title="Direct MP4 Ep 1",
            slug="direct-mp4-ep-1",
            url="https://animeyt.cc/501/anime/direct-mp4-ep-1/",
            player_sources=[
                animeyt.AnimeYTPlayerSource(
                    url="https://archive.org/download/show/ep1.mp4",
                    quality="720p",
                    height=720,
                    label="Omega",
                    is_direct=True,
                )
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)

            async def fake_stream(direct_u, out_p, hdrs, cancel_ev, size_b, on_prog):
                out_p.write_bytes(b"directmp4")
                return out_p

            with (
                patch.object(uploader, "fetch_animeyt_post", AsyncMock(return_value=direct_post)),
                patch.object(uploader, "ensure_ytdlp", return_value=Path("/usr/bin/yt-dlp")),
                patch.object(uploader, "_run_ytdlp_download") as mock_ytdlp,
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=fake_stream),
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            ):
                out_f = await uploader.download_from_url(
                    direct_post.url,
                    dest,
                    dest / "bin",
                    asyncio.Event(),
                )
            self.assertTrue(out_f.is_file())
            self.assertEqual(out_f.name, "Direct MP4 Ep 1.mp4")
            mock_ytdlp.assert_not_called()

        # 2) Sniffer preserves iframe inner Referer instead of overwriting with animeyt.cc
        sniff_post = animeyt.AnimeYTPost(
            post_id="502",
            title="Sniff Referer Ep 2",
            slug="sniff-referer-ep-2",
            url="https://animeyt.cc/502/anime/sniff-referer-ep-2/",
            player_sources=[
                animeyt.AnimeYTPlayerSource(
                    url="https://byse.example/e/xyz999",
                    quality="1080p",
                    height=1080,
                    label="Byse",
                )
            ],
        )
        seen_hdrs: list[dict[str, str]] = []
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            inner_sniff = WebSniffResult(
                page_url="https://byse.example/e/xyz999",
                title="Byse Stream",
                media_urls=["https://cdn.byse.example/master.m3u8"],
                headers={"Referer": "https://byse.example/e/xyz999", "Origin": "https://byse.example"},
            )

            async def fake_ff(stream_url, out_path, headers, cancel_event):
                seen_hdrs.append(dict(headers))
                out_path.write_bytes(b"hlsbytes")
                return out_path

            with (
                patch.object(uploader, "fetch_animeyt_post", AsyncMock(return_value=sniff_post)),
                patch.object(uploader, "ensure_ytdlp", return_value=None),
                patch.object(uploader, "sniff_web_media", AsyncMock(return_value=inner_sniff)),
                patch.object(uploader, "_resolve_hls_variant_for_height", AsyncMock(side_effect=lambda u, h, m: u)),
                patch.object(uploader, "_ffmpeg_stream_copy_download", side_effect=fake_ff),
                patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            ):
                out_f2 = await uploader.download_from_url(
                    sniff_post.url,
                    dest,
                    dest / "bin",
                    asyncio.Event(),
                )
            self.assertTrue(out_f2.is_file())
            self.assertEqual(seen_hdrs[0].get("Referer"), "https://byse.example/e/xyz999")

    async def test_post_update_announces_summary_to_results_channel(self) -> None:
        from core import git_updater
        from core.self_healer import SelfHealingSupervisor

        summary = git_updater.summarize_update_changes(
            commit_subjects=["Arregla descargas AnimeYT y subida rápida a Telegram"],
            changed_files=["core/animeyt.py", "core/uploader.py"],
        )
        self.assertTrue(summary)
        formatted = git_updater.format_update_channel_announcement(summary)
        self.assertIn("Actualización del bot", formatted)

        sent_messages: list[tuple[int, str]] = []

        class _FakeDB:
            def __init__(self) -> None:
                self.settings = {
                    "pending_post_update_audit": "1",
                    "pending_update_channel_notice": "• Mejora en descargas y subidas de AnimeYT",
                    "last_announced_git_sha": "",
                }

            async def get_setting(self, key: str, default: str = "") -> str:
                return self.settings.get(key, default)

            async def set_setting(self, key: str, val: str) -> None:
                self.settings[key] = val

            async def get_effective_output_channel(self, *_args):
                return (-1001234567890, "Canal Resultados")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = SimpleNamespace(data_dir=Path(tmp), base_dir=Path(tmp), owner_id=999)
            db = _FakeDB()
            sup = SelfHealingSupervisor(
                client=SimpleNamespace(),
                config=cfg,
                db=db,
                queue_mgr=SimpleNamespace(),
                direct_store=SimpleNamespace(),
                user_session=SimpleNamespace(),
            )
            auditor = SimpleNamespace(
                run_full_audit=AsyncMock(
                    return_value=SimpleNamespace(overall_ok=True, ok_count=5, warn_count=0, results=[])
                )
            )

            async def fake_send(_cli, chat_id, text, **_kw):
                sent_messages.append((int(chat_id), text))

            with (
                patch("core.self_healer.asyncio.sleep", AsyncMock()),
                patch("core.self_healer.safe_send_message", side_effect=fake_send),
                patch("core.git_updater.get_current_git_sha", AsyncMock(return_value="abc123")),
                patch("core.module_auditor.format_audit_report", return_value="AUDIT OK"),
            ):
                await sup.handle_startup_notices(auditor)

        channel_msgs = [t for cid, t in sent_messages if cid == -1001234567890]
        self.assertEqual(len(channel_msgs), 1)
        self.assertIn("Mejora en descargas y subidas de AnimeYT", channel_msgs[0])
        self.assertEqual(db.settings["pending_post_update_audit"], "")
        self.assertEqual(db.settings["pending_update_channel_notice"], "")

    async def test_git_updater_hardened_origin_branch_and_reset_error_check(self) -> None:
        from core import git_updater

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            (repo_dir / ".git").mkdir()
            (repo_dir / "bot.py").write_text("# v1", encoding="utf-8")
            (repo_dir / "core").mkdir()
            (repo_dir / "handlers").mkdir()

            seen_cmds: list[tuple[str, ...]] = []

            async def fake_git(_cwd: Path, *args: str) -> tuple[int, str, str]:
                seen_cmds.append(args)
                cmd = " ".join(args)
                if cmd.startswith("remote set-url"):
                    return 0, "", ""
                if cmd == "rev-parse HEAD":
                    return 0, "1111111111111111111111111111111111111111", ""
                if cmd == "ls-remote --symref origin HEAD":
                    return 0, "ref: refs/heads/prod-sync\tHEAD\n2222222222222222222222222222222222222222\tHEAD", ""
                if cmd.startswith("fetch --depth 1 origin "):
                    return (0, "", "") if args[-1] == "prod-sync" else (1, "", "no ref")
                if cmd == "rev-parse FETCH_HEAD":
                    return 0, "2222222222222222222222222222222222222222", ""
                if cmd.startswith("checkout -B") or cmd.startswith("reset --hard"):
                    return 1, "", "permission denied"
                return 0, "", ""

            env_patch = {
                "GIT_ADDRESS": "https://git.example.com/user/my-bot-repo",
                "BRANCH": "",
                "GIT_BRANCH": "",
                "ACCESS_TOKEN": "",
            }
            with (
                patch.dict("os.environ", env_patch, clear=False),
                patch.object(git_updater.shutil, "which", return_value="/usr/bin/git"),
                patch.object(git_updater, "_run_git", side_effect=fake_git),
            ):
                ok, msg, changed, _ = await git_updater.pull_from_github_detailed(
                    repo_dir, app_dir=repo_dir
                )

            self.assertFalse(ok)
            self.assertFalse(changed)
            self.assertIn("permission denied", msg)
            self.assertIn(("remote", "set-url", "origin", "https://git.example.com/user/my-bot-repo"), seen_cmds)
            self.assertIn(("fetch", "--depth", "1", "origin", "prod-sync"), seen_cmds)


if __name__ == "__main__":
    unittest.main()
