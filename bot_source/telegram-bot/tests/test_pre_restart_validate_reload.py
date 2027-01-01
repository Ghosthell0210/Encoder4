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

TEST_DIR = Path(__file__).resolve().parent
BOT_ROOT = TEST_DIR.parent
for _p in (str(TEST_DIR), str(BOT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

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

    def test_timeout_and_cancel_clean_process_tree_including_grandchild(self) -> None:
        """Al expirar timeout o cancelarse, debe terminar el subproceso y su descendencia sin huérfanos."""
        import json
        import os
        import time

        def _is_alive(pid: int) -> bool:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                return True
            stat_path = Path(f"/proc/{pid}/stat")
            if stat_path.is_file():
                try:
                    raw = stat_path.read_text(encoding="utf-8")
                    # Estado 'Z' = zombie pendiente de reap, ya no está ejecutándose.
                    rparen = raw.rfind(")")
                    if rparen != -1 and raw[rparen + 2 : rparen + 3] == "Z":
                        return False
                except OSError:
                    return False
            return True

        def _wait_dead(pids: list[int], timeout_s: float = 3.0) -> bool:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if not any(_is_alive(p) for p in pids):
                    return True
                time.sleep(0.05)
            return not any(_is_alive(p) for p in pids)

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                base = Path(td)
                pids_file = base / "pids.json"
                # 1) Timeout directo en _run_subprocess_with_live_output -> limpia padre y nieto
                hang_script = (
                    "import json, os, subprocess, sys, time\n"
                    f"from pathlib import Path\n"
                    "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                    f"Path({str(pids_file)!r}).write_text(json.dumps({{'parent': os.getpid(), 'child': gc.pid}}))\n"
                    "print('__HYDRO_IMPORT_START__:core.slow_mod', flush=True)\n"
                    "time.sleep(60)\n"
                )
                timed_out, _rc, out_lines, _err = await module_auditor._run_subprocess_with_live_output(
                    [sys.executable, "-c", hang_script],
                    cwd=base,
                    timeout_sec=0.4,
                    kill_grace_sec=0.3,
                )
                self.assertTrue(timed_out)
                self.assertTrue(any("core.slow_mod" in ln for ln in out_lines))
                pids = json.loads(pids_file.read_text(encoding="utf-8"))
                self.assertTrue(_wait_dead([pids["parent"], pids["child"]]), f"Procesos siguen vivos: {pids}")

                # 2) CancelledError -> limpia padre y nieto y relanza CancelledError
                pids_cancel = base / "pids_cancel.json"
                cancel_script = (
                    "import json, os, subprocess, sys, time\n"
                    "from pathlib import Path\n"
                    "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                    f"Path({str(pids_cancel)!r}).write_text(json.dumps({{'parent': os.getpid(), 'child': gc.pid}}))\n"
                    "time.sleep(60)\n"
                )
                task = asyncio.create_task(
                    module_auditor._run_subprocess_with_live_output(
                        [sys.executable, "-c", cancel_script],
                        cwd=base,
                        timeout_sec=10.0,
                        kill_grace_sec=0.3,
                    )
                )
                deadline = asyncio.get_running_loop().time() + 3.0
                while not pids_cancel.is_file() and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.05)
                self.assertTrue(pids_cancel.is_file())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                c_pids = json.loads(pids_cancel.read_text(encoding="utf-8"))
                self.assertTrue(_wait_dead([c_pids["parent"], c_pids["child"]]), f"Procesos siguen vivos tras cancel: {c_pids}")

                # 3) Timeout del despacho exterior en pre_restart_validate() con descendiente colgado
                pids_outer = base / "pids_outer.json"
                core_dir = base / "core"
                core_dir.mkdir(parents=True, exist_ok=True)
                (core_dir / "__init__.py").write_text("", encoding="utf-8")
                (core_dir / "module_auditor.py").write_text(
                    textwrap.dedent(
                        f"""
                        import json, os, subprocess, sys, time
                        from pathlib import Path

                        async def pre_restart_validate(base_dir: Path) -> tuple[bool, list[str]]:
                            print("__HYDRO_IMPORT_START__:core.fast_mod", flush=True)
                            print("__HYDRO_IMPORT_DONE__:core.fast_mod:12", flush=True)
                            print("__HYDRO_IMPORT_START__:core.hung_mod", flush=True)
                            gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                            Path({str(pids_outer)!r}).write_text(json.dumps({{"parent": os.getpid(), "child": gc.pid}}))
                            time.sleep(60)
                            return True, []
                        """
                    ).lstrip(),
                    encoding="utf-8",
                )
                ok, errs = await module_auditor.pre_restart_validate(
                    base,
                    probe_timeout_sec=0.5,
                    dispatch_timeout_sec=1.5,
                )
                self.assertFalse(ok)
                joined = "\n".join(errs)
                self.assertIn("Timeout", joined)
                self.assertIn("core.hung_mod", joined)
                self.assertIn("core.fast_mod (12 ms)", joined)
                o_pids = json.loads(pids_outer.read_text(encoding="utf-8"))
                self.assertTrue(_wait_dead([o_pids["parent"], o_pids["child"]]), f"Descendencia exterior sigue viva: {o_pids}")

                # 4) Timeout sin nuevo grupo de procesos (nivel 2 dentro del grupo del nivel 1) -> también limpia nieto
                pids_inner = base / "pids_inner.json"
                inner_script = (
                    "import json, os, subprocess, sys, time\n"
                    "from pathlib import Path\n"
                    "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                    f"Path({str(pids_inner)!r}).write_text(json.dumps({{'parent': os.getpid(), 'child': gc.pid}}))\n"
                    "time.sleep(60)\n"
                )
                timed_out2, _rc2, _out2, _err2 = await module_auditor._run_subprocess_with_live_output(
                    [sys.executable, "-c", inner_script],
                    cwd=base,
                    timeout_sec=0.4,
                    kill_grace_sec=0.3,
                    use_process_group=False,
                )
                self.assertTrue(timed_out2)
                i_pids = json.loads(pids_inner.read_text(encoding="utf-8"))
                self.assertTrue(_wait_dead([i_pids["parent"], i_pids["child"]]), f"Descendencia nivel 2 sigue viva: {i_pids}")

        asyncio.run(_run())

    def test_dead_leader_with_inheriting_child_is_cleaned_and_normal_exit_passes(self) -> None:
        """Si el líder sale pero un hijo mantiene stdout/stderr abiertos, debe vencer drenaje, matar al hijo y fallar; un cierre normal no es timeout."""
        import json
        import os
        import time

        def _is_alive(pid: int) -> bool:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                return True
            stat_path = Path(f"/proc/{pid}/stat")
            if stat_path.is_file():
                try:
                    raw = stat_path.read_text(encoding="utf-8")
                    rparen = raw.rfind(")")
                    if rparen != -1 and raw[rparen + 2 : rparen + 3] == "Z":
                        return False
                except OSError:
                    return False
            return True

        def _wait_dead(pids: list[int], timeout_s: float = 3.0) -> bool:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if not any(_is_alive(p) for p in pids):
                    return True
                time.sleep(0.05)
            return not any(_is_alive(p) for p in pids)

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                base = Path(td)

                # 1) use_process_group=True: líder sale inmediatamente tras crear hijo que hereda stdout/stderr
                pids_pg = base / "pids_pg.json"
                orphan_pg_script = (
                    "import json, os, subprocess, sys\n"
                    "from pathlib import Path\n"
                    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                    f"Path({str(pids_pg)!r}).write_text(json.dumps({{'parent': os.getpid(), 'child': child.pid}}))\n"
                    "print('__HYDRO_IMPORT_START__:core.fast_done', flush=True)\n"
                    "print('__HYDRO_IMPORT_DONE__:core.fast_done:5', flush=True)\n"
                    "sys.exit(0)\n"
                )
                timed_out, rc, out_lines, err_lines = await module_auditor._run_subprocess_with_live_output(
                    [sys.executable, "-c", orphan_pg_script],
                    cwd=base,
                    timeout_sec=5.0,
                    drain_timeout_sec=0.4,
                    kill_grace_sec=0.3,
                    use_process_group=True,
                )
                self.assertTrue(timed_out)
                self.assertEqual(rc, 0)
                self.assertTrue(any("core.fast_done" in ln for ln in out_lines))
                self.assertTrue(any("pipes stdout/stderr" in ln for ln in err_lines), err_lines)
                pg_pids = json.loads(pids_pg.read_text(encoding="utf-8"))
                self.assertTrue(_wait_dead([pg_pids["parent"], pg_pids["child"]]), f"Hijo heredero (pg) sigue vivo: {pg_pids}")

                # 2) pre_restart_validate() exterior: auditor en disco devuelve True y sale dejando hijo con pipes abiertos
                pids_val = base / "pids_val.json"
                core_dir = base / "core"
                core_dir.mkdir(parents=True, exist_ok=True)
                (core_dir / "__init__.py").write_text("", encoding="utf-8")
                (core_dir / "module_auditor.py").write_text(
                    textwrap.dedent(
                        f"""
                        import json, os, subprocess, sys
                        from pathlib import Path

                        async def pre_restart_validate(base_dir: Path) -> tuple[bool, list[str]]:
                            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                            Path({str(pids_val)!r}).write_text(json.dumps({{"parent": os.getpid(), "child": child.pid}}))
                            return True, []
                        """
                    ).lstrip(),
                    encoding="utf-8",
                )
                ok, errs = await module_auditor.pre_restart_validate(
                    base,
                    probe_timeout_sec=2.0,
                    dispatch_timeout_sec=5.0,
                )
                self.assertFalse(ok, f"No debía devolver True si quedó descendiente con pipes abiertos: {errs}")
                joined = "\n".join(errs)
                self.assertIn("pipes stdout/stderr", joined)
                val_pids = json.loads(pids_val.read_text(encoding="utf-8"))
                self.assertTrue(_wait_dead([val_pids["parent"], val_pids["child"]]), f"Hijo heredero (outer) sigue vivo: {val_pids}")

                # 3) use_process_group=False (nivel 2): líder crea hijo heredero, da margen al muestreo y sale
                pids_nogrp = base / "pids_nogrp.json"
                orphan_nogrp_script = (
                    "import json, os, subprocess, sys, time\n"
                    "from pathlib import Path\n"
                    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                    f"Path({str(pids_nogrp)!r}).write_text(json.dumps({{'parent': os.getpid(), 'child': child.pid}}))\n"
                    "time.sleep(0.3)\n"
                    "sys.exit(0)\n"
                )
                timed_out_ng, rc_ng, _out_ng, err_ng = await module_auditor._run_subprocess_with_live_output(
                    [sys.executable, "-c", orphan_nogrp_script],
                    cwd=base,
                    timeout_sec=5.0,
                    drain_timeout_sec=0.4,
                    kill_grace_sec=0.3,
                    use_process_group=False,
                )
                self.assertTrue(timed_out_ng)
                self.assertEqual(rc_ng, 0)
                self.assertTrue(any("pipes stdout/stderr" in ln for ln in err_ng), err_ng)
                ng_pids = json.loads(pids_nogrp.read_text(encoding="utf-8"))
                self.assertTrue(_wait_dead([ng_pids["parent"], ng_pids["child"]]), f"Hijo heredero (sin grupo) sigue vivo: {ng_pids}")

                # 4) Cierre normal cerrando pipes NO se marca como timeout
                ok_to, ok_rc, ok_out, ok_err = await module_auditor._run_subprocess_with_live_output(
                    [sys.executable, "-c", "print('clean_exit_ok', flush=True)"],
                    cwd=base,
                    timeout_sec=5.0,
                    drain_timeout_sec=1.0,
                    use_process_group=True,
                )
                self.assertFalse(ok_to)
                self.assertEqual(ok_rc, 0)
                self.assertEqual(ok_out, ["clean_exit_ok"])
                self.assertEqual(ok_err, [])

        asyncio.run(_run())

    def test_import_progress_formatter_and_update_flow_blocks_restart_on_failure(self) -> None:
        """El formateador reporta módulo colgado/más lentos y /update no marca auditoría ni reinicia si falla validación."""
        from unittest.mock import AsyncMock, patch

        # 1) Diagnóstico acotado de progreso y latencias
        summary = module_auditor._format_import_progress_lines(
            [
                "__HYDRO_IMPORT_START__:config",
                "__HYDRO_IMPORT_DONE__:config:15",
                "__HYDRO_IMPORT_START__:core.database",
                "__HYDRO_IMPORT_DONE__:core.database:230",
                "__HYDRO_IMPORT_START__:core.heavy",
                "__HYDRO_IMPORT_DONE__:core.heavy:890",
                "__HYDRO_IMPORT_START__:bot",
            ],
            timed_out=True,
            timeout_sec=35.0,
        )
        txt = "\n".join(summary)
        self.assertIn("Timeout en validación de imports (35s)", txt)
        self.assertIn("Último módulo iniciado sin finalizar: bot", txt)
        self.assertIn("core.heavy (890 ms)", txt)
        self.assertIn("core.heavy (890ms)", txt)

        # 2) Flujo real /update en handlers/admin_handlers.py: validación fallida NO guarda pending_post_update_audit ni reinicia
        h_mod = sys.modules.get("hydrogram")
        if h_mod is not None and not hasattr(h_mod, "filters"):
            class _FakeFilter:
                def __init__(self, commands: list[str] | None = None) -> None:
                    self.commands = commands or []

                def __and__(self, _other: object) -> "_FakeFilter":
                    return self

                def __or__(self, _other: object) -> "_FakeFilter":
                    return self

                def __invert__(self) -> "_FakeFilter":
                    return self

            h_mod.filters = types.SimpleNamespace(
                command=lambda c, **_kw: _FakeFilter([c] if isinstance(c, str) else list(c)),
                private=_FakeFilter(),
                group=_FakeFilter(),
                regex=lambda *_a, **_kw: _FakeFilter(),
                document=_FakeFilter(),
                text=_FakeFilter(),
            )
        ht_mod = sys.modules.get("hydrogram.types")
        if ht_mod is not None:
            for attr in ("CallbackQuery", "InlineKeyboardButton", "InlineKeyboardMarkup", "Message"):
                if not hasattr(ht_mod, attr):
                    setattr(ht_mod, attr, object)
        he_mod = sys.modules.get("hydrogram.errors")
        if he_mod is not None:
            for err_name in (
                "PasswordHashInvalid",
                "PhoneCodeExpired",
                "PhoneCodeInvalid",
                "PhoneNumberInvalid",
                "SessionPasswordNeeded",
            ):
                if not hasattr(he_mod, err_name):
                    setattr(he_mod, err_name, type(err_name, (Exception,), {}))
        from handlers import admin_handlers

        class _FakeClient:
            def __init__(self) -> None:
                self.commands: dict[object, object] = {}

            def on_message(self, flt: object = None, **_kw: object):
                cmds = getattr(flt, "commands", None)

                def _dec(fn: object):
                    if cmds:
                        self.commands[tuple(cmds)] = fn
                    return fn

                return _dec

            def on_callback_query(self, *_a: object, **_kw: object):
                return lambda fn: fn

        class _FakeWaitMsg:
            def __init__(self) -> None:
                self.edits: list[str] = []

            async def edit_text(self, text: str, **_kw: object) -> "_FakeWaitMsg":
                self.edits.append(text)
                return self

        class _FakeMsg:
            def __init__(self, user_id: int, text: str) -> None:
                self.from_user = types.SimpleNamespace(id=user_id, first_name="Owner", username="owner")
                self.chat = types.SimpleNamespace(id=user_id, type="private")
                self.text = text
                self.wait = _FakeWaitMsg()

            async def reply_text(self, text: str, **_kw: object) -> _FakeWaitMsg:
                self.wait.edits.append(text)
                return self.wait

        async def _run() -> None:
            saved_settings: dict[str, str] = {}

            async def _set_setting(key: str, value: str) -> None:
                saved_settings[key] = value

            async def _get_setting(key: str, default: str = "") -> str:
                return saved_settings.get(key, default)

            fake_db = types.SimpleNamespace(
                set_setting=_set_setting,
                get_setting=_get_setting,
                is_owner=lambda uid: uid == 1001,
                is_authorized=lambda uid: uid == 1001,
                checkpoint=AsyncMock(),
            )
            fake_cfg = types.SimpleNamespace(owner_id=1001, base_dir=Path(tempfile.gettempdir()))
            restart_mock = AsyncMock()
            client = _FakeClient()
            admin_handlers.register_admin_handlers(
                app=client,  # type: ignore[arg-type]
                config=fake_cfg,  # type: ignore[arg-type]
                db=fake_db,  # type: ignore[arg-type]
                queue_mgr=types.SimpleNamespace(concurrency_limit=1),  # type: ignore[arg-type]
                user_session=types.SimpleNamespace(status_label=lambda: "OFF", login_in_progress=False),  # type: ignore[arg-type]
                on_restart_requested=restart_mock,
            )
            cmd_update = client.commands[("update",)]
            msg = _FakeMsg(1001, "/update")
            with (
                patch.object(admin_handlers, "pull_from_github_detailed", new=AsyncMock(return_value=(True, "Descargado abc123", True, "fix"))),
                patch.object(
                    admin_handlers,
                    "pre_restart_validate",
                    new=AsyncMock(return_value=(False, ["Timeout en validación de imports (35s).", "Último módulo iniciado sin finalizar: bot"])),
                ),
            ):
                await cmd_update(client, msg)  # type: ignore[operator]

            self.assertNotIn("pending_post_update_audit", saved_settings)
            self.assertNotIn("pending_update_channel_notice", saved_settings)
            restart_mock.assert_not_awaited()
            final_text = msg.wait.edits[-1]
            self.assertIn("validación fallida", final_text)
            self.assertIn("Timeout en validación de imports (35s)", final_text)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
