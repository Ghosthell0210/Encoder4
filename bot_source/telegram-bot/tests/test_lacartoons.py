"""Tests para integración de LACartoons (búsqueda, catálogo por temporadas, embeds y rescate Chromium)."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from tests import test_regression  # noqa: E402


def _ensure_external_stubs() -> None:
    if "hydrogram" in sys.modules:
        hg = sys.modules["hydrogram"]
        hg_types = getattr(hg, "types", None)
        if hg_types is not None and not hasattr(hg_types, "InlineKeyboardButton"):
            class _InlineKeyboardButton:
                def __init__(self, text: str, callback_data: str | None = None, url: str | None = None, **_kw) -> None:
                    self.text = text
                    self.callback_data = callback_data
                    self.url = url

            class _InlineKeyboardMarkup:
                def __init__(self, inline_keyboard) -> None:
                    self.inline_keyboard = inline_keyboard

            hg_types.InlineKeyboardButton = _InlineKeyboardButton
            hg_types.InlineKeyboardMarkup = _InlineKeyboardMarkup


_ensure_external_stubs()


class TestLaCartoonsIntegration(unittest.IsolatedAsyncioTestCase):
    def test_search_html_parser_and_url_routing(self) -> None:
        from core import lacartoons, series_extractor

        sample_search_html = """
        <div class="conjuntos-series">
          <a href="/serie/281">
            <div class="serie serie-Activa">
              <img src="/rails/active_storage/blobs/poster281.jpg" />
              <div class="informacion-serie">
                <p class="nombre-serie">Ben 10: Fuerza Alienigena</p>
                <span class="marcador marcadorSeries marcador-cartoon">Cartoon Network</span>
              </div>
            </div>
          </a>
          <a href="/serie/281"><div>duplicado</div></a>
          <a href="/serie/280">
            <div class="serie serie-Activa">
              <img src="/img/ben10.jpg" />
              <p class="nombre-serie">Ben 10</p>
              <span class="marcadorSeries">Cartoon Network</span>
            </div>
          </a>
        </div>
        """
        results = lacartoons.parse_lacartoons_search_html(sample_search_html)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].series_id, "281")
        self.assertEqual(results[0].title, "Ben 10: Fuerza Alienigena")
        self.assertEqual(results[0].url, "https://www.lacartoons.com/serie/281")
        self.assertEqual(results[0].network, "Cartoon Network")
        self.assertEqual(results[0].poster_url, "https://www.lacartoons.com/rails/active_storage/blobs/poster281.jpg")

        self.assertTrue(series_extractor.is_likely_series_url("https://www.lacartoons.com/serie/281"))
        self.assertFalse(series_extractor.is_likely_series_url("https://www.lacartoons.com/serie/capitulo/1?t=1"))

    async def test_series_catalog_and_unified_search_keyboard(self) -> None:
        from core import lacartoons, series_extractor, unified_search, ui_helpers

        sample_series_html = """
        <html><body>
          <div class="contenedor-informacion-serie">
            <div class="imagen-serie"><img src="/img/hora.jpg" /></div>
            <h2 class="subtitulo-linea">Hora de Aventura
              <span class="marcador marcador-cartoon">Cartoon Network</span>
            </h2>
            <div class="informacion-serie-seccion">
              <p>Episodios:<span>2</span></p>
              <p>Idioma:<span>Español Latino</span></p>
              <p>Año:<span class="marcador marcador-año">2010</span></p>
              <p>Valoración:<span class="valoracion1">9</span></p>
              <p>Reseña:<br><span>Finn y Jake recorren Ooo.</span></p>
            </div>
          </div>
          <section class="contenedor-episodio-temporada">
            <h4 class="accordion" data-temporada-id="1">Temporada 1</h4>
            <div class="episodio-panel">
              <ul class="listas-de-episodion">
                <li><a href="/serie/capitulo/22721?t=1">Capitulo 1- Panico En La Fiesta Del Palacio</a></li>
              </ul>
            </div>
            <h4 class="accordion" data-temporada-id="2">Temporada 2</h4>
            <div class="episodio-panel">
              <ul class="listas-de-episodion">
                <li><a href="/serie/capitulo/22747?t=2">Capitulo 1- Llego de la nocheosfera</a></li>
              </ul>
            </div>
          </section>
        </body></html>
        """
        lacartoons.clear_lacartoons_cache()
        with mock.patch.object(lacartoons, "_fetch_text_http", mock.AsyncMock(return_value=sample_series_html)):
            catalog = await series_extractor.extract_series_catalog("https://www.lacartoons.com/serie/375")

        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(catalog.series_title, "Hora de Aventura")
        self.assertEqual(catalog.year, "2010")
        self.assertEqual(catalog.overview, "Finn y Jake recorren Ooo.")
        self.assertEqual(catalog.poster_url, "https://www.lacartoons.com/img/hora.jpg")
        self.assertEqual(len(catalog.seasons), 2)
        self.assertEqual(catalog.seasons[0].season_number, 1)
        self.assertEqual(catalog.seasons[0].episodes[0].url, "https://www.lacartoons.com/serie/capitulo/22721?t=1")
        self.assertEqual(catalog.seasons[1].season_number, 2)
        self.assertEqual(catalog.seasons[1].episodes[0].url, "https://www.lacartoons.com/serie/capitulo/22747?t=2")

        # Unified search + keyboard filter button
        sample_search_item = [
            lacartoons.LaCartoonsSearchResult(
                series_id="375",
                title="Hora de Aventura",
                url="https://www.lacartoons.com/serie/375",
                network="Cartoon Network",
            )
        ]
        with mock.patch.object(unified_search, "search_lacartoons", mock.AsyncMock(return_value=sample_search_item)):
            items = await unified_search.search_unified("hora de aventura", source="lacartoons")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source_site, "lacartoons")
        self.assertEqual(items[0].site_label, "LACartoons")

        kb = ui_helpers.build_unified_search_keyboard("s1", items, active_source="lacartoons")
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        self.assertIn("uni:flt:s1:lacartoons", cbs)

    async def test_episode_embed_sanitization_handler_and_unsupported_url_chromium_rescue(self) -> None:
        from core import lacartoons, uploader
        from sites.lacartoons_site import LaCartoonsHandler

        sample_ep_html = """
        <html><body>
          <div class="serie-video-informacion">
            <h2 class="subtitulo-linea">2 Perros Tontos <span class="marcadorSeries">Cartoon Network</span></h2>
            <h3>Episodio 1 de la temporada 1: <span>El problema de la puerta</span></h3>
            <iframe src="https://pl15541632.profitablecpmratenetwork.com/ad.html"></iframe>
            <iframe src="https://cubeembed.rpmvid.com/#9qilx"></iframe>
            <iframe src="https://ok.ru/videoembed/1392690399817&quot; XSSMARK=&quot;1"></iframe>
          </div>
        </body></html>
        """
        lacartoons.clear_lacartoons_cache()
        handler = LaCartoonsHandler()
        self.assertTrue(handler.matches("https://www.lacartoons.com/serie/capitulo/1?t=1"))
        self.assertFalse(handler.matches("https://www.lacartoons.com/serie/1"))

        with mock.patch.object(lacartoons, "_fetch_text_http", mock.AsyncMock(return_value=sample_ep_html)):
            opts = await handler.get_options("https://www.lacartoons.com/serie/capitulo/1?t=1")

        self.assertEqual(len(opts), 2)
        # ok.ru tiene prioridad 0 sobre cubeembed.rpmvid.com
        self.assertEqual(opts[0].url, "https://ok.ru/videoembed/1392690399817")
        self.assertEqual(opts[1].url, "https://cubeembed.rpmvid.com/#9qilx")
        self.assertEqual(opts[0].headers.get("Referer"), "https://www.lacartoons.com/serie/capitulo/1?t=1")

        # Verifica rescate Chromium cuando yt-dlp responde Unsupported URL en un embed (rpmvid/embedorigin)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out_mp4 = td_path / "Ep01.mp4"

            async def _fake_ytdlp(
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
                if "cubeembed.rpmvid.com" in url:
                    return 1, None, "ERROR: Unsupported URL: https://cubeembed.rpmvid.com/#9qilx\n"
                out_mp4.write_bytes(b"mp4-ok")
                return 0, out_mp4, ""

            sniff_calls: list[str] = []

            async def _fake_sniff(url: str, **_kw):
                sniff_calls.append(url)
                return types.SimpleNamespace(
                    page_url=url,
                    title="Ep 1",
                    media_urls=["https://cdn.rpmvid.test/master.m3u8"],
                    headers={"Referer": "https://cubeembed.rpmvid.com/"},
                    cookies=[],
                )

            rpm_opt = [opts[1]]
            with (
                mock.patch.object(uploader, "_validate_external_url", side_effect=lambda u: u),
                mock.patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                mock.patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                mock.patch.object(uploader, "sniff_web_media", side_effect=_fake_sniff),
                mock.patch.object(uploader, "_sort_candidates_by_resolution_and_size", mock.AsyncMock(return_value=["https://cdn.rpmvid.test/master.m3u8"])),
                mock.patch.object(uploader, "_resolve_hls_variant_for_height", mock.AsyncMock(return_value="https://cdn.rpmvid.test/720.m3u8")),
            ):
                res = await uploader._download_with_site_handler(
                    handler,
                    rpm_opt,
                    td_path,
                    td_path,
                    asyncio.Event(),
                    720,
                    "Ep01.mp4",
                    {},
                    None,
                    None,
                )
            self.assertEqual(res, out_mp4)
            self.assertEqual(sniff_calls, ["https://cubeembed.rpmvid.com/#9qilx"])

    async def test_embedorigin_resolver_and_handler_integration(self) -> None:
        from core import lacartoons
        from sites import lacartoons_site
        from sites.lacartoons_site import LaCartoonsHandler

        self.assertTrue(lacartoons.is_embedorigin_url("https://embedorigin.cc/e/ivhphzennuzg"))
        self.assertTrue(lacartoons.is_embedorigin_url("https://streamorigin.cc/e/abc12345"))
        self.assertFalse(lacartoons.is_embedorigin_url("https://ok.ru/videoembed/123"))
        self.assertEqual(lacartoons._extract_embedorigin_code("https://embedorigin.cc/e/ivhphzennuzg"), "ivhphzennuzg")

        step1_html = (
            '<html><body><script id="so-play" type="application/json">'
            '{"data":{"file_code":"ivhphzennuzg","duration":1408,"hls":"","mp4":"","ad":"ADTOK","view":"VIEWTOK"}}'
            "</script></body></html>"
        )
        step2_checkin_err = (
            '<html><body><script id="so-play" type="application/json">'
            '{"error":"This player has not checked in yet"}'
            "</script></body></html>"
        )
        step2_ok_html = (
            '<html><body><script id="so-play" type="application/json">'
            '{"data":{"hls":"https://cdn.so-test.cc/abc/master.m3u8"}}'
            "</script></body></html>"
        )

        fetched_urls: list[str] = []
        posted_calls: list[tuple[str, dict]] = []

        async def _fake_fetch(url: str, **_kw) -> str:
            fetched_urls.append(url)
            if "ad=ADTOK" in url:
                return step2_ok_html if "view=VIEWTOK" in url else step2_checkin_err
            return step1_html

        async def _fake_post(url: str, payload: dict, **_kw) -> int:
            posted_calls.append((url, payload))
            return 204

        with (
            mock.patch.object(lacartoons, "_fetch_text_http", side_effect=_fake_fetch),
            mock.patch.object(lacartoons, "_post_json_http", side_effect=_fake_post),
        ):
            res = await lacartoons.resolve_embedorigin_stream(
                "https://embedorigin.cc/e/ivhphzennuzg",
                referer="https://www.lacartoons.com/serie/capitulo/1",
            )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res[0], "https://cdn.so-test.cc/abc/master.m3u8")
        self.assertEqual(res[1].get("Referer"), "https://embedorigin.cc/")
        self.assertEqual(res[1].get("Origin"), "https://embedorigin.cc")
        self.assertEqual(len(posted_calls), 1)
        self.assertTrue(posted_calls[0][0].endswith("/app/v1/play/ivhphzennuzg/beat"))
        self.assertEqual(posted_calls[0][1].get("view"), "VIEWTOK")
        self.assertEqual(len(fetched_urls), 3)
        self.assertIn("ref=https%3A%2F%2Fwww.lacartoons.com%2Fserie%2Fcapitulo%2F1", fetched_urls[1])
        self.assertIn("view=VIEWTOK", fetched_urls[2])

        # Rechaza dominios de anuncios o esquemas inválidos
        self.assertEqual(lacartoons._validate_resolved_stream_url("javascript:alert(1)"), "")
        self.assertEqual(lacartoons._validate_resolved_stream_url("https://doubleclick.net/x.m3u8"), "")

        # Integración con LaCartoonsHandler.get_options
        fake_ep = lacartoons.LaCartoonsEpisodeData(
            episode_id="1",
            url="https://www.lacartoons.com/serie/capitulo/1",
            series_title="Ben 10",
            episode_title="Y Fueron 10",
            embeds=[lacartoons.LaCartoonsEmbedSource(url="https://embedorigin.cc/e/ivhphzennuzg", provider="EmbedOrigin", priority=1)],
        )
        handler = LaCartoonsHandler()
        with (
            mock.patch.object(lacartoons_site, "fetch_lacartoons_episode", mock.AsyncMock(return_value=fake_ep)),
            mock.patch.object(
                lacartoons_site,
                "resolve_embedorigin_stream",
                mock.AsyncMock(return_value=("https://cdn.so-test.cc/abc/master.m3u8", {"Referer": "https://embedorigin.cc/", "Origin": "https://embedorigin.cc"})),
            ),
        ):
            opts = await handler.get_options("https://www.lacartoons.com/serie/capitulo/1")
        self.assertEqual(len(opts), 1)
        self.assertEqual(opts[0].url, "https://cdn.so-test.cc/abc/master.m3u8")
        self.assertEqual(opts[0].headers.get("Origin"), "https://embedorigin.cc")

