"""Pruebas para soporte yt-dlp[default], --remote-components ejs:github y detección ampliada de Deno."""

from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_BOT_ROOT = Path(__file__).resolve().parent.parent
if str(_BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(_BOT_ROOT))
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()

for _opt_mod in ("aiosqlite", "psutil"):
    if _opt_mod not in sys.modules:
        try:
            importlib.import_module(_opt_mod)
        except ImportError:
            _stub = types.ModuleType(_opt_mod)
            if _opt_mod == "aiosqlite":
                _stub.Connection = object  # type: ignore[attr-defined]
            sys.modules[_opt_mod] = _stub

from core import ffmpeg_bootstrap, uploader  # noqa: E402


class TestYtdlpEjsSupport(unittest.IsolatedAsyncioTestCase):
    def test_requirements_and_pip_update_use_ytdlp_default_extra(self) -> None:
        req_text = (_BOT_ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("yt-dlp[default]", req_text)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            data_dir = root / "data"
            bin_dir.mkdir()
            fake_res = MagicMock(returncode=0, stdout="ok", stderr="")
            with (
                patch.object(ffmpeg_bootstrap, "_detect_ytdlp", return_value="python -m yt_dlp"),
                patch.object(ffmpeg_bootstrap.subprocess, "run", return_value=fake_res) as run_mock,
            ):
                ok, _ = ffmpeg_bootstrap.maybe_update_ytdlp(bin_dir, data_dir=data_dir, cooldown_sec=0)
            self.assertTrue(ok)
            cmd_used = run_mock.call_args[0][0]
            self.assertIn("yt-dlp[default]", cmd_used)

    def test_ytdlp_remote_components_args_feature_detection_and_cache(self) -> None:
        self.assertTrue(hasattr(ffmpeg_bootstrap, "ytdlp_remote_components_args"))
        ffmpeg_bootstrap._YTDLP_FLAG_CACHE.clear()
        help_new = MagicMock(returncode=0, stdout="  --remote-components COMPONENTS  ...", stderr="")
        with patch.object(ffmpeg_bootstrap.subprocess, "run", return_value=help_new) as run_mock:
            args1 = ffmpeg_bootstrap.ytdlp_remote_components_args("yt-dlp-new")
            args2 = ffmpeg_bootstrap.ytdlp_remote_components_args("yt-dlp-new")
        self.assertEqual(args1, ["--remote-components", "ejs:github"])
        self.assertEqual(args2, ["--remote-components", "ejs:github"])
        self.assertEqual(run_mock.call_count, 1)

        help_old = MagicMock(returncode=0, stdout="  --dump-single-json  ...", stderr="")
        with patch.object(ffmpeg_bootstrap.subprocess, "run", return_value=help_old):
            self.assertEqual(ffmpeg_bootstrap.ytdlp_remote_components_args("yt-dlp-old"), [])

    def test_detect_js_runtime_checks_user_deno_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            deno_bin = home / ".deno" / "bin" / "deno"
            deno_bin.parent.mkdir(parents=True, exist_ok=True)
            deno_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            deno_bin.chmod(0o755)
            with (
                patch.object(ffmpeg_bootstrap.shutil, "which", return_value=None),
                patch.object(ffmpeg_bootstrap.Path, "home", return_value=home),
            ):
                self.assertEqual(ffmpeg_bootstrap.detect_js_runtime(), ("deno", str(deno_bin)))

    async def test_probe_and_download_include_remote_components_for_youtube(self) -> None:
        probe_cmd: list[str] = []

        class _FakeProc:
            returncode = 0

            async def communicate(self):
                return b'{"id":"dQw4w9WgXcQ","title":"ok","formats":[]}', b""

        async def _fake_probe_exec(*cmd, **_kw):
            probe_cmd.extend(str(c) for c in cmd)
            return _FakeProc()

        with (
            patch.object(uploader, "detect_js_runtime", return_value=("deno", "/usr/bin/deno")),
            patch.object(uploader, "detect_bgutil_pot_args", return_value=[]),
            patch.object(uploader, "ytdlp_remote_components_args", return_value=["--remote-components", "ejs:github"]),
            patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_probe_exec),
        ):
            rc, data, _ = await uploader._run_ytdlp_json_probe(
                "yt-dlp",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            )
        self.assertEqual(rc, 0)
        self.assertIsNotNone(data)
        self.assertIn("--remote-components", probe_cmd)
        self.assertIn("ejs:github", probe_cmd)

        dl_cmd: list[str] = []

        class _FakeStdout:
            async def readline(self) -> bytes:
                return b""

        class _FakeDlProc:
            stdout = _FakeStdout()
            returncode = 0

            async def wait(self) -> int:
                return 0

        async def _fake_dl_exec(*cmd, **_kw):
            dl_cmd.extend(str(c) for c in cmd)
            out_idx = dl_cmd.index("-o") + 1
            (Path(dl_cmd[out_idx]).parent / "clip.webm").write_bytes(b"ok")
            return _FakeDlProc()

        with tempfile.TemporaryDirectory() as td:
            with (
                patch.object(uploader, "detect_js_runtime", return_value=("deno", "/usr/bin/deno")),
                patch.object(uploader, "detect_bgutil_pot_args", return_value=[]),
                patch.object(uploader, "ytdlp_remote_components_args", return_value=["--remote-components", "ejs:github"]),
                patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_dl_exec),
            ):
                rc_dl, f_out, _ = await uploader._run_ytdlp_download(
                    "yt-dlp",
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    Path(td),
                    asyncio.Event(),
                    1080,
                    {},
                )
        self.assertEqual(rc_dl, 0)
        self.assertIsNotNone(f_out)
        self.assertIn("--remote-components", dl_cmd)
        self.assertIn("ejs:github", dl_cmd)

    def test_ensure_deno_downloads_verifies_and_installs_atomically(self) -> None:
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("deno", "#!/bin/sh\necho 'deno 2.3.5 (release)'\n")
        fake_zip = buf.getvalue()

        ffmpeg_bootstrap._JS_RUNTIME_VERSION_CACHE.clear()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()

            def _fake_dl(_url: str, dest: Path, timeout: int = 180) -> None:
                dest.write_bytes(fake_zip)

            with (
                patch.object(ffmpeg_bootstrap.sys, "platform", "linux"),
                patch.object(ffmpeg_bootstrap.platform, "machine", return_value="x86_64"),
                patch.object(ffmpeg_bootstrap.shutil, "which", return_value=None),
                patch.object(ffmpeg_bootstrap.Path, "home", return_value=root / "nohome"),
                patch.object(ffmpeg_bootstrap, "_download_file", side_effect=_fake_dl),
            ):
                res = ffmpeg_bootstrap.ensure_deno(bin_dir)

            expected = bin_dir / "deno"
            self.assertEqual(res, ("deno", str(expected)))
            self.assertTrue(expected.is_file())
            self.assertFalse((bin_dir / "deno.new").exists())
            ver_str, ver_tuple = ffmpeg_bootstrap.get_js_runtime_version("deno", str(expected))
            self.assertEqual(ver_str, "2.3.5")
            self.assertEqual(ver_tuple, (2, 3, 5))

    def test_detect_js_runtime_prefers_supported_deno_over_old_node(self) -> None:
        ffmpeg_bootstrap._JS_RUNTIME_VERSION_CACHE.clear()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            old_node = root / "node"
            old_node.write_text("#!/bin/sh\necho 'v18.20.4'\n", encoding="utf-8")
            old_node.chmod(0o755)
            new_deno = bin_dir / "deno"
            new_deno.write_text("#!/bin/sh\necho 'deno 2.3.5'\n", encoding="utf-8")
            new_deno.chmod(0o755)

            def _fake_which(name: str) -> str | None:
                return str(old_node) if name == "node" else None

            with patch.object(ffmpeg_bootstrap.shutil, "which", side_effect=_fake_which):
                self.assertEqual(ffmpeg_bootstrap.detect_js_runtime(bin_dir), ("deno", str(new_deno)))

    def test_maybe_update_ytdlp_uses_pip_for_wrapper_and_invalidates_caches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            data_dir = root / "data"
            bin_dir.mkdir()
            wrapper = bin_dir / "yt-dlp"
            wrapper.write_text("#!/usr/bin/env python3\nimport yt_dlp\n", encoding="utf-8")
            wrapper.chmod(0o755)

            ffmpeg_bootstrap._YTDLP_VERSION_CACHE[(str(wrapper), wrapper.stat().st_mtime)] = "2024.12.01"
            ffmpeg_bootstrap._YTDLP_FLAG_CACHE[(str(wrapper), wrapper.stat().st_mtime, "--remote-components")] = False

            with patch.object(ffmpeg_bootstrap.subprocess, "run", return_value=MagicMock(returncode=0, stdout="ok", stderr="")) as run_mock:
                ok, detail = ffmpeg_bootstrap.maybe_update_ytdlp(bin_dir, data_dir=data_dir, cooldown_sec=0)

            self.assertTrue(ok)
            self.assertIn("pip", detail)
            first_cmd = run_mock.call_args_list[0][0][0]
            self.assertIn("pip", first_cmd)
            self.assertIn("yt-dlp[default]", first_cmd)
            self.assertNotIn("-U", first_cmd[:2])
            self.assertEqual(ffmpeg_bootstrap._YTDLP_FLAG_CACHE, {})
            self.assertEqual(ffmpeg_bootstrap._YTDLP_VERSION_CACHE, {})

    def test_verify_ytdlp_runtime_detects_shadowed_executable(self) -> None:
        ffmpeg_bootstrap._YTDLP_VERSION_CACHE.clear()
        ffmpeg_bootstrap._YTDLP_FLAG_CACHE.clear()
        ffmpeg_bootstrap._JS_RUNTIME_VERSION_CACHE.clear()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            other_dir = root / "sysbin"
            bin_dir.mkdir()
            other_dir.mkdir()
            local_yt = bin_dir / "yt-dlp"
            other_yt = other_dir / "yt-dlp"
            local_yt.write_text("#!/bin/sh\necho '2026.12.12'\n", encoding="utf-8")
            other_yt.write_text("#!/bin/sh\necho '2024.12.01'\n", encoding="utf-8")
            local_yt.chmod(0o755)
            other_yt.chmod(0o755)
            deno_bin = bin_dir / "deno"
            deno_bin.write_text("#!/bin/sh\necho 'deno 2.3.5'\n", encoding="utf-8")
            deno_bin.chmod(0o755)

            def _fake_run(cmd, **_kw):
                if "--version" in cmd:
                    return MagicMock(returncode=0, stdout="2026.12.12\n" if str(local_yt) in cmd[0] else "deno 2.3.5\n", stderr="")
                if "--help" in cmd:
                    return MagicMock(returncode=0, stdout="  --remote-components  ...", stderr="")
                return MagicMock(returncode=0, stdout="", stderr="")

            with (
                patch.dict(ffmpeg_bootstrap.os.environ, {"PATH": f"{bin_dir}:{other_dir}"}),
                patch.object(ffmpeg_bootstrap.subprocess, "run", side_effect=_fake_run),
            ):
                info = ffmpeg_bootstrap.verify_ytdlp_runtime(bin_dir)

            self.assertEqual(info["resolved_path"], str(local_yt.resolve()))
            self.assertEqual(info["version"], "2026.12.12")
            self.assertEqual(info["js_name"], "deno")
            self.assertEqual(info["js_version"], "2.3.5")
            self.assertTrue(info["js_supported"])
            self.assertTrue(info["ejs_ok"])
            self.assertIn(str(other_yt.resolve()), info["shadowed_paths"])


if __name__ == "__main__":
    unittest.main()
