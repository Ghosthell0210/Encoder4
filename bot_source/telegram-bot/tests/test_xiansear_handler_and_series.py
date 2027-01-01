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
from sites.xiansear import handler as xiansear_mod  # noqa: E402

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


_QUETZAL_EP_ID = "5ac12e91-83b9-4edd-8954-a15998cbf391"
_QUETZAL_EP_URL = "https://www.xiansear.one/ver/donghua/jade-dynasty/temporada-4-episodio-25"
_QUETZAL_EP_HTML = (
    '<!DOCTYPE html><html lang="es"><head>'
    '<title>Jade Dynasty 4 Episodio 25 Sub Español · Xiansear</title>'
    '</head><body><h1>Jade Dynasty 4 Episodio 25</h1>'
    '<script>self.__next_f.push([1,"5:[\\"$\\",\\"$L48\\",null,{'
    '\\"sources\\":[{\\"id\\":\\"pl_quetzal\\",\\"label\\":\\"Quetzal\\",\\"url\\":\\"\\",'
    '\\"kind\\":\\"quetzal\\",\\"quetzalCount\\":3,\\"own\\":true}],'
    f'\\"episodeId\\":\\"{_QUETZAL_EP_ID}\\"}}]")</script>'
    '</body></html>'
)
_SYNTH_MT = "SYNTH_MT_TOKEN_PLACEHOLDER_0123456789"
_SYNTH_T = "SYNTH_T_TOKEN_PLACEHOLDER_9876543210"


class TestXiansearQuetzalLote2(unittest.TestCase):
    def setUp(self) -> None:
        sites_registry.clear_site_handlers()
        self.handler = XiansearHandler()
        sites_registry.register_site_handler(self.handler)

    def tearDown(self) -> None:
        sites_registry.clear_site_handlers()

    def test_extract_quetzal_info_uuid_and_cap(self) -> None:
        ep_id, count = xiansear_mod._extract_quetzal_info(_QUETZAL_EP_HTML)
        self.assertEqual(ep_id, _QUETZAL_EP_ID)
        self.assertEqual(count, 3)

        # Cap a 6 aunque el HTML declare un número alto
        high_html = _QUETZAL_EP_HTML.replace('"quetzalCount\\":3', '"quetzalCount\\":99')
        self.assertEqual(xiansear_mod._extract_quetzal_info(high_html), (_QUETZAL_EP_ID, 6))

        # Rechaza episodeId que no es UUID válido
        bad_uuid_html = _QUETZAL_EP_HTML.replace(_QUETZAL_EP_ID, "not-a-uuid&admin=1")
        self.assertEqual(xiansear_mod._extract_quetzal_info(bad_uuid_html), ("", 0))

        # HTML legado sin Quetzal no activa resolver
        self.assertEqual(xiansear_mod._extract_quetzal_info(_EPISODE_HTML), ("", 0))

    def test_is_quetzal_hls_url_strict(self) -> None:
        self.assertTrue(
            xiansear_mod.is_quetzal_hls_url(f"https://www.xiansear.one/api/quetzal/master?mt={_SYNTH_MT}")
        )
        self.assertTrue(
            xiansear_mod.is_quetzal_hls_url(f"https://xiansear.net/api/quetzal/master?mt={_SYNTH_MT}")
        )
        self.assertFalse(
            xiansear_mod.is_quetzal_hls_url(f"https://evil-xiansear.one/api/quetzal/master?mt={_SYNTH_MT}")
        )
        self.assertFalse(
            xiansear_mod.is_quetzal_hls_url(f"https://user:pass@xiansear.one/api/quetzal/master?mt={_SYNTH_MT}")
        )
        self.assertFalse(
            xiansear_mod.is_quetzal_hls_url(f"https://www.xiansear.one/api/other/master?mt={_SYNTH_MT}")
        )
        self.assertFalse(xiansear_mod.is_quetzal_hls_url("http://[invalid"))

    def test_quetzal_meta_redirects_size_json_and_redaction(self) -> None:
        start_url = f"https://xiansear.net/api/quetzal/meta?episodeId={_QUETZAL_EP_ID}&i=0"

        # 1) Redirección válida dentro de allowlist (.net -> www.xiansear.one)
        calls: list[str] = []

        async def _req_valid_redir(u: str, _h: dict[str, str]):
            calls.append(u)
            if len(calls) == 1:
                return (
                    302,
                    {"Location": f"https://www.xiansear.one/api/quetzal/meta?episodeId={_QUETZAL_EP_ID}&i=0"},
                    b"",
                )
            return 200, {"Content-Type": "application/json"}, b'{"ok":true,"heights":[720]}'

        with mock.patch.object(xiansear_mod, "_validate_external_url", side_effect=lambda u: u), mock.patch.object(
            xiansear_mod, "is_safe_public_http_url", return_value=True
        ):
            st, data = asyncio.run(
                xiansear_mod._fetch_json_with_validated_redirects(
                    start_url, {"Referer": _QUETZAL_EP_URL}, request_once_fn=_req_valid_redir
                )
            )
        self.assertEqual(st, 200)
        self.assertEqual(data, {"ok": True, "heights": [720]})
        self.assertEqual(len(calls), 2)

        # 2) Redirección a host no autorizado -> bloqueada (fail-closed)
        async def _req_evil_redir(_u: str, _h: dict[str, str]):
            return 302, {"Location": f"https://evil.example/api/quetzal/meta?mt={_SYNTH_MT}"}, b""

        with mock.patch.object(xiansear_mod, "_validate_external_url", side_effect=lambda u: u), mock.patch.object(
            xiansear_mod, "is_safe_public_http_url", return_value=True
        ):
            with self.assertRaises(ValueError) as ctx:
                asyncio.run(
                    xiansear_mod._fetch_json_with_validated_redirects(
                        start_url, {}, request_once_fn=_req_evil_redir
                    )
                )
        self.assertNotIn(_SYNTH_MT, str(ctx.exception))

        # 3) Redirección con userinfo -> bloqueada
        async def _req_userinfo_redir(_u: str, _h: dict[str, str]):
            return 302, {"Location": "https://user:pass@xiansear.one/api/quetzal/meta"}, b""

        with mock.patch.object(xiansear_mod, "_validate_external_url", side_effect=lambda u: u), mock.patch.object(
            xiansear_mod, "is_safe_public_http_url", return_value=True
        ):
            with self.assertRaises(ValueError):
                asyncio.run(
                    xiansear_mod._fetch_json_with_validated_redirects(
                        start_url, {}, request_once_fn=_req_userinfo_redir
                    )
                )

        # 3b) DNS fail-closed -> aunque _validate_external_url devuelva raw, is_safe_public_http_url=False bloquea
        with mock.patch.object(xiansear_mod, "_validate_external_url", side_effect=lambda u: u), mock.patch.object(
            xiansear_mod, "is_safe_public_http_url", return_value=False
        ):
            with self.assertRaises(ValueError) as dns_ctx:
                asyncio.run(
                    xiansear_mod._fetch_json_with_validated_redirects(
                        start_url, {}, request_once_fn=_req_valid_redir
                    )
                )
        self.assertNotIn(_QUETZAL_EP_ID, str(dns_ctx.exception))

        # 4) Redirección sin Location / excede saltos / cuerpo grande / JSON inválido
        async def _req_no_loc(_u: str, _h: dict[str, str]):
            return 302, {}, b""

        async def _req_loop(_u: str, _h: dict[str, str]):
            return 302, {"Location": start_url}, b""

        async def _req_oversize(_u: str, _h: dict[str, str]):
            return 200, {}, b"x" * 2048

        async def _req_bad_json(_u: str, _h: dict[str, str]):
            return 200, {}, b"{not-json"

        with (
            mock.patch.object(xiansear_mod, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(xiansear_mod, "is_safe_public_http_url", return_value=True),
            self.assertLogs("hydrocompress.sites.xiansear", level="WARNING") as cm,
        ):
            self.assertEqual(
                asyncio.run(
                    xiansear_mod._fetch_json_with_validated_redirects(
                        start_url, {}, request_once_fn=_req_no_loc
                    )
                ),
                (302, None),
            )
            self.assertEqual(
                asyncio.run(
                    xiansear_mod._fetch_json_with_validated_redirects(
                        start_url, {}, request_once_fn=_req_loop, max_redirects=2
                    )
                ),
                (302, None),
            )
            self.assertEqual(
                asyncio.run(
                    xiansear_mod._fetch_json_with_validated_redirects(
                        start_url, {}, request_once_fn=_req_oversize, max_bytes=256
                    )
                ),
                (200, None),
            )
            self.assertEqual(
                asyncio.run(
                    xiansear_mod._fetch_json_with_validated_redirects(
                        start_url, {}, request_once_fn=_req_bad_json
                    )
                ),
                (200, None),
            )
        joined_logs = "\n".join(cm.output)
        self.assertIn("[REDACTED]", joined_logs)
        self.assertNotIn(_QUETZAL_EP_ID, joined_logs)

    def test_quetzal_get_options_hls_first_embeds_fallback_and_resilience(self) -> None:
        async def _fake_fetch_html(_u: str, bin_dir=None):
            return _QUETZAL_EP_HTML, {"User-Agent": "TestUA/1.0", "Referer": _QUETZAL_EP_URL}, []

        async def _fake_meta(url: str, _hdrs: dict[str, str]):
            if "&i=0" in url:
                return 200, {
                    "sources": [
                        {"index": 0, "host": "voe", "mode": "native"},
                        {"index": 1, "host": "byse", "mode": "embed"},
                        {"index": 2, "host": "voe", "mode": "embed"},
                    ],
                    "title": "JD S04E025 O",
                    "duration": 1158.64,
                    "heights": [720],
                    "hls": f"/api/quetzal/master?mt={_SYNTH_MT}",
                }
            if "&i=1" in url:
                return 200, {
                    "embed": {
                        "host": "byse",
                        "code": "2kjtr1whiruo",
                        "url": "https://bysejikuar.com/e/2kjtr1whiruo",
                    }
                }
            if "&i=2" in url:
                return 200, {
                    "embed": {
                        "host": "voe",
                        "code": "tmeeovhxagxs",
                        "url": "https://voe.sx/e/tmeeovhxagxs",
                    }
                }
            return 404, {"ok": False, "error": "no-source", "count": 3}

        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch_html),
            mock.patch.object(xiansear_mod, "_fetch_quetzal_meta_json", side_effect=_fake_meta),
            mock.patch.object(xiansear_mod, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(xiansear_mod, "is_safe_public_http_url", return_value=True),
            tempfile.TemporaryDirectory() as td,
        ):
            opts = asyncio.run(self.handler.get_options(_QUETZAL_EP_URL, bin_dir=Path(td)))

        self.assertEqual(len(opts), 3)
        self.assertEqual(opts[0].url, f"https://www.xiansear.one/api/quetzal/master?mt={_SYNTH_MT}")
        self.assertEqual(opts[0].stream_type, "hls")
        self.assertEqual(opts[0].height, 720)
        self.assertEqual(opts[0].duration, 1158.64)
        self.assertEqual(opts[0].headers.get("Origin"), "https://www.xiansear.one")
        self.assertEqual(opts[0].headers.get("Referer"), _QUETZAL_EP_URL)

        self.assertEqual(opts[1].url, "https://bysejikuar.com/e/2kjtr1whiruo")
        self.assertEqual(opts[1].stream_type, "")
        self.assertEqual(opts[1].height, 0)
        self.assertEqual(opts[2].url, "https://voe.sx/e/tmeeovhxagxs")
        self.assertEqual(opts[2].height, 0)

        # Timeout en i=0, 404 no-source en i=1, HLS falso + embed no permitido + embed legítimo en i=2
        async def _fake_meta_partial(url: str, _hdrs: dict[str, str]):
            if "&i=0" in url:
                raise asyncio.TimeoutError(f"timeout {_SYNTH_MT}")
            if "&i=1" in url:
                return 200, {
                    "embed": {"host": "evil", "url": "https://attacker.example/e/abc123"},
                }
            if "&i=2" in url:
                return 200, {
                    "hls": f"https://evil.example/api/quetzal/master?mt={_SYNTH_MT}",
                    "duration": 10**400,
                    "heights": [10**400, -5, True, "720p"],
                    "embed": {"host": "byse", "url": "https://bysejikuar.com/e/fallback123"},
                }
            return 404, {"ok": False, "error": "no-source", "count": 3}

        with (
            mock.patch.object(series_extractor, "_fetch_page_html", side_effect=_fake_fetch_html),
            mock.patch.object(xiansear_mod, "_fetch_quetzal_meta_json", side_effect=_fake_meta_partial),
            mock.patch.object(xiansear_mod, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(xiansear_mod, "is_safe_public_http_url", return_value=True),
            self.assertLogs("hydrocompress.sites.xiansear", level="WARNING") as cm,
            tempfile.TemporaryDirectory() as td,
        ):
            partial_opts = asyncio.run(self.handler.get_options(_QUETZAL_EP_URL, bin_dir=Path(td)))

        self.assertEqual([o.url for o in partial_opts], ["https://bysejikuar.com/e/fallback123"])
        self.assertEqual(partial_opts[0].duration, 0.0)
        self.assertTrue(any("rechazada" in m.lower() for m in cm.output))
        self.assertTrue(any("embed quetzal rechazado" in m.lower() for m in cm.output))
        self.assertFalse(any(_QUETZAL_EP_ID in m for m in cm.output))

    def test_quetzal_metadata_bounds_and_embed_allowlist(self) -> None:
        self.assertEqual(xiansear_mod._safe_parse_duration(10**400), 0.0)
        self.assertEqual(xiansear_mod._safe_parse_duration(float("inf")), 0.0)
        self.assertEqual(xiansear_mod._safe_parse_duration(float("nan")), 0.0)
        self.assertEqual(xiansear_mod._safe_parse_duration(-12.5), 0.0)
        self.assertEqual(xiansear_mod._safe_parse_duration(True), 0.0)
        self.assertEqual(xiansear_mod._safe_parse_duration(1158.64), 1158.64)

        self.assertEqual(xiansear_mod._safe_parse_max_height([10**400, -1, True, float("inf"), "720p"]), 0)
        self.assertEqual(xiansear_mod._safe_parse_max_height([360, 720, 999999]), 720)
        self.assertEqual(xiansear_mod._safe_parse_max_height("720"), 0)

        self.assertTrue(xiansear_mod._is_allowed_quetzal_embed_url("https://bysejikuar.com/e/abc"))
        self.assertTrue(xiansear_mod._is_allowed_quetzal_embed_url("https://www.voe.sx/e/xyz"))
        self.assertFalse(xiansear_mod._is_allowed_quetzal_embed_url("https://evil-voe.sx/e/xyz"))
        self.assertFalse(xiansear_mod._is_allowed_quetzal_embed_url("https://user:pass@bysejikuar.com/e/abc"))
        self.assertFalse(xiansear_mod._is_allowed_quetzal_embed_url("https://attacker.example/e/abc"))

    def test_hls_redirect_allowlist_variants_and_malformed_manifest(self) -> None:
        from core import hls_downloader

        allowed = xiansear_mod._ALLOWED_HOSTS
        master_url = f"https://www.xiansear.one/api/quetzal/master?mt={_SYNTH_MT}"
        valid_manifest = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:6\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720\n"
            f"/api/quetzal/m3u8?t={_SYNTH_T}\n"
        )
        evil_variant_manifest = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:6\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720\n"
            f"https://evil.example/api/quetzal/m3u8?t={_SYNTH_T}\n"
        )

        # 1) Redirect válido dentro de allowlist Xiansear
        seen: list[str] = []

        async def _req_hls_ok(u: str, _h: dict[str, str]):
            seen.append(u)
            if len(seen) == 1:
                return 302, {"Location": f"https://xiansear.net/api/quetzal/master?mt={_SYNTH_MT}"}, ""
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, valid_manifest

        with (
            mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=True),
        ):
            txt = asyncio.run(
                hls_downloader._fetch_text_with_validated_redirects(
                    master_url,
                    {},
                    request_once_fn=_req_hls_ok,
                    allowed_hosts=allowed,
                    fail_closed_dns=True,
                )
            )
        self.assertIn("#EXTM3U", txt)
        self.assertEqual(len(seen), 2)

        # 2) Redirect HLS fuera de allowlist -> ValueError fail-closed sin filtrar token
        async def _req_hls_evil(_u: str, _h: dict[str, str]):
            return 302, {"Location": f"https://evil.example/stream.m3u8?mt={_SYNTH_MT}"}, ""

        with (
            mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=True),
        ):
            with self.assertRaises(ValueError) as ctx:
                asyncio.run(
                    hls_downloader._fetch_text_with_validated_redirects(
                        master_url,
                        {},
                        request_once_fn=_req_hls_evil,
                        allowed_hosts=allowed,
                        fail_closed_dns=True,
                    )
                )
        self.assertNotIn(_SYNTH_MT, str(ctx.exception))

        # 3) Variante externa en playlist maestra -> ValueError fail-closed
        with (
            mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=True),
        ):
            with self.assertRaises(ValueError):
                asyncio.run(
                    hls_downloader._resolve_hls_variant_for_height(
                        master_url,
                        {},
                        720,
                        fetch_text_fn=mock.AsyncMock(return_value=evil_variant_manifest),
                        is_hls=True,
                        allowed_hosts=allowed,
                        fail_closed_dns=True,
                    )
                )

        # 4) Manifest malformado (sin #EXTM3U) en modo estricto -> ValueError
        with (
            mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=True),
        ):
            with self.assertRaises(ValueError):
                asyncio.run(
                    hls_downloader._resolve_hls_variant_for_height(
                        master_url,
                        {},
                        720,
                        fetch_text_fn=mock.AsyncMock(return_value="<html>blocked</html>"),
                        is_hls=True,
                        allowed_hosts=allowed,
                        fail_closed_dns=True,
                    )
                )

        # 5) DNS fail-closed en _ffmpeg_stream_copy_download -> no invoca ffmpeg
        spawn_mock = mock.AsyncMock()
        with (
            mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=False),
            tempfile.TemporaryDirectory() as td,
        ):
            with self.assertRaises(ValueError):
                asyncio.run(
                    hls_downloader._ffmpeg_stream_copy_download(
                        master_url,
                        Path(td) / "out.mp4",
                        {},
                        asyncio.Event(),
                        create_subprocess_exec_fn=spawn_mock,
                        is_hls=True,
                        allowed_hosts=allowed,
                        fail_closed_dns=True,
                    )
                )
        spawn_mock.assert_not_called()

    def test_default_fetch_text_real_aiohttp_local_server(self) -> None:
        try:
            import aiohttp
        except ImportError:
            self.skipTest("aiohttp real no instalado en este sandbox; se ejecuta en CI")
        if getattr(aiohttp.ClientSession, "__name__", "") == "_StubClientSession":
            self.skipTest("aiohttp real no instalado en este sandbox (stub activo); se ejecuta en CI")

        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        from core import hls_downloader

        class _H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/redir":
                    self.send_response(302)
                    self.send_header("Location", "/manifest")
                    self.end_headers()
                    return
                if self.path == "/manifest":
                    body = b"#EXTM3U\n#EXT-X-VERSION:6\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, _fmt, *_args):
                return

        srv = HTTPServer(("127.0.0.1", 0), _H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u):
                txt = asyncio.run(
                    hls_downloader._default_fetch_text(f"{base}/redir", {}, allowed_hosts=frozenset({"127.0.0.1"}))
                )
                self.assertIn("#EXTM3U", txt)
                with self.assertRaises(ValueError):
                    asyncio.run(
                        hls_downloader._default_fetch_text(f"{base}/redir", {}, allowed_hosts=frozenset({"xiansear.one"}))
                    )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_extensionless_hls_explicit_flag_and_uploader_routing(self) -> None:
        from core import hls_downloader

        master_url = f"https://www.xiansear.one/api/quetzal/master?mt={_SYNTH_MT}"
        master_m3u8 = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:6\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720\n"
            f"/api/quetzal/m3u8?t={_SYNTH_T}\n"
        )

        # 1) Sin is_hls=True (comportamiento global intacto): no consulta URL sin .m3u8
        fetch_mock = mock.AsyncMock(return_value=master_m3u8)
        same = asyncio.run(
            hls_downloader._resolve_hls_variant_for_height(
                master_url, {}, 720, fetch_text_fn=fetch_mock
            )
        )
        self.assertEqual(same, master_url)
        fetch_mock.assert_not_called()

        # 2) Con is_hls=True explícito: resuelve variante relativa al origen Quetzal
        resolved = asyncio.run(
            hls_downloader._resolve_hls_variant_for_height(
                master_url, {}, 720, fetch_text_fn=fetch_mock, is_hls=True
            )
        )
        self.assertEqual(resolved, f"https://www.xiansear.one/api/quetzal/m3u8?t={_SYNTH_T}")
        fetch_mock.assert_called_once()

        # 3) _ffmpeg_stream_copy_download solo añade -f hls cuando is_hls=True
        captured_cmds: list[list[str]] = []

        class _FakeProc:
            returncode = 0

            async def communicate(self):
                return b"", b""

            def terminate(self):
                pass

            async def wait(self):
                return 0

        async def _fake_spawn(*cmd, **_kw):
            captured_cmds.append(list(cmd))
            out_file = Path(cmd[-1])
            out_file.write_bytes(b"\x00" * 16384)
            return _FakeProc()

        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "ep.mp4"
            asyncio.run(
                hls_downloader._ffmpeg_stream_copy_download(
                    master_url,
                    out_p,
                    {"Referer": _QUETZAL_EP_URL},
                    asyncio.Event(),
                    create_subprocess_exec_fn=_fake_spawn,
                    is_hls=False,
                )
            )
            asyncio.run(
                hls_downloader._ffmpeg_stream_copy_download(
                    master_url,
                    out_p,
                    {"Referer": _QUETZAL_EP_URL},
                    asyncio.Event(),
                    create_subprocess_exec_fn=_fake_spawn,
                    is_hls=True,
                )
            )

        self.assertNotIn("-f", captured_cmds[0])
        self.assertIn("-f", captured_cmds[1])
        self.assertEqual(captured_cmds[1][captured_cmds[1].index("-f") + 1], "hls")

        # 4) uploader._download_with_site_handler enruta SiteOption(stream_type="hls") antes que embeds
        from sites.base import SiteOption

        q_opts = [
            SiteOption(
                url=master_url,
                height=720,
                headers={"Referer": _QUETZAL_EP_URL, "Origin": "https://www.xiansear.one"},
                label="Quetzal HLS 720p",
                stream_type="hls",
            ),
            SiteOption(
                url="https://bysejikuar.com/e/2kjtr1whiruo",
                height=0,
                headers={"Referer": _QUETZAL_EP_URL},
                label="Byse",
                stream_type="",
            ),
        ]
        seen_resolve: list[tuple[str, bool, object, bool]] = []
        seen_ff: list[tuple[str, bool, object, bool]] = []

        async def _fake_resolve(
            u: str,
            _h: dict[str, str],
            _mh,
            *,
            is_hls: bool = False,
            allowed_hosts=None,
            fail_closed_dns: bool = False,
        ):
            seen_resolve.append((u, is_hls, allowed_hosts, fail_closed_dns))
            return u

        async def _fake_ff(
            u: str,
            out_path: Path,
            _h: dict[str, str],
            _ev,
            *,
            is_hls: bool = False,
            allowed_hosts=None,
            fail_closed_dns: bool = False,
            max_height=None,
        ):
            seen_ff.append((u, is_hls, allowed_hosts, fail_closed_dns))
            out_path.write_bytes(b"ok")
            return out_path

        with (
            mock.patch.object(uploader, "ensure_ytdlp", return_value=None),
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "_resolve_hls_variant_for_height", side_effect=_fake_resolve),
            mock.patch.object(uploader, "_ffmpeg_stream_copy_download", side_effect=_fake_ff),
            tempfile.TemporaryDirectory() as td,
        ):
            res_path = asyncio.run(
                uploader._download_with_site_handler(
                    site_handler=self.handler,
                    site_opts=q_opts,
                    dest_dir=Path(td),
                    bin_dir=Path(td),
                    cancel_event=asyncio.Event(),
                    max_height=720,
                    filename_hint="jd_ep25.mp4",
                    extra_headers={},
                    on_progress=None,
                    audio_lang=None,
                )
            )
            self.assertTrue(res_path.exists())
        self.assertEqual(seen_resolve, [(master_url, True, self.handler.allowed_hls_hosts, True)])
        self.assertEqual(seen_ff, [(master_url, True, self.handler.allowed_hls_hosts, True)])

        # 5) Con strict_hls_candidate (allowed_hls_hosts), uploader NO entrega el HLS Quetzal a yt-dlp
        ytdlp_called_urls: list[str] = []

        async def _fake_ytdlp_track(_yt, url, *_a, **_kw):
            ytdlp_called_urls.append(url)
            return 1, None, f"ERROR: [generic] HTTP Error 403 at {url}"

        with (
            mock.patch.object(uploader, "ensure_ytdlp", return_value=Path("/fake/yt-dlp")),
            mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp_track),
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "_resolve_hls_variant_for_height", side_effect=_fake_resolve),
            mock.patch.object(uploader, "_ffmpeg_stream_copy_download", side_effect=_fake_ff),
            tempfile.TemporaryDirectory() as td,
        ):
            asyncio.run(
                uploader._download_with_site_handler(
                    site_handler=self.handler,
                    site_opts=q_opts,
                    dest_dir=Path(td),
                    bin_dir=Path(td),
                    cancel_event=asyncio.Event(),
                    max_height=720,
                    filename_hint="jd_ep25.mp4",
                    extra_headers={},
                    on_progress=None,
                    audio_lang=None,
                )
            )
        self.assertEqual(ytdlp_called_urls, [])

        # 5b) Si yt-dlp falla en un handler sin allowlist HLS y devuelve URL con ?mt=..., redacta el token
        class _NonStrictHandler:
            site_name = "generic_test"

        async def _fake_ytdlp_fail(*_a, **_kw):
            return 1, None, f"ERROR: [generic] HTTP Error 403 at {master_url}"

        with (
            mock.patch.object(uploader, "ensure_ytdlp", return_value=Path("/fake/yt-dlp")),
            mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp_fail),
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "_resolve_hls_variant_for_height", side_effect=_fake_resolve),
            mock.patch.object(uploader, "_ffmpeg_stream_copy_download", side_effect=_fake_ff),
            self.assertLogs("hydrocompress.uploader", level="WARNING") as cm_up,
            tempfile.TemporaryDirectory() as td,
        ):
            asyncio.run(
                uploader._download_with_site_handler(
                    site_handler=_NonStrictHandler(),
                    site_opts=q_opts,
                    dest_dir=Path(td),
                    bin_dir=Path(td),
                    cancel_event=asyncio.Event(),
                    max_height=720,
                    filename_hint="jd_ep25.mp4",
                    extra_headers={},
                    on_progress=None,
                    audio_lang=None,
                )
            )
        joined_up = "\n".join(cm_up.output)
        self.assertIn("[REDACTED_QUERY]", joined_up)
        self.assertNotIn(_SYNTH_MT, joined_up)

        # 6) Si el resolver HLS bloquea por allowlist/DNS, no aborta el fallback al siguiente candidato
        async def _fake_resolve_block(*_a, **_kw):
            raise ValueError(f"Host HLS fuera de allowlist ({master_url})")

        with (
            mock.patch.object(uploader, "ensure_ytdlp", return_value=Path("/fake/yt-dlp")),
            mock.patch.object(
                uploader,
                "_run_ytdlp_download",
                side_effect=lambda _yt, url, d, *_a, **_kw: (
                    (0, Path(d) / "ok.mp4", "") if "bysejikuar.com" in url else (1, None, "err")
                ),
            ),
            mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(uploader, "_resolve_hls_variant_for_height", side_effect=_fake_resolve_block),
            mock.patch.object(uploader, "_ffmpeg_stream_copy_download", side_effect=_fake_ff),
            self.assertLogs("hydrocompress.uploader", level="WARNING") as cm_fb,
            tempfile.TemporaryDirectory() as td,
        ):
            Path(td, "ok.mp4").write_bytes(b"ok")
            res_fb = asyncio.run(
                uploader._download_with_site_handler(
                    site_handler=self.handler,
                    site_opts=q_opts,
                    dest_dir=Path(td),
                    bin_dir=Path(td),
                    cancel_event=asyncio.Event(),
                    max_height=720,
                    filename_hint="jd_ep25.mp4",
                    extra_headers={},
                    on_progress=None,
                    audio_lang=None,
                )
            )
            self.assertEqual(res_fb.name, "ok.mp4")
        self.assertTrue(any("allowlist/dns" in m.lower() for m in cm_fb.output))
        self.assertFalse(any(_SYNTH_MT in m for m in cm_fb.output))

    def test_link_checker_does_not_cache_expirable_quetzal_tokens(self) -> None:
        from core import link_checker

        q_master = f"https://www.xiansear.one/api/quetzal/master?mt={_SYNTH_MT}"
        q_m3u8 = f"https://www.xiansear.one/api/quetzal/m3u8?t={_SYNTH_T}"
        regular = "https://www.xiansear.one/serie/jade-dynasty"

        self.assertTrue(link_checker._has_expirable_query_token(q_master))
        self.assertTrue(link_checker._has_expirable_query_token(q_m3u8))
        self.assertFalse(link_checker._has_expirable_query_token(regular))

        link_checker._CHECK_CACHE.clear()
        probe_calls = 0

        def _fake_probe(_u: str, _t: float):
            nonlocal probe_calls
            probe_calls += 1
            return "available", "HTTP 200"

        with (
            mock.patch.object(link_checker, "_is_safe_public_http_url", return_value=True),
            mock.patch.object(link_checker, "_probe_generic_http_sync", side_effect=_fake_probe),
        ):
            r1 = asyncio.run(link_checker.check_link_availability(q_master))
            r2 = asyncio.run(link_checker.check_link_availability(q_master))
            self.assertEqual((r1.status, r2.status), ("available", "available"))
            self.assertEqual(probe_calls, 2)
            self.assertNotIn(q_master, link_checker._CHECK_CACHE)

            asyncio.run(link_checker.check_link_availability(regular))
            asyncio.run(link_checker.check_link_availability(regular))
            self.assertEqual(probe_calls, 3)
        link_checker._CHECK_CACHE.clear()


    def test_strict_hls_blocks_external_segment_key_map_redirect_and_toctou(self) -> None:
        from core import hls_downloader

        allowed = frozenset({"www.xiansear.one", "xiansear.one"})
        media_url = f"https://www.xiansear.one/api/quetzal/m3u8?t={_SYNTH_T}"

        class _FakeProc:
            returncode = 0

            async def communicate(self):
                return b"", b""

            def terminate(self):
                pass

            async def wait(self):
                return 0

        # Helper para verificar bloqueos sin peticiones externas ni spawn de FFmpeg
        def _run_blocked_manifest(manifest_text: str) -> None:
            fetched_urls: list[str] = []
            spawn_mock = mock.AsyncMock()

            async def _fetch_bytes(u: str, _hdrs: dict[str, str], _max_b: int) -> bytes:
                fetched_urls.append(u)
                if u == media_url:
                    return manifest_text.encode("utf-8")
                return b"\x00" * 16

            with (
                mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
                mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=True),
                tempfile.TemporaryDirectory() as td,
            ):
                with self.assertRaises(ValueError):
                    asyncio.run(
                        hls_downloader._ffmpeg_stream_copy_download(
                            media_url,
                            Path(td) / "out.mp4",
                            {},
                            asyncio.Event(),
                            create_subprocess_exec_fn=spawn_mock,
                            is_hls=True,
                            allowed_hosts=allowed,
                            fail_closed_dns=True,
                            fetch_bytes_fn=_fetch_bytes,
                        )
                    )
            self.assertEqual(fetched_urls, [media_url])
            spawn_mock.assert_not_called()

        # 1) Segmento externo
        _run_blocked_manifest(
            "#EXTM3U\n#EXT-X-VERSION:6\n#EXTINF:4.0,\nhttps://evil.example/seg1.ts\n#EXT-X-ENDLIST\n"
        )
        # 2) KEY AES-128 externa
        _run_blocked_manifest(
            '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="https://evil.example/k.key"\n'
            f"#EXTINF:4.0,\n/api/quetzal/seg?t={_SYNTH_T}\n#EXT-X-ENDLIST\n"
        )
        # 3) EXT-X-MAP externo
        _run_blocked_manifest(
            '#EXTM3U\n#EXT-X-MAP:URI="https://evil.example/init.mp4"\n'
            f"#EXTINF:4.0,\n/api/quetzal/seg?t={_SYNTH_T}\n#EXT-X-ENDLIST\n"
        )
        # 4) Directiva no soportada con URI remoto
        _run_blocked_manifest(
            '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,URI="https://www.xiansear.one/api/quetzal/audio.m3u8"\n'
            f"#EXTINF:4.0,\n/api/quetzal/seg?t={_SYNTH_T}\n#EXT-X-ENDLIST\n"
        )

        # 5) Redirect de segmento a host externo (fail-closed y sin filtrar token)
        seg_url = f"https://www.xiansear.one/api/quetzal/seg?t={_SYNTH_T}"

        async def _req_seg_redir(u: str, _hdrs: dict[str, str], _max_b: int):
            self.assertEqual(u, seg_url)
            return 302, {"Location": f"https://evil.example/seg.ts?mt={_SYNTH_MT}"}, b""

        with (
            mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=True),
        ):
            with self.assertRaises(ValueError) as ctx_r:
                asyncio.run(
                    hls_downloader._fetch_bytes_with_validated_redirects(
                        seg_url,
                        {},
                        request_once_fn=_req_seg_redir,
                        allowed_hosts=allowed,
                        fail_closed_dns=True,
                    )
                )
        self.assertNotIn(_SYNTH_MT, str(ctx_r.exception))

        # 6) TOCTOU: playlist limpio al resolver variante, cambiado con segmento externo al consumir
        master_url = f"https://www.xiansear.one/api/quetzal/master?mt={_SYNTH_MT}"
        clean_master = (
            "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720\n"
            f"/api/quetzal/m3u8?t={_SYNTH_T}\n"
        )
        swapped_media = (
            "#EXTM3U\n#EXTINF:4.0,\nhttps://evil.example/injected.ts\n#EXT-X-ENDLIST\n"
        )
        toctou_fetches: list[str] = []
        toctou_spawn = mock.AsyncMock()

        async def _fetch_swapped(u: str, _hdrs: dict[str, str], _max_b: int) -> bytes:
            toctou_fetches.append(u)
            return swapped_media.encode("utf-8")

        with (
            mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=True),
            tempfile.TemporaryDirectory() as td,
        ):
            picked = asyncio.run(
                hls_downloader._resolve_hls_variant_for_height(
                    master_url,
                    {},
                    720,
                    fetch_text_fn=mock.AsyncMock(return_value=clean_master),
                    is_hls=True,
                    allowed_hosts=allowed,
                    fail_closed_dns=True,
                )
            )
            self.assertEqual(picked, media_url)
            with self.assertRaises(ValueError):
                asyncio.run(
                    hls_downloader._ffmpeg_stream_copy_download(
                        picked,
                        Path(td) / "out.mp4",
                        {},
                        asyncio.Event(),
                        create_subprocess_exec_fn=toctou_spawn,
                        is_hls=True,
                        allowed_hosts=allowed,
                        fail_closed_dns=True,
                        fetch_bytes_fn=_fetch_swapped,
                    )
                )
        self.assertEqual(toctou_fetches, [media_url])
        toctou_spawn.assert_not_called()

        # 7) Playlist válido con KEY AES-128 y MAP: reescrito local sin URLs remotas y FFmpeg offline file,crypto
        captured_cmd: list[str] = []
        captured_playlist: list[str] = []
        key_url = f"https://www.xiansear.one/api/quetzal/key?t={_SYNTH_T}"
        map_url = f"https://www.xiansear.one/api/quetzal/init.mp4?t={_SYNTH_T}"
        valid_manifest = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:7\n"
            f'#EXT-X-KEY:METHOD=AES-128,URI="{key_url}"\n'
            f'#EXT-X-MAP:URI="{map_url}"\n'
            "#EXTINF:4.0,\n"
            f"{seg_url}\n"
            "#EXT-X-ENDLIST\n"
        )

        async def _fetch_valid(u: str, _hdrs: dict[str, str], _max_b: int) -> bytes:
            if u == media_url:
                return valid_manifest.encode("utf-8")
            if u == key_url:
                return b"\x01" * 16
            if u == map_url:
                return b"INITMAP"
            if u == seg_url:
                return b"SEGBYTES"
            raise AssertionError(f"URL inesperada: {u}")

        async def _spawn_capture(*cmd, **_kw):
            captured_cmd.extend(cmd)
            pl_path = Path(cmd[cmd.index("-i") + 1])
            captured_playlist.append(pl_path.read_text(encoding="utf-8"))
            Path(cmd[-1]).write_bytes(b"MP4OUT")
            return _FakeProc()

        with (
            mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=True),
            tempfile.TemporaryDirectory() as td,
        ):
            res_p = asyncio.run(
                hls_downloader._ffmpeg_stream_copy_download(
                    media_url,
                    Path(td) / "out.mp4",
                    {},
                    asyncio.Event(),
                    create_subprocess_exec_fn=_spawn_capture,
                    is_hls=True,
                    allowed_hosts=allowed,
                    fail_closed_dns=True,
                    fetch_bytes_fn=_fetch_valid,
                )
            )
            self.assertIsNotNone(res_p)
            self.assertTrue(res_p.exists())
        self.assertEqual(captured_cmd[captured_cmd.index("-protocol_whitelist") + 1], "file,crypto")
        input_arg = captured_cmd[captured_cmd.index("-i") + 1]
        self.assertTrue(input_arg.endswith("index.m3u8"))
        self.assertNotIn("http://", input_arg)
        self.assertNotIn("https://", input_arg)
        rewritten_txt = captured_playlist[0]
        self.assertNotIn("http://", rewritten_txt)
        self.assertNotIn("https://", rewritten_txt)
        self.assertIn('URI="key_000.key"', rewritten_txt)
        self.assertIn('URI="map_000.mp4"', rewritten_txt)
        self.assertIn("seg_00000.m4s", rewritten_txt)

        # 8) Playlist válido sin cifrado usa protocol_whitelist solo "file"
        plain_cmd: list[str] = []

        async def _spawn_plain(*cmd, **_kw):
            plain_cmd.extend(cmd)
            Path(cmd[-1]).write_bytes(b"MP4PLAIN")
            return _FakeProc()

        async def _fetch_plain(u: str, _hdrs: dict[str, str], _max_b: int) -> bytes:
            if u == media_url:
                return f"#EXTM3U\n#EXTINF:4.0,\n{seg_url}\n#EXT-X-ENDLIST\n".encode("utf-8")
            return b"SEGPLAIN"

        with (
            mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=True),
            tempfile.TemporaryDirectory() as td,
        ):
            res_plain = asyncio.run(
                hls_downloader._ffmpeg_stream_copy_download(
                    media_url,
                    Path(td) / "plain.mp4",
                    {},
                    asyncio.Event(),
                    create_subprocess_exec_fn=_spawn_plain,
                    is_hls=True,
                    allowed_hosts=allowed,
                    fail_closed_dns=True,
                    fetch_bytes_fn=_fetch_plain,
                )
            )
            self.assertIsNotNone(res_plain)
        self.assertEqual(plain_cmd[plain_cmd.index("-protocol_whitelist") + 1], "file")

        # 9) Límite de tamaño de recurso excedido en _fetch_bytes_with_validated_redirects
        async def _req_too_big(_u: str, _hdrs: dict[str, str], _max_b: int):
            return 200, {}, b"X" * 100

        with (
            mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u),
            mock.patch.object(hls_downloader, "is_safe_public_http_url", return_value=True),
        ):
            with self.assertRaises(ValueError):
                asyncio.run(
                    hls_downloader._fetch_bytes_with_validated_redirects(
                        seg_url,
                        {},
                        request_once_fn=_req_too_big,
                        max_bytes=50,
                        allowed_hosts=allowed,
                        fail_closed_dns=True,
                    )
                )

    def test_default_fetch_bytes_real_aiohttp_local_server(self) -> None:
        try:
            import aiohttp
        except ImportError:
            self.skipTest("aiohttp real no instalado en este sandbox; se ejecuta en CI")
        if getattr(aiohttp.ClientSession, "__name__", "") == "_StubClientSession":
            self.skipTest("aiohttp real no instalado en este sandbox (stub activo); se ejecuta en CI")

        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        from core import hls_downloader

        class _H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/redir":
                    self.send_response(302)
                    self.send_header("Location", "/seg")
                    self.end_headers()
                    return
                if self.path == "/seg":
                    body = b"0123456789" * 10
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, _fmt, *_args):
                return

        srv = HTTPServer(("127.0.0.1", 0), _H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with mock.patch.object(hls_downloader, "_validate_external_url", side_effect=lambda u: u):
                data = asyncio.run(
                    hls_downloader._default_fetch_bytes(
                        f"{base}/redir",
                        {},
                        max_bytes=200,
                        allowed_hosts=frozenset({"127.0.0.1"}),
                    )
                )
                self.assertEqual(len(data), 100)
                with self.assertRaises(ValueError):
                    asyncio.run(
                        hls_downloader._default_fetch_bytes(
                            f"{base}/seg",
                            {},
                            max_bytes=50,
                            allowed_hosts=frozenset({"127.0.0.1"}),
                        )
                    )
                with self.assertRaises(ValueError):
                    asyncio.run(
                        hls_downloader._default_fetch_bytes(
                            f"{base}/redir",
                            {},
                            max_bytes=200,
                            allowed_hosts=frozenset({"xiansear.one"}),
                        )
                    )
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
