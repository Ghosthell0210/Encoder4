"""Pruebas de regresión para empaquetado/modo captura en /ls y reparación de YouTube."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Asegurar stubs ligeros si faltan dependencias opcionales en el entorno de tests
if "aiohttp" not in sys.modules:
    aio_stub = types.ModuleType("aiohttp")
    aio_stub.ClientTimeout = lambda *a, **kw: None
    aio_stub.ClientSession = object
    aio_stub.TCPConnector = lambda *a, **kw: None
    aio_stub.web = types.ModuleType("aiohttp.web")
    sys.modules["aiohttp"] = aio_stub
    sys.modules["aiohttp.web"] = aio_stub.web
if "psutil" not in sys.modules:
    ps_stub = types.ModuleType("psutil")
    ps_stub.virtual_memory = lambda: types.SimpleNamespace(available=4 * 1024**3, total=8 * 1024**3, percent=25.0)
    ps_stub.cpu_count = lambda logical=True: 2
    ps_stub.cpu_percent = lambda interval=None: 10.0
    ps_stub.disk_usage = lambda _p: types.SimpleNamespace(free=20 * 1024**3, total=40 * 1024**3, used=20 * 1024**3, percent=50.0)
    sys.modules["psutil"] = ps_stub
if "hydrogram" not in sys.modules:
    hg = types.ModuleType("hydrogram")
    hg_types = types.ModuleType("hydrogram.types")

    class _Btn:
        def __init__(self, text: str, callback_data: str | None = None, url: str | None = None, **_kw) -> None:
            self.text = text
            self.callback_data = callback_data
            self.url = url

    class _Markup:
        def __init__(self, inline_keyboard: list[list[_Btn]]) -> None:
            self.inline_keyboard = inline_keyboard

    hg_types.InlineKeyboardButton = _Btn
    hg_types.InlineKeyboardMarkup = _Markup
    hg_enums = types.ModuleType("hydrogram.enums")
    hg_enums.ParseMode = types.SimpleNamespace(MARKDOWN="markdown", HTML="html")
    hg_errors = types.ModuleType("hydrogram.errors")
    hg_errors.BadRequest = type("BadRequest", (Exception,), {})
    hg_errors.FloodWait = type("FloodWait", (Exception,), {"value": 1})
    hg_errors.MessageNotModified = type("MessageNotModified", (Exception,), {})
    hg.types = hg_types
    hg.enums = hg_enums
    hg.errors = hg_errors
    sys.modules["hydrogram"] = hg
    sys.modules["hydrogram.types"] = hg_types
    sys.modules["hydrogram.enums"] = hg_enums
    sys.modules["hydrogram.errors"] = hg_errors

from core import archive_tools, ui_helpers, uploader, web_sniffer  # noqa: E402


class TestLsPackAndUi(unittest.IsolatedAsyncioTestCase):
    def test_sanitize_archive_stem_and_measure(self) -> None:
        self.assertEqual(archive_tools.sanitize_archive_stem("Mi Lote: 2026?.zip"), "Mi Lote_ 2026")
        self.assertEqual(archive_tools.sanitize_archive_stem("   ...  ", fallback="pack"), "pack")
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "a.txt").write_bytes(b"12345")
            sub = ws / "carpeta"
            sub.mkdir()
            (sub / "b.bin").write_bytes(b"abcdefgh")
            total_b, total_f = archive_tools.measure_workspace_items(ws, ["a.txt", "carpeta"])
            self.assertEqual(total_b, 13)
            self.assertEqual(total_f, 2)

    async def test_create_workspace_archive_zip_store_and_normal_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            bin_d = Path(td) / "bin"
            ws.mkdir()
            bin_d.mkdir()
            (ws / "doc1.txt").write_text("hola mundo " * 40, encoding="utf-8")
            folder = ws / "lote_dir"
            folder.mkdir()
            (folder / "doc2.txt").write_text("archivo dos " * 30, encoding="utf-8")

            with patch.object(archive_tools, "ensure_7zz", return_value=None):
                out_zip = await archive_tools.create_workspace_archive(
                    ws,
                    ["doc1.txt", "lote_dir"],
                    "",
                    "mi_paquete",
                    bin_d,
                    fmt="zip",
                    level="normal",
                    min_free_reserve_bytes=0,
                )
                self.assertTrue(out_zip.is_file())
                self.assertEqual(out_zip.suffix, ".zip")
                with zipfile.ZipFile(out_zip, "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn("doc1.txt", names)
                    self.assertIn("lote_dir/doc2.txt", names)

                out_store = await archive_tools.create_workspace_archive(
                    ws,
                    ["doc1.txt"],
                    "",
                    "rapido",
                    bin_d,
                    fmt="zip",
                    level="store",
                    min_free_reserve_bytes=0,
                )
                with zipfile.ZipFile(out_store, "r") as zf:
                    info = zf.getinfo("doc1.txt")
                    self.assertEqual(info.compress_type, zipfile.ZIP_STORED)

                with self.assertRaises(PermissionError):
                    await archive_tools.create_workspace_archive(
                        ws, ["../fuera.txt"], "", "mal", bin_d, min_free_reserve_bytes=0
                    )

                with self.assertRaises(RuntimeError):
                    await archive_tools.create_workspace_archive(
                        ws, ["doc1.txt"], "", "sin7z", bin_d, fmt="7z", min_free_reserve_bytes=0
                    )

                with self.assertRaises(RuntimeError):
                    await archive_tools.create_workspace_archive(
                        ws, ["doc1.txt"], "", "conclave", bin_d, fmt="zip", password="secret", min_free_reserve_bytes=0
                    )

    def test_ls_keyboards_capture_pagination_select_and_post_pack(self) -> None:
        entries = [
            archive_tools.WorkspaceEntry(
                name=f"file_{i}.pdf",
                rel_path=f"file_{i}.pdf",
                is_dir=False,
                size=1024 * (i + 1),
                is_archive=False,
                is_video=False,
            )
            for i in range(15)
        ]
        kb_norm = ui_helpers.build_ls_keyboard(entries, "", capture_mode=True, page=0, page_size=12)
        labels_norm = [b.text for row in kb_norm.inline_keyboard for b in row]
        self.assertTrue(any("Captura: ON" in t for t in labels_norm))
        self.assertTrue(any("Seleccionar" in t for t in labels_norm))
        self.assertTrue(any("1/2" in t for t in labels_norm))

        kb_sel = ui_helpers.build_ls_keyboard(
            entries,
            "",
            select_mode=True,
            selected_rels={"file_0.pdf", "file_1.pdf"},
            page=0,
            page_size=12,
        )
        labels_sel = [b.text for row in kb_sel.inline_keyboard for b in row]
        self.assertTrue(any(t.startswith("☑") for t in labels_sel))
        self.assertTrue(any("Encapsular (2)" in t for t in labels_sel))

        kb_cfg = ui_helpers.build_ls_pack_config_keyboard("7z", "max", has_password=True)
        cfg_data = [b.callback_data for row in kb_cfg.inline_keyboard for b in row]
        self.assertIn("ls:pkfmt:7z", cfg_data)
        self.assertIn("ls:pklvl:max", cfg_data)
        self.assertIn("ls:pkgo", cfg_data)

        kb_done = ui_helpers.build_ls_pack_done_keyboard("tok1", 3, 4096)
        done_labels = [b.text for row in kb_done.inline_keyboard for b in row]
        self.assertTrue(any("Mantener originales" in t for t in done_labels))
        self.assertTrue(any("Borrar originales" in t for t in done_labels))


class TestYouTubeFix(unittest.IsolatedAsyncioTestCase):
    def test_sniffer_skips_google_signin_rejected(self) -> None:
        bad_url = "https://accounts.google.com/v3/signin/rejected?continue=https://www.youtube.com/signin"
        self.assertFalse(web_sniffer._is_video_embed_url(bad_url, "https://www.youtube.com/watch?v=abc123"))
        self.assertTrue(web_sniffer._is_video_embed_url("https://vimeos.net/embed-xyz.html", "https://example.com/p"))

    def test_youtube_helpers_and_public_cookie_rejection(self) -> None:
        self.assertTrue(uploader._is_youtube_url("https://www.youtube.com/watch?v=abc"))
        self.assertTrue(uploader._is_youtube_url("https://youtu.be/abc"))
        self.assertFalse(uploader._is_youtube_url("https://example.com/watch?v=abc"))
        self.assertTrue(uploader._is_youtube_bot_check_error("ERROR: Sign in to confirm you're not a bot"))
        self.assertTrue(
            uploader._is_login_redirect_error(
                "ERROR: Unsupported URL: https://accounts.google.com/v3/signin/rejected?continue=..."
            )
        )
        with tempfile.TemporaryDirectory() as td:
            pub_ck = Path(td) / "public" / "youtube_cookies.txt"
            pub_ck.parent.mkdir(parents=True)
            pub_ck.write_text("# cookie", encoding="utf-8")
            with patch.dict(os.environ, {"YOUTUBE_COOKIES_FILE": str(pub_ck)}, clear=False):
                self.assertIsNone(uploader._find_youtube_cookies_file(Path(td) / "bin"))

    async def test_run_ytdlp_download_passes_player_client_and_preserves_vp9(self) -> None:
        captured: list[str] = []

        class _FakeStdout:
            async def readline(self) -> bytes:
                return b""

        class _FakeProc:
            stdout = _FakeStdout()
            returncode = 0

            async def wait(self) -> int:
                return 0

        async def _fake_exec(*cmd, **_kw):
            captured.extend(str(c) for c in cmd)
            out_idx = captured.index("-o") + 1
            out_dir = Path(captured[out_idx]).parent
            (out_dir / "video.webm").write_bytes(b"ok")
            return _FakeProc()

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            with patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_exec):
                rc, f_out, _ = await uploader._run_ytdlp_download(
                    "yt-dlp",
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    dest,
                    asyncio.Event(),
                    1080,
                    {},
                    youtube_player_client="android_vr",
                )
            self.assertEqual(rc, 0)
            self.assertIsNotNone(f_out)
            self.assertIn("--extractor-args", captured)
            self.assertIn("youtube:player_client=android_vr", captured)
            self.assertIn("res,fps,vcodec:vp9", captured)

    async def test_download_from_url_youtube_bot_check_retries_clients_without_playwright(self) -> None:
        seen_clients: list[str | None] = []

        async def _fake_ytdlp(*_a, **kw):
            seen_clients.append(kw.get("youtube_player_client"))
            return 1, None, "ERROR: [youtube] abc: Sign in to confirm you're not a bot."

        sniff_mock = AsyncMock()
        with tempfile.TemporaryDirectory() as td:
            with (
                patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                patch.object(uploader, "ensure_curl_cffi", return_value=False),
                patch.object(uploader, "_head_direct_url", AsyncMock(return_value=(False, 0, ""))),
                patch.object(uploader, "_find_youtube_cookies_file", return_value=None),
                patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_ytdlp),
                patch.object(uploader, "sniff_web_media", sniff_mock),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    await uploader.download_from_url(
                        "https://www.youtube.com/watch?v=abc123",
                        Path(td),
                        Path(td) / "bin",
                        asyncio.Event(),
                    )
            self.assertIn("YouTube bloqueó la descarga", str(ctx.exception))
            self.assertIn("not a bot", str(ctx.exception).lower())
            self.assertNotIn("Unsupported URL", str(ctx.exception))
            self.assertEqual(seen_clients[0], None)
            self.assertEqual(seen_clients[1:], list(uploader._YOUTUBE_FALLBACK_CLIENTS))
            sniff_mock.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
