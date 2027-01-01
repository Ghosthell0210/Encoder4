"""Tests unitarios offline para sites/xiansear y extracción multi-temporada de xiansear.net."""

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

            class _StubClientSession:
                def __init__(self, *a, **kw) -> None:
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a) -> None:
                    return None

            aio.ClientSession = _StubClientSession
            sys.modules["aiohttp"] = aio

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
            sys.modules["hydrogram.errors"] = h_err

            h_types = types.ModuleType("hydrogram.types")
            h_types.InlineKeyboardButton = lambda *a, **kw: types.SimpleNamespace(
                text=a[0] if a else kw.get("text", ""), callback_data=kw.get("callback_data", "")
            )
            h_types.InlineKeyboardMarkup = lambda rows, *a, **kw: types.SimpleNamespace(inline_keyboard=rows)
            sys.modules["hydrogram.types"] = h_types


_ensure_external_stubs()

from core import series_extractor, uploader  # noqa: E402
from sites import registry as sites_registry  # noqa: E402
from sites.xiansear import XiansearHandler  # noqa: E402

EP4_22_URL = "https://www.xiansear.net/ver/donghua/i-will-eternal/temporada-4-episodio-22"
SERIE_URL = "https://www.xiansear.net/serie/i-will-eternal"

_EPISODE_HTML = r"""<!DOCTYPE html><html lang="es"><head>
<title>I Will Eternal 4 Episodio 22 Sub Español · Xiansear</title>
<script type="application/ld+json">
[{"@context":"https://schema.org","@type":"VideoObject","name":"I Will Eternal 4 Episodio 22 Sub Español","duration":"PT24M","embedUrl":"https://rumble.com/embed/v7h2fmk/"}]
</script>
</head><body>
<h1>I Will Eternal 4 Episodio 22 Sub Español</h1>
<nav>
  <a href="/ver/donghua/i-will-eternal/temporada-1-episodio-1">T1 E1</a>
  <a href="/ver/donghua/i-will-eternal/temporada-2-episodio-1">T2 E1</a>
  <a href="/ver/donghua/i-will-eternal/temporada-3-episodio-1">T3 E1</a>
  <a href="/ver/donghua/i-will-eternal/temporada-4-episodio-21">T4 E21</a>
  <a href="/ver/donghua/i-will-eternal/temporada-4-episodio-22">T4 E22</a>
</nav>
<script>self.__next_f.push([1,"5:[\"$\",\"$L48\",null,{\"sources\":[{\"id\":\"pl_wyvern\",\"label\":\"Wyvern\",\"url\":\"\",\"kind\":\"wyvern\"},{\"id\":\"pl_1776109287310_xrh6g\",\"label\":\"Celestial (Dailymotion)\",\"url\":\"https://geo.dailymotion.com/player/x1nsci.html?video=k4q03PwcaBWNAoNhyMm\",\"kind\":\"iframe\"},{\"id\":\"pl_pegasus\",\"label\":\"Pegasus\",\"url\":\"https://rumble.com/embed/v7h2fmk/\",\"kind\":\"pegasus\"},{\"id\":\"pl_1776109229953_ksedm\",\"label\":\"Phoenix (Rumble)\",\"url\":\"https://rumble.com/embed/v7h2fmk/?pub=3ukcvp\",\"kind\":\"iframe\"},{\"id\":\"pl_other\",\"label\":\"OkRu Mirror\",\"url\":\"https://ok.ru/videoembed/99887766\",\"kind\":\"iframe\"}]}]"])</script>
</body></html>"""

_SERIE_HTML = r"""<!DOCTYPE html><html lang="es"><head>
<title>I Will Eternal Sub Español — Ver Online · Xiansear</title>
</head><body>
<h1>I Will Eternal</h1>
<a href="/ver/donghua/i-will-eternal/temporada-1-episodio-1">Episodio 1</a>
<a href="/ver/donghua/i-will-eternal/temporada-1-episodio-2">Episodio 2</a>
<script>self.__next_f.push([1,"12:[\"$\",\"$L55\",null,{\"rows\":[[\"b9d1b47f-bbe2-4d06-ab16-56879f2b44e1\",1,1,null,75,0],[ \"6371421d-41fe-4b16-8d2f-02c113b71990\",1,2,null,61,0],[\"eb4cec44-c084-42d2-82e9-fb8cc7edc5c6\",2,1,null,27,0],[\"aa4cec44-c084-42d2-82e9-fb8cc7edc5c7\",3,1,null,27,0],[\"bb4cec44-c084-42d2-82e9-fb8cc7edc5c8\",4,22,null,27,0]]}"])</script>
</body></html>"""


class TestXiansearHandlerAndSeries(unittest.TestCase):
    def setUp(self) -> None:
        sites_registry.clear_site_handlers()
        self.handler = XiansearHandler()
        sites_registry.register_site_handler(self.handler)

    def tearDown(self) -> None:
        sites_registry.clear_site_handlers()

    def test_matches_only_xiansear_and_www_hosts(self) -> None:
        self.assertTrue(self.handler.matches(EP4_22_URL))
        self.assertTrue(self.handler.matches(SERIE_URL))
        self.assertTrue(self.handler.matches("https://xiansear.net/ver/donghua/i-will-eternal/temporada-1-episodio-1"))
        self.assertTrue(self.handler.matches("http://www.xiansear.net/serie/i-will-eternal"))

        self.assertFalse(self.handler.matches("https://base.xiansear.net/assets/123"))
        self.assertFalse(self.handler.matches("https://evilxiansear.net/ver/donghua/x"))
        self.assertFalse(self.handler.matches("https://seriesdonghua.com/doupo-cangqiong-7-episodio-114/"))
        self.assertFalse(self.handler.matches(""))

    def _run_episode_probe_via_registry(self) -> uploader.UrlProbeResult:
        async def _fake_fetch(target_url: str, bin_dir=None):
            self.assertEqual(target_url, EP4_22_URL)
            return _EPISODE_HTML, {"User-Agent": "TestUA/1.0", "Referer": EP4_22_URL}, []

        async def _fake_head(_u: str):
            return False, 0, ""

        async def _fake_sniff(_u: str, bin_dir=None, **_kw):
            return types.SimpleNamespace(media_urls=[], headers={}, cookies=[], title="")

        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch),
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "is_compucalitv_url", return_value=False),
            mock.patch.object(uploader, "is_animeyt_url", return_value=False),
            mock.patch.object(uploader, "identify_file_host", return_value=None),
            mock.patch.object(uploader, "_head_direct_url", side_effect=_fake_head),
            mock.patch.object(uploader, "filter_available_download_options", new=mock.AsyncMock(side_effect=lambda opts, **_kw: (list(opts), 0, 0))),
            mock.patch.object(uploader, "ensure_ytdlp", return_value=None),
            mock.patch.object(uploader, "sniff_web_media", side_effect=_fake_sniff),
            tempfile.TemporaryDirectory() as td,
        ):
            probe = asyncio.run(uploader.probe_url_info(EP4_22_URL, Path(td)))

        self.assertEqual(probe.extractor_key, "xiansear")
        self.assertGreaterEqual(len(probe.qualities), 1)
        self.assertEqual(probe.qualities[0].format_id, "https://rumble.com/embed/v7h2fmk/")
        return probe

    def test_episode_probe_prioritizes_rumble_then_dailymotion_then_others(self) -> None:
        async def _fake_fetch(target_url: str, bin_dir=None):
            return _EPISODE_HTML, {"User-Agent": "TestUA/1.0", "Referer": EP4_22_URL}, []

        with mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch), tempfile.TemporaryDirectory() as td:
            opts = asyncio.run(self.handler.get_options(EP4_22_URL, bin_dir=Path(td)))

        # Prioridad: Rumble (0) -> Dailymotion normalizado (1) -> OkRu (2) -> espejo Rumble duplicado (3)
        self.assertEqual(
            [o.url for o in opts],
            [
                "https://rumble.com/embed/v7h2fmk/",
                "https://www.dailymotion.com/video/k4q03PwcaBWNAoNhyMm",
                "https://ok.ru/videoembed/99887766",
                "https://rumble.com/embed/v7h2fmk/?pub=3ukcvp",
            ],
        )
        self.assertTrue(all(o.headers.get("Referer") == EP4_22_URL for o in opts))
        self.assertTrue(all(o.duration == 1440.0 for o in opts))
        self.assertFalse(any("wyvern" in o.label.lower() for o in opts))

        probe = self._run_episode_probe_via_registry()
        self.assertEqual(probe.extractor_key, "xiansear")
        self.assertEqual(probe.qualities[0].format_id, "https://rumble.com/embed/v7h2fmk/")
        self.assertEqual(probe.duration, 1440.0)
        self.assertIn("I Will Eternal 4 Episodio 22", probe.title)

    def test_series_page_without_player_returns_empty_and_warns(self) -> None:
        async def _fake_fetch(_target_url: str, bin_dir=None):
            return _SERIE_HTML, {"User-Agent": "TestUA/1.0", "Referer": SERIE_URL}, []

        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch),
            self.assertLogs("hydrocompress.sites.xiansear", level="WARNING") as cm,
            tempfile.TemporaryDirectory() as td,
        ):
            opts = asyncio.run(self.handler.get_options(SERIE_URL, bin_dir=Path(td)))

        self.assertEqual(opts, [])
        self.assertTrue(any("sin reproductor" in msg.lower() for msg in cm.output))

    def test_broken_html_returns_empty_and_logs_warning(self) -> None:
        async def _fake_fetch(_target_url: str, bin_dir=None):
            return "<html><body>truncado sin cierre", {"User-Agent": "TestUA/1.0", "Referer": EP4_22_URL}, []

        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch),
            self.assertLogs("hydrocompress.sites.xiansear", level="WARNING") as cm,
            tempfile.TemporaryDirectory() as td,
        ):
            opts = asyncio.run(self.handler.get_options(EP4_22_URL, bin_dir=Path(td)))

        self.assertEqual(opts, [])
        self.assertTrue(any("roto" in msg.lower() for msg in cm.output))

    def test_series_extractor_parses_episode_and_all_seasons_from_xiansear(self) -> None:
        self.assertTrue(series_extractor.is_likely_series_url(EP4_22_URL))
        self.assertTrue(series_extractor.is_likely_series_url(SERIE_URL))

        slug, s_num, ep_num, title = series_extractor.parse_series_season_episode(EP4_22_URL)
        self.assertEqual(slug, "i-will-eternal")
        self.assertEqual(s_num, 4)
        self.assertEqual(ep_num, 22)
        self.assertEqual(title, "I Will Eternal")

        parents = series_extractor._guess_parent_series_urls(EP4_22_URL, slug, s_num)
        self.assertEqual(parents[0], "https://www.xiansear.net/serie/i-will-eternal")

        # 1) Página de serie /serie/i-will-eternal con 4 temporadas en Next.js RSC
        async def _fake_fetch_serie(target_url: str, bin_dir=None):
            return _SERIE_HTML, {"User-Agent": "TestUA/1.0"}, []

        with mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch_serie):
            cat_serie = asyncio.run(series_extractor.extract_series_catalog(SERIE_URL))

        assert cat_serie is not None
        self.assertEqual(cat_serie.series_title, "I Will Eternal")
        self.assertEqual([s.season_number for s in cat_serie.seasons], [1, 2, 3, 4])
        self.assertEqual(cat_serie.total_episodes, 5)
        self.assertEqual(cat_serie.seasons[-1].episodes[0].url, EP4_22_URL)

        # 2) Página de episodio directamente muestra temporadas y episodio actual T04E22
        ep_html_without_nav = _EPISODE_HTML.replace("<nav>", "<div class='ep-list'>").replace("</nav>", "</div>")

        async def _fake_fetch_ep_or_serie(target_url: str, bin_dir=None):
            if "/serie/" in target_url:
                return _SERIE_HTML, {"User-Agent": "TestUA/1.0"}, []
            return ep_html_without_nav, {"User-Agent": "TestUA/1.0"}, []

        with mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch_ep_or_serie):
            cat_ep = asyncio.run(series_extractor.extract_series_catalog(EP4_22_URL))

        assert cat_ep is not None
        self.assertEqual(cat_ep.series_title, "I Will Eternal")
        assert cat_ep.current_episode is not None
        self.assertEqual((cat_ep.current_episode.season, cat_ep.current_episode.episode), (4, 22))
        self.assertEqual(cat_ep.current_episode.url, EP4_22_URL)
        self.assertEqual([s.season_number for s in cat_ep.seasons], [1, 2, 3, 4])

    def test_exact_host_allowlist_net_and_one(self) -> None:
        exact_hosts = (
            "xiansear.net",
            "www.xiansear.net",
            "xiansear.one",
            "www.xiansear.one",
        )
        for host in exact_hosts:
            for scheme in ("https", "http"):
                ep_url = f"{scheme}://{host}/ver/donghua/i-will-eternal/temporada-4-episodio-22"
                serie_url = f"{scheme}://{host}/serie/i-will-eternal"
                padded_url = f"  {scheme.upper()}://{host.upper()}/serie/i-will-eternal  "
                for candidate in (ep_url, serie_url, padded_url):
                    with self.subTest(allowed=candidate):
                        self.assertTrue(series_extractor.is_xiansear_url(candidate))
                        self.assertTrue(self.handler.matches(candidate))
                        self.assertIs(sites_registry.get_site_handler(candidate), self.handler)
                        self.assertTrue(series_extractor.is_likely_series_url(candidate))

        rejected_urls = (
            # Subdominios arbitrarios
            "https://sub.xiansear.net/ver/donghua/i-will-eternal/temporada-1-episodio-1",
            "https://cdn.xiansear.one/serie/i-will-eternal",
            "https://a.b.xiansear.one/watch/123",
            # Lookalikes (prefijo, sufijo, punto final, otro TLD)
            "https://evil-xiansear.net/watch/123",
            "https://evil-xiansear.one/watch/123",
            "https://xiansear.net.evil.com/watch/123",
            "https://xiansear.one.attacker.io/watch/123",
            "https://xiansear.one./watch/123",
            "https://xiansear.net./watch/123",
            "https://xiansear.org/watch/123",
            "https://evilxiansear.one/ver/donghua/i-will-eternal/temporada-1-episodio-1",
            # Userinfo / credenciales / '@' en netloc
            "https://user:pass@xiansear.one/ver/donghua/i-will-eternal/temporada-1-episodio-1",
            "https://user@xiansear.net/serie/i-will-eternal",
            "https://@xiansear.one/serie/i-will-eternal",
            "https://xiansear.one@evil.example/watch/123",
            # Esquemas no HTTP/HTTPS
            "ftp://xiansear.one/serie/i-will-eternal",
            "javascript://xiansear.one/serie/i-will-eternal",
            "file:///xiansear.one/serie/i-will-eternal",
            "ws://xiansear.net/watch/123",
            # Vacías o malformadas
            "",
            "   ",
            "http://[invalid",
        )
        for bad_url in rejected_urls:
            with self.subTest(rejected=bad_url):
                self.assertFalse(series_extractor.is_xiansear_url(bad_url))
                self.assertFalse(self.handler.matches(bad_url))
                self.assertIsNone(sites_registry.get_site_handler(bad_url))

        # Para rutas neutras (sin tokens genéricos tipo -episodio-/serie/),
        # is_likely_series_url no debe clasificar hosts no permitidos ni userinfo/esquemas inválidos.
        neutral_rejected_urls = (
            "https://sub.xiansear.net/watch/123",
            "https://cdn.xiansear.one/watch/123",
            "https://evil-xiansear.net/watch/123",
            "https://evil-xiansear.one/watch/123",
            "https://xiansear.net.evil.com/watch/123",
            "https://xiansear.one.attacker.io/watch/123",
            "https://xiansear.one./watch/123",
            "https://xiansear.org/watch/123",
            "https://user:pass@xiansear.one/watch/123",
            "https://user@xiansear.net/watch/123",
            "https://@xiansear.one/watch/123",
            "ftp://xiansear.one/watch/123",
            "javascript://xiansear.one/watch/123",
            "file:///xiansear.one/watch/123",
            "",
            "   ",
            "http://[invalid",
        )
        for bad_url in neutral_rejected_urls:
            with self.subTest(neutral_rejected=bad_url):
                self.assertFalse(series_extractor.is_likely_series_url(bad_url))

    def test_xiansear_one_registry_episode_and_series_flow(self) -> None:
        ep_one = "https://www.xiansear.one/ver/donghua/i-will-eternal/temporada-4-episodio-22"
        serie_one = "https://www.xiansear.one/serie/i-will-eternal"
        serie_one_html = _SERIE_HTML.replace("xiansear.net", "xiansear.one")

        selected = sites_registry.get_site_handler(ep_one)
        self.assertIs(selected, self.handler)

        async def _fake_fetch_ep(target_url: str, bin_dir=None):
            self.assertEqual(target_url, ep_one)
            return _EPISODE_HTML, {"User-Agent": "TestUA/1.0", "Referer": ep_one}, []

        with mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch_ep), tempfile.TemporaryDirectory() as td:
            opts = asyncio.run(selected.get_options(ep_one, bin_dir=Path(td)))

        self.assertGreaterEqual(len(opts), 1)
        self.assertEqual(opts[0].url, "https://rumble.com/embed/v7h2fmk/")
        self.assertTrue(all(o.headers.get("Referer") == ep_one for o in opts))

        slug, s_num, ep_num, title = series_extractor.parse_series_season_episode(ep_one)
        self.assertEqual((slug, s_num, ep_num, title), ("i-will-eternal", 4, 22, "I Will Eternal"))

        parents_one = series_extractor._guess_parent_series_urls(ep_one, slug, s_num)
        self.assertEqual(parents_one[0], serie_one)

        # Userinfo no debe activar ruta Xiansear en _guess_parent_series_urls
        parents_userinfo = series_extractor._guess_parent_series_urls(
            "https://user:pass@xiansear.one/ver/donghua/i-will-eternal/temporada-4-episodio-22",
            slug,
            s_num,
        )
        self.assertNotIn("https://user:pass@xiansear.one/serie/i-will-eternal", parents_userinfo)

        async def _fake_fetch_serie(target_url: str, bin_dir=None):
            return serie_one_html, {"User-Agent": "TestUA/1.0"}, []

        with mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch_serie):
            cat_one = asyncio.run(series_extractor.extract_series_catalog(serie_one))

        assert cat_one is not None
        self.assertEqual([s.season_number for s in cat_one.seasons], [1, 2, 3, 4])
        self.assertEqual(cat_one.total_episodes, 5)
        self.assertEqual(cat_one.seasons[-1].episodes[0].url, ep_one)

        # Host lookalike no debe disparar extracción RSC de Xiansear
        evil_serie = "https://evil-xiansear.one/serie/i-will-eternal"
        evil_html = serie_one_html.replace('<a href="/ver/donghua/i-will-eternal/temporada-1-episodio-1">Episodio 1</a>', "")
        evil_html = evil_html.replace('<a href="/ver/donghua/i-will-eternal/temporada-1-episodio-2">Episodio 2</a>', "")

        async def _fake_fetch_evil(target_url: str, bin_dir=None):
            return evil_html, {"User-Agent": "TestUA/1.0"}, []

        async def _fake_fetch_pw_empty(target_url: str, bin_dir=None):
            return "", {}, []

        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch_evil),
            mock.patch.object(series_extractor, "_fetch_page_html_playwright", side_effect=_fake_fetch_pw_empty),
        ):
            cat_evil = asyncio.run(series_extractor.extract_series_catalog(evil_serie))

        self.assertIsNone(cat_evil)

        # URL con userinfo no debe disparar extracción RSC de Xiansear
        userinfo_serie = "https://user:pass@xiansear.one/serie/i-will-eternal"
        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch_evil),
            mock.patch.object(series_extractor, "_fetch_page_html_playwright", side_effect=_fake_fetch_pw_empty),
        ):
            cat_userinfo = asyncio.run(series_extractor.extract_series_catalog(userinfo_serie))

        self.assertIsNone(cat_userinfo)

    def test_mutation_unregistered_handler_fails_episode_probe(self) -> None:
        sites_registry.unregister_site_handler(self.handler)
        self.assertIsNone(sites_registry.get_site_handler(EP4_22_URL))
        with self.assertRaises(AssertionError):
            self._run_episode_probe_via_registry()


if __name__ == "__main__":
    unittest.main()
