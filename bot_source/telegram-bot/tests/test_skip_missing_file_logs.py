"""Pruebas de omisión de logs/dossier/incidentes/Auto-Log para archivos eliminados, 404/410 o expirados."""

from __future__ import annotations

import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

# Stubs mínimos para importar self_healer si faltan dependencias opcionales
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

from core import error_dossier


class TestSkipMissingFileLogs(unittest.TestCase):
    def test_detector_matches_only_deleted_404_410_expired_remote_files(self) -> None:
        positive_cases = (
            ("El servidor devolvió HTTP 404 Not Found", "", ""),
            ("HTTP Error 410: Gone", "", ""),
            ("El archivo fue eliminado por el propietario", "", ""),
            ("This transfer has expired", "", ""),
            ("File was deleted or never existed", "", ""),
            ("El enlace expiró", "", ""),
            ("Recurso no encontrado", "", "not_found"),
            ("No existe en MediaFire", "", "not_found"),
        )
        for text, exc_t, cat in positive_cases:
            with self.subTest(text=text, cat=cat):
                self.assertTrue(
                    error_dossier.is_non_actionable_missing_error(text, exc_type=exc_t, category=cat)
                )

        negative_cases = (
            ("HTTP 403 Forbidden Cloudflare Turnstile", "RuntimeError", "antibot"),
            ("Provided cookies are no longer valid", "RuntimeError", "youtube"),
            ("Invalid token on remote API", "RuntimeError", "auth"),
            ("No space left on device", "OSError", "disk"),
            ("FFmpeg broken pipe error", "RuntimeError", "ffmpeg"),
            ("No such file or directory: ffmpeg", "FileNotFoundError", ""),
            ("404", "KeyError", ""),
            ("Connection timed out after 30s", "TimeoutError", "timeout"),
            ("Archivo corrupto o truncado", "BadZipFile", "corrupt"),
        )
        for text, exc_t, cat in negative_cases:
            with self.subTest(text=text, exc_t=exc_t):
                self.assertFalse(
                    error_dossier.is_non_actionable_missing_error(text, exc_type=exc_t, category=cat)
                )

    def test_record_error_entry_skips_missing_files_and_keeps_real_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            skipped = error_dossier.record_error_entry(
                data_dir,
                source="queue_job",
                module="core.queue_manager",
                exc_type="RuntimeError",
                category="not_found",
                error_text="HTTP 404 Not Found: archivo eliminado",
                dedup_window_sec=0.0,
            )
            self.assertIsNone(skipped)
            self.assertFalse(error_dossier.daily_error_log_path(data_dir).exists())

            kept = error_dossier.record_error_entry(
                data_dir,
                source="queue_job",
                module="core.queue_manager",
                exc_type="TimeoutError",
                category="timeout",
                error_text="Connection timed out after 30s",
                dedup_window_sec=0.0,
            )
            self.assertIsNotNone(kept)
            assert kept is not None
            self.assertTrue(kept.is_file())
            self.assertIn("Connection timed out", kept.read_text(encoding="utf-8"))

    def test_user_facing_sentence_still_explains_deleted_file(self) -> None:
        msg = error_dossier.describe_user_error_sentence("HTTP 404 Not Found", category="not_found")
        self.assertEqual(msg, "El archivo o enlace fue eliminado o ya no está disponible en el servidor.")

    def test_self_healer_log_handler_skips_missing_remote_file_incidents(self) -> None:
        # Stub hydrogram mínimo si falta para importar core.self_healer
        if "hydrogram" not in sys.modules:
            try:
                __import__("hydrogram")
            except ImportError:
                h_mod = types.ModuleType("hydrogram")
                h_types = types.ModuleType("hydrogram.types")
                h_enums = types.ModuleType("hydrogram.enums")
                h_err = types.ModuleType("hydrogram.errors")
                h_mod.Client = object  # type: ignore[attr-defined]
                h_types.InlineKeyboardMarkup = object  # type: ignore[attr-defined]
                h_types.InlineKeyboardButton = object  # type: ignore[attr-defined]
                h_types.Message = object  # type: ignore[attr-defined]
                h_enums.ParseMode = SimpleNamespace(MARKDOWN="md", HTML="html", DISABLED="none")  # type: ignore[attr-defined]
                for en in ("BadRequest", "FloodWait", "MessageNotModified", "RPCError"):
                    setattr(h_err, en, type(en, (Exception,), {}))
                sys.modules["hydrogram"] = h_mod
                sys.modules["hydrogram.types"] = h_types
                sys.modules["hydrogram.enums"] = h_enums
                sys.modules["hydrogram.errors"] = h_err

        from core.self_healer import SelfHealingSupervisor

        with tempfile.TemporaryDirectory() as td:
            cfg = SimpleNamespace(data_dir=Path(td), owner_id=0)
            sup = SelfHealingSupervisor.__new__(SelfHealingSupervisor)
            sup.config = cfg
            sup._error_log_handler = None
            sup.report_incident = MagicMock()
            sup.install_logging_error_capture()
            handler = sup._error_log_handler
            root_logger = logging.getLogger()
            try:
                test_logger = logging.getLogger("hydrocompress.test_missing")
                test_logger.error("HTTP 404 Not Found: el archivo fue eliminado en Mega")
                sup.report_incident.assert_not_called()
                self.assertFalse(error_dossier.daily_error_log_path(Path(td)).exists())

                test_logger.error("Timeout descargando chunk de video")
                sup.report_incident.assert_called_once()
                self.assertTrue(error_dossier.daily_error_log_path(Path(td)).exists())
            finally:
                if handler is not None:
                    root_logger.removeHandler(handler)

    def test_queue_manager_source_guards_error_log_dossier_and_autolog(self) -> None:
        src = (BOT_ROOT / "core" / "queue_manager.py").read_text(encoding="utf-8")
        self.assertIn("is_missing_remote = is_non_actionable_missing_error(", src)
        self.assertIn("if is_missing_remote:\n                logger.info(", src)
        self.assertIn("if collector.has_issues and not is_missing_remote:", src)


if __name__ == "__main__":
    unittest.main()
