"""Pruebas unitarias para integración de BlizzBoyGames (WP API, blizzpaste, Pastebin y seguridad)."""

from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

# Stubs mínimos para dependencias opcionales si no están instaladas en el entorno de pruebas
for _mod_name in ("aiohttp", "dotenv", "aiosqlite", "psutil"):
    if _mod_name not in sys.modules:
        try:
            __import__(_mod_name)
        except ImportError:
            _stub = types.ModuleType(_mod_name)
            if _mod_name == "dotenv":
                _stub.load_dotenv = lambda *_a, **_kw: None  # type: ignore[attr-defined]
            elif _mod_name == "aiosqlite":
                _stub.Connection = object  # type: ignore[attr-defined]
            elif _mod_name == "aiohttp":
                class _ClientTimeout:
                    def __init__(self, **_kw): pass
                _stub.ClientTimeout = _ClientTimeout  # type: ignore[attr-defined]
                _stub.ClientSession = object  # type: ignore[attr-defined]
            sys.modules[_mod_name] = _stub

from core import blizzboygames
from sites.blizzboygames_site import BlizzBoyGamesHandler


SAMPLE_WP_POSTS = [
    {
        "id": 1001,
        "slug": "juegos-gratis-de-la-semana",
        "title": {"rendered": "¡Juegos Gratis de la Semana!"},
        "link": "https://www.blizzboygames.net/juegos-gratis-de-la-semana/",
        "excerpt": {"rendered": "<p>Epic Games gratis.</p>"},
        "content": {"rendered": '<p><a href="https://store.epicgames.com/">Epic</a></p>'},
    },
    {
        "id": 1002,
        "slug": "descargar-netflix",
        "title": {"rendered": "Descargar Netflix"},
        "link": "https://www.blizzboygames.net/descargar-netflix/",
        "excerpt": {"rendered": "<p>App de streaming.</p>"},
        "content": {"rendered": "<p>Streaming.</p>"},
    },
    {
        "id": 1003,
        "slug": "rayman-legends-oferta-25",
        "title": {"rendered": "Rayman Legends (Oferta -25%)"},
        "link": "https://www.blizzboygames.net/rayman-legends-oferta-25/",
        "excerpt": {"rendered": "<p>Oferta.</p>"},
        "content": {"rendered": "<p>Instant Gaming.</p>"},
    },
    {
        "id": 68053,
        "slug": "well-dweller-pc-full-espanol",
        "title": {"rendered": "Well Dweller PC Full Español"},
        "link": "https://www.blizzboygames.net/well-dweller-pc-full-espanol/",
        "excerpt": {"rendered": "<p>Aventura de plataformas metroidvania.</p>"},
        "content": {
            "rendered": (
                '<p><img src="https://www.blizzboygames.net/wp-content/uploads/2017/06/Separador.png" /></p>'
                '<p><img src="https://www.blizzboygames.net/wp-content/uploads/2026/09/WELLDWE.jpg" /></p>'
                "<p>Plataforma: PC<br>Idioma (Textos): Español, Inglés<br>Genero: Acción, Aventura<br>"
                "Tamaño: 614 MB<br>Versión: ElAmigos Update 02/10/2026<br>"
                "Almacenamiento: 2 GB<br>Contraseña: <strong>www.blizzboygames.net</strong></p>"
                '<a href="https://blizzpaste.com/?v=99111"><img src="https://www.blizzboygames.net/wp-content/uploads/Descargar-Mediafire.png" /></a>'
                '<a href="https://blizzpaste.com/?v=99222"><img src="https://www.blizzboygames.net/wp-content/uploads/Descargar-GDrive.png" /></a>'
                '<a href="https://blizzpaste.com/?v=99333"><img src="https://www.blizzboygames.net/wp-content/uploads/Descargar-Mas.png" /></a>'
                '<a href="https://blizzpaste.com/?v=512"><img src="https://www.blizzboygames.net/wp-content/uploads/WinRarLogo.jpg" /></a>'
                '<a href="https://blizzpaste.com/?v=511"><img src="https://www.blizzboygames.net/wp-content/uploads/JdownLogo.jpg" /></a>'
                '<a href="https://www.instant-gaming.com/es/24132/">Comprar</a>'
            )
        },
    },
]


class TestBlizzBoyGames(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        blizzboygames.clear_blizzboygames_cache()

    def test_url_helpers_and_pastebin_conversion(self) -> None:
        self.assertTrue(blizzboygames.is_blizzboygames_url("https://www.blizzboygames.net/well-dweller-pc-full-espanol/"))
        self.assertFalse(blizzboygames.is_blizzboygames_url("https://evil.example/blizzboygames.net/"))
        self.assertTrue(blizzboygames.is_blizzpaste_url("https://blizzpaste.com/?v=12345"))
        self.assertFalse(blizzboygames.is_blizzpaste_url("https://pastebin.com/AbCd1234"))

        self.assertEqual(blizzboygames.to_pastebin_raw_url("https://pastebin.com/AbCd1234"), "https://pastebin.com/raw/AbCd1234")
        self.assertEqual(blizzboygames.to_pastebin_raw_url("https://www.pastebin.com/raw/AbCd1234"), "https://pastebin.com/raw/AbCd1234")
        self.assertIsNone(blizzboygames.to_pastebin_raw_url("https://pastebin.com/login"))
        self.assertIsNone(blizzboygames.to_pastebin_raw_url("https://pastebin.com/u/someone"))

        masked = blizzboygames._mask_url_for_log("https://blizzpaste.com/?v=SECRET_V_TOKEN")
        self.assertNotIn("SECRET_V_TOKEN", masked)
        self.assertIn("[REDACTED]", masked)

    def test_parse_filters_promos_and_extracts_game_metadata_and_buttons(self) -> None:
        results = blizzboygames.parse_blizzboygames_wp_posts(SAMPLE_WP_POSTS)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "Well Dweller PC Full Español")
        self.assertEqual(results[0].source_site, "blizzboygames")
        self.assertIn("WELLDWE.jpg", results[0].poster_url)
        self.assertIn("614", results[0].size_text)

        post = blizzboygames.parse_blizzboygames_wp_post(SAMPLE_WP_POSTS[3])
        self.assertIsNotNone(post)
        assert post is not None
        self.assertEqual(post.platform, "PC")
        self.assertIn("www.blizzboygames.net", post.passwords)
        self.assertIn("Español", post.languages)
        self.assertIn("Acción", post.genres)
        # Deben aparecer los 3 servidores y NO WinRAR/JDownloader/instant-gaming
        self.assertEqual(len(post.downloads), 3)
        labels = [d.label for d in post.downloads]
        self.assertEqual(labels, ["MediaFire (resolver)", "Google Drive (resolver)", "Más servidores (resolver)"])
        self.assertTrue(all(d.needs_browser_resolve for d in post.downloads))

    def test_extract_links_and_expand_pastebin_with_ssrf_guard(self) -> None:
        html_blob = (
            '<div class="tab_content">'
            '<a href="https://pastebin.com/ZzYy1122">Ver en Pastebin</a> '
            '<a href="https://www.mediafire.com/file/abc123/game.rar/file">MF</a> '
            '<a href="https://push-sdk.com/f/sdk.js?z=1">ad</a> '
            '<a href="http://127.0.0.1/secret.rar">local</a>'
            '</div>'
        )
        direct, pbs = blizzboygames.extract_links_from_blizzpaste_html(html_blob)
        self.assertEqual(direct, ["https://www.mediafire.com/file/abc123/game.rar/file"])
        self.assertEqual(pbs, ["https://pastebin.com/raw/ZzYy1122"])

        self.assertFalse(blizzboygames._is_safe_public_http_url("http://127.0.0.1/test"))
        self.assertFalse(blizzboygames._is_safe_public_http_url("http://169.254.169.254/latest"))
        self.assertFalse(blizzboygames._is_safe_public_http_url("ftp://example.com/a"))

    async def test_expand_pastebin_links_reads_raw_and_filters_hosts(self) -> None:
        fake_raw = (
            "Servidor 1: https://mega.nz/file/TEST123#KEY\n"
            "Servidor 2: https://gofile.io/d/GOF999\n"
            "Basura: https://push-sdk.com/ads\n"
            "Local: http://192.168.1.1/file.rar\n"
        )
        with (
            patch.object(blizzboygames, "_is_safe_public_http_url", side_effect=lambda u: "192.168." not in u),
            patch.object(blizzboygames, "_fetch_text_sync", return_value=fake_raw) as fetch_mock,
        ):
            out = await blizzboygames.expand_pastebin_links(["https://pastebin.com/ZzYy1122"])
        fetch_mock.assert_called_once()
        self.assertEqual(fetch_mock.call_args[0][0], "https://pastebin.com/raw/ZzYy1122")
        self.assertEqual(out, ["https://mega.nz/file/TEST123#KEY", "https://gofile.io/d/GOF999"])

    async def test_search_and_site_handler(self) -> None:
        handler = BlizzBoyGamesHandler()
        self.assertTrue(handler.matches("https://www.blizzboygames.net/well-dweller-pc-full-espanol/"))
        self.assertFalse(handler.matches("https://pivigames.blog/algo/"))

        with patch.object(blizzboygames, "_fetch_wp_json", return_value=SAMPLE_WP_POSTS):
            res = await blizzboygames.search_blizzboygames("well dweller")
        self.assertEqual(len(res), 1)

        with patch.object(blizzboygames, "_fetch_wp_json", side_effect=[[SAMPLE_WP_POSTS[3]], {"source_url": "https://www.blizzboygames.net/cover.jpg"}]):
            opts = await handler.get_options("https://www.blizzboygames.net/well-dweller-pc-full-espanol/")
        self.assertEqual(len(opts), 3)
        self.assertFalse(opts[0].is_direct_file)

    async def test_resolve_blizzpaste_rejects_invalid_and_handles_missing_browser(self) -> None:
        links, err = await blizzboygames.resolve_blizzpaste_links("https://example.com/?v=1")
        self.assertEqual(links, [])
        self.assertIn("inválida", err)

        links2, err2 = await blizzboygames.resolve_blizzpaste_links("https://blizzpaste.com/?v=999")
        # En sandbox sin Patchright/Chromium devuelve error limpio (sin silenciar ni explotar)
        self.assertEqual(links2, [])
        self.assertTrue(bool(err2))

    def test_build_filename(self) -> None:
        name = blizzboygames.build_blizzboygames_filename("Well Dweller: Full!", release_tag="ElAmigos", ext=".rar")
        self.assertEqual(name, "Well Dweller Full! [ElAmigos].rar")


if __name__ == "__main__":
    unittest.main()
