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

from config import BotConfig  # noqa: E402
from core import live_monitor, mega_mkv, queue_manager, series_extractor, ui_helpers, unified_search, uploader  # noqa: E402
from core.compucalitv import CompucaliDownloadSource  # noqa: E402
from core.database import WatchedChannelRecord, make_canonical_item_key  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from handlers.user_handlers import register_user_handlers  # noqa: E402
from sites.mega_mkv import MegaMkvHandler  # noqa: E402


_MOVIE_POST_HTML = """
<article class="tmdb-release-card">
  <div class="tmdb-meta-item"><strong>Título Latino:</strong> Una Vida Magnífica</div>
  <div class="tmdb-meta-item"><strong>Título Original:</strong> A Big Bold Beautiful Journey</div>
  <div class="tmdb-meta-item"><strong>Año:</strong> 2025</div>
  <div class="tmdb-meta-item"><strong>Duración:</strong> 109 min</div>
  <div class="tmdb-meta-item"><strong>Género:</strong> Drama, Romance, Fantasía</div>
  <div class="tmdb-synopsis-box">Sarah y David emprenden un viaje extraordinario a través de sus recuerdos.</div>
  <div class="tmdb-password-tag"><strong>Contraseña:</strong> Www.Mega-Mkv.com</div>
  <section class="tmdb-download-block">
    <h3 class="tmdb-block-title">MKV 720p Castellano</h3>
    <div class="tmdb-audio-list">Audio: Español Castellano</div>
    <div class="tmdb-specs-line">Tamaño: 1.4 GB · Resolución: 1280x720</div>
    <div class="tmdb-servers-tag">Servidores: Mediafire, Mega</div>
    <a class="myButton" href="https://pastesmkv.xyz/?v=cast720">DESCARGAR 720p</a>
  </section>
  <section class="tmdb-download-block">
    <h3 class="tmdb-block-title">MKV 1080p Latino-Dual</h3>
    <div class="tmdb-audio-list">Audio: Español Latino | Inglés</div>
    <div class="tmdb-specs-line">Tamaño: 3.2 GB · Resolución: 1920x1080</div>
    <div class="tmdb-servers-tag">Servidores: Pixeldrain, Mediafire, GoFile</div>
    <a class="myButton" href="https://pastesmkv.xyz/?v=lat1080">DESCARGAR 1080p</a>
  </section>
  <section class="tmdb-download-block">
    <h3 class="tmdb-block-title">MKV 2160p 4K Latino-Dual</h3>
    <div class="tmdb-audio-list">Audio: Español Latino | Inglés</div>
    <div class="tmdb-specs-line">Tamaño: 8.5 GB · Resolución: 3840x2160</div>
    <div class="tmdb-servers-tag">Servidores: Mediafire</div>
    <a class="myButton" href="https://pastesmkv.xyz/?v=lat2160">DESCARGAR 4K</a>
  </section>
</article>
"""

_PASTE_MOVIE_1080_HTML = """
<html><head><title>Una Vida Magnifica 1080p - Paste mega-mkv.com</title></head>
<body>
  <div class="tmdb-password-tag"><strong>Contraseña:</strong> Www.Mega-Mkv.com</div>
  <div id="tab_content_1">
    <div class="content-wrapper">
      <a href="https://pastesmkv.xyz/fs/aaa111">1Fichier</a>
      <a href="https://pastesmkv.xyz/fs/bbb222">Mediafire.com</a>
      <a href="https://pastesmkv.xyz/fs/ccc333">Pixeldrain.com</a>
    </div>
  </div>
  <div id="tab_content_2">
    <a href="https://t.me/megamkv_canal">Ver en Telegram</a>
  </div>
</body></html>
"""

_PASTE_SERIES_HTML = """
<html><head><title>Fallout Temporada 1 1080p Latino Dual - Paste mega-mkv.com</title></head>
<body>
  <div id="tab_content_1">
    <ol class="count">
      <li data-count="Capitulo 01"><a href="https://pastesmkv.xyz/fs/ep1mf">Mediafire.com</a></li>
      <li data-count="Capitulo 02"><a href="https://pastesmkv.xyz/fs/ep2mf">Mediafire.com</a></li>
    </ol>
    <ol class="count">
      <li data-count="Capitulo 01"><a href="https://pastesmkv.xyz/fs/ep1pd">Pixeldrain.com</a></li>
      <li data-count="Capitulo 02"><a href="https://pastesmkv.xyz/fs/ep2pd">Pixeldrain.com</a></li>
    </ol>
  </div>
  <div id="tab_content_2">
    <a href="https://t.me/megamkv_online">Telegram Online</a>
  </div>
</body></html>
"""

_FS_HTML_TEMPLATE = """
<script>
  const cachedUrl = "";
  const apiUrl = "https://shrinkearn.com/api?api=xyz123&url={encoded}";
  const fallbackUrl = "https://shrinkearn.com/st?api=xyz123&url={encoded}";
</script>
"""


class MegaMkvIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        mega_mkv.clear_mega_mkv_cache()

    def tearDown(self) -> None:
        mega_mkv.clear_mega_mkv_cache()

    def test_url_detection_episode_params_and_dedup_keys(self) -> None:
        self.assertTrue(mega_mkv.is_mega_mkv_url("https://mega-mkv.com/una-vida-magnifica-2025-mkv-1080p-latino-dual/"))
        self.assertTrue(mega_mkv.is_mega_mkv_url("https://pastesmkv.xyz/?v=xyz123"))
        self.assertFalse(mega_mkv.is_mega_mkv_url("https://compucalitv.tv/movies/test/"))

        self.assertEqual(mega_mkv.parse_mega_mkv_catalog_route("https://mega-mkv.com/"), "estrenos")
        self.assertEqual(mega_mkv.parse_mega_mkv_catalog_route("https://mega-mkv.com/category/series-mkv/"), "tvshows")
        self.assertEqual(mega_mkv.parse_mega_mkv_catalog_route("https://mega-mkv.com/category/anime/"), "animes")
        self.assertIsNone(mega_mkv.parse_mega_mkv_catalog_route("https://mega-mkv.com/una-vida-magnifica-2025-mkv-1080p-latino-dual/"))

        base = "https://mega-mkv.com/fallout-temporada-1-mkv-1080p/"
        self.assertTrue(mega_mkv.is_mega_mkv_series_url(base))
        ep1 = mega_mkv.build_mega_mkv_episode_url(base, 1, 1)
        ep2 = mega_mkv.build_mega_mkv_episode_url(base, 1, 2)
        self.assertFalse(mega_mkv.is_mega_mkv_series_url(ep1))
        self.assertEqual(mega_mkv.parse_mega_mkv_episode_param(ep2), (1, 2))
        self.assertNotEqual(make_canonical_item_key(ep1), make_canonical_item_key(ep2))

    def test_paste_html_and_fs_js_unwrapper(self) -> None:
        parsed_mov = mega_mkv.parse_pastesmkv_html(_PASTE_MOVIE_1080_HTML, "https://pastesmkv.xyz/?v=lat1080")
        self.assertEqual(parsed_mov.passwords, ["Www.Mega-Mkv.com"])
        self.assertEqual(len(parsed_mov.movie_links), 3)
        self.assertTrue(all("t.me/" not in u for _, u in parsed_mov.movie_links))

        parsed_ser = mega_mkv.parse_pastesmkv_html(_PASTE_SERIES_HTML, "https://pastesmkv.xyz/?v=ser1")
        self.assertEqual(len(parsed_ser.episodes), 4)
        self.assertEqual([(e.season, e.episode, e.provider) for e in parsed_ser.episodes], [
            (1, 1, "mediafire"),
            (1, 2, "mediafire"),
            (1, 1, "pixeldrain"),
            (1, 2, "pixeldrain"),
        ])

        fs_html = _FS_HTML_TEMPLATE.format(encoded="https%3A%2F%2Fpixeldrain.com%2Fu%2Fabc987")
        self.assertEqual(mega_mkv.extract_direct_url_from_fs_html(fs_html), "https://pixeldrain.com/u/abc987")

    async def test_fetch_movie_post_language_quality_priority_and_ranking(self) -> None:
        wp_payload = [
            {
                "id": 7711,
                "slug": "una-vida-magnifica-2025-mkv-1080p-latino-dual",
                "link": "https://mega-mkv.com/una-vida-magnifica-2025-mkv-1080p-latino-dual/",
                "date": "2025-11-10T10:00:00",
                "title": {"rendered": "Una Vida Magnífica (2025) MKV 1080p Latino-Dual"},
                "content": {"rendered": _MOVIE_POST_HTML},
                "categories": [30, 102028],
                "yoast_head_json": {"og_image": [{"url": "https://img.example/magnifica.jpg"}]},
            }
        ]
        fs_targets = {
            "https://pastesmkv.xyz/fs/aaa111": "https%3A%2F%2F1fichier.com%2F%3Ffile1",
            "https://pastesmkv.xyz/fs/bbb222": "https%3A%2F%2Fwww.mediafire.com%2Ffile%2Fmf1080%2Fvid.part1.rar%2Ffile",
            "https://pastesmkv.xyz/fs/ccc333": "https%3A%2F%2Fpixeldrain.com%2Fu%2Fpd1080",
            "https://pastesmkv.xyz/fs/cast1": "https%3A%2F%2Fwww.mediafire.com%2Ffile%2Fmf720%2Fvid.mkv%2Ffile",
            "https://pastesmkv.xyz/fs/uhd1": "https%3A%2F%2Fwww.mediafire.com%2Ffile%2Fmf4k%2Fvid4k.mkv%2Ffile",
        }

        async def _fake_fetch_meta(url: str, *, referer: str = "", allow_redirects: bool = True):
            if "pastesmkv.xyz/?v=lat1080" in url:
                return 200, url, _PASTE_MOVIE_1080_HTML, {}
            if "pastesmkv.xyz/?v=cast720" in url:
                return 200, url, '<a href="https://pastesmkv.xyz/fs/cast1">Mediafire</a>', {}
            if "pastesmkv.xyz/?v=lat2160" in url:
                return 200, url, '<a href="https://pastesmkv.xyz/fs/uhd1">Mediafire</a>', {}
            if url in fs_targets:
                return 200, url, _FS_HTML_TEMPLATE.format(encoded=fs_targets[url]), {}
            return 404, url, "", {}

        with (
            patch.object(mega_mkv, "_fetch_wp_json", AsyncMock(return_value=wp_payload)),
            patch.object(mega_mkv, "_fetch_text_with_meta", side_effect=_fake_fetch_meta),
        ):
            post = await mega_mkv.fetch_mega_mkv_post(
                "https://mega-mkv.com/una-vida-magnifica-2025-mkv-1080p-latino-dual/"
            )

        self.assertIsNotNone(post)
        assert post is not None
        self.assertEqual(post.year, "2025")
        self.assertIn("Www.Mega-Mkv.com", post.passwords)
        self.assertEqual(post.poster_url, "https://img.example/magnifica.jpg")

        # Si el usuario elige 1080p, debe respetar 1080p primero y elegir Pixeldrain antes que Mediafire y 1Fichier
        _, hosts_1080, _ = mega_mkv.rank_mega_mkv_sources(post, max_height=1080)
        self.assertEqual(hosts_1080[0], "https://pixeldrain.com/u/pd1080")
        self.assertEqual(hosts_1080[1], "https://www.mediafire.com/file/mf1080/vid.part1.rar/file")
        self.assertTrue(hosts_1080.index("https://www.mediafire.com/file/mf1080/vid.part1.rar/file") < hosts_1080.index("https://1fichier.com/?file1"))

        # Prioridad Latino/Dual > Castellano incluso dentro de un score directo
        self.assertGreater(
            mega_mkv.score_mega_mkv_language_and_format("MKV 1080p Español Latino Dual"),
            mega_mkv.score_mega_mkv_language_and_format("MKV 1080p Español Castellano"),
        )

    async def test_turnstile_and_vip_protection_detection(self) -> None:
        protected_html = """
        <article class="tmdb-release-card">
          <div class="tmdb-password-tag"><strong>Contraseña:</strong> Www.Mega-Mkv.com</div>
          <section class="tmdb-download-block">
            <h3 class="tmdb-block-title">MKV 1080p Latino-Dual</h3>
            <div class="tmdb-audio-list">Audio: Español Latino | Inglés</div>
            <div class="tmdb-specs-line">Tamaño: 3.1 GB · Resolución: 1920x1080</div>
            <a class="myButton" href="https://xl.gl/mdYMAE">OPCIÓN 1 ENLACES GRATIS</a>
            <a class="myButton" href="https://www.vip-mkv.com/?v=secret">OPCIÓN 2 VIP</a>
          </section>
        </article>
        """
        wp_payload = [
            {
                "id": 9901,
                "slug": "una-vida-magnifica-2025-mkv-1080p-latino-dual",
                "link": "https://mega-mkv.com/una-vida-magnifica-2025-mkv-1080p-latino-dual/",
                "title": {"rendered": "Una Vida Magnífica (2025) MKV 1080p Latino-Dual"},
                "content": {"rendered": protected_html},
                "categories": [30],
            }
        ]

        async def _fake_gate(url: str, *, referer: str = "", allow_redirects: bool = True):
            return 200, "https://g.xl.gl/?t=abc", '<div class="cf-turnstile"></div>', {}

        with (
            patch.object(mega_mkv, "_fetch_wp_json", AsyncMock(return_value=wp_payload)),
            patch.object(mega_mkv, "_fetch_text_with_meta", side_effect=_fake_gate),
        ):
            post = await mega_mkv.fetch_mega_mkv_post(
                "https://mega-mkv.com/una-vida-magnifica-2025-mkv-1080p-latino-dual/"
            )
            self.assertIsNotNone(post)
            assert post is not None
            self.assertTrue(post.turnstile_only)
            self.assertIn("Turnstile", post.protected_notice)

            with self.assertRaises(ValueError) as ctx_err:
                await uploader.probe_url_info(post.url, BOT_ROOT / "bin")
            self.assertIn("Turnstile", str(ctx_err.exception))

    async def test_series_catalog_episode_resolution_and_live_monitor_seguir(self) -> None:
        series_html = """
        <article class="tmdb-release-card">
          <div class="tmdb-password-tag"><strong>Contraseña:</strong> Www.Mega-Mkv.com</div>
          <section class="tmdb-download-block">
            <h3 class="tmdb-block-title">Temporada 1 - 1080p Latino-Dual</h3>
            <div class="tmdb-audio-list">Audio: Español Latino | Inglés</div>
            <div class="tmdb-specs-line">Tamaño: 1.5 GB · Resolución: 1920x1080</div>
            <a class="myButton" href="https://pastesmkv.xyz/?v=ser1">VER ENLACES</a>
          </section>
        </article>
        """
        wp_payload = [
            {
                "id": 5510,
                "slug": "fallout-temporada-1-mkv-1080p-latino",
                "link": "https://mega-mkv.com/fallout-temporada-1-mkv-1080p-latino/",
                "title": {"rendered": "Fallout Temporada 1 (2024) MKV 1080p Latino Dual"},
                "content": {"rendered": series_html},
                "categories": [55, 30],
            }
        ]

        async def _fake_fetch(url: str, *, referer: str = "", allow_redirects: bool = True):
            if "pastesmkv.xyz/?v=ser1" in url:
                return 200, url, _PASTE_SERIES_HTML, {}
            if "pastesmkv.xyz/fs/ep2pd" in url:
                return 200, url, _FS_HTML_TEMPLATE.format(encoded="https%3A%2F%2Fpixeldrain.com%2Fu%2Fep2"), {}
            if "pastesmkv.xyz/fs/ep2mf" in url:
                return 200, url, _FS_HTML_TEMPLATE.format(encoded="https%3A%2F%2Fwww.mediafire.com%2Ffile%2Fep2%2Fep2.rar%2Ffile"), {}
            return 404, url, "", {}

        with (
            patch.object(mega_mkv, "_fetch_wp_json", AsyncMock(return_value=wp_payload)),
            patch.object(mega_mkv, "_fetch_text_with_meta", side_effect=_fake_fetch),
        ):
            catalog = await series_extractor.extract_series_catalog(
                "https://mega-mkv.com/fallout-temporada-1-mkv-1080p-latino/",
                bin_dir=BOT_ROOT / "bin",
            )
            self.assertIsNotNone(catalog)
            assert catalog is not None
            self.assertEqual(catalog.total_episodes, 2)
            ep2_url = catalog.seasons[0].episodes[1].url
            self.assertIn("mmkv_ep=T01E02", ep2_url)

            ep2_post = await mega_mkv.fetch_mega_mkv_post(ep2_url)
            self.assertIsNotNone(ep2_post)
            assert ep2_post is not None
            self.assertEqual(ep2_post.post_type, "episodes")
            self.assertEqual(len(ep2_post.downloads), 2)

            # Verificar LiveChannelMonitor (/seguir)
            self.assertTrue(live_monitor.is_series_watch_url("https://mega-mkv.com/fallout-temporada-1-mkv-1080p-latino/"))
            enqueued_jobs = []
            fake_db = SimpleNamespace(
                is_item_processed=AsyncMock(return_value=None),
                get_user=AsyncMock(return_value=None),
                get_default_options=AsyncMock(return_value={}),
                update_channel_check_state=AsyncMock(),
            )
            fake_qm = SimpleNamespace(
                has_active_dedup_key=lambda k: False,
                enqueue=AsyncMock(side_effect=lambda j: enqueued_jobs.append(j) or len(enqueued_jobs)),
            )
            mon = live_monitor.LiveChannelMonitor(
                SimpleNamespace(send_message=AsyncMock()),
                BotConfig(api_id=1, api_hash="x", bot_token="y", owner_id=1, bin_dir=BOT_ROOT / "bin"),
                fake_db,
                fake_qm,
            )
            ch_rec = WatchedChannelRecord(
                id=12,
                user_id=99,
                chat_id=99,
                channel_url="https://mega-mkv.com/fallout-temporada-1-mkv-1080p-latino/",
                channel_name="Fallout",
                post_action="raw",
                max_height=1080,
                enabled=True,
                last_live_id="T01E01",
                last_checked_at=0,
                created_at=0,
                watch_kind="series",
                last_episode_num=10001,  # T01E01 ya entregado -> debe detectar T01E02
            )
            ok, _msg = await mon._check_single_series(ch_rec)
            self.assertTrue(ok)
            self.assertEqual(len(enqueued_jobs), 1)
            self.assertEqual(enqueued_jobs[0].source_url, ep2_url)
            self.assertEqual(enqueued_jobs[0].media_meta["source_site"], "mega_mkv")

    async def test_uploader_download_respects_quality_and_auto_extracts_multipart_rar_with_password(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest_dir = Path(tmp) / "work"
            dest_dir.mkdir(parents=True, exist_ok=True)
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)

            post = mega_mkv.MegaMkvPost(
                post_id=8801,
                title="Película Prueba (2025) MKV Latino Dual",
                original_title="Test Movie",
                slug="pelicula-prueba-2025",
                post_type="movies",
                url="https://mega-mkv.com/pelicula-prueba-2025/",
                passwords=["Www.Mega-Mkv.com"],
                downloads=[
                    CompucaliDownloadSource(
                        url="https://www.mediafire.com/file/p720/movie720.mkv/file",
                        quality="720p",
                        height=720,
                        provider="mediafire",
                        lang="Español Castellano",
                    ),
                    CompucaliDownloadSource(
                        url="https://www.mediafire.com/file/p1/movie1080.part1.rar/file",
                        quality="1080p Latino Dual",
                        height=1080,
                        provider="mediafire",
                        lang="Español Latino, Inglés",
                    ),
                    CompucaliDownloadSource(
                        url="https://www.mediafire.com/file/p2/movie1080.part2.rar/file",
                        quality="1080p Latino Dual",
                        height=1080,
                        provider="mediafire",
                        lang="Español Latino, Inglés",
                    ),
                ],
            )
            dl_calls: list[str] = []
            used_passwords: list[str | None] = []

            async def _fake_resolve_host(u: str):
                return SimpleNamespace(
                    direct_url=u,
                    headers={},
                    cookies=[],
                    filename=Path(u.rsplit("/file", 1)[0]).name,
                    size_bytes=64,
                )

            async def _fake_stream_dl(
                u: str,
                out_path: Path,
                headers: dict[str, str],
                cancel_event,
                expected_size: int = 0,
                on_progress=None,
                allow_multirange: bool = True,
            ):
                dl_calls.append(u)
                out_path.write_bytes(b"Rar!\x1a\x07\x00partdata")
                return out_path

            async def _fake_probe_arc(arc_p: Path, _bin: Path, password=None):
                return SimpleNamespace(status="needs_password", detail="encrypted headers")

            async def _fake_extract_arc(arc_p: Path, ext_dir: Path, _bin: Path, password=None):
                used_passwords.append(password)
                if password != "Www.Mega-Mkv.com":
                    raise RuntimeError("Wrong password")
                out_mkv = ext_dir / "Pelicula.Prueba.1080p.Latino.mkv"
                out_mkv.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 1024)
                return [out_mkv]

            with (
                patch.object(uploader, "fetch_mega_mkv_post", AsyncMock(return_value=post)),
                patch.object(uploader, "resolve_host_link", side_effect=_fake_resolve_host),
                patch.object(uploader, "_head_direct_url", AsyncMock(return_value=(False, 64, ""))),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream_dl),
                patch.object(uploader, "probe_archive_status", side_effect=_fake_probe_arc),
                patch.object(uploader, "extract_archive", side_effect=_fake_extract_arc),
                patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
            ):
                out_path = await uploader.download_from_url(
                    post.url,
                    dest_dir,
                    bin_dir,
                    asyncio.Event(),
                    max_height=1080,
                    strict_resolution=True,
                )

            self.assertTrue(out_path.exists())
            self.assertEqual(len(dl_calls), 2)
            self.assertTrue(all("movie1080.part" in u for u in dl_calls))
            self.assertNotIn("https://www.mediafire.com/file/p720/movie720.mkv/file", dl_calls)
            self.assertIn("Www.Mega-Mkv.com", used_passwords)

    async def test_unified_search_keyboards_handler_and_queue_retry(self) -> None:
        mmkv_res = [
            mega_mkv.MegaMkvSearchResult(
                post_id=301,
                title="Una Vida Magnífica (2025) MKV 1080p Latino Dual",
                original_title="A Big Bold Beautiful Journey",
                slug="una-vida-magnifica-2025",
                post_type="movies",
                url="https://mega-mkv.com/una-vida-magnifica-2025-mkv-1080p-latino-dual/",
                year="2025",
                poster_url="https://img.example/mmkv.jpg",
                languages=["Español Latino", "Dual"],
                language_score=55,
            )
        ]
        with (
            patch.object(unified_search, "search_compucalitv", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_mega_mkv", AsyncMock(return_value=mmkv_res)),
            patch.object(unified_search, "search_animeyt", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_animeflv", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_donghuas", AsyncMock(return_value=[])),
        ):
            items = await unified_search.search_unified("Una Vida Magnífica", source="all", limit=10)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source_site, "mega_mkv")
        self.assertEqual(items[0].site_badge, "🎞️")
        self.assertEqual(items[0].item_id, "mm_301")

        kb_uni = ui_helpers.build_unified_search_keyboard("s1", items, active_source="all")
        cbs_uni = [b.callback_data for row in kb_uni.inline_keyboard for b in row]
        self.assertIn("uni:flt:s1:mega_mkv", cbs_uni)
        self.assertIn("uni:pick:s1:mm_301", cbs_uni)

        kb_cat = ui_helpers.build_compucali_catalog_keyboard(
            "cat1",
            mmkv_res,
            "estrenos",
            active_site="mega_mkv",
        )
        cbs_cat = [b.callback_data for row in kb_cat.inline_keyboard for b in row]
        self.assertIn("est:src:cat1:mega_mkv", cbs_cat)
        self.assertIn("est:src:cat1:compucalitv", cbs_cat)
        self.assertFalse(any((c or "").startswith("rnk:") for c in cbs_cat))

        handler = MegaMkvHandler()
        self.assertTrue(handler.matches("https://mega-mkv.com/test/"))
        self.assertTrue(handler.matches("https://pastesmkv.xyz/?v=abc"))
        self.assertFalse(handler.matches("https://compucalitv.tv/movies/test/"))
        self.assertTrue(handler.supports_search)
        self.assertFalse(handler.handles_download)

        # Verificar retry candidates de QueueManager para Mega-MKV
        mmkv_post = mega_mkv.MegaMkvPost(
            post_id=8802,
            title="Test Retry",
            original_title="",
            slug="test-retry",
            post_type="movies",
            url="https://mega-mkv.com/test-retry/",
            downloads=[
                CompucaliDownloadSource(url="https://pixeldrain.com/u/bad1", quality="1080p", provider="pixeldrain", height=1080),
                CompucaliDownloadSource(url="https://www.mediafire.com/file/good2/test.mkv/file", quality="1080p", provider="mediafire", height=1080),
            ],
        )
        self.assertTrue(queue_manager.is_mega_mkv_url(mmkv_post.url))
        remaining = queue_manager.list_mega_mkv_server_candidates(
            mmkv_post,
            max_height=1080,
            exclude_urls={"https://pixeldrain.com/u/bad1"},
        )
        self.assertEqual([c.url for c in remaining], ["https://www.mediafire.com/file/good2/test.mkv/file"])

    async def test_user_handlers_estrenos_mega_and_switch(self) -> None:
        handlers_map: dict[str, object] = {}

        class _RegApp:
            def on_message(self, *args, **kwargs):
                def _dec(fn):
                    handlers_map[fn.__name__] = fn
                    return fn
                return _dec

            def on_callback_query(self, *args, **kwargs):
                def _dec(fn):
                    handlers_map[fn.__name__] = fn
                    return fn
                return _dec

        fake_app = _RegApp()
        fake_db = SimpleNamespace(is_authorized=AsyncMock(return_value=True))
        fake_qm = SimpleNamespace()
        cfg = BotConfig(api_id=1, api_hash="x", bot_token="y", owner_id=42, bin_dir=BOT_ROOT / "bin")
        register_user_handlers(fake_app, cfg, fake_db, fake_qm, SimpleNamespace())

        sent_texts: list[tuple[str, object]] = []

        class _SentMsg:
            def __init__(self) -> None:
                self.photo = None
                self.caption = None

            async def edit_text(self, text, **kwargs):
                sent_texts.append((text, kwargs.get("reply_markup")))

            async def delete(self):
                return None

        async def _reply_text(text, **kwargs):
            sent_texts.append((text, kwargs.get("reply_markup")))
            return _SentMsg()

        msg = SimpleNamespace(
            text="/estrenos mega",
            from_user=SimpleNamespace(id=42, first_name="Tester", username="tester"),
            chat=SimpleNamespace(id=42),
            reply_text=_reply_text,
        )
        sample_cat = [
            mega_mkv.CompucaliCatalogItem(
                post_id=1,
                title="Película Estreno MKV (2025) Latino Dual",
                original_title="",
                slug="pelicula-estreno",
                post_type="movies",
                url="https://mega-mkv.com/pelicula-estreno/",
                year="2025",
            )
        ]
        with patch("handlers.user_handlers.fetch_mega_mkv_estrenos", AsyncMock(return_value=sample_cat)):
            await handlers_map["cmd_estrenos"](fake_app, msg)

        self.assertTrue(any("Mega-MKV" in txt for txt, _ in sent_texts))

    async def test_observability_diagnostics_and_failure_categories(self) -> None:
        """Verifica diagnóstico estructurado por etapa, logs sin secretos y distinción explícita de fallos."""
        with tempfile.TemporaryDirectory() as tmp:
            dest_dir = Path(tmp) / "work"
            dest_dir.mkdir(parents=True, exist_ok=True)
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)

            # 1) Ficha sin HTML/JSON utilizable -> 'ficha inaccesible/no parseable' + status HTTP
            mega_mkv.clear_mega_mkv_cache()
            post_url = "https://mega-mkv.com/pelicula-inaccesible-2025/?token=SECRET123"
            with (
                patch.object(mega_mkv, "_fetch_wp_json", AsyncMock(return_value=None)),
                patch.object(
                    mega_mkv,
                    "_fetch_text_with_meta",
                    AsyncMock(return_value=(403, post_url, "Just a moment...", {})),
                ),
                self.assertLogs("hydrocompress.mega_mkv", level="WARNING") as cm_inacc,
            ):
                res_none = await mega_mkv.fetch_mega_mkv_post(post_url)
            self.assertIsNone(res_none)
            diag_1 = mega_mkv.get_last_mega_mkv_diagnostic()
            self.assertEqual(diag_1.get("category"), "ficha inaccesible/no parseable")
            self.assertEqual(diag_1.get("method"), "html_fallback")
            self.assertEqual(diag_1.get("html_status"), 403)
            joined_1 = "\n".join(cm_inacc.output)
            self.assertIn("ficha inaccesible/no parseable", joined_1)
            self.assertIn("html_status=403", joined_1)
            self.assertNotIn("SECRET123", joined_1)

            with (
                patch.object(uploader, "fetch_mega_mkv_post", AsyncMock(return_value=None)),
                patch.object(uploader, "get_last_mega_mkv_diagnostic", return_value=diag_1),
                patch.object(uploader, "ensure_ytdlp", return_value=""),
                patch.object(
                    uploader,
                    "sniff_web_media",
                    AsyncMock(return_value=SimpleNamespace(media_urls=[], embed_urls=[], headers={}, cookies=[])),
                ),
                self.assertLogs("hydrocompress.uploader", level="WARNING") as cm_up_none,
            ):
                with self.assertRaises(RuntimeError):
                    await uploader.download_from_url(post_url, dest_dir, bin_dir, asyncio.Event())
            up_none_logs = "\n".join(cm_up_none.output)
            self.assertIn("ficha inaccesible/no parseable", up_none_logs)
            self.assertNotIn("SECRET123", up_none_logs)

            # 2) Ficha sin bloques -> 'ficha sin fuentes publicadas'
            mega_mkv.clear_mega_mkv_cache()
            empty_blocks_wp = [
                {
                    "id": 9101,
                    "slug": "sin-bloques-2025",
                    "link": "https://mega-mkv.com/sin-bloques-2025/",
                    "title": {"rendered": "Película Sin Bloques (2025)"},
                    "content": {"rendered": "<article><p>Sin enlaces todavía.</p></article>"},
                    "categories": [30],
                }
            ]
            with (
                patch.object(mega_mkv, "_fetch_wp_json", AsyncMock(return_value=empty_blocks_wp)),
                self.assertLogs("hydrocompress.mega_mkv", level="WARNING") as cm_noblock,
            ):
                post_noblock = await mega_mkv.fetch_mega_mkv_post("https://mega-mkv.com/sin-bloques-2025/")
            self.assertIsNotNone(post_noblock)
            assert post_noblock is not None
            self.assertEqual(post_noblock.diagnostics.get("blocks_parsed"), 0)
            self.assertEqual(post_noblock.diagnostics.get("category"), "ficha sin fuentes publicadas")
            self.assertIn("ficha sin fuentes publicadas", "\n".join(cm_noblock.output))
            with (
                patch.object(uploader, "fetch_mega_mkv_post", AsyncMock(return_value=post_noblock)),
                patch.object(uploader, "ensure_ytdlp", return_value=""),
                self.assertLogs("hydrocompress.uploader", level="WARNING") as cm_up_noblock,
            ):
                with self.assertRaises(RuntimeError) as ctx_nb:
                    await uploader.download_from_url(post_noblock.url, dest_dir, bin_dir, asyncio.Event())
            self.assertIn("ficha sin fuentes publicadas", str(ctx_nb.exception))
            self.assertIn("ficha sin fuentes publicadas", "\n".join(cm_up_noblock.output))

            # 3) Fallo de paste (excepción devuelta por gather no silenciada) -> 'resolución de enlaces fallida'
            mega_mkv.clear_mega_mkv_cache()
            one_paste_html = (
                '<section class="tmdb-download-block">'
                '<h3 class="tmdb-block-title">MKV 1080p Latino</h3>'
                '<a href="https://pastesmkv.xyz/?v=paste_err_tok">DESCARGAR</a>'
                "</section>"
            )
            wp_paste_fail = [
                {
                    "id": 9102,
                    "slug": "fallo-paste-2025",
                    "link": "https://mega-mkv.com/fallo-paste-2025/",
                    "title": {"rendered": "Película Fallo Paste (2025)"},
                    "content": {"rendered": one_paste_html},
                    "categories": [30],
                }
            ]
            with (
                patch.object(mega_mkv, "_fetch_wp_json", AsyncMock(return_value=wp_paste_fail)),
                patch.object(mega_mkv, "fetch_pastesmkv", AsyncMock(side_effect=TimeoutError("paste timeout?secret=abc"))),
                self.assertLogs("hydrocompress.mega_mkv", level="WARNING") as cm_pfail,
            ):
                post_pfail = await mega_mkv.fetch_mega_mkv_post("https://mega-mkv.com/fallo-paste-2025/")
            self.assertIsNotNone(post_pfail)
            assert post_pfail is not None
            self.assertEqual(post_pfail.diagnostics.get("pastes_exceptions"), {"TimeoutError": 1})
            self.assertEqual(post_pfail.diagnostics.get("category"), "resolución de enlaces fallida")
            pfail_logs = "\n".join(cm_pfail.output)
            self.assertIn("TimeoutError", pfail_logs)
            self.assertIn("fetch_pastesmkv", pfail_logs)
            self.assertNotIn("paste_err_tok", pfail_logs)
            self.assertNotIn("secret=abc", pfail_logs)
            with (
                patch.object(uploader, "fetch_mega_mkv_post", AsyncMock(return_value=post_pfail)),
                patch.object(uploader, "ensure_ytdlp", return_value=""),
                self.assertLogs("hydrocompress.uploader", level="WARNING"),
            ):
                with self.assertRaises(RuntimeError) as ctx_pf:
                    await uploader.download_from_url(post_pfail.url, dest_dir, bin_dir, asyncio.Event())
            self.assertIn("resolución de enlaces fallida", str(ctx_pf.exception))

            # 4) Fallo de unwrap (/fs/) por excepción + enlace no desenvuelto -> 'resolución de enlaces fallida'
            mega_mkv.clear_mega_mkv_cache()
            wp_unwrap_fail = [
                {
                    "id": 9103,
                    "slug": "fallo-unwrap-2025",
                    "link": "https://mega-mkv.com/fallo-unwrap-2025/",
                    "title": {"rendered": "Película Fallo Unwrap (2025)"},
                    "content": {"rendered": one_paste_html},
                    "categories": [30],
                }
            ]
            parsed_two_fs = mega_mkv.ParsedPasteResult(
                paste_url="https://pastesmkv.xyz/?v=paste_err_tok",
                title="Película Fallo Unwrap",
                movie_links=[
                    ("pixeldrain", "https://pastesmkv.xyz/fs/fs_exc"),
                    ("mediafire", "https://pastesmkv.xyz/fs/fs_same"),
                ],
            )

            async def _fake_unwrap(u: str, referer: str = "") -> str:
                if "fs_exc" in u:
                    raise RuntimeError("http 502 bad gateway")
                return u

            with (
                patch.object(mega_mkv, "_fetch_wp_json", AsyncMock(return_value=wp_unwrap_fail)),
                patch.object(mega_mkv, "fetch_pastesmkv", AsyncMock(return_value=parsed_two_fs)),
                patch.object(mega_mkv, "unwrap_pastesmkv_fs_url", side_effect=_fake_unwrap),
                self.assertLogs("hydrocompress.mega_mkv", level="WARNING") as cm_ufail,
            ):
                post_ufail = await mega_mkv.fetch_mega_mkv_post("https://mega-mkv.com/fallo-unwrap-2025/")
            self.assertIsNotNone(post_ufail)
            assert post_ufail is not None
            self.assertEqual(post_ufail.diagnostics.get("unwrap_exceptions"), {"RuntimeError": 1})
            self.assertEqual(post_ufail.diagnostics.get("unwrap_unresolved"), 1)
            self.assertEqual(post_ufail.diagnostics.get("category"), "resolución de enlaces fallida")
            ufail_logs = "\n".join(cm_ufail.output)
            self.assertIn("RuntimeError", ufail_logs)
            self.assertIn("unwrap_movie", ufail_logs)

            # 5) Filtros que dejan cero candidatos -> 'fuentes descartadas por filtros' + motivo/conteos en logs
            post_with_sources = mega_mkv.MegaMkvPost(
                post_id=9104,
                title="Película Filtrada (2025)",
                original_title="",
                slug="pelicula-filtrada-2025",
                post_type="movies",
                url="https://mega-mkv.com/pelicula-filtrada-2025/",
                downloads=[
                    CompucaliDownloadSource(
                        url="https://pixeldrain.com/u/only1080",
                        quality="1080p",
                        height=1080,
                        provider="pixeldrain",
                    )
                ],
                diagnostics={"method": "wp_rest", "wp_status": 200, "blocks_parsed": 1, "paste_urls_count": 1, "unwrap_attempts": 1, "unwrap_ok": 1},
            )
            # 5a) Descarte por preferred_provider
            with (
                patch.object(uploader, "fetch_mega_mkv_post", AsyncMock(return_value=post_with_sources)),
                patch.object(uploader, "ensure_ytdlp", return_value=""),
                self.assertLogs("hydrocompress.uploader", level="WARNING") as cm_fprov,
            ):
                with self.assertRaises(RuntimeError) as ctx_fprov:
                    await uploader.download_from_url(
                        post_with_sources.url,
                        dest_dir,
                        bin_dir,
                        asyncio.Event(),
                        preferred_provider="mediafire",
                    )
            fprov_logs = "\n".join(cm_fprov.output)
            self.assertIn("fuentes descartadas por filtros", fprov_logs)
            self.assertIn("preferred_provider:mediafire", fprov_logs)
            self.assertIn("raw=1->ranked=1->excl=1->grp=1->prov=0->res=0", fprov_logs)
            self.assertIn("sin fuentes en MediaFire", str(ctx_fprov.exception))

            # 5b) Descarte por excluded_source_urls
            with (
                patch.object(uploader, "fetch_mega_mkv_post", AsyncMock(return_value=post_with_sources)),
                patch.object(uploader, "ensure_ytdlp", return_value=""),
                self.assertLogs("hydrocompress.uploader", level="WARNING") as cm_fexcl,
            ):
                with self.assertRaises(RuntimeError) as ctx_fexcl:
                    await uploader.download_from_url(
                        post_with_sources.url,
                        dest_dir,
                        bin_dir,
                        asyncio.Event(),
                        excluded_source_urls=["https://pixeldrain.com/u/only1080"],
                    )
            fexcl_logs = "\n".join(cm_fexcl.output)
            self.assertIn("fuentes descartadas por filtros", fexcl_logs)
            self.assertIn("excluded_urls", fexcl_logs)
            self.assertIn("raw=1->ranked=1->excl=0", fexcl_logs)
            self.assertIn("fuentes descartadas por filtros", str(ctx_fexcl.exception))


if __name__ == "__main__":
    unittest.main()
