"""Pruebas unitarias para core/juegosdepcfull.py, sites/juegosdepcfull_site.py y core/link_checker.py."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

_BOT_ROOT = Path(__file__).resolve().parent.parent
if str(_BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(_BOT_ROOT))
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()

if importlib.util.find_spec("aiosqlite") is None:
    _aiosql_stub = types.ModuleType("aiosqlite")
    _aiosql_stub.Connection = object  # type: ignore[attr-defined]
    _aiosql_stub.Row = object  # type: ignore[attr-defined]
    sys.modules["aiosqlite"] = _aiosql_stub

from core import juegosdepcfull  # noqa: E402
from core import link_checker  # noqa: E402
from sites.juegosdepcfull_site import JuegosDePCFullHandler  # noqa: E402


class TestJuegosDePCFullAndLinkChecker(unittest.TestCase):
    def setUp(self) -> None:
        juegosdepcfull.clear_juegosdepcfull_cache()
        link_checker.clear_link_check_cache()

    def test_juegosdepcfull_urls_and_handler(self) -> None:
        self.assertTrue(juegosdepcfull.is_juegosdepcfull_url("https://juegosdepcfull.com/resident-evil-village/"))
        self.assertTrue(juegosdepcfull.is_juegosdepcfull_url("https://www.juegosdepcfull.com/tenebris-somnia/"))
        self.assertFalse(juegosdepcfull.is_juegosdepcfull_url("https://evil-juegosdepcfull.com/x/"))
        self.assertFalse(juegosdepcfull.is_juegosdepcfull_url("ftp://juegosdepcfull.com/x/"))
        self.assertTrue(juegosdepcfull.is_playpastelinks_url("https://playpastelinks.com/p/G0c3I"))
        self.assertFalse(juegosdepcfull.is_playpastelinks_url("https://playpastelinks.com/login"))
        self.assertFalse(juegosdepcfull.is_playpastelinks_url("https://evil.example/p/G0c3I"))
        self.assertTrue(JuegosDePCFullHandler().matches("https://juegosdepcfull.com/algo/"))
        self.assertFalse(JuegosDePCFullHandler().matches("https://pivigames.blog/algo/"))

    def test_playpastelinks_extracts_public_links_and_skips_login_or_turnstile(self) -> None:
        public_html = (
            '<html><body>'
            '<a href="https://mega.nz/file/aaa#bbb">MEGA</a>'
            '<a href="https://www.mediafire.com/file/xyz123/game.part1.rar/file">MF1</a>'
            '<a href="https://www.mediafire.com/file/xyz456/game.part2.rar/file">MF2</a>'
            '<a href="http://127.0.0.1/ssrf.rar">local</a>'
            '<a href="https://playpastelinks.com/login">login</a>'
            '</body></html>'
        )
        extracted = juegosdepcfull.extract_direct_links_from_playpastelinks_html(public_html)
        self.assertEqual(len(extracted), 3)
        self.assertIn("https://mega.nz/file/aaa#bbb", extracted)
        self.assertIn("https://www.mediafire.com/file/xyz123/game.part1.rar/file", extracted)
        self.assertFalse(any("playpastelinks.com" in u for u in extracted))

        login_html = (
            '<form method="post" action="">'
            '<input type="email" name="correo">'
            '<input type="password" name="contrasena">'
            '<button>Ingresar</button>'
            '<a href="https://mega.nz/file/should_skip#k">skip</a>'
            '</form>'
        )
        self.assertTrue(juegosdepcfull.is_playpastelinks_login_html(login_html))
        self.assertEqual(juegosdepcfull.extract_direct_links_from_playpastelinks_html(login_html), [])

        ts_html = '<div class="cf-turnstile"></div><a href="https://mega.nz/file/should_skip#k">skip</a>'
        self.assertTrue(juegosdepcfull.is_playpastelinks_login_html(ts_html))
        self.assertEqual(juegosdepcfull.extract_direct_links_from_playpastelinks_html(ts_html), [])

    def test_juegosdepcfull_wp_search_and_post_parser(self) -> None:
        sample = [
            {
                "link": "https://juegosdepcfull.com/resident-evil-village-deluxe-edition-pc1/",
                "title": {"rendered": "Resident Evil Village Deluxe Edition PC"},
                "content": {
                    "rendered": (
                        "<p>Tamaño: 29.5 GB · Contraseña: juegosdepcfull.com</p>"
                        '<a href="https://playpastelinks.com/p/G0c3I">Public</a>'
                        '<a href="https://playpastelinks.com/p/iPJjG">Login</a>'
                    )
                },
                "excerpt": {"rendered": "<p>Survival horror. Tamaño: 29.5 GB</p>"},
                "_embedded": {"wp:featuredmedia": [{"source_url": "https://juegosdepcfull.com/cover.jpg"}]},
            }
        ]
        sres = juegosdepcfull.parse_juegosdepcfull_wp_posts(sample)
        self.assertEqual(len(sres), 1)
        self.assertEqual(sres[0].source_site, "juegosdepcfull")
        self.assertEqual(sres[0].poster_url, "https://juegosdepcfull.com/cover.jpg")

        public_paste = (
            '<a href="https://mega.nz/file/111#key">M1</a>'
            '<a href="https://www.mediafire.com/file/222/rev.part1.rar/file">MF1</a>'
            '<a href="https://www.mediafire.com/file/333/rev.part2.rar/file">MF2</a>'
        )
        login_paste = '<form><input type="password" name="contrasena"><button>Ingresar</button></form>'

        async def _fake_fetch(url: str, **_kw):
            if "wp-json" in url:
                import json

                return json.dumps(sample)
            if "G0c3I" in url:
                return public_paste
            return login_paste

        with mock.patch.object(juegosdepcfull, "_fetch_text", side_effect=_fake_fetch):
            post = asyncio.run(
                juegosdepcfull.fetch_juegosdepcfull_post(
                    "https://juegosdepcfull.com/resident-evil-village-deluxe-edition-pc1/"
                )
            )
        self.assertIsNotNone(post)
        assert post is not None
        self.assertEqual(post.source_site, "juegosdepcfull")
        self.assertEqual(len(post.downloads), 2)
        by_prov = {o.provider: o for o in post.downloads}
        self.assertEqual(by_prov["mega"].kind, "single")
        self.assertEqual(by_prov["mediafire"].kind, "multipart")
        self.assertEqual(by_prov["mediafire"].part_count, 2)
        self.assertTrue(juegosdepcfull.build_juegosdepcfull_filename(post.title).endswith(".rar"))

    def test_link_checker_hides_dead_keeps_alive_and_unknown_and_drops_broken_multipart(self) -> None:
        async def _run() -> None:
            alive_url = "https://www.mediafire.com/file/alive1/ok.rar/file"
            dead_url = "https://www.mediafire.com/file/dead1/gone.rar/file"
            mega_dead = "https://mega.nz/file/deadmega#key"
            timeout_url = "https://www.mediafire.com/file/slow1/slow.rar/file"
            mp_ok_1 = "https://gofile.io/d/part1ok"
            mp_dead_2 = "https://gofile.io/d/part2gone"

            async def _fake_resolve(u: str):
                if u in {alive_url, mp_ok_1}:
                    return types.SimpleNamespace(direct_url=u)
                if u in {dead_url, mp_dead_2}:
                    raise RuntimeError("HTTP 404 Not Found: file deleted")
                if u == timeout_url:
                    raise TimeoutError("timed out")
                return None

            async def _fake_probe_mega(u: str, bin_dir=None):
                raise RuntimeError("Mega bloqueó este archivo (-16)")

            opts = [
                types.SimpleNamespace(label="MF OK", kind="single", urls=[alive_url]),
                types.SimpleNamespace(label="MF Dead", kind="single", urls=[dead_url]),
                types.SimpleNamespace(label="Mega Dead", kind="single", urls=[mega_dead]),
                types.SimpleNamespace(label="MF Slow", kind="single", urls=[timeout_url]),
                types.SimpleNamespace(label="GF Broken Multipart", kind="multipart", urls=[mp_ok_1, mp_dead_2]),
            ]

            with (
                mock.patch.object(link_checker, "_is_safe_public_http_url", return_value=True),
                mock.patch.object(link_checker, "resolve_host_link", side_effect=_fake_resolve) as res_mock,
                mock.patch("core.mega_dl.probe_mega", side_effect=_fake_probe_mega),
            ):
                kept, removed, dead_urls = await link_checker.filter_available_download_options(
                    opts,
                    url_getter=lambda o: o.urls,
                    is_multipart=lambda o: o.kind == "multipart",
                    concurrency=2,
                    keep_unknown=True,
                )
                self.assertEqual([o.label for o in kept], ["MF OK", "MF Slow"])
                self.assertEqual(removed, 3)
                self.assertEqual(dead_urls, 3)

                # Caché TTL: los vivos y caídos no vuelven a sondearse; el timeout sí.
                calls_before = res_mock.call_count
                res_alive_cached = await link_checker.check_link_availability(alive_url)
                res_dead_cached = await link_checker.check_link_availability(dead_url)
                self.assertEqual(res_alive_cached.status, "available")
                self.assertEqual(res_dead_cached.status, "dead")
                self.assertEqual(res_mock.call_count, calls_before)

                res_timeout_retry = await link_checker.check_link_availability(timeout_url)
                self.assertEqual(res_timeout_retry.status, "unknown")
                self.assertEqual(res_mock.call_count, calls_before + 1)

        asyncio.run(_run())

    def test_link_checker_blocks_ssrf_and_masks_query_in_logs(self) -> None:
        async def _run() -> None:
            res = await link_checker.check_link_availability("http://127.0.0.1:8080/secret?token=abc")
            self.assertEqual(res.status, "dead")
            masked = link_checker._mask_url_for_log("https://example.com/file?token=supersecret")
            self.assertEqual(masked, "https://example.com/file?[REDACTED]")
            self.assertNotIn("supersecret", masked)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
