"""Tests de regresión para límite de disco en /ls, PiviGames, AnkerGames y errores amigables."""

from __future__ import annotations

import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BOT_DIR = Path(__file__).resolve().parents[1]
if str(BOT_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_DIR))


def _install_minimal_stubs() -> None:
    import test_error_classify_and_dns_retry as _stub_mod

    _stub_mod._ensure_external_stubs()
    h_mod = sys.modules.get("hydrogram")
    if h_mod is not None and not hasattr(h_mod, "filters"):
        h_mod.filters = SimpleNamespace(
            command=lambda *a, **k: None,
            regex=lambda *a, **k: None,
            text=None,
        )
    h_err = sys.modules.get("hydrogram.errors")
    if h_err is not None and not hasattr(h_err, "RPCError"):
        h_err.RPCError = type("RPCError", (Exception,), {})
    h_types = sys.modules.get("hydrogram.types")
    if h_types is not None:
        h_types.InlineKeyboardButton = lambda *a, **k: SimpleNamespace(
            text=a[0] if a else k.get("text", ""),
            callback_data=k.get("callback_data", ""),
            url=k.get("url", ""),
        )
    aio = sys.modules.get("aiohttp")
    if aio is not None and not hasattr(aio, "ClientError"):
        aio.ClientError = type("ClientError", (Exception,), {})


_install_minimal_stubs()

from core.ankergames import (
    AnkerSearchResult,
    build_ankergames_filename,
    extract_ankergames_post_from_html,
    extract_ankergames_search_results_from_html,
    is_ankergames_url,
    is_cloudflare_challenge_html,
)
from core.dodi_repacks import DodiSearchResult
from core.error_dossier import describe_user_error_sentence
from core.gamezfull import GamezfullSearchResult
from core.pivigames import (
    PiviSearchResult,
    build_pivigames_filename,
    extract_download_links_from_rendered_html,
    is_pastevi_url,
    is_pivigames_url,
    parse_pivigames_wp_post,
    parse_pivigames_wp_posts,
)
from core.juegosdepcfull import JuegosDePCFullSearchResult, parse_juegosdepcfull_wp_post
from core.ui_helpers import compute_bot_disk_snapshot, format_disk_usage_bar
from handlers.pcgames_handlers import (
    _disabled_pcgame_source_reason,
    _format_pcgames_search_summary,
    _interleave_pc_results,
    _item_source,
    build_pcgames_search_keyboard,
    format_pcgames_ficha_caption,
)
from sites.ankergames_site import AnkerGamesHandler
from sites.pivigames_site import PiviGamesHandler


class LsBudgetPcGamesAndUserErrorsTests(unittest.TestCase):
    def test_ls_disk_snapshot_manual_auto_overlap_and_host_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir = root / "work"
            ws_dir = root / "workspace"
            work_dir.mkdir()
            ws_dir.mkdir()
            (work_dir / "a.bin").write_bytes(b"x" * (3 * 1024**2))
            (ws_dir / "b.bin").write_bytes(b"y" * (2 * 1024**2))

            cfg_manual = SimpleNamespace(
                work_dir=work_dir,
                links_dir=ws_dir,
                workspace_dir=ws_dir,
                disk_limit_mode="manual",
                max_disk_gb=10.0,
                disk_reserve_gb=1.0,
            )
            fake_du = SimpleNamespace(total=200 * 1024**3, used=100 * 1024**3, free=100 * 1024**3)
            with patch("shutil.disk_usage", return_value=fake_du):
                snap = compute_bot_disk_snapshot(cfg_manual, ws_dir, workspace_bytes=2 * 1024**2)
            self.assertTrue(snap["is_manual"])
            self.assertEqual(snap["total_bytes"], 10 * 1024**3)
            self.assertEqual(snap["used_bytes"], 5 * 1024**2)
            self.assertFalse(snap["capped_by_host"])
            self.assertEqual(format_disk_usage_bar(5 * 1024**3, snap["total_bytes"], width=10), "[█████░░░░░] 50%")

            # Sin doble conteo cuando workspace_dir está dentro de work_dir
            nested_ws = work_dir / "ls"
            nested_ws.mkdir()
            (nested_ws / "c.bin").write_bytes(b"z" * (1 * 1024**2))
            cfg_nested = SimpleNamespace(
                work_dir=work_dir,
                links_dir=nested_ws,
                workspace_dir=nested_ws,
                disk_limit_mode="manual",
                max_disk_gb=10.0,
                disk_reserve_gb=1.0,
            )
            with patch("shutil.disk_usage", return_value=fake_du):
                snap_nested = compute_bot_disk_snapshot(cfg_nested, nested_ws, workspace_bytes=1 * 1024**2)
            self.assertEqual(snap_nested["used_bytes"], 4 * 1024**2)

            # Tope real del host cuando el servidor tiene menos libre que el presupuesto del bot
            low_du = SimpleNamespace(total=200 * 1024**3, used=197 * 1024**3, free=3 * 1024**3)
            with patch("shutil.disk_usage", return_value=low_du):
                snap_cap = compute_bot_disk_snapshot(cfg_manual, ws_dir, workspace_bytes=2 * 1024**2)
            self.assertTrue(snap_cap["capped_by_host"])
            self.assertEqual(snap_cap["free_bytes"], 2 * 1024**3)

            # Modo auto usa el disco físico del servidor
            cfg_auto = SimpleNamespace(
                work_dir=work_dir,
                links_dir=ws_dir,
                workspace_dir=ws_dir,
                disk_limit_mode="auto",
                max_disk_gb=10.0,
                disk_reserve_gb=1.0,
            )
            with patch("shutil.disk_usage", return_value=fake_du):
                snap_auto = compute_bot_disk_snapshot(cfg_auto, ws_dir)
            self.assertFalse(snap_auto["is_manual"])
            self.assertEqual(snap_auto["total_bytes"], 200 * 1024**3)
            self.assertEqual(snap_auto["used_bytes"], 100 * 1024**3)

    def test_describe_user_error_sentences_cover_key_failures(self) -> None:
        cases = [
            ("HTTP 404 Not Found: file deleted", "eliminado"),
            ("HTTP 403 Forbidden Cloudflare Turnstile", "anti-bot"),
            ("429 Too Many Requests / FloodWait", "limitó"),
            ("timed out connecting to host", "tardó"),
            ("Servidor devolvió página HTML en lugar del archivo", "página web"),
            ("Wrong password for encrypted RAR", "contraseña"),
            ("missing_volume .part2.rar", "multiparte"),
            ("Corrupt BadZipFile truncated", "dañado"),
            ("No space left on device (ENOSPC)", "espacio"),
            ("Killed OOM MemoryError", "memoria"),
            ("Falta cuenta /login activa", "/login"),
            ("Sign in to confirm you're not a bot", "YouTube"),
            ("No se encontró el enlace directo", "enlace"),
            ("FFmpeg broken pipe", "video"),
            ("Torrents desactivados", "torrent"),
            ("Unexpected mystery bug token=SECRET123", "inesperado"),
        ]
        for raw, expected_word in cases:
            msg = describe_user_error_sentence(raw)
            self.assertIn(expected_word.lower(), msg.lower(), f"Failed for {raw!r}: {msg!r}")
            self.assertNotIn("SECRET123", msg)

    def test_pivigames_wp_parser_pastevi_and_ssrf_guard(self) -> None:
        self.assertTrue(is_pivigames_url("https://pivigames.blog/eldri/"))
        self.assertFalse(is_pivigames_url("https://example.com/eldri/"))
        self.assertTrue(is_pastevi_url("https://pastevi.com/?v=kkS"))
        self.assertFalse(is_pastevi_url("https://evil-pastevi.com/?v=kkS"))
        self.assertTrue(PiviGamesHandler().matches("https://pivigames.blog/hollow-knight-silksong-pc-espanol/"))

        sample_posts = [
            {
                "slug": "football-manager-27-oferta-41",
                "link": "https://pivigames.blog/football-manager-27-oferta-41/",
                "title": {"rendered": "Oferta promo"},
                "content": {"rendered": "<p>promo</p>"},
                "excerpt": {"rendered": "<p>promo</p>"},
            },
            {
                "slug": "hollow-knight-silksong-pc-espanol",
                "link": "https://pivigames.blog/hollow-knight-silksong-pc-espanol/",
                "title": {"rendered": "Hollow Knight Silksong PC ESPAÑOL"},
                "content": {
                    "rendered": (
                        '<p>Peso: 12.5 GB. Contraseña después de extraer.</p>'
                        '<p>Contraseña: pivigames.blog</p>'
                        '<a href="https://pastevi.com/?v=kkS">Descargar</a>'
                        '<a href="https://gofile.io/d/abc123">Gofile</a>'
                    )
                },
                "excerpt": {"rendered": "<p>Aventura de acción en 2D.</p>"},
                "_embedded": {
                    "wp:featuredmedia": [{"source_url": "https://pivigames.blog/cover.jpg"}],
                    "wp:term": [[{"name": "Acción"}, {"name": "Juegos PC"}]],
                },
            },
        ]
        results = parse_pivigames_wp_posts(sample_posts)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].source_site, "pivigames")
        self.assertEqual(results[0].poster_url, "https://pivigames.blog/cover.jpg")

        post = parse_pivigames_wp_post(sample_posts[1])
        self.assertIsNotNone(post)
        assert post is not None
        self.assertEqual(post.genres, ["Acción"])
        self.assertEqual(post.passwords, ["pivigames.blog"])
        self.assertNotIn("después", post.passwords)
        self.assertTrue(any(o.needs_browser_resolve and o.provider == "pastevi" for o in post.downloads))
        self.assertTrue(any(o.provider == "gofile" and not o.needs_browser_resolve for o in post.downloads))
        self.assertTrue(build_pivigames_filename(post.title).endswith(".rar"))

        rendered = (
            '<a href="https://pastevi.com/?v=kkS">self</a>'
            '<a href="http://127.0.0.1/secret.rar">ssrf</a>'
            '<a href="https://buzzheavier.com/abc123">bh</a>'
            '<a href="https://www.mediafire.com/file/xyz/game.rar">mf</a>'
        )
        extracted = extract_download_links_from_rendered_html(rendered)
        self.assertIn("https://buzzheavier.com/abc123", extracted)
        self.assertIn("https://www.mediafire.com/file/xyz/game.rar", extracted)
        self.assertFalse(any("127.0.0.1" in u for u in extracted))
        self.assertFalse(any("pastevi.com" in u for u in extracted))

    def test_ankergames_challenge_detection_and_generic_parsing(self) -> None:
        self.assertTrue(is_ankergames_url("https://ankergames.net/game/test-game"))
        self.assertFalse(is_ankergames_url("https://example.org/game/test"))
        self.assertTrue(AnkerGamesHandler().matches("https://ankergames.net/game/test-game"))

        cf_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
        self.assertTrue(is_cloudflare_challenge_html(cf_html))
        self.assertEqual(extract_ankergames_search_results_from_html(cf_html, query="test"), [])
        self.assertIsNone(extract_ankergames_post_from_html(cf_html, "https://ankergames.net/game/test"))

        clean_search = '<a href="/game/alpha-quest">Alpha Quest</a><a href="/other">Ignore</a>'
        s_res = extract_ankergames_search_results_from_html(clean_search, query="alpha")
        self.assertEqual(len(s_res), 1)
        self.assertEqual(s_res[0].url, "https://ankergames.net/game/alpha-quest")

        clean_post = (
            '<html><head>'
            '<meta property="og:title" content="Alpha Quest" />'
            '<meta property="og:description" content="Indie RPG" />'
            '<meta property="og:image" content="https://cdn.example.com/a.jpg" />'
            '</head><body>'
            '<a href="https://gofile.io/d/z99">DL</a>'
            '<a href="http://127.0.0.1/evil.zip">SSRF</a>'
            '</body></html>'
        )
        post = extract_ankergames_post_from_html(clean_post, "https://ankergames.net/game/alpha-quest")
        self.assertIsNotNone(post)
        assert post is not None
        self.assertEqual(post.title, "Alpha Quest")
        self.assertEqual(len(post.downloads), 1)
        self.assertEqual(post.downloads[0].urls, ["https://gofile.io/d/z99"])
        self.assertTrue(build_ankergames_filename("Alpha Quest").endswith(".rar"))

    def test_pcgames_interleave_and_filters_for_four_sources(self) -> None:
        gz = [GamezfullSearchResult(title="G1", url="https://gamezfull.com/g1/")]
        dd = [DodiSearchResult(title="D1", url="https://dodi-repacks.pro/d1/")]
        jd = [JuegosDePCFullSearchResult(title="J1", url="https://juegosdepcfull.com/j1/")]
        merged = _interleave_pc_results(gz, dd, jd)
        self.assertEqual([_item_source(x) for x in merged], ["gamezfull", "dodi", "juegosdepcfull"])
        summary = _format_pcgames_search_summary("elden", merged)
        self.assertIn("Gamezfull", summary)
        self.assertIn("DODI", summary)
        self.assertIn("JuegosDePCFull", summary)
        self.assertNotIn("PiviGames", summary)
        self.assertNotIn("AnkerGames", summary)
        kb = build_pcgames_search_keyboard("pgs_1", merged)
        cb_data = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn("pcgames:flt:pgs_1:juegosdepcfull", cb_data)
        self.assertNotIn("pcgames:flt:pgs_1:pivigames", cb_data)
        self.assertNotIn("pcgames:flt:pgs_1:ankergames", cb_data)

        self.assertIsNotNone(_disabled_pcgame_source_reason("https://pivigames.blog/p1/"))
        self.assertIsNotNone(_disabled_pcgame_source_reason("https://www.blizzboygames.net/b1/"))
        self.assertIsNotNone(_disabled_pcgame_source_reason("https://ankergames.net/game/a1"))
        self.assertIsNone(_disabled_pcgame_source_reason("https://juegosdepcfull.com/j1/"))

        jd_post = parse_juegosdepcfull_wp_post(
            {
                "link": "https://juegosdepcfull.com/j1/",
                "title": {"rendered": "J1 Game"},
                "content": {"rendered": '<a href="https://playpastelinks.com/p/G0c3I">DL</a>'},
            },
            resolved_urls=["https://mega.nz/file/abc#key"],
        )
        assert jd_post is not None
        cap = format_pcgames_ficha_caption(jd_post, checked_total=3, checked_removed=2)
        self.assertIn("JuegosDePCFull", cap)
        self.assertIn("1/3", cap)
        self.assertIn("2 caída(s) ocultada(s)", cap)

    def test_queue_manager_source_enforces_user_friendly_error_and_guaranteed_send(self) -> None:
        import asyncio
        from unittest import mock
        from core import queue_manager
        from core.ffmpeg_engine import CompressionOptions

        class _FakeDB:
            async def get_setting(self, _k: str, default: str = "") -> str:
                return "0"

            async def get_user(self, _uid: int):
                return None

            async def delete_pending_job(self, _jid: str) -> None:
                return None

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                cfg = SimpleNamespace(
                    work_dir=td_path / "work",
                    links_dir=td_path / "links",
                    data_dir=td_path / "data",
                    bin_dir=td_path / "bin",
                    max_concurrent_jobs=1,
                    fast_transfer_workers=1,
                    max_cpu_threads=2,
                    progress_interval_sec=0.0,
                    disk_reserve_gb=0.0,
                    owner_id=123,
                    large_file_uploader="split",
                )
                cfg.work_dir.mkdir(parents=True, exist_ok=True)
                cfg.data_dir.mkdir(parents=True, exist_ok=True)
                mgr = queue_manager.QueueManager(
                    client=object(),
                    config=cfg,
                    db=_FakeDB(),
                    direct_store=SimpleNamespace(),
                    user_session=SimpleNamespace(is_connected=False, is_premium=False),
                )
                dl_mock = mock.AsyncMock(side_effect=RuntimeError("HTTP Error 404: Not Found"))

                # 1. Dueño recibe tarjeta técnica completa + resumen legible
                owner_edits: list[str] = []

                class _Msg:
                    def __init__(self, sink: list[str]) -> None:
                        self._sink = sink
                        self.text = ""
                        self.chat = SimpleNamespace(id=123)

                    async def edit_text(self, text: str, **_kw):
                        self._sink.append(text)
                        self.text = text

                owner_job = queue_manager.CompressionJob(
                    job_id="own01",
                    user_id=123,
                    user_label="@owner",
                    chat_id=123,
                    status_message=_Msg(owner_edits),
                    filename="Ep01.mp4",
                    options=CompressionOptions(),
                    source_url="https://example.com/1",
                    action_kind="leech",
                )
                with mock.patch.object(queue_manager, "download_from_url", dl_mock):
                    await mgr._execute_job(owner_job)
                self.assertIn("Motivo:", owner_edits[-1])
                self.assertIn("not_found", owner_edits[-1])
                self.assertIn("Resumen:", owner_edits[-1])
                self.assertIn("eliminado", owner_edits[-1].lower())

                # 2. Usuario normal con status_message=None recibe igualmente la oración clara
                sent_messages: list[tuple[int, str]] = []

                async def _fake_send(_client, chat_id: int, text: str, **_kw):
                    sent_messages.append((chat_id, text))

                user_job = queue_manager.CompressionJob(
                    job_id="usr01",
                    user_id=999,
                    user_label="@user",
                    chat_id=999,
                    status_message=None,
                    filename="Juego.rar",
                    options=CompressionOptions(),
                    source_url="https://example.com/2",
                    action_kind="leech",
                )
                with (
                    mock.patch.object(queue_manager, "download_from_url", dl_mock),
                    mock.patch.object(queue_manager, "safe_send_message", _fake_send),
                ):
                    await mgr._execute_job(user_job)
                self.assertGreaterEqual(len(sent_messages), 1)
                self.assertEqual(sent_messages[-1][0], 999)
                self.assertIn("Problema:", sent_messages[-1][1])
                self.assertIn("eliminado", sent_messages[-1][1].lower())
                self.assertNotIn("Motivo:", sent_messages[-1][1])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
