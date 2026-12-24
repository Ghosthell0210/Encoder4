"""Pruebas para timeout dinámico y diagnóstico de extracción en core.archive_tools."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import stat
import sys
import tempfile
import types
import unittest
from unittest import mock

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()
if importlib.util.find_spec("aiosqlite") is None:
    _aiosql_stub = types.ModuleType("aiosqlite")
    _aiosql_stub.Connection = object  # type: ignore[attr-defined]
    _aiosql_stub.Row = object  # type: ignore[attr-defined]
    sys.modules["aiosqlite"] = _aiosql_stub

from core import archive_tools  # noqa: E402


class TestExtractTimeout(unittest.TestCase):
    def test_sum_and_estimate_timeout_scales_with_multipart_size(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1 = root / "Game.part1.rar"
            p2 = root / "Game.part2.rar"
            p1.write_bytes(b"Rar!\x1a\x07\x01\x00" + b"x" * 1024)
            p2.write_bytes(b"y" * 2048)
            total = archive_tools._sum_archive_volume_bytes(p1, True)
            self.assertEqual(total, p1.stat().st_size + p2.stat().st_size)
            self.assertEqual(archive_tools._estimate_extract_timeout_sec(p1, True), 300.0)

            with mock.patch.object(
                archive_tools, "_sum_archive_volume_bytes", return_value=5 * 1024 * 1024 * 1024
            ):
                t_5gb = archive_tools._estimate_extract_timeout_sec(p1, True)
                self.assertGreater(t_5gb, 1000.0)
                self.assertLess(t_5gb, 1500.0)

            with mock.patch.object(
                archive_tools, "_sum_archive_volume_bytes", return_value=40 * 1024 * 1024 * 1024
            ):
                self.assertEqual(archive_tools._estimate_extract_timeout_sec(p1, True), 3600.0)

    def test_timeout_logs_tool_and_extracted_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_unrar = bin_dir / "unrar"
            fake_unrar.write_text(
                "#!/bin/sh\n"
                "dest=\"$6\"\n"
                "mkdir -p \"$dest\"\n"
                "dd if=/dev/zero of=\"$dest/partial.bin\" bs=1024 count=64 2>/dev/null\n"
                "sleep 10\n",
                encoding="utf-8",
            )
            fake_unrar.chmod(fake_unrar.stat().st_mode | stat.S_IXUSR)

            arc = root / "Demo.part1.rar"
            arc.write_bytes(b"Rar!\x1a\x07\x01\x00" + b"0" * 4096)
            dest = root / "out"

            with self.assertLogs("hydrocompress.archives", level="WARNING") as cm:
                with self.assertRaises(RuntimeError) as ctx:
                    asyncio.run(
                        archive_tools.extract_archive(
                            arc,
                            dest,
                            bin_dir,
                            password="clave",
                            timeout_sec=0.4,
                        )
                    )
            err = str(ctx.exception)
            self.assertIn("unrar", err)
            self.assertIn("extraídos", err)
            joined = "\n".join(cm.output)
            self.assertIn("herramienta=unrar", joined)
            self.assertIn("con_password=True", joined)
            self.assertNotIn("clave", joined)
            self.assertNotIn("clave", err)

    def test_uploader_breaks_password_loop_on_timeout(self) -> None:
        src = (BOT_ROOT / "core" / "uploader.py").read_text(encoding="utf-8")
        self.assertIn('"tiempo límite"', src)
        self.assertIn('isinstance(exc_ext, TimeoutError):', src)


if __name__ == "__main__":
    unittest.main()
