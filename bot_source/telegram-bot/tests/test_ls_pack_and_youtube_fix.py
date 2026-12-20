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


class TestArchiveRarAndSplitting(unittest.IsolatedAsyncioTestCase):
    def test_detect_7zz_excludes_unrar_and_rar_urls(self) -> None:
        from core import ffmpeg_bootstrap

        with tempfile.TemporaryDirectory() as td:
            bin_d = Path(td)
            fake_which = lambda name: "/usr/bin/unrar" if name == "unrar" else None
            with patch.object(ffmpeg_bootstrap.shutil, "which", side_effect=fake_which):
                self.assertIsNone(ffmpeg_bootstrap._detect_7zz(bin_d))
                self.assertEqual(ffmpeg_bootstrap._detect_unrar(bin_d), "/usr/bin/unrar")
                self.assertIsNone(ffmpeg_bootstrap._detect_rar(bin_d))

            urls = ffmpeg_bootstrap._resolve_rar_urls()
            self.assertTrue(len(urls) >= 2)
            self.assertTrue(all(u.startswith("https://www.rarlab.com/rar/rarlinux-x64-") for u in urls))

            with (
                patch.object(ffmpeg_bootstrap.sys, "platform", "linux"),
                patch.object(ffmpeg_bootstrap.platform, "machine", return_value="aarch64"),
                patch.object(ffmpeg_bootstrap, "_detect_rar", return_value=None),
                patch.object(ffmpeg_bootstrap, "_download_file") as dl_mock,
            ):
                self.assertIsNone(ffmpeg_bootstrap.ensure_rar(bin_d))
                dl_mock.assert_not_called()

    def test_multipart_and_preview_helpers(self) -> None:
        self.assertFalse(archive_tools.is_secondary_multipart_member(Path("juego.rar")))
        self.assertFalse(archive_tools.is_secondary_multipart_member(Path("juego.part1.rar")))
        self.assertTrue(archive_tools.is_secondary_multipart_member(Path("juego.part2.rar")))
        self.assertFalse(archive_tools.is_secondary_multipart_member(Path("juego.7z.001")))
        self.assertTrue(archive_tools.is_secondary_multipart_member(Path("juego.7z.002")))
        self.assertTrue(archive_tools.is_secondary_multipart_member(Path("juego.r00")))
        self.assertTrue(archive_tools.is_secondary_multipart_member(Path("juego.z01")))

        self.assertEqual(archive_tools.format_archive_split_label(0), "Sin dividir")
        self.assertEqual(archive_tools.format_archive_split_label(1024), "1 GB")
        self.assertEqual(archive_tools.format_archive_split_label(1900), "1.9 GB")
        self.assertEqual(archive_tools.format_archive_split_label(250), "250 MB")

        self.assertEqual(archive_tools.format_archive_preview_name("pack", "rar", 0), "pack.rar")
        self.assertEqual(archive_tools.format_archive_preview_name("pack", "rar", 500), "pack.part1.rar")
        self.assertEqual(archive_tools.format_archive_preview_name("pack", "7z", 1900), "pack.7z.001")
        self.assertEqual(archive_tools.format_archive_preview_name("pack", "zip", 100), "pack.zip.001")

    async def test_create_workspace_archive_parts_rar_split_and_password_masking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            bin_d = Path(td) / "bin"
            ws.mkdir()
            bin_d.mkdir()
            (ws / "datos.bin").write_bytes(b"A" * 2048)

            # Sin binario rar debe dar mensaje claro sugiriendo 7z/ZIP
            with patch.object(archive_tools, "ensure_rar", return_value=None):
                with self.assertRaises(RuntimeError) as ctx:
                    await archive_tools.create_workspace_archive_parts(
                        ws, ["datos.bin"], "", "mi_rar", bin_d, fmt="rar", min_free_reserve_bytes=0
                    )
                self.assertIn("RARLab", str(ctx.exception))
                self.assertIn("7z", str(ctx.exception))

            # Simular rar generando 3 volúmenes (orden natural part1, part2, part10)
            captured_cmds: list[list[str]] = []

            class _FakeProc:
                def __init__(self, rc: int = 0, err: bytes = b"") -> None:
                    self.returncode = rc
                    self._err = err

                async def communicate(self):
                    return b"", self._err

            async def _fake_rar_ok(*cmd, **_kw):
                argv = [str(c) for c in cmd]
                captured_cmds.append(argv)
                out_arg = Path(argv[argv.index("-v500m") + 1])
                out_arg.with_name("mi_rar.part10.rar").write_bytes(b"p10")
                out_arg.with_name("mi_rar.part2.rar").write_bytes(b"p2")
                out_arg.with_name("mi_rar.part1.rar").write_bytes(b"p1")
                return _FakeProc(0)

            # Pre-crear mi_rar.part1.rar para comprobar evasión de colisiones
            (ws / "mi_rar.part1.rar").write_bytes(b"existing")
            with (
                patch.object(archive_tools, "ensure_rar", return_value=str(bin_d / "rar")),
                patch.object(archive_tools.asyncio, "create_subprocess_exec", side_effect=_fake_rar_ok),
            ):
                parts = await archive_tools.create_workspace_archive_parts(
                    ws,
                    ["datos.bin"],
                    "",
                    "mi_rar",
                    bin_d,
                    fmt="rar",
                    level="max",
                    password="miClaveSecreta",
                    split_mb=500,
                    min_free_reserve_bytes=0,
                )
            self.assertEqual([p.name for p in parts], ["mi_rar_1.part1.rar", "mi_rar_1.part2.rar", "mi_rar_1.part10.rar"])
            self.assertIn("-m5", captured_cmds[0])
            self.assertIn("-hpmiClaveSecreta", captured_cmds[0])
            self.assertIn("-v500m", captured_cmds[0])
            # Ninguna carpeta temporal .pack_* debe quedar en ws
            self.assertFalse(any(p.name.startswith(".pack_") for p in ws.iterdir()))

            # Error debe enmascarar contraseña y limpiar temporales
            async def _fake_rar_fail(*_cmd, **_kw):
                return _FakeProc(1, b"Error with password miClaveSecreta invalid")

            with (
                patch.object(archive_tools, "ensure_rar", return_value=str(bin_d / "rar")),
                patch.object(archive_tools.asyncio, "create_subprocess_exec", side_effect=_fake_rar_fail),
            ):
                with self.assertRaises(RuntimeError) as err_ctx:
                    await archive_tools.create_workspace_archive_parts(
                        ws,
                        ["datos.bin"],
                        "",
                        "fail_rar",
                        bin_d,
                        fmt="rar",
                        password="miClaveSecreta",
                        min_free_reserve_bytes=0,
                    )
            self.assertNotIn("miClaveSecreta", str(err_ctx.exception))
            self.assertIn("***", str(err_ctx.exception))
            self.assertFalse(any(p.name.startswith(".pack_") for p in ws.iterdir()))

    async def test_create_workspace_archive_parts_zip_and_7z_split_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            bin_d = Path(td) / "bin"
            ws.mkdir()
            bin_d.mkdir()
            (ws / "file.dat").write_bytes(b"Z" * 1024)

            # ZIP dividido sin 7zz debe fallar con mensaje claro
            with patch.object(archive_tools, "ensure_7zz", return_value=None):
                with self.assertRaises(RuntimeError) as ctx:
                    await archive_tools.create_workspace_archive_parts(
                        ws, ["file.dat"], "", "splitzip", bin_d, fmt="zip", split_mb=100, min_free_reserve_bytes=0
                    )
                self.assertIn("7zz", str(ctx.exception))

            seen_cmds: list[list[str]] = []

            class _FakeProc:
                returncode = 0

                async def communicate(self):
                    return b"", b""

            async def _fake_7zz(*cmd, **_kw):
                argv = [str(c) for c in cmd]
                seen_cmds.append(argv)
                out_arg = Path(argv[-2])
                out_arg.with_name(out_arg.name + ".001").write_bytes(b"111")
                out_arg.with_name(out_arg.name + ".002").write_bytes(b"222")
                return _FakeProc()

            with (
                patch.object(archive_tools, "ensure_7zz", return_value=str(bin_d / "7zz")),
                patch.object(archive_tools.asyncio, "create_subprocess_exec", side_effect=_fake_7zz),
            ):
                p7z = await archive_tools.create_workspace_archive_parts(
                    ws,
                    ["file.dat"],
                    "",
                    "pack7",
                    bin_d,
                    fmt="7z",
                    level="normal",
                    password="pw7",
                    split_mb=100,
                    min_free_reserve_bytes=0,
                )
                pzip = await archive_tools.create_workspace_archive_parts(
                    ws,
                    ["file.dat"],
                    "",
                    "packz",
                    bin_d,
                    fmt="zip",
                    level="store",
                    split_mb=100,
                    min_free_reserve_bytes=0,
                )

            self.assertEqual([p.name for p in p7z], ["pack7.7z.001", "pack7.7z.002"])
            self.assertIn("-t7z", seen_cmds[0])
            self.assertIn("-mhe=on", seen_cmds[0])
            self.assertIn("-v100m", seen_cmds[0])
            self.assertEqual([p.name for p in pzip], ["packz.zip.001", "packz.zip.002"])
            self.assertIn("-tzip", seen_cmds[1])
            self.assertIn("-v100m", seen_cmds[1])

    async def test_extract_archive_rar_falls_back_from_7zz_to_unrar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_d = root / "bin"
            bin_d.mkdir()
            rar_p = root / "demo.rar"
            rar_p.write_bytes(b"Rar!\x1a\x07\x01\x00dummy")
            dest = root / "out"
            called_tools: list[str] = []

            class _Proc:
                def __init__(self, rc: int, err: bytes = b"") -> None:
                    self.returncode = rc
                    self._err = err

                async def communicate(self):
                    return b"", self._err

            async def _fake_exec(*cmd, **_kw):
                tool = Path(str(cmd[0])).name
                called_tools.append(tool)
                if tool == "7zz":
                    return _Proc(2, b"Unsupported Method")
                (dest / "hello.txt").write_text("ok", encoding="utf-8")
                return _Proc(0)

            with (
                patch.object(archive_tools, "_detect_unrar", return_value=None),
                patch.object(archive_tools, "ensure_7zz", return_value=str(bin_d / "7zz")),
                patch.object(archive_tools, "ensure_unrar", return_value=str(bin_d / "unrar")),
                patch.object(archive_tools.asyncio, "create_subprocess_exec", side_effect=_fake_exec),
            ):
                extracted = await archive_tools.extract_archive(rar_p, dest, bin_d)

            self.assertEqual(called_tools, ["7zz", "unrar"])
            self.assertEqual([p.name for p in extracted], ["hello.txt"])

    def test_rar_split_and_chat_archive_keyboards(self) -> None:
        kb_cfg = ui_helpers.build_ls_pack_config_keyboard("rar", "max", has_password=True, split_mb=1900)
        cb_cfg = [b.callback_data for row in kb_cfg.inline_keyboard for b in row]
        lbl_cfg = [b.text for row in kb_cfg.inline_keyboard for b in row]
        self.assertIn("ls:pkfmt:rar", cb_cfg)
        self.assertIn("ls:pksplit:1900", cb_cfg)
        self.assertIn("ls:pksplit:custom", cb_cfg)
        self.assertIn("✅ RAR", lbl_cfg)
        self.assertIn("✅ 1.9 GB", lbl_cfg)

        kb_custom = ui_helpers.build_ls_pack_config_keyboard(
            "zip", "store", has_password=False, split_mb=250, back_to_ls=True
        )
        lbl_custom = [b.text for row in kb_custom.inline_keyboard for b in row]
        cb_custom = [b.callback_data for row in kb_custom.inline_keyboard for b in row]
        self.assertIn("✅ 250 MB", lbl_custom)
        self.assertIn("ls:open:", cb_custom)

        kb_done = ui_helpers.build_ls_pack_done_keyboard("tok1", 2, 4096, part_count=3)
        lbl_done = [b.text for row in kb_done.inline_keyboard for b in row]
        self.assertTrue(any("3 partes" in t for t in lbl_done))
        self.assertTrue(any("Links (3)" in t for t in lbl_done))

        kb_saved = ui_helpers.build_workspace_saved_keyboard("tok1", include_pack_btn=True)
        cb_saved = [b.callback_data for row in kb_saved.inline_keyboard for b in row]
        self.assertIn("ls:tokpack:tok1", cb_saved)

        kb_arc = ui_helpers.build_chat_archive_keyboard("tok1", is_secondary_part=False)
        cb_arc = [b.callback_data for row in kb_arc.inline_keyboard for b in row]
        self.assertIn("chatarc:ext:tok1", cb_arc)
        self.assertIn("chatarc:extsend:tok1", cb_arc)
        self.assertIn("chatarc:extpwd:tok1", cb_arc)
        self.assertIn("ls:tokpack:tok1", cb_arc)

        kb_sec = ui_helpers.build_chat_archive_keyboard("tok1", is_secondary_part=True)
        cb_sec = [b.callback_data for row in kb_sec.inline_keyboard for b in row]
        self.assertNotIn("chatarc:ext:tok1", cb_sec)
        self.assertIn("ls:tokpack:tok1", cb_sec)


if __name__ == "__main__":
    unittest.main()
