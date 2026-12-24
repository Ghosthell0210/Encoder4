"""Pruebas para pre_restart_validate usando la copia actualizada en disco de core/module_auditor.py."""

from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

import test_regression  # noqa: E402

test_regression._ensure_external_stubs()


def _ensure_auditor_dep_stubs() -> None:
    """Stubs mínimos solo para importar core.module_auditor en entornos sin psutil/aiosqlite."""
    if "aiosqlite" not in sys.modules:
        try:
            importlib.import_module("aiosqlite")
        except ImportError:
            sys.modules["aiosqlite"] = types.ModuleType("aiosqlite")

    if "psutil" not in sys.modules:
        try:
            importlib.import_module("psutil")
        except ImportError:
            ps = types.ModuleType("psutil")
            ps.Process = lambda *a, **kw: types.SimpleNamespace(
                num_threads=lambda: 1,
                net_connections=lambda **_kw: [],
                connections=lambda **_kw: [],
            )
            ps.disk_usage = lambda *_a, **_kw: types.SimpleNamespace(total=1, used=0, free=1)
            ps.virtual_memory = lambda: types.SimpleNamespace(total=1, available=1, percent=0.0)
            sys.modules["psutil"] = ps


_ensure_auditor_dep_stubs()

from core import module_auditor  # noqa: E402


class PreRestartValidateDiskReloadTests(unittest.TestCase):
    def test_pre_restart_validate_uses_updated_disk_auditor(self) -> None:
        """Debe ejecutar core.module_auditor actualizado en base_dir, no la lista obsoleta en RAM."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            core_dir = base / "core"
            core_dir.mkdir(parents=True, exist_ok=True)
            (core_dir / "__init__.py").write_text("", encoding="utf-8")
            (core_dir / "alpha_ok.py").write_text("VALUE = 42\n", encoding="utf-8")
            (core_dir / "module_auditor.py").write_text(
                textwrap.dedent(
                    """
                    import importlib
                    from pathlib import Path

                    async def pre_restart_validate(base_dir: Path) -> tuple[bool, list[str]]:
                        importlib.import_module("core.alpha_ok")
                        return True, []
                    """
                ).lstrip(),
                encoding="utf-8",
            )

            ok, errs = asyncio.run(module_auditor.pre_restart_validate(base))
            self.assertTrue(ok, f"Debió validar el auditor actualizado en disco; errs={errs}")
            self.assertEqual(errs, [])

    def test_pre_restart_validate_reports_missing_module_from_disk_auditor(self) -> None:
        """Si el auditor en disco lista un módulo ausente, debe reportar fallo limpio."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            core_dir = base / "core"
            core_dir.mkdir(parents=True, exist_ok=True)
            (core_dir / "__init__.py").write_text("", encoding="utf-8")
            (core_dir / "module_auditor.py").write_text(
                textwrap.dedent(
                    """
                    import importlib
                    from pathlib import Path

                    async def pre_restart_validate(base_dir: Path) -> tuple[bool, list[str]]:
                        try:
                            importlib.import_module("core.module_missing_xyz")
                        except Exception as exc:
                            return False, [f"core.module_missing_xyz: {type(exc).__name__}: {exc}"]
                        return True, []
                    """
                ).lstrip(),
                encoding="utf-8",
            )

            ok, errs = asyncio.run(module_auditor.pre_restart_validate(base))
            self.assertFalse(ok)
            self.assertTrue(any("core.module_missing_xyz" in e for e in errs), errs)

    def test_pre_restart_validate_reports_syntax_error_before_subprocess(self) -> None:
        """Un SyntaxError en el código descargado en disco debe bloquear el reinicio."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            core_dir = base / "core"
            core_dir.mkdir(parents=True, exist_ok=True)
            (core_dir / "__init__.py").write_text("", encoding="utf-8")
            (core_dir / "broken.py").write_text("def broken(:\n", encoding="utf-8")
            (core_dir / "module_auditor.py").write_text(
                "from pathlib import Path\nasync def pre_restart_validate(base_dir: Path):\n    return True, []\n",
                encoding="utf-8",
            )

            ok, errs = asyncio.run(module_auditor.pre_restart_validate(base))
            self.assertFalse(ok)
            self.assertTrue(any("broken.py" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
