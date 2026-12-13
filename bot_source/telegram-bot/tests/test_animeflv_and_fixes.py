from __future__ import annotations

import asyncio
import json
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

import importlib  # noqa: E402
import types  # noqa: E402

if "aiosqlite" not in sys.modules:
    try:
        importlib.import_module("aiosqlite")
    except ImportError:
        asql = types.ModuleType("aiosqlite")
        asql.Connection = object
        asql.Row = object
        sys.modules["aiosqlite"] = asql

_herr = sys.modules.get("hydrogram.errors")
if _herr is not None:
    for _exc_name in (
        "PasswordHashInvalid",
        "PhoneCodeExpired",
        "PhoneCodeInvalid",
        "PhoneNumberInvalid",
        "SessionPasswordNeeded",
    ):
        if not hasattr(_herr, _exc_name):
            setattr(_herr, _exc_name, type(_exc_name, (Exception,), {}))

from core import animeflv, animeyt, compucalitv, host_extractors, unified_search, uploader  # noqa: E402
from core.error_classify import HostLinkError, classify_download_error  # noqa: E402
from core.host_extractors import ExtractedHostLink  # noqa: E402
from core.live_monitor import is_series_watch_url  # noqa: E402
from core.ui_helpers import build_animeyt_search_keyboard, build_unified_search_keyboard  # noqa: E402
from sites.animeflv import AnimeFLVHandler  # noqa: E402
from sites.registry import clear_site_handlers, get_site_handler, register_site_handler  # noqa: E402


SAMPLE_ANIMEFLV_SEARCH_JSON = json.dumps(
    {
        "items": [
            {
                "id": 901,
                "title": "Tensei Kizoku, Kantei Skill de Nariagaru 3rd Season",
                "slug": "tensei-kizoku-kantei-skill-de-nariagaru-3rd-season",
                "url": "https://animeflv.at/anime/tensei-kizoku-kantei-skill-de-nariagaru-3rd-season/",
                "type": "Anime",
                "rating": "4.8",
                "year": "2026",
            }
        ]
    }
)

SAMPLE_ANIMEFLV_SEARCH_HTML = """
<main>
  <article class="Anime">
    <a href="https://animeflv.at/anime/tensei-kizoku-kantei-skill-de-nariagaru-3rd-season/">
      <img src="https://animeflv.at/wp-content/uploads/poster.jpg" alt="Tensei Kizoku">
      <span class="Type">Anime</span>
      <span class="Vts">★ 4.7</span>
    </a>
    <h3>Tensei Kizoku, Kantei Skill de Nariagaru 3rd Season</h3>
    <div class="Description">Sinopsis de prueba</div>
  </article>
</main>
"""

SAMPLE_ANIMEFLV_SERIES_HTML = """
<html><head>
<title>Ver Tensei Kizoku, Kantei Skill de Nariagaru 3rd Season Sub Español — AnimeFLV</title>
<meta property="og:image" content="https://animeflv.at/cover.jpg">
</head><body>
<h1>Tensei Kizoku, Kantei Skill de Nariagaru 3rd Season</h1>
<div class="Description">Ars Louvent regresa con nuevos retos.</div>
<nav class="Nvgnrs"><a href="/genero/fantasia">Fantasía</a><a href="/genero/accion">Acción</a></nav>
<script>
var anime_info = ["901", "Tensei Kizoku, Kantei Skill de Nariagaru 3rd Season", "tensei-kizoku-kantei-skill-de-nariagaru-3rd-season"];
var episodes = [
  [2, 2002, "https://animeflv.at/ver/tensei-kizoku-kantei-skill-de-nariagaru-3rd-season-2/", "/ep2.jpg"],
  [1, 2001, "https://animeflv.at/ver/tensei-kizoku-kantei-skill-de-nariagaru-3rd-season-1/", "/ep1.jpg"]
];
</script>
</body></html>
"""

SAMPLE_ANIMEFLV_EPISODE_HTML = """
<html><head><title>Ver Tensei Kizoku 3rd Season Episodio 1 — AnimeFLV</title></head>
<body>
<h1>Tensei Kizoku 3rd Season Episodio 1</h1>
<a href="https://animeflv.at/anime/tensei-kizoku-kantei-skill-de-nariagaru-3rd-season/">Ver anime</a>
<script>
var videos = {
  "SUB": [
    {"server": "1Fichier", "title": "1Fichier", "url": "https://1fichier.com/?excluded999"},
    {"server": "YourUpload", "title": "YourUpload", "url": "https://www.yourupload.com/embed/abc123"},
    {"server": "MEGA", "title": "MEGA", "code": "<iframe src=\\"https://mega.nz/embed/megaAAA#keyAAA\\"></iframe>"},
    {"server": "Transfer", "title": "Transfer.it", "url": "https://transfer.it/t/trAAA111"}
  ],
  "LAT": [
    {"server": "MEGA", "title": "MEGA", "url": "https://mega.nz/file/latBBB#keyBBB"}
  ]
};
</script>
<table class="Dwnl">
  <tr><td>1Fichier</td><td>HD</td><td>Sub Español</td><td><a href="https://1fichier.com/?dl1fichier">Descargar</a></td></tr>
  <tr><td>Pixeldrain</td><td>1080p</td><td>Sub Español</td><td><a href="https://pixeldrain.com/u/px777">Descargar</a></td></tr>
</table>
</body></html>
"""


class AnimeFLVAndExclusionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        animeflv.clear_animeflv_cache()

    def tearDown(self) -> None:
        animeflv.clear_animeflv_cache()
        clear_site_handlers()

    async def test_search_animeflv_json_and_html_fallback(self) -> None:
        async def _fake_get_json(url: str, **_kw: object) -> str:
            if "wp-json" in url:
                return SAMPLE_ANIMEFLV_SEARCH_JSON
            return ""

        with patch.object(animeflv, "_fetch_text_http", side_effect=_fake_get_json):
            res = await animeflv.search_animeflv("Tensei Kizoku", limit=10)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].post_id, "901")
        self.assertIn("animeflv.at/anime/", res[0].url)

        animeflv.clear_animeflv_cache()

        async def _fake_get_html(url: str, **_kw: object) -> str:
            if "wp-json" in url:
                return ""
            return SAMPLE_ANIMEFLV_SEARCH_HTML

        with patch.object(animeflv, "_fetch_text_http", side_effect=_fake_get_html):
            res_html = await animeflv.search_animeflv("Tensei Kizoku", limit=10)
        self.assertEqual(len(res_html), 1)
        self.assertIn("tensei-kizoku", res_html[0].slug)

    async def test_series_and_episode_parsing_excludes_1fichier_and_prioritizes_mega_transfer(self) -> None:
        async def _fake_fetch(url: str, **_kw: object) -> str:
            if "/anime/" in url:
                return SAMPLE_ANIMEFLV_SERIES_HTML
            return SAMPLE_ANIMEFLV_EPISODE_HTML

        with patch.object(animeflv, "_fetch_text_http", side_effect=_fake_fetch):
            series_post = await animeflv.fetch_animeflv_post(
                "https://animeflv.at/anime/tensei-kizoku-kantei-skill-de-nariagaru-3rd-season/"
            )
            ep_post = await animeflv.fetch_animeflv_post(
                "https://animeflv.at/ver/tensei-kizoku-kantei-skill-de-nariagaru-3rd-season-1/"
            )

        assert series_post is not None
        self.assertEqual(series_post.post_type, "anime")
        self.assertEqual([e.episode_number for e in series_post.episodes], [1, 2])
        self.assertIn("Fantasía", series_post.genres)
        cat = animeflv.build_animeflv_series_catalog(series_post)
        assert cat is not None
        self.assertEqual(len(cat.seasons[0].episodes), 2)
        self.assertTrue(is_series_watch_url(series_post.url))

        assert ep_post is not None
        self.assertEqual(ep_post.post_type, "ver")
        self.assertIn("tensei-kizoku-kantei-skill-de-nariagaru-3rd-season", ep_post.parent_series_url)

        embeds, direct_hosts, _ = animeflv.rank_animeflv_sources(ep_post)
        planned = animeflv.plan_animeflv_download_candidates(ep_post)
        all_urls = [*embeds, *direct_hosts, *(u for _, u in planned)]
        self.assertFalse(any("1fichier" in u.lower() for u in all_urls), "1Fichier debe quedar excluido")

        # Mega y Transfer.it deben estar por delante de otros hosts y de embeds
        planned_hosts = [u for kind, u in planned if kind == "host"]
        self.assertGreaterEqual(len(planned_hosts), 3)
        self.assertIn("mega.nz", planned_hosts[0].lower())
        self.assertIn("transfer.it", planned_hosts[1].lower())

        # SiteHandler registry check
        register_site_handler(AnimeFLVHandler())
        handler = get_site_handler(ep_post.url)
        self.assertIsNotNone(handler)
        self.assertEqual(handler.name, "animeflv")

    async def test_1fichier_excluded_across_animeyt_compucalitv_and_user_handlers(self) -> None:
        ayt_post = animeyt.AnimeYTPost(
            post_id="777",
            title="Test Anime",
            slug="test-anime",
            url="https://animeyt.cc/777/anime/test/",
            downloads=[
                animeyt.AnimeYTDownloadSource(url="https://1fichier.com/?bad", quality="1080p", provider="1fichier", height=1080),
                animeyt.AnimeYTDownloadSource(url="https://pixeldrain.com/u/good", quality="1080p", provider="pixeldrain", height=1080),
            ],
        )
        _emb, ayt_hosts, _ = animeyt.rank_animeyt_sources(ayt_post)
        self.assertEqual(ayt_hosts, ["https://pixeldrain.com/u/good"])

        ccv_post = compucalitv.CompucaliPost(
            post_id=555,
            title="Test Movie",
            original_title="Test Movie",
            slug="test-movie",
            post_type="movies",
            url="https://compucalitv.tv/test-movie/",
            downloads=[
                compucalitv.CompucaliDownloadSource(url="https://1fichier.com/?badccv", provider="1fichier", height=1080),
                compucalitv.CompucaliDownloadSource(url="https://mediafire.com/file/goodmf/movie.mp4", provider="mediafire", height=1080),
            ],
        )
        _c_emb, c_hosts, _c_mag = compucalitv.rank_compucalitv_sources(ccv_post)
        self.assertEqual(c_hosts, ["https://mediafire.com/file/goodmf/movie.mp4"])

        uh_text = (BOT_ROOT / "handlers" / "user_handlers.py").read_text(encoding="utf-8")
        prov_block_idx = uh_text.index("prov_cycle = (")
        prov_snippet = uh_text[prov_block_idx : prov_block_idx + 400]
        self.assertNotIn('"1fichier"', prov_snippet)

    async def test_unified_search_and_ui_keyboards_include_animeflv(self) -> None:
        fake_afv = [
            animeflv.AnimeFLVSearchResult(
                post_id="901",
                title="Tensei Kizoku",
                slug="tensei-kizoku",
                url="https://animeflv.at/anime/tensei-kizoku/",
                post_type="tv",
            )
        ]
        with (
            patch.object(unified_search, "search_compucalitv", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_animeyt", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_animeflv", AsyncMock(return_value=fake_afv)),
            patch.object(unified_search, "search_donghuas", AsyncMock(return_value=[])),
        ):
            items = await unified_search.search_unified("Tensei Kizoku", source="all", limit=10)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source_site, "animeflv")
        self.assertEqual(items[0].site_badge, "🍥")
        self.assertTrue(items[0].item_id.startswith("af_"))

        kb_uni = build_unified_search_keyboard(
            "s1",
            items,
            active_source="all",
            page=0,
        )
        callbacks_uni = [btn.callback_data for row in kb_uni.inline_keyboard for btn in row]
        self.assertIn("uni:flt:s1:animeflv", callbacks_uni)
        self.assertIn("uni:pick:s1:af_901", callbacks_uni)

        # Compatibility for existing AnimeYT callbacks + new source filters
        kb_anime = build_animeyt_search_keyboard(
            "s2",
            [
                SimpleNamespace(
                    post_id="901",
                    item_id="af_901",
                    source_site="animeflv",
                    site_badge="🍥",
                    title="Tensei Kizoku",
                    post_type="tv",
                    year="2026",
                )
            ],
            page=0,
            active_source="all",
            show_source_filters=True,
        )
        callbacks_anime = [btn.callback_data for row in kb_anime.inline_keyboard for btn in row]
        self.assertIn("ayt:flt:s2:animeflv", callbacks_anime)
        self.assertIn("ayt:pick:s2:af_901", callbacks_anime)


class TransferItAnd404FixesTests(unittest.IsolatedAsyncioTestCase):
    async def test_error_classification_marks_404_and_expired_transfer_as_not_found(self) -> None:
        for msg in (
            "MediaFire devolvió HTTP 404.",
            "Transfer.it: el archivo fue eliminado o expiró (HTTP 404).",
            "Transfer.it: el enlace expiró, fue eliminado o no existe (código -9).",
            "No se pudo descargar 'X': This transfer has expired",
            "archivo eliminado en el servidor",
        ):
            cat, transient = classify_download_error(msg)
            self.assertEqual(cat, "not_found", msg=f"No clasificó como not_found: {msg}")
            self.assertFalse(transient)

    async def test_transfer_it_native_api_resolution_and_expired_errors(self) -> None:
        class _FakeResp:
            def __init__(self, status: int, data: object) -> None:
                self.status = status
                self._data = data

            async def json(self, **_kw: object) -> object:
                return self._data

            async def __aenter__(self) -> _FakeResp:
                return self

            async def __aexit__(self, *_a: object) -> None:
                return None

        class _FakeSession:
            def __init__(self, responses: list[_FakeResp]) -> None:
                self._responses = responses
                self._idx = 0

            def post(self, *_a: object, **_kw: object) -> _FakeResp:
                resp = self._responses[self._idx]
                self._idx += 1
                return resp

            async def __aenter__(self) -> _FakeSession:
                return self

            async def __aexit__(self, *_a: object) -> None:
                return None

        success_sess = _FakeSession(
            [
                _FakeResp(200, [{"f": [{"t": 0, "h": "node123", "s": 12345678, "a": "", "k": ""}]}]),
                _FakeResp(200, [{"g": "https://cdn.transfer.it/dl/node123", "s": 12345678}]),
            ]
        )
        with patch.object(host_extractors.aiohttp, "ClientSession", return_value=success_sess):
            extracted = await host_extractors._extract_transfer_it("https://transfer.it/t/abcXYZ123")
        self.assertEqual(extracted.host, "transfer")
        self.assertEqual(extracted.direct_url, "https://cdn.transfer.it/dl/node123")
        self.assertEqual(extracted.size_bytes, 12345678)

        expired_sess = _FakeSession([_FakeResp(200, [-9])])
        with patch.object(host_extractors.aiohttp, "ClientSession", return_value=expired_sess):
            with self.assertRaises(HostLinkError) as ctx:
                await host_extractors._extract_transfer_it("https://transfer.it/t/expired99")
        self.assertIn("-9", str(ctx.exception))
        self.assertEqual(classify_download_error(ctx.exception), ("not_found", False))

    async def test_download_from_url_skips_broken_404_url_and_uses_next_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest_dir = Path(tmp) / "dl"
            bin_dir = Path(tmp) / "bin"
            dest_dir.mkdir()
            bin_dir.mkdir()

            post = compucalitv.CompucaliPost(
                post_id=1400940,
                title="Clayface (2026)",
                original_title="Clayface (2026)",
                slug="clayface-2026",
                post_type="movies",
                url="https://compucalitv.tv/clayface-2026/",
                downloads=[
                    compucalitv.CompucaliDownloadSource(
                        url="https://mediafire.com/file/dead404/clayface.part1.rar",
                        provider="mediafire",
                        height=1080,
                    ),
                    compucalitv.CompucaliDownloadSource(
                        url="https://mediafire.com/file/dead404/clayface.part2.rar",
                        provider="mediafire",
                        height=1080,
                    ),
                    compucalitv.CompucaliDownloadSource(
                        url="https://buzzheavier.com/alive200",
                        provider="buzzheavier",
                        height=1080,
                    ),
                ],
                player_sources=[
                    compucalitv.CompucaliPlayerSource(
                        url="https://videoapp.zip/e/movie/1400940",
                        height=1080,
                    )
                ],
            )

            called_urls: list[str] = []

            async def _fake_resolve(u: str) -> ExtractedHostLink:
                called_urls.append(u)
                if "mediafire.com" in u:
                    raise HostLinkError("MediaFire devolvió HTTP 404.")
                return ExtractedHostLink(
                    host="buzzheavier",
                    direct_url="https://dl.buzzheavier.com/alive200",
                    filename="Clayface (2026).mp4",
                )

            async def _fake_stream(
                _u: str,
                out_path: Path,
                *_a: object,
                **_kw: object,
            ) -> Path:
                out_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + (b"0" * 1024))
                return out_path

            with (
                patch.object(uploader, "is_compucalitv_url", return_value=True),
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=post)),
                patch.object(uploader, "sort_compucalitv_hosts_by_health", side_effect=lambda h, *_a, **_kw: h),
                patch.object(uploader, "ensure_ytdlp", return_value=None),
                patch.object(uploader, "resolve_host_link", side_effect=_fake_resolve),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream),
            ):
                res_file = await uploader.download_from_url(
                    post.url,
                    dest_dir=dest_dir,
                    bin_dir=bin_dir,
                    cancel_event=asyncio.Event(),
                    max_height=1080,
                )

            self.assertTrue(res_file.is_file())
            self.assertEqual(called_urls.count("https://mediafire.com/file/dead404/clayface.part1.rar"), 1)
            self.assertEqual(called_urls.count("https://mediafire.com/file/dead404/clayface.part2.rar"), 0)
            self.assertEqual(called_urls.count("https://buzzheavier.com/alive200"), 1)

    async def test_animeflv_download_from_url_skips_404_transfer_and_uses_mega(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest_dir = Path(tmp) / "dl"
            bin_dir = Path(tmp) / "bin"
            dest_dir.mkdir()
            bin_dir.mkdir()

            afv_post = animeflv.AnimeFLVPost(
                post_id="901",
                title="Tensei Kizoku E01",
                slug="tensei-kizoku-1",
                url="https://animeflv.at/ver/tensei-kizoku-1/",
                post_type="ver",
                downloads=[
                    animeflv.AnimeFLVDownloadSource(
                        url="https://1fichier.com/?never_tried",
                        provider="1fichier",
                        height=1080,
                        audio_lang="sub",
                    ),
                    animeflv.AnimeFLVDownloadSource(
                        url="https://transfer.it/t/broken404",
                        provider="transfer",
                        height=1080,
                        audio_lang="sub",
                    ),
                    animeflv.AnimeFLVDownloadSource(
                        url="https://pixeldrain.com/u/okafv",
                        provider="pixeldrain",
                        height=1080,
                        audio_lang="sub",
                    ),
                ],
            )

            resolved_targets: list[str] = []

            async def _fake_resolve(u: str) -> ExtractedHostLink:
                resolved_targets.append(u)
                if "transfer.it" in u:
                    raise HostLinkError("Transfer.it: el archivo fue eliminado o expiró (HTTP 404).")
                return ExtractedHostLink(
                    host="pixeldrain",
                    direct_url="https://pixeldrain.com/api/file/okafv",
                    filename="Tensei_Kizoku_E01.mp4",
                )

            async def _fake_stream(_u: str, out_path: Path, *_a: object, **_kw: object) -> Path:
                out_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + (b"0" * 1024))
                return out_path

            with (
                patch.object(uploader, "fetch_animeflv_post", AsyncMock(return_value=afv_post)),
                patch.object(uploader, "ensure_ytdlp", return_value=None),
                patch.object(uploader, "resolve_host_link", side_effect=_fake_resolve),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream),
            ):
                out_file = await uploader.download_from_url(
                    afv_post.url,
                    dest_dir=dest_dir,
                    bin_dir=bin_dir,
                    cancel_event=asyncio.Event(),
                )

            self.assertTrue(out_file.is_file())
            self.assertNotIn("https://1fichier.com/?never_tried", resolved_targets)
            self.assertIn("https://transfer.it/t/broken404", resolved_targets)
            self.assertIn("https://pixeldrain.com/u/okafv", resolved_targets)


if __name__ == "__main__":
    unittest.main()
