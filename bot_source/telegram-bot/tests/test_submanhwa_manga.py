"""Pruebas reales para SubManhwa: URLs, búsqueda paginada, CBZ, ZIP de CBZs, rangos, cola y handlers."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import zipfile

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
from core import submanhwa, ui_helpers, unified_search  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from core.queue_manager import CompressionJob, QueueManager, _build_delivery_caption  # noqa: E402
from handlers import manga_handlers, user_handlers  # noqa: E402

_REAL_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00\xff\xd9" + b"\x00" * 32
_REAL_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00" + b"\x00" * 32
_REAL_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 \x18\x00\x00\x00" + b"\x00" * 32


class TestSubmanhwaManga(unittest.TestCase):
    def setUp(self) -> None:
        submanhwa.clear_submanhwa_cache()
        manga_handlers.pending_manga_searches.clear()
        manga_handlers.pending_manga_details.clear()
        manga_handlers.awaiting_manga_search_users.clear()
        manga_handlers.awaiting_manga_range_users.clear()

    def test_url_classification(self) -> None:
        self.assertTrue(submanhwa.is_submanhwa_url("https://submanhwa.com/serie/solo-leveling/"))
        self.assertTrue(submanhwa.is_submanhwa_url("https://www.submanhwa.com/serie/solo-leveling/capitulo-12-5/"))
        self.assertFalse(submanhwa.is_submanhwa_url("https://example.com/serie/solo-leveling/"))
        self.assertFalse(submanhwa.is_submanhwa_url("https://submanhwa.com/"))

        self.assertTrue(submanhwa.is_submanhwa_series_url("https://submanhwa.com/serie/solo-leveling/"))
        self.assertFalse(submanhwa.is_submanhwa_series_url("https://submanhwa.com/manga-genre/accion/"))
        self.assertFalse(submanhwa.is_submanhwa_series_url("https://submanhwa.com/serie/solo-leveling/capitulo-10/"))

        self.assertTrue(submanhwa.is_submanhwa_chapter_url("https://submanhwa.com/serie/solo-leveling/capitulo-10/"))
        self.assertTrue(submanhwa.is_submanhwa_chapter_url("https://submanhwa.com/serie/solo-leveling/capitulo-12-5/"))
        self.assertFalse(submanhwa.is_submanhwa_chapter_url("https://submanhwa.com/serie/solo-leveling/"))

    def test_search_pagination_and_metadata_parsing(self) -> None:
        def _search_page(items: list[tuple[int, str]], has_next: bool) -> str:
            cards = []
            for idx, name in items:
                cards.append(
                    f"""
                    <div class="c-tabs-item__content">
                      <div class="tab-thumb"><img data-src="https://submanhwa.com/wp-content/uploads/cov-{idx}.jpg" /></div>
                      <div class="post-title"><h3><a href="https://submanhwa.com/serie/obra-{idx}/">{name}</a></h3></div>
                      <div class="latest-chap"><span class="chapter"><a href="#">Capítulo {idx * 10}</a></span></div>
                      <div class="mg_status"><div class="summary-content">En emisión</div></div>
                      <div class="post-total-rating"><span class="score">4.8</span></div>
                      <div class="mg_genres"><div class="summary-content"><a>Acción</a><a>Fantasía</a></div></div>
                    </div>
                    """
                )
            next_btn = '<a class="next page-numbers" href="https://submanhwa.com/page/2/?s=solo">Siguiente</a>' if has_next else ""
            return f"<html><body>{''.join(cards)}<div class='pagination'>{next_btn}</div></body></html>"

        page1 = _search_page([(i, f"Solo Obra {i}") for i in range(1, 7)], has_next=True)
        page2 = _search_page([(i, f"Solo Obra {i}") for i in range(7, 10)], has_next=False)

        async def _fake_fetch(url: str, **_kw) -> str:
            return page2 if "/page/2/" in url else page1

        with (
            patch.object(submanhwa, "_fetch_sitemap_xml", AsyncMock(return_value="")),
            patch.object(submanhwa, "_fetch_submanhwa_html", side_effect=_fake_fetch),
        ):
            results = asyncio.run(submanhwa.search_submanhwa("solo", limit=0))

        self.assertEqual(len(results), 9)
        self.assertEqual(results[0].title, "Solo Obra 1")
        self.assertEqual(results[0].poster_url, "https://submanhwa.com/wp-content/uploads/cov-1.jpg")
        self.assertEqual(results[0].latest_chapter, "Capítulo 10")
        self.assertEqual(results[0].status, "En emisión")
        self.assertEqual(results[0].rating, "4.8")
        self.assertEqual(results[0].genres, ["Acción", "Fantasía"])

    def test_fetch_manga_reorders_ascending_and_uses_ajax_fallback(self) -> None:
        series_html_desc = """
        <html>
          <head><meta property="og:title" content="Leer Manhwa Torre Oscura Online Sub Español - SubManhwa" /></head>
          <body>
            <div class="post-title"><h1>Torre Oscura</h1></div>
            <div class="summary_image"><img data-lazy-src="/wp-content/uploads/torre.webp" /></div>
            <div class="summary__content"><p>Sinopsis de prueba para Torre Oscura.</p></div>
            <div class="author-content"><a>Autor Prueba</a></div>
            <div class="genres-content"><a>Acción</a><a>Aventura</a></div>
            <div class="post-status"><div class="post-content_item"><div class="summary-heading">Estado</div><div class="summary-content">Finalizado</div></div></div>
            <ul class="main version-chap">
              <li class="wp-manga-chapter"><a href="https://submanhwa.com/serie/torre-oscura/capitulo-3/">Capítulo 3</a><span class="chapter-release-date">Hoy</span></li>
              <li class="wp-manga-chapter"><a href="https://submanhwa.com/serie/torre-oscura/capitulo-2-5/">Capítulo 2.5</a></li>
              <li class="wp-manga-chapter"><a href="https://submanhwa.com/serie/torre-oscura/capitulo-1/">Capítulo 1</a></li>
            </ul>
          </body>
        </html>
        """
        manga = submanhwa.parse_submanhwa_manga_html(series_html_desc, "https://submanhwa.com/serie/torre-oscura/")
        self.assertEqual(manga.title, "Torre Oscura")
        self.assertEqual(manga.status, "Finalizado")
        self.assertEqual(manga.author, "Autor Prueba")
        self.assertEqual(manga.poster_url, "https://submanhwa.com/wp-content/uploads/torre.webp")
        self.assertEqual([c.chapter_num for c in manga.chapters], [1.0, 2.5, 3.0])

        # Ahora probamos fallback AJAX de Madara cuando el HTML inicial trae #manga-chapters-holder vacío
        empty_html = """
        <html><body>
          <div class="post-title"><h1>Manga AJAX</h1></div>
          <div id="manga-chapters-holder" data-id="777"></div>
        </body></html>
        """
        ajax_ul = """
        <ul class="main version-chap">
          <li class="wp-manga-chapter"><a href="https://submanhwa.com/serie/manga-ajax/capitulo-2/">Capítulo 2</a></li>
          <li class="wp-manga-chapter"><a href="https://submanhwa.com/serie/manga-ajax/capitulo-1/">Capítulo 1</a></li>
        </ul>
        """
        with (
            patch.object(submanhwa, "_fetch_sitemap_xml", AsyncMock(return_value="")),
            patch.object(submanhwa, "_fetch_submanhwa_html", AsyncMock(return_value=empty_html)),
            patch.object(submanhwa, "_post_submanhwa_form", AsyncMock(return_value=ajax_ul)),
        ):
            ajax_manga = asyncio.run(submanhwa.fetch_submanhwa_manga("https://submanhwa.com/serie/manga-ajax/"))
        self.assertEqual([c.chapter_num for c in ajax_manga.chapters], [1.0, 2.0])

    def test_sitemap_catalog_search_and_no_cf_fallback(self) -> None:
        index_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <sitemapindex>
          <sitemap><loc>https://submanhwa.com/manga_page_1/sitemap.xml</loc></sitemap>
          <sitemap><loc>https://submanhwa.com/manga_page_2/sitemap.xml</loc></sitemap>
        </sitemapindex>"""
        page1_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <sitemapindex>
          <sitemap><loc>https://submanhwa.com/el-amigo-de-la-infancia/sitemap.xml</loc><lastmod>2026-12-10</lastmod></sitemap>
          <sitemap><loc>https://submanhwa.com/juego-de-dinero/sitemap.xml</loc><lastmod>2026-12-14</lastmod></sitemap>
        </sitemapindex>"""
        page2_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <sitemapindex>
          <sitemap><loc>https://submanhwa.com/lookism-big-deal/sitemap.xml</loc><lastmod>2026-12-15</lastmod></sitemap>
        </sitemapindex>"""

        async def _fake_sitemap(url: str, **_kw) -> str:
            if url.endswith("/manga_page_1/sitemap.xml"):
                return page1_xml
            if url.endswith("/manga_page_2/sitemap.xml"):
                return page2_xml
            if url.endswith("/sitemap.xml"):
                return index_xml
            return ""

        html_spy = AsyncMock(side_effect=AssertionError("No debe invocar HTML/Playwright si sitemap cargó"))
        with (
            patch.object(submanhwa, "_fetch_sitemap_xml", side_effect=_fake_sitemap),
            patch.object(submanhwa, "_fetch_submanhwa_html", html_spy),
        ):
            hits = asyncio.run(submanhwa.search_submanhwa("juego de dinero"))
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0].url, "https://submanhwa.com/serie/juego-de-dinero")
            self.assertEqual(hits[0].title, "Juego De Dinero")

            hits_infancia = asyncio.run(submanhwa.search_submanhwa("amigo de la infancia"))
            self.assertEqual(len(hits_infancia), 1)
            self.assertEqual(hits_infancia[0].slug, "el-amigo-de-la-infancia")

            # Consulta inexistente en el catálogo cargado: debe devolver [] sin caer en Cloudflare /?s=
            empty_hits = asyncio.run(submanhwa.search_submanhwa("zenith"))
            self.assertEqual(empty_hits, [])
        html_spy.assert_not_called()

    def test_sitemap_chapters_skip_playwright_and_parse_laravel_reader(self) -> None:
        series_sitemap = """<?xml version="1.0" encoding="UTF-8"?>
        <urlset>
          <url><loc>https://submanhwa.com/serie/lookism-big-deal</loc><lastmod>2026-12-15</lastmod></url>
          <url><loc>https://submanhwa.com/serie/lookism-big-deal/10</loc><lastmod>2026-12-15</lastmod></url>
          <url><loc>https://submanhwa.com/serie/lookism-big-deal/2-5</loc><lastmod>2026-12-12</lastmod></url>
          <url><loc>https://submanhwa.com/serie/lookism-big-deal/1</loc><lastmod>2026-12-10</lastmod></url>
        </urlset>"""

        seen_calls: list[dict] = []

        async def _blocked_fast_html(url: str, **kwargs) -> str:
            seen_calls.append({"url": url, **kwargs})
            raise RuntimeError("SubManhwa devolvió HTTP 403")

        with (
            patch.object(submanhwa, "_fetch_sitemap_xml", AsyncMock(return_value=series_sitemap)),
            patch.object(submanhwa, "_fetch_submanhwa_html", side_effect=_blocked_fast_html),
        ):
            manga = asyncio.run(submanhwa.fetch_submanhwa_manga("https://submanhwa.com/serie/lookism-big-deal/"))

        self.assertEqual(manga.url, "https://submanhwa.com/serie/lookism-big-deal")
        self.assertEqual([c.chapter_num for c in manga.chapters], [1.0, 2.5, 10.0])
        self.assertEqual(manga.chapters[1].label, "Capítulo 2.5")
        self.assertEqual(len(seen_calls), 1)
        self.assertIs(seen_calls[0].get("allow_playwright"), False)
        self.assertIs(seen_calls[0].get("report_block"), False)

        # Selector ampliado para lector Laravel (.reader-content / #chapter-images)
        laravel_reader_html = """
        <html><body>
          <h1>Lookism Big Deal - Capítulo 2.5</h1>
          <div id="chapter-images">
            <img src="https://submanhwa.com/images/logo.png" />
            <img src="https://cdn.submanhwa.com/lookism/2-5/001.webp" />
            <img data-src="https://cdn.submanhwa.com/lookism/2-5/002.jpg" />
          </div>
        </body></html>
        """
        parsed_ch = submanhwa.parse_submanhwa_chapter_html(
            laravel_reader_html,
            "https://submanhwa.com/serie/lookism-big-deal/2-5",
        )
        self.assertEqual(parsed_ch.chapter_num, 2.5)
        self.assertEqual(
            parsed_ch.images,
            [
                "https://cdn.submanhwa.com/lookism/2-5/001.webp",
                "https://cdn.submanhwa.com/lookism/2-5/002.jpg",
            ],
        )

    def test_chapter_images_parsing_and_binary_validation(self) -> None:
        chap_html = """
        <html><body>
          <div class="c-btn_back"><a href="https://submanhwa.com/serie/torre-oscura/">Torre Oscura</a></div>
          <h1 id="chapter-heading">Torre Oscura - Capítulo 12.5</h1>
          <div class="reading-content">
            <img src="https://submanhwa.com/wp-content/themes/madara/images/logo.png" />
            <img data-src="https://cdn.submanhwa.com/ch12/01.jpg" />
            <img data-lazy-src="https://cdn.submanhwa.com/ch12/02.png" />
            <img src="data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==" data-original="https://cdn.submanhwa.com/ch12/03.webp" />
            <img src="https://cdn.submanhwa.com/banners/discord-banner.png" />
          </div>
        </body></html>
        """
        parsed = submanhwa.parse_submanhwa_chapter_html(
            chap_html,
            "https://submanhwa.com/serie/torre-oscura/capitulo-12-5/",
        )
        self.assertEqual(parsed.manga_title, "Torre Oscura")
        self.assertEqual(parsed.manga_url, "https://submanhwa.com/serie/torre-oscura/")
        self.assertEqual(parsed.chapter_num, 12.5)
        self.assertEqual(
            parsed.images,
            [
                "https://cdn.submanhwa.com/ch12/01.jpg",
                "https://cdn.submanhwa.com/ch12/02.png",
                "https://cdn.submanhwa.com/ch12/03.webp",
            ],
        )

        # Rechaza HTML / reto Cloudflare aunque la URL acabe en .jpg
        self.assertIsNone(submanhwa.detect_image_extension(b"<!DOCTYPE html><html><title>Just a moment...</title></html>", "https://cdn/01.jpg", "text/html"))
        self.assertEqual(submanhwa.detect_image_extension(_REAL_JPEG, "https://cdn/p1", ""), ".jpg")
        self.assertEqual(submanhwa.detect_image_extension(_REAL_PNG, "https://cdn/p2", ""), ".png")
        self.assertEqual(submanhwa.detect_image_extension(_REAL_WEBP, "https://cdn/p3", ""), ".webp")

    def test_chapter_range_selection_parser(self) -> None:
        chapters = [
            submanhwa.SubmanhwaChapter(index=1, label="Cap. 1", url="https://submanhwa.com/serie/x/cap-1/", chapter_num=1.0),
            submanhwa.SubmanhwaChapter(index=2, label="Cap. 2", url="https://submanhwa.com/serie/x/cap-2/", chapter_num=2.0),
            submanhwa.SubmanhwaChapter(index=3, label="Cap. 2.5", url="https://submanhwa.com/serie/x/cap-2-5/", chapter_num=2.5),
            submanhwa.SubmanhwaChapter(index=4, label="Cap. 3", url="https://submanhwa.com/serie/x/cap-3/", chapter_num=3.0),
            submanhwa.SubmanhwaChapter(index=5, label="Cap. 4", url="https://submanhwa.com/serie/x/cap-4/", chapter_num=4.0),
        ]
        self.assertEqual(submanhwa.parse_manga_chapter_selection("todos", chapters), ([0, 1, 2, 3, 4], []))
        self.assertEqual(submanhwa.parse_manga_chapter_selection("ultimos 2", chapters), ([3, 4], []))
        self.assertEqual(submanhwa.parse_manga_chapter_selection("primeros 2", chapters), ([0, 1], []))
        self.assertEqual(submanhwa.parse_manga_chapter_selection("1, 2.5, 99", chapters), ([0, 2], ["99"]))
        self.assertEqual(submanhwa.parse_manga_chapter_selection("2-4", chapters), ([1, 2, 3, 4], []))

    def test_real_cbz_and_zip_pack_creation(self) -> None:
        ch1 = submanhwa.SubmanhwaChapter(
            index=1,
            label="Capítulo 1",
            url="https://submanhwa.com/serie/mi-manhwa/capitulo-1/",
            chapter_num=1.0,
        )
        ch2 = submanhwa.SubmanhwaChapter(
            index=2,
            label="Capítulo 2.5",
            url="https://submanhwa.com/serie/mi-manhwa/capitulo-2-5/",
            chapter_num=2.5,
        )

        async def _fake_chap_imgs(ch_url: str) -> submanhwa.SubmanhwaChapterImages:
            tag = "1" if "capitulo-1" in ch_url else "2"
            return submanhwa.SubmanhwaChapterImages(
                manga_title="Mi Manhwa",
                manga_url="https://submanhwa.com/serie/mi-manhwa/",
                chapter_label=f"Capítulo {tag}",
                chapter_url=ch_url,
                chapter_num=1.0 if tag == "1" else 2.5,
                images=[
                    f"https://cdn.submanhwa.com/c{tag}/01.jpg",
                    f"https://cdn.submanhwa.com/c{tag}/02.png",
                    f"https://cdn.submanhwa.com/c{tag}/03.webp",
                ],
            )

        async def _fake_bin(img_url: str, **_kw) -> tuple[bytes, str]:
            if img_url.endswith(".png"):
                return _REAL_PNG, "image/png"
            if img_url.endswith(".webp"):
                return _REAL_WEBP, "image/webp"
            return _REAL_JPEG, "image/jpeg"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            with (
                patch.object(submanhwa, "fetch_submanhwa_chapter_images", side_effect=_fake_chap_imgs),
                patch.object(submanhwa, "_fetch_submanhwa_binary", side_effect=_fake_bin),
            ):
                # 1) Un solo capítulo -> devuelve .cbz directo
                res_single = asyncio.run(
                    submanhwa.download_chapters_to_zip_pack("Mi Manhwa", [ch1], tmp_dir / "single")
                )
                self.assertEqual(res_single.mode, "single_cbz")
                self.assertEqual(res_single.output_path.suffix, ".cbz")
                self.assertEqual(res_single.total_pages, 3)
                with zipfile.ZipFile(res_single.output_path, "r") as zf:
                    names = zf.namelist()
                    self.assertIn("0001.jpg", names)
                    self.assertIn("0002.png", names)
                    self.assertIn("0003.webp", names)
                    self.assertIn("ComicInfo.xml", names)
                    xml_txt = zf.read("ComicInfo.xml").decode("utf-8")
                    self.assertIn("<Series>Mi Manhwa</Series>", xml_txt)

                # 2) Múltiples capítulos -> devuelve .zip con archivos .cbz individuales adentro
                res_zip = asyncio.run(
                    submanhwa.download_chapters_to_zip_pack(
                        "Mi Manhwa",
                        [ch1, ch2],
                        tmp_dir / "batch",
                        selection_label="Completo (2 caps)",
                    )
                )
                self.assertEqual(res_zip.mode, "zip_pack")
                self.assertEqual(res_zip.output_path.suffix, ".zip")
                self.assertEqual(res_zip.chapters_packed, 2)
                self.assertEqual(res_zip.total_pages, 6)
                with zipfile.ZipFile(res_zip.output_path, "r") as outer_zip:
                    inner_names = outer_zip.namelist()
                    self.assertEqual(len(inner_names), 2)
                    self.assertTrue(all(n.endswith(".cbz") for n in inner_names))
                    for inner_name in inner_names:
                        nested_path = tmp_dir / inner_name
                        nested_path.write_bytes(outer_zip.read(inner_name))
                        with zipfile.ZipFile(nested_path, "r") as nested_cbz:
                            self.assertIn("0001.jpg", nested_cbz.namelist())
                            self.assertIn("ComicInfo.xml", nested_cbz.namelist())

    def test_unified_search_and_keyboard_include_submanhwa(self) -> None:
        smh_items = [
            submanhwa.SubmanhwaSearchResult(
                title="Omniscient Reader",
                url="https://submanhwa.com/serie/omniscient-reader/",
                slug="omniscient-reader",
                latest_chapter="Capítulo 210",
                status="En emisión",
                rating="4.9",
            )
        ]
        with (
            patch.object(unified_search, "search_compucalitv", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_mega_mkv", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_animeyt", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_animeflv", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_donghuas", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_submanhwa", AsyncMock(return_value=smh_items)),
        ):
            merged = asyncio.run(unified_search.search_unified("omniscient"))

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].source_site, "submanhwa")
        self.assertEqual(merged[0].site_badge, "📖")
        self.assertEqual(merged[0].post_type, "manga")

        kb = ui_helpers.build_unified_search_keyboard("s1", merged, active_source="all", page=0)
        cb_data = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn("uni:flt:s1:submanhwa", cb_data)

    def test_manga_handlers_keyboards_and_queue_processing(self) -> None:
        chapters = [
            submanhwa.SubmanhwaChapter(index=i, label=f"Capítulo {i}", url=f"https://submanhwa.com/serie/s/cap-{i}/", chapter_num=float(i))
            for i in range(1, 16)
        ]
        manga = submanhwa.SubmanhwaManga(
            title="Solo Leveling",
            url="https://submanhwa.com/serie/solo-leveling/",
            chapters=chapters,
        )
        home_kb = manga_handlers.build_manga_home_keyboard("mg1", manga, direct_chapter_idx=14)
        home_cbs = [b.callback_data for r in home_kb.inline_keyboard for b in r]
        self.assertIn("manga:ep:mg1:14", home_cbs)
        self.assertIn("manga:allzip:mg1", home_cbs)
        self.assertIn("manga:txt:mg1:0", home_cbs)

        ch_kb = manga_handlers.build_manga_chapters_keyboard(
            "mg1", manga, page=0, select_mode=True, selected_indices={0, 1}
        )
        ch_cbs = [b.callback_data for r in ch_kb.inline_keyboard for b in r]
        self.assertIn("manga:gozip:mg1", ch_cbs)
        self.assertIn("manga:gosep:mg1", ch_cbs)
        self.assertIn("manga:ch:mg1:1", ch_cbs)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            cfg = BotConfig(
                api_id=1,
                api_hash="h",
                bot_token="1:t",
                owner_id=1,
                data_dir=tmp_root / "data",
                work_dir=tmp_root / "work",
                links_dir=tmp_root / "links",
                workspace_dir=tmp_root / "ws",
                bin_dir=tmp_root / "bin",
                db_path=tmp_root / "bot.db",
            )
            cfg.data_dir.mkdir(parents=True, exist_ok=True)
            cfg.work_dir.mkdir(parents=True, exist_ok=True)
            cfg.workspace_dir.mkdir(parents=True, exist_ok=True)
            db = AsyncMock()
            db.get_setting = AsyncMock(return_value="pixeldrain")
            db.get_effective_output_channel = AsyncMock(return_value=None)
            db.record_job_completion = AsyncMock()
            db.record_job_metrics = AsyncMock()
            db.get_custom_thumb = AsyncMock(return_value="")
            db.delete_persisted_job = AsyncMock()
            db.update_user_stats = AsyncMock()
            db.record_job_history = AsyncMock()
            qm = QueueManager(
                MagicMock(),
                cfg,
                db,
                MagicMock(),
                MagicMock(is_connected=False, is_premium=False),
            )
            qm._resolve_destination_chat = AsyncMock(return_value=(101, "Privado"))  # type: ignore[method-assign]
            qm._send_text_safe = AsyncMock()  # type: ignore[method-assign]

            out_zip = tmp_root / "Solo Leveling [Completo].zip"
            out_zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

            fake_msg = MagicMock()
            fake_msg.chat = MagicMock(id=101)
            fake_msg.id = 55
            fake_msg.edit_text = AsyncMock()
            job = CompressionJob(
                job_id="mjob1",
                user_id=1,
                user_label="@tester",
                chat_id=101,
                status_message=fake_msg,
                filename="Solo Leveling [Completo].zip",
                options=CompressionOptions(send_as_document=True),
                source_url=manga.url,
                action_kind="leech",
                expect_video=False,
                save_to_server=True,
                media_meta={
                    "title": "Solo Leveling",
                    "category": "manga",
                    "source_site": "submanhwa",
                    "manga_selection_label": "Completo (2 caps)",
                    "manga_chapters": [
                        {"index": 1, "label": "Cap 1", "url": chapters[0].url, "chapter_num": 1.0},
                        {"index": 2, "label": "Cap 2", "url": chapters[1].url, "chapter_num": 2.0},
                    ],
                },
            )
            fake_pack = submanhwa.SubmanhwaPackResult(
                output_path=out_zip,
                mode="zip_pack",
                chapters_packed=2,
                total_pages=24,
                total_bytes=out_zip.stat().st_size,
                cbz_names=["Solo Leveling - Cap 001.cbz", "Solo Leveling - Cap 002.cbz"],
            )

            cap_txt = _build_delivery_caption(
                job,
                action_label="Descarga directa",
                res_lbl="N/A",
                in_size=4096,
                out_size=4096,
                elapsed=3.2,
                output_path=out_zip,
            )
            self.assertIn("Solo Leveling", cap_txt)
            self.assertIn("SubManhwa", cap_txt)

            with patch("core.queue_manager.download_chapters_to_zip_pack", AsyncMock(return_value=fake_pack)):
                asyncio.run(qm._execute_job(job))
            self.assertEqual(job.media_meta["manga_total_pages"], 24)
            self.assertEqual(job.media_meta["manga_chapters_packed"], 2)
            self.assertEqual(job.media_meta["manga_pack_mode"], "zip_pack")
            self.assertTrue((cfg.workspace_dir / "Solo Leveling [Completo].zip").is_file())

    def test_user_handlers_routes_submanhwa_url(self) -> None:
        msg_handlers: list = []

        class _FakeApp:
            def on_message(self, *args, **kwargs):
                def _dec(fn):
                    msg_handlers.append(fn)
                    return fn
                return _dec

            def on_callback_query(self, *args, **kwargs):
                return lambda fn: fn

            def on_inline_query(self, *args, **kwargs):
                return lambda fn: fn

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            cfg = BotConfig(
                api_id=1,
                api_hash="h",
                bot_token="1:t",
                owner_id=123,
                data_dir=tmp_root / "data",
                work_dir=tmp_root / "work",
                links_dir=tmp_root / "links",
                workspace_dir=tmp_root / "ws",
                bin_dir=tmp_root / "bin",
                db_path=tmp_root / "bot.db",
            )
            fake_db = MagicMock()
            fake_db.is_authorized = AsyncMock(return_value=True)
            fake_db.get_user = AsyncMock(return_value=None)
            fake_db.get_default_options = AsyncMock(return_value={})
            fake_qm = MagicMock()
            fake_qm.has_pending_password_prompt = MagicMock(return_value=False)

            user_handlers.register_user_handlers(
                _FakeApp(),  # type: ignore[arg-type]
                cfg,
                fake_db,
                fake_qm,
                MagicMock(),
            )
            on_text = next(fn for fn in msg_handlers if fn.__name__ == "on_text_message")
            msg = MagicMock()
            msg.from_user = MagicMock(id=123, username="user", first_name="User")
            msg.chat = MagicMock(id=456)
            msg.text = "https://submanhwa.com/serie/solo-leveling/"
            msg.reply_text = AsyncMock(return_value=MagicMock())

            mock_open = AsyncMock(return_value=True)
            with patch.object(user_handlers, "open_submanhwa_url", mock_open):
                asyncio.run(on_text(MagicMock(), msg))
            mock_open.assert_awaited_once()

    def test_cdp_ua_override_and_turnstile_click(self) -> None:
        cdp_calls: list[tuple[str, dict]] = []

        class _FakeCDP:
            async def send(self, method: str, params: dict) -> None:
                cdp_calls.append((method, params))

        class _FakeCtx:
            async def new_cdp_session(self, _page) -> _FakeCDP:
                return _FakeCDP()

        ua = (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/146.0.7680.15 Safari/537.36"
        )
        asyncio.run(submanhwa._apply_cdp_user_agent(_FakeCtx(), MagicMock(), ua))
        self.assertEqual(len(cdp_calls), 1)
        method, params = cdp_calls[0]
        self.assertEqual(method, "Emulation.setUserAgentOverride")
        brands = [b["brand"] for b in params["userAgentMetadata"]["brands"]]
        self.assertIn("Google Chrome", brands)
        self.assertNotIn("HeadlessChrome", str(params))
        self.assertEqual(params["userAgentMetadata"]["brands"][0]["version"], "146")

        # Sin iframe Turnstile -> devuelve False
        empty_page = MagicMock()
        empty_page.frames = [MagicMock(url="https://submanhwa.com/serie/x/1")]
        self.assertFalse(asyncio.run(submanhwa._try_click_cf_turnstile(empty_page)))

        # Con iframe Turnstile visible -> mueve ratón y hace clic, devuelve True
        cf_el = MagicMock()
        cf_el.scroll_into_view_if_needed = AsyncMock()
        cf_el.bounding_box = AsyncMock(return_value={"x": 100.0, "y": 200.0, "width": 300.0, "height": 65.0})
        cf_frame = MagicMock(url="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile")
        cf_frame.frame_element = AsyncMock(return_value=cf_el)

        cf_page = MagicMock()
        cf_page.frames = [cf_frame]
        cf_page.mouse = MagicMock()
        cf_page.mouse.move = AsyncMock()
        cf_page.mouse.click = AsyncMock()

        self.assertTrue(asyncio.run(submanhwa._try_click_cf_turnstile(cf_page)))
        cf_page.mouse.click.assert_awaited_once()
        cx, cy = cf_page.mouse.click.call_args.args
        self.assertGreater(cx, 100.0)
        self.assertLess(cx, 145.0)
        self.assertAlmostEqual(cy, 232.5, places=1)

    def test_zip_pack_aborts_early_on_consecutive_cf_403(self) -> None:
        chapters = [
            submanhwa.SubmanhwaChapter(
                index=i,
                label=f"Capítulo {i}",
                url=f"https://submanhwa.com/serie/obra/{i}",
                chapter_num=float(i),
            )
            for i in range(1, 7)
        ]
        fetch_mock = AsyncMock(
            side_effect=RuntimeError("SubManhwa devolvió HTTP 403 (bloqueo o protección Cloudflare activa).")
        )
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(submanhwa, "fetch_submanhwa_chapter_images", fetch_mock),
                patch.object(submanhwa.asyncio, "sleep", AsyncMock()),
            ):
                with self.assertRaises(RuntimeError) as ctx_err:
                    asyncio.run(submanhwa.download_chapters_to_zip_pack("Obra", chapters, Path(tmp)))
        self.assertIn("403", str(ctx_err.exception))
        self.assertEqual(fetch_mock.await_count, 3)

    def test_olympus_manga_client_and_search(self) -> None:
        from core import olympus_manga

        self.assertTrue(olympus_manga.is_olympus_url("https://olympusbiblioteca.com/series/comic-solo-leveling"))
        self.assertTrue(olympus_manga.is_olympus_series_url("https://olympusbiblioteca.com/series/comic-solo-leveling"))
        self.assertTrue(olympus_manga.is_olympus_chapter_url("https://olympusbiblioteca.com/series/comic-solo-leveling/capitulo/1"))

        mock_series_json = {
            "data": {
                "series": {
                    "current_page": 1,
                    "last_page": 1,
                    "data": [
                        {
                            "id": 11,
                            "name": "Academia de la Ascension",
                            "slug": "academia-de-la-ascension",
                            "cover": "/img/240/academia.jpg",
                            "chapter_count": 50,
                            "status": {"id": 1, "name": "Activo"},
                        }
                    ],
                }
            }
        }
        mock_chapters_json = {
            "data": [
                {"name": "1", "id": 101, "published_at": "2023-06-16T16:12:46.000000Z"},
                {"name": "2", "id": 102, "published_at": "2023-06-17T16:12:46.000000Z"},
            ],
            "meta": {"current_page": 1, "last_page": 1},
        }

        async def _fake_olympus_json(url: str, **_kw):
            if "/api/series?" in url:
                return mock_series_json
            if "/api/series/" in url and "/chapters" in url:
                return mock_chapters_json
            return None

        async def _fake_olympus_html(url: str):
            return """
            <html><head><meta property="og:title" content="Academia de la Ascension - Capítulo 2" /></head>
            <body>
              <img src="https://img.imolbl1.site/comics/11/102/01.webp" />
              <img src="https://img.imolbl1.site/comics/11/102/02.jpg" />
            </body></html>
            """

        with (
            patch.object(olympus_manga, "_fetch_olympus_json", side_effect=_fake_olympus_json),
            patch.object(olympus_manga, "_fetch_olympus_html", side_effect=_fake_olympus_html),
        ):
            results = asyncio.run(olympus_manga.search_olympus("academia"))
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].title, "Academia de la Ascension")
            self.assertEqual(results[0].source_site, "olympus")

            manga = asyncio.run(olympus_manga.fetch_olympus_manga("https://olympusbiblioteca.com/series/comic-academia-de-la-ascension"))
            self.assertEqual(manga.title, "Academia de la Ascension")
            self.assertEqual(len(manga.chapters), 2)
            self.assertEqual(manga.chapters[0].chapter_num, 1.0)
            self.assertEqual(manga.chapters[1].chapter_num, 2.0)

            ch_imgs = asyncio.run(olympus_manga.fetch_olympus_chapter_images("https://olympusbiblioteca.com/series/comic-academia-de-la-ascension/capitulo/2"))
            self.assertEqual(ch_imgs.chapter_num, 2.0)
            self.assertEqual(ch_imgs.manga_url, "https://olympusbiblioteca.com/series/comic-academia-de-la-ascension")
            self.assertEqual(len(ch_imgs.images), 2)
            self.assertIn("01.webp", ch_imgs.images[0])

            manga_from_ch = asyncio.run(
                olympus_manga.fetch_olympus_manga(
                    "https://olympusbiblioteca.com/series/comic-academia-de-la-ascension/capitulo/2"
                )
            )
            self.assertEqual(manga_from_ch.url, "https://olympusbiblioteca.com/series/comic-academia-de-la-ascension")
            self.assertEqual(manga_from_ch.source_site, "olympus")

    def test_manga_command_combines_olympus_and_preserves_source_site(self) -> None:
        from core import olympus_manga

        olympus_manga.clear_olympus_cache()
        msg_handlers: list = []

        class _FakeApp:
            def on_message(self, *args, **kwargs):
                def _dec(fn):
                    msg_handlers.append(fn)
                    return fn
                return _dec

            def on_callback_query(self, *args, **kwargs):
                return lambda fn: fn

        fake_db = MagicMock()
        fake_db.is_authorized = AsyncMock(return_value=True)
        fake_db.get_user = AsyncMock(return_value=None)
        fake_db.get_default_options = AsyncMock(return_value={})
        fake_qm = MagicMock()
        fake_qm.enqueue = AsyncMock(return_value=1)

        manga_handlers.register_manga_handlers(_FakeApp(), MagicMock(owner_id=1), fake_db, fake_qm)  # type: ignore[arg-type]
        cmd_manga = next(fn for fn in msg_handlers if fn.__name__ == "cmd_manga")

        smh_res = [
            submanhwa.SubmanhwaSearchResult(
                title="Solo Leveling SM",
                url="https://submanhwa.com/serie/solo-leveling/",
                source_site="submanhwa",
            )
        ]
        oly_res = [
            submanhwa.SubmanhwaSearchResult(
                title="Solo Leveling OLY",
                url="https://olympusbiblioteca.com/series/comic-solo-leveling",
                source_site="olympus",
            )
        ]

        status_msg = MagicMock()
        status_msg.edit_text = AsyncMock()
        msg = MagicMock()
        msg.from_user = MagicMock(id=1, username="tester", first_name="Tester")
        msg.chat = MagicMock(id=99)
        msg.text = "/manga solo leveling"
        msg.reply_text = AsyncMock(return_value=status_msg)

        with (
            patch.object(manga_handlers, "search_submanhwa", AsyncMock(return_value=smh_res)),
            patch.object(manga_handlers, "search_olympus", AsyncMock(return_value=oly_res)),
        ):
            asyncio.run(cmd_manga(MagicMock(), msg))

        self.assertEqual(len(manga_handlers.pending_manga_searches), 1)
        stored = next(iter(manga_handlers.pending_manga_searches.values()))
        self.assertEqual([r.source_site for r in stored["results"]], ["olympus", "submanhwa"])
        summary_html = manga_handlers._format_manga_search_summary("solo leveling", stored["results"], page=0)
        self.assertIn("Olympus", summary_html)
        self.assertIn("SubManhwa", summary_html)

        oly_manga = submanhwa.SubmanhwaManga(
            title="Solo Leveling OLY",
            url="https://olympusbiblioteca.com/series/comic-solo-leveling",
            source_site="olympus",
            chapters=[
                submanhwa.SubmanhwaChapter(
                    index=1,
                    label="Capítulo 1",
                    url="https://olympusbiblioteca.com/series/comic-solo-leveling/capitulo/1",
                    chapter_num=1.0,
                )
            ],
        )
        anchor = MagicMock()
        anchor.photo = None
        anchor.caption = None
        anchor.edit_text = AsyncMock()
        anchor.reply_text = AsyncMock(return_value=status_msg)
        asyncio.run(
            manga_handlers._enqueue_manga_pack_job(
                anchor_msg=anchor,
                user_id=1,
                user_label="@tester",
                chat_id=99,
                manga=oly_manga,
                chapters=oly_manga.chapters,
                save_to_server=False,
                pack_as_zip=False,
                db=fake_db,
                queue_mgr=fake_qm,
            )
        )
        enqueued_job = fake_qm.enqueue.call_args.args[0]
        self.assertEqual(enqueued_job.media_meta["source_site"], "olympus")
        cap_txt = _build_delivery_caption(
            enqueued_job,
            action_label="Descarga directa",
            res_lbl="N/A",
            in_size=1024,
            out_size=1024,
            elapsed=1.0,
            output_path=Path("Solo Leveling OLY - Cap 001.cbz"),
        )
        self.assertIn("Olympus Scanlation", cap_txt)

    def test_patchright_bootstrap_helpers(self) -> None:
        from core import ffmpeg_bootstrap

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            self.assertFalse(ffmpeg_bootstrap.is_patchright_available(tmp_p / "bin"))
            self.assertIsNone(ffmpeg_bootstrap.find_full_chromium_executable(tmp_p / "bin"))

            # Chromium completo usa --headless=new sin --no-zygote en el intento principal,
            # mientras headless-shell mantiene --headless y reserva --no-zygote como fallback
            full_fake = tmp_p / "chromium-1248" / "chrome-linux64" / "chrome"
            shell_fake = tmp_p / "chromium_headless_shell-1259" / "chrome-headless-shell-linux64" / "chrome-headless-shell"
            full_attempts = ffmpeg_bootstrap._build_chromium_smoke_attempts(full_fake, tmp_p / "prof")
            shell_attempts = ffmpeg_bootstrap._build_chromium_smoke_attempts(shell_fake, tmp_p / "prof")

            self.assertIn("--headless=new", full_attempts[0][1])
            self.assertNotIn("--no-zygote", full_attempts[0][1])
            self.assertTrue(any(a.startswith("--user-data-dir=") for a in full_attempts[0][1]))
            self.assertIn("--disable-crash-reporter", full_attempts[0][1])
            self.assertIn("--headless", shell_attempts[0][1])
            self.assertIn("--no-zygote", shell_attempts[1][1])

            # Subproceso real que exige --headless=new y rechaza --no-zygote (fallaba con código viejo)
            full_fake.parent.mkdir(parents=True, exist_ok=True)
            full_fake.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "args = sys.argv[1:]\n"
                "if '--no-zygote' in args or '--headless' in args or '--headless=new' not in args:\n"
                "    sys.stderr.write('unsupported legacy headless/no-zygote\\n')\n"
                "    sys.exit(2)\n"
                "print('<html><body></body></html>')\n",
                encoding="utf-8",
            )
            full_fake.chmod(0o755)
            smoke_env = ffmpeg_bootstrap.build_disk_safe_env(tmp_p / "bin")
            self.assertEqual(smoke_env.get("DBUS_SESSION_BUS_ADDRESS"), "disabled:")
            ok_full, msg_full = ffmpeg_bootstrap._smoke_test_chromium(full_fake, smoke_env, timeout_sec=5)
            self.assertTrue(ok_full, msg_full)
            self.assertIn("headless=new", msg_full)

            # Subproceso real que se cuelga: TimeoutExpired debe reportar el motivo y stderr, nunca cortarse en '--dum'
            hang_exe = tmp_p / "chromium-1248" / "chrome-linux64" / "chrome_hang"
            hang_exe.write_text(
                f"#!{sys.executable}\n"
                "import sys, time\n"
                "sys.stderr.write('stuck waiting dbus\\n')\n"
                "sys.stderr.flush()\n"
                "time.sleep(5)\n",
                encoding="utf-8",
            )
            hang_exe.chmod(0o755)
            ok_hang, msg_hang = ffmpeg_bootstrap._smoke_test_chromium(hang_exe, smoke_env, timeout_sec=1)
            self.assertFalse(ok_hang)
            self.assertIn("Timeout tras 1s", msg_hang)
            self.assertIn("stuck waiting dbus", msg_hang)
            self.assertNotIn("--dum", msg_hang)


if __name__ == "__main__":
    unittest.main()
