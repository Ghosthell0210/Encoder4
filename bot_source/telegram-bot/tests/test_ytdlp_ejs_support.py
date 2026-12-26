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


if __name__ == "__main__":
    unittest.main()
