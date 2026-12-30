"""Regresión: /ytcookies test debe mostrar el detalle real de yt-dlp (no '[url-invalida]') y redactar queries."""

from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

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
                _stub.Row = dict  # type: ignore[attr-defined]
            sys.modules[_opt_mod] = _stub

from test_phase2_fixes_and_features import _ensure_ui_and_handler_stubs  # noqa: E402

_ensure_ui_and_handler_stubs()

import hydrogram.errors as _herr  # noqa: E402
for _err_name in ("PasswordHashInvalid", "PhoneCodeExpired", "PhoneCodeInvalid", "PhoneNumberInvalid", "SessionPasswordNeeded"):
    if not hasattr(_herr, _err_name):
        setattr(_herr, _err_name, type(_err_name, (Exception,), {}))
import hydrogram.types as _ht  # noqa: E402
for _t_name in ("Message", "CallbackQuery"):
    if not hasattr(_ht, _t_name):
        setattr(_ht, _t_name, object)

import config as bot_config  # noqa: E402
from handlers import admin_handlers  # noqa: E402


class _DummyApp:
    def __init__(self) -> None:
        self.message_handlers: list[tuple[object, object]] = []
        self.callback_handlers: list[tuple[object, object]] = []

    def on_message(self, flt, group: int = 0):
        def _dec(fn):
            self.message_handlers.append((flt, fn))
            return fn
        return _dec

    def on_callback_query(self, flt):
        def _dec(fn):
            self.callback_handlers.append((flt, fn))
            return fn
        return _dec


class _DummyMsg:
    def __init__(self, user_id: int, text: str) -> None:
        self.from_user = types.SimpleNamespace(id=user_id, first_name="Owner", username="owner")
        self.chat = types.SimpleNamespace(id=user_id, type="private")
        self.text = text
        self.replies: list[str] = []

    async def reply_text(self, text: str, **_kw):
        self.replies.append(str(text))
        return self

    async def edit_text(self, text: str, **_kw):
        self.replies.append(str(text))
        return self


class TestYtCookiesTestErrorDetail(unittest.TestCase):
    def test_ytcookies_test_shows_real_ytdlp_error_and_redacts_query(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data_dir = root / "data"
                data_dir.mkdir(parents=True, exist_ok=True)
                exp = int(time.time()) + 30 * 86400
                (data_dir / "youtube_cookies.txt").write_text(
                    "# Netscape HTTP Cookie File\n"
                    f".youtube.com\tTRUE\t/\tTRUE\t{exp}\tSID\tFAKE_SID_FOR_TEST\n",
                    encoding="utf-8",
                )
                cfg = bot_config.BotConfig(
                    api_id=1,
                    api_hash="hash",
                    bot_token="tok",
                    owner_id=100,
                    work_dir=root / "work",
                    bin_dir=root / "bin",
                    data_dir=data_dir,
                    workspace_dir=data_dir / "workspace",
                    links_dir=root / "links",
                    db_path=data_dir / "bot.db",
                )
                app = _DummyApp()
                admin_handlers.register_admin_handlers(
                    app,  # type: ignore[arg-type]
                    cfg,
                    db=types.SimpleNamespace(),  # type: ignore[arg-type]
                    queue_mgr=types.SimpleNamespace(),  # type: ignore[arg-type]
                    user_session=types.SimpleNamespace(),  # type: ignore[arg-type]
                    direct_store=types.SimpleNamespace(),  # type: ignore[arg-type]
                )
                cmd_fn = next(
                    fn for _flt, fn in app.message_handlers
                    if getattr(fn, "__name__", "") == "cmd_ytcookies"
                )

                raw_err = (
                    "ERROR: [youtube] jNQXAC9IVRw: nsig extraction failed: "
                    "https://example.com/player?token=TOPSECRET123\n"
                    "please report this issue on https://github.com/yt-dlp/yt-dlp/issues?q=abc"
                )
                msg = _DummyMsg(100, "/ytcookies test")
                probe_mock = AsyncMock(return_value=(1, None, raw_err))
                with (
                    patch.object(admin_handlers, "ensure_ytdlp", return_value="yt-dlp"),
                    patch("core.uploader._run_ytdlp_json_probe", new=probe_mock),
                ):
                    await cmd_fn(app, msg)

                # Un intento predeterminado más todos los clientes alternativos del descargador.
                self.assertEqual(probe_mock.await_count, 1 + len(__import__("core.uploader", fromlist=["_YOUTUBE_FALLBACK_CLIENTS"])._YOUTUBE_FALLBACK_CLIENTS))
                joined = "\n".join(msg.replies)
                self.assertNotIn("[url-invalida]", joined)
                self.assertIn("nsig extraction failed", joined)
                self.assertNotIn("TOPSECRET123", joined)
                self.assertNotIn("FAKE_SID_FOR_TEST", joined)
                self.assertIn("[REDACTED_QUERY]", joined)

        asyncio.run(_run())

    def test_ytcookies_test_youtube_brackets_do_not_trigger_invalid_ipv6_url(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                data_dir = root / "data"
                data_dir.mkdir(parents=True, exist_ok=True)
                exp = int(time.time()) + 30 * 86400
                (data_dir / "youtube_cookies.txt").write_text(
                    "# Netscape HTTP Cookie File\n"
                    f".youtube.com\tTRUE\t/\tTRUE\t{exp}\tSID\tFAKE_SID_FOR_TEST\n",
                    encoding="utf-8",
                )
                cfg = bot_config.BotConfig(
                    api_id=1,
                    api_hash="hash",
                    bot_token="tok",
                    owner_id=100,
                    work_dir=root / "work",
                    bin_dir=root / "bin",
                    data_dir=data_dir,
                    workspace_dir=data_dir / "workspace",
                    links_dir=root / "links",
                    db_path=data_dir / "bot.db",
                )
                app = _DummyApp()
                admin_handlers.register_admin_handlers(
                    app,  # type: ignore[arg-type]
                    cfg,
                    db=types.SimpleNamespace(),  # type: ignore[arg-type]
                    queue_mgr=types.SimpleNamespace(),  # type: ignore[arg-type]
                    user_session=types.SimpleNamespace(),  # type: ignore[arg-type]
                    direct_store=types.SimpleNamespace(),  # type: ignore[arg-type]
                )
                cmd_fn = next(
                    fn for _flt, fn in app.message_handlers
                    if getattr(fn, "__name__", "") == "cmd_ytcookies"
                )
                raw_err = "ERROR: [youtube] jNQXAC9IVRw: Sign in to confirm you're not a bot; please report this issue if persistent."
                msg = _DummyMsg(100, "/ytcookies test")
                with (
                    patch.object(admin_handlers, "ensure_ytdlp", return_value="yt-dlp"),
                    patch("core.uploader._run_ytdlp_json_probe", new=AsyncMock(return_value=(1, None, raw_err))),
                ):
                    await cmd_fn(app, msg)

                joined = "\n".join(msg.replies)
                self.assertNotIn("[url-invalida]", joined)
                self.assertIn("ERROR: [youtube] jNQXAC9IVRw:", joined)
                self.assertIn("Sign in to confirm", joined)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
