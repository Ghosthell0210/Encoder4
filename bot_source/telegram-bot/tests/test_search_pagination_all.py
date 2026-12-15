"""Pruebas reales de paginación completa y eliminación de topes en todos los buscadores."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()

from core import (  # noqa: E402
    animeflv,
    animeyt,
    apk_stores,
    books_search,
    compucalitv,
    dodi_repacks,
    donghua_search,
    gamezfull,
    mega_mkv,
    unified_search,
)


class TestSearchPaginationAll(unittest.TestCase):
    def setUp(self) -> None:
        compucalitv.clear_compucalitv_cache()
        mega_mkv.clear_mega_mkv_cache()
        animeyt.clear_animeyt_cache()
        animeflv.clear_animeflv_cache()
        donghua_search._SEARCH_CACHE.clear()
        gamezfull._SEARCH_CACHE.clear()
        dodi_repacks._SEARCH_CACHE.clear()
        apk_stores._SEARCH_CACHE.clear()
        books_search._SEARCH_CACHE.clear()

    def test_compucalitv_paginates_all_pages_beyond_18(self) -> None:
        async def _fake_api(path: str, params=None, **_kw):
            params = params or {}
            if path != "/search" or params.get("post_type") != "movies":
                return {"error": False, "data": {"posts": [], "pagination": {"last_page": 1}}}
            pg = int(params.get("page") or 1)
            counts = {1: 15, 2: 15, 3: 10}
            cnt = counts.get(pg, 0)
            offset = (pg - 1) * 15
            posts = [
                {
                    "_id": 1000 + offset + i,
                    "slug": f"dragon-movie-{offset + i}",
                    "title": f"Dragon Movie {offset + i}",
                    "type": "movies",
                    "release_date": "2024-01-01",
                }
                for i in range(1, cnt + 1)
            ]
            return {"error": False, "data": {"posts": posts, "pagination": {"last_page": 3}}}

        with (
            patch.object(compucalitv, "_fetch_api_json", side_effect=_fake_api),
            patch.object(compucalitv, "_validate_external_url", side_effect=lambda u: u),
        ):
            res = asyncio.run(compucalitv.search_compucalitv("dragon"))
        self.assertEqual(len(res), 40)
        self.assertEqual(len({r.post_id for r in res}), 40)

    def test_mega_mkv_paginates_wp_rest_beyond_25(self) -> None:
        def _make_wp_post(idx: int) -> dict:
            return {
                "id": 5000 + idx,
                "slug": f"marvel-pelicula-{idx}-1080p-latino-mkv",
                "link": f"https://mega-mkv.com/marvel-pelicula-{idx}-1080p-latino-mkv/",
                "title": {"rendered": f"Marvel Película {idx} 1080p Latino MKV"},
                "content": {"rendered": "Audio Latino Dual MKV"},
            }

        async def _fake_wp(path: str, params=None):
            params = params or {}
            self.assertEqual(params.get("per_page"), 100)
            pg = int(params.get("page") or 1)
            if pg == 1:
                return [_make_wp_post(i) for i in range(1, 101)]
            if pg == 2:
                return [_make_wp_post(i) for i in range(101, 126)]
            return []

        with patch.object(mega_mkv, "_fetch_wp_json", side_effect=_fake_wp):
            res = asyncio.run(mega_mkv.search_mega_mkv("marvel"))
        self.assertEqual(len(res), 125)
        self.assertEqual(len({r.url for r in res}), 125)

    def test_animeyt_combines_json_and_paginated_html_beyond_12(self) -> None:
        json_payload = json.dumps(
            {
                "results": [
                    {
                        "id": i,
                        "title": f"Dragon Anime JSON {i}",
                        "type": "TV",
                        "url": f"https://animeyt.cc/tv/dragon-anime-{i}/",
                    }
                    for i in range(1, 9)
                ]
            }
        )

        def _html_page(start_idx: int, end_idx: int, has_next: bool) -> str:
            cards = "".join(
                f'<article class="aniyt-anime-card"><h3><a href="https://animeyt.cc/tv/dragon-anime-{i}/">Dragon Anime {i}</a></h3></article>'
                for i in range(start_idx, end_idx + 1)
            )
            nav = '<a href="https://animeyt.cc/page/2/?s=dragon">2</a><a href="https://animeyt.cc/page/3/?s=dragon">3</a>' if has_next else ""
            return f"<html><body>{cards}{nav}</body></html>"

        async def _fake_fetch(url: str, **_kw) -> str:
            if "wp-json" in url:
                return json_payload
            if "/page/2/" in url:
                return _html_page(15, 24, False)
            if "/page/3/" in url:
                return _html_page(25, 28, False)
            return _html_page(5, 14, True)

        with patch.object(animeyt, "_fetch_text_http", side_effect=_fake_fetch):
            res = asyncio.run(animeyt.search_animeyt("dragon"))
        self.assertEqual(len(res), 28)

    def test_animeflv_combines_json_and_paginated_browse(self) -> None:
        json_payload = json.dumps(
            {
                "items": [
                    {
                        "id": i,
                        "title": f"Anime FLV {i}",
                        "url": f"https://animeflv.at/anime/anime-flv-{i}/",
                        "type": "Anime",
                    }
                    for i in range(1, 6)
                ],
                "has_more": True,
            }
        )

        def _browse_html(start_i: int, end_i: int, with_pg2: bool) -> str:
            arts = "".join(
                f'<article class="Anime alt B"><a href="https://animeflv.at/anime/anime-flv-{i}/"><h3>Anime FLV {i}</h3></a></article>'
                for i in range(start_i, end_i + 1)
            )
            nav = '<a href="https://animeflv.at/browse/?q=no&amp;page=2">2</a>' if with_pg2 else ""
            return f"<html><body>{arts}{nav}</body></html>"

        async def _fake_fetch(url: str, **_kw) -> str:
            if "wp-json" in url:
                return json_payload
            if "page=2" in url:
                return _browse_html(21, 32, False)
            return _browse_html(1, 20, True)

        with patch.object(animeflv, "_fetch_text_http", side_effect=_fake_fetch):
            res = asyncio.run(animeflv.search_animeflv("no"))
        self.assertEqual(len(res), 32)

    def test_donghuas_paginates_all_three_sites_beyond_18(self) -> None:
        def _sdh_html(start_i: int, end_i: int, with_p2: bool) -> str:
            cards = "".join(
                f'<article class="donghua-card"><a href="/donghua/sd-{i}/"><h3>SD {i}</h3></a></article>'
                for i in range(start_i, end_i + 1)
            )
            nav = '<a href="https://seriesdonghua.com/buscar.php?s=soul&amp;page=2">2</a>' if with_p2 else ""
            return f"<html><body>{cards}{nav}</body></html>"

        def _dhl_html(start_i: int, end_i: int, with_p2: bool) -> str:
            cards = "".join(
                f'<a class="poster-card" href="/series/dl-{i}"><img src="https://img/dl{i}.jpg" alt="DL {i}"/><span>DL {i}</span></a>'
                for i in range(start_i, end_i + 1)
            )
            nav = '<a href="https://donghualife.com/series?q=soul&amp;page=2">2</a>' if with_p2 else ""
            return f"<html><body>{cards}{nav}</body></html>"

        def _xs_html(start_i: int, end_i: int, with_p2: bool) -> str:
            cards = "".join(
                f'<a class="xs-poster-card" href="/serie/xs-{i}"><p>XS {i}</p><p>2024</p></a>'
                for i in range(start_i, end_i + 1)
            )
            nav = '<a href="https://xiansear.net/catalogo?q=soul&amp;page=2">2</a>' if with_p2 else ""
            return f"<html><body>{cards}{nav}</body></html>"

        async def _fake_fetch(url: str, **_kw) -> str:
            if "seriesdonghua.com" in url:
                return _sdh_html(16, 25, False) if "page=2" in url else _sdh_html(1, 15, True)
            if "old.donghualife.com" in url:
                return ""
            if "donghualife.com" in url:
                return _dhl_html(13, 20, False) if "page=2" in url else _dhl_html(1, 12, True)
            if "xiansear.net" in url:
                return _xs_html(11, 15, False) if "page=2" in url else _xs_html(1, 10, True)
            return ""

        with patch.object(donghua_search, "_fetch_text_http", side_effect=_fake_fetch):
            res = asyncio.run(donghua_search.search_donghuas("soul"))
        self.assertEqual(len(res), 60)

    def test_unified_search_returns_all_beyond_30(self) -> None:
        ccv = [
            compucalitv.CompucaliSearchResult(
                post_id=i,
                title=f"Hero {i}",
                original_title="",
                slug=f"hero-{i}",
                post_type="movies",
                url=f"https://compucalitv.tv/peliculas/hero-{i}",
            )
            for i in range(1, 26)
        ]
        mmkv = [
            mega_mkv.MegaMkvSearchResult(
                post_id=100 + i,
                title=f"Hero MKV {i}",
                original_title="",
                slug=f"hero-mkv-{i}",
                post_type="movies",
                url=f"https://mega-mkv.com/hero-mkv-{i}/",
            )
            for i in range(1, 26)
        ]
        ayt = [
            animeyt.AnimeYTSearchResult(
                post_id=f"a{i}",
                title=f"Hero Anime {i}",
                slug=f"hero-anime-{i}",
                url=f"https://animeyt.cc/tv/hero-anime-{i}/",
            )
            for i in range(1, 11)
        ]
        with (
            patch.object(unified_search, "search_compucalitv", AsyncMock(return_value=ccv)),
            patch.object(unified_search, "search_mega_mkv", AsyncMock(return_value=mmkv)),
            patch.object(unified_search, "search_animeyt", AsyncMock(return_value=ayt)),
            patch.object(unified_search, "search_animeflv", AsyncMock(return_value=[])),
            patch.object(unified_search, "search_donghuas", AsyncMock(return_value=[])),
        ):
            merged = asyncio.run(unified_search.search_unified("hero"))
        self.assertEqual(len(merged), 60)

    def test_gamezfull_and_dodi_paginate_all_beyond_18(self) -> None:
        def _gz_page(s_i: int, e_i: int, has_p2: bool) -> str:
            cards = "".join(
                f'<article class="post"><h2 class="entry-title"><a href="https://www.gamezfull.com/game-{i}/">Game PC {i}</a></h2></article>'
                for i in range(s_i, e_i + 1)
            )
            nav = '<a href="https://www.gamezfull.com/page/2/?s=game">2</a>' if has_p2 else ""
            return f"<html><body>{cards}{nav}</body></html>"

        async def _fake_gz(url: str) -> str:
            return _gz_page(23, 44, False) if "/page/2/" in url else _gz_page(1, 22, True)

        def _dodi_page(s_i: int, e_i: int, has_p2: bool) -> str:
            cards = "".join(
                f'<article class="post"><h2 class="entry-title"><a href="https://dodi-repacks.pro/repack-{i}/">Repack {i}</a></h2></article>'
                for i in range(s_i, e_i + 1)
            )
            nav = '<a href="https://dodi-repacks.pro/page/2/?s=repack">2</a>' if has_p2 else ""
            return f"<html><body>{cards}{nav}</body></html>"

        async def _fake_dodi(url: str) -> str:
            return _dodi_page(21, 40, False) if "/page/2/" in url else _dodi_page(1, 20, True)

        with (
            patch.object(gamezfull, "_fetch_gamezfull_html", side_effect=_fake_gz),
            patch.object(dodi_repacks, "_fetch_dodi_html", side_effect=_fake_dodi),
        ):
            gz_res = asyncio.run(gamezfull.search_gamezfull("game"))
            dd_res = asyncio.run(dodi_repacks.search_dodi_repacks("repack"))

        self.assertEqual(len(gz_res), 44)
        self.assertEqual(len(dd_res), 40)

    def test_apk_stores_returns_beyond_10_per_store_and_paginates(self) -> None:
        def _ud_html(s_i: int, e_i: int, has_p2: bool) -> str:
            cards = "".join(
                f'<div class="item"><div class="name"><a href="https://app-{i}.en.uptodown.com/android" title="App {i}">App {i}</a></div></div>'
                for i in range(s_i, e_i + 1)
            )
            nav = '<a href="https://en.uptodown.com/android/search?q=app&page=2">2</a>' if has_p2 else ""
            return f"<html><body>{cards}{nav}</body></html>"

        ap_html = "".join(
            f'<a class="first-info" href="https://apkpure.com/app-{i}/com.app.p{i}"><p class="p1">AP App {i}</p></a>'
            for i in range(1, 19)
        )

        async def _fake_store_html(url: str, **_kw) -> str:
            if "uptodown" in url:
                return _ud_html(13, 20, False) if "page=2" in url else _ud_html(1, 12, True)
            return f"<html><body>{ap_html}</body></html>"

        with patch.object(apk_stores, "_fetch_store_html", side_effect=_fake_store_html):
            merged = asyncio.run(apk_stores.search_apk_stores("app"))
        self.assertEqual(len(merged), 38)

    def test_books_search_paginates_beyond_30(self) -> None:
        async def _fake_json(url: str, **_kw):
            if "gutendex.com" in url:
                if "page=2" in url:
                    return {
                        "results": [
                            {"id": 200 + i, "title": f"Libro Gutenberg {20 + i}", "languages": ["es"], "authors": [{"name": "Autor A"}], "formats": {}}
                            for i in range(1, 21)
                        ],
                        "next": None,
                    }
                return {
                    "results": [
                        {"id": 100 + i, "title": f"Libro Gutenberg {i}", "languages": ["es"], "authors": [{"name": "Autor A"}], "formats": {}}
                        for i in range(1, 21)
                    ],
                    "next": f"{books_search.GUTENDEX_BOOKS_URL}?languages=es&search=historia&page=2",
                }
            if "openlibrary.org" in url:
                pg = 2 if "page=2" in url else 1
                cnt = 50 if pg == 1 else 25
                base = 0 if pg == 1 else 50
                return {
                    "numFound": 75,
                    "docs": [
                        {"key": f"/works/OL{base + i}W", "title": f"Historia Universal {base + i}", "language": ["spa"], "author_name": ["Autor B"]}
                        for i in range(1, cnt + 1)
                    ],
                }
            return None

        with patch.object(books_search, "_fetch_json_get", side_effect=_fake_json):
            _mode, _q, res, _errs = asyncio.run(books_search.search_books("historia"))
        self.assertGreaterEqual(len(res), 100)


if __name__ == "__main__":
    unittest.main()
