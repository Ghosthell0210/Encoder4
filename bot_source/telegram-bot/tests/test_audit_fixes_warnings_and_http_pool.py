"""Pruebas de auditoría (Opción C): warnings en excepciones y pool aiohttp compartido."""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import sys
import types

# Bootstrap de stubs de dependencias opcionales
import tests.test_regression  # noqa: F401
sys.modules.setdefault("aiosqlite", types.ModuleType("aiosqlite"))

from core import compucalitv, database, ffmpeg_bootstrap, host_extractors, lacartoons


class TestAuditFixesWarningsAndHttpPool(unittest.IsolatedAsyncioTestCase):
    def test_database_prune_corrupt_archives_logs_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "bot.db"
            with (
                patch.object(Path, "glob", side_effect=OSError("permiso denegado")),
                self.assertLogs("hydrocompress.database", level="WARNING") as cm,
            ):
                database._prune_corrupt_archives(db_p, keep=2)
            self.assertTrue(any("permiso denegado" in m for m in cm.output))

    def test_ffmpeg_bootstrap_find_missing_shared_libs_logs_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "chromium"
            exe.write_bytes(b"")
            with (
                patch.object(ffmpeg_bootstrap.shutil, "which", return_value="/usr/bin/ldd"),
                patch.object(ffmpeg_bootstrap.subprocess, "run", side_effect=OSError("ldd roto")),
                self.assertLogs("hydrocompress.bootstrap", level="WARNING") as cm,
            ):
                res = ffmpeg_bootstrap.find_missing_shared_libs(exe)
            self.assertEqual(res, [])
            self.assertTrue(any("ldd roto" in m for m in cm.output))

    async def test_host_extractors_folder_logs_warning_instead_of_silent_pass(self) -> None:
        cases = [
            ("https://terabox.com/s/1abc", "_fetch_terabox_list"),
            ("https://www.swisstransfer.com/d/12345678-1234-1234-1234-1234567890ab", "_fetch_swisstransfer_items"),
            ("https://www.filemail.com/d/abcdef", "_fetch_filemail_items"),
        ]
        for url, fn_name in cases:
            with (
                patch.object(host_extractors, fn_name, AsyncMock(side_effect=RuntimeError(f"boom_{fn_name}"))),
                self.assertLogs("hydrocompress.hosts", level="WARNING") as cm,
            ):
                out = await host_extractors.expand_host_folder(url)
            self.assertIsNone(out)
            self.assertTrue(any(f"boom_{fn_name}" in m for m in cm.output))

    async def test_shared_aiohttp_session_reused_in_lacartoons_and_compucalitv(self) -> None:
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.text = AsyncMock(return_value="<html>ok</html>")
        fake_resp.json = AsyncMock(return_value={"error": False, "data": []})
        fake_resp.__aenter__ = AsyncMock(return_value=fake_resp)
        fake_resp.__aexit__ = AsyncMock(return_value=False)

        fake_sess = MagicMock()
        fake_sess.get = MagicMock(return_value=fake_resp)
        fake_sess.post = MagicMock(return_value=fake_resp)

        # LACartoons _fetch_text_http reutiliza la sesión compartida sin instanciar ClientSession
        with (
            patch.object(lacartoons, "has_curl_cffi", return_value=False),
            patch.object(lacartoons, "get_shared_aiohttp_session", AsyncMock(return_value=fake_sess)),
            patch.object(lacartoons.aiohttp, "ClientSession", side_effect=AssertionError("No debe crear nueva sesión")),
        ):
            txt = await lacartoons._fetch_text_http("https://www.lacartoons.com/?Titulo=test")
        self.assertEqual(txt, "<html>ok</html>")
        fake_sess.get.assert_called()

        # CompucaliTV _fetch_api_json reutiliza la sesión compartida sin instanciar ClientSession
        fake_sess.get.reset_mock()
        with (
            patch.object(compucalitv, "has_curl_cffi", return_value=False),
            patch.object(compucalitv, "get_shared_aiohttp_session", AsyncMock(return_value=fake_sess)),
            patch.object(compucalitv.aiohttp, "ClientSession", side_effect=AssertionError("No debe crear nueva sesión")),
            patch.object(compucalitv.net_guard, "get_cookies_for_url", return_value={}),
            patch.object(compucalitv.net_guard, "get_active_proxy", return_value=""),
            patch.object(compucalitv.net_guard, "acquire_domain_slot", AsyncMock()),
        ):
            data = await compucalitv._fetch_api_json("/search", {"q": "matrix"})
        self.assertEqual(data, {"error": False, "data": []})
        fake_sess.get.assert_called_once()

        # host_extractors exporta get_shared_aiohttp_session como alias directo
        self.assertIs(host_extractors.get_shared_aiohttp_session, host_extractors._get_shared_aiohttp_session)


if __name__ == "__main__":
    unittest.main()
