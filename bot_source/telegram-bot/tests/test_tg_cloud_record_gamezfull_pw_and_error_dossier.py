"""Tests para grabación nativa de Telegram en /futbol, auto-clave Gamezfull y dossier diario de errores."""

from __future__ import annotations

import asyncio
import binascii
import importlib
import logging
import os
import sqlite3
import struct
import sys
import tempfile
import types
import unittest
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from tests import test_regression  # noqa: E402

test_regression._ensure_external_stubs()

try:
    import aiosqlite as _real_asql  # type: ignore  # noqa: F401
    if not hasattr(_real_asql, "connect"):
        raise ImportError("stub")
except ImportError:
    _asql = types.ModuleType("aiosqlite")
    _asql.Connection = object  # type: ignore[attr-defined]
    _asql.Row = sqlite3.Row  # type: ignore[attr-defined]
    _asql.connect = AsyncMock()  # type: ignore[attr-defined]
    sys.modules["aiosqlite"] = _asql

from tests.test_phase2_fixes_and_features import _ensure_ui_and_handler_stubs  # noqa: E402

_ensure_ui_and_handler_stubs()

import hydrogram  # noqa: E402

if not hasattr(hydrogram, "filters"):
    class _FallbackFilter:
        def __and__(self, other):
            return self

        def __rand__(self, other):
            return self

        def __or__(self, other):
            return self

        def __invert__(self):
            return self

    hydrogram.filters = SimpleNamespace(  # type: ignore[attr-defined]
        command=lambda *_a, **_kw: _FallbackFilter(),
        text=_FallbackFilter(),
        private=_FallbackFilter(),
        document=_FallbackFilter(),
        video=_FallbackFilter(),
        audio=_FallbackFilter(),
        photo=_FallbackFilter(),
        regex=lambda *_a, **_kw: _FallbackFilter(),
    )


def _import_admin_handlers():
    import hydrogram  # type: ignore
    from hydrogram import types as h_types  # type: ignore

    had_filters = hasattr(hydrogram, "filters")
    prev_filters = getattr(hydrogram, "filters", None)
    had_cb = hasattr(h_types, "CallbackQuery")
    had_msg = hasattr(h_types, "Message")
    prev_cb = getattr(h_types, "CallbackQuery", None)
    prev_msg = getattr(h_types, "Message", None)

    if not had_filters:
        class _Filter:
            def __and__(self, other):
                return self

            def __rand__(self, other):
                return self

            def __or__(self, other):
                return self

            def __invert__(self):
                return self

        hydrogram.filters = SimpleNamespace(
            command=lambda *_a, **_kw: _Filter(),
            text=_Filter(),
            private=_Filter(),
            document=_Filter(),
            regex=lambda *_a, **_kw: _Filter(),
        )
    if not had_cb:
        h_types.CallbackQuery = object
    if not had_msg:
        h_types.Message = object

    try:
        from handlers import admin_handlers as mod  # noqa: E402
        return mod
    finally:
        if not had_filters and hasattr(hydrogram, "filters"):
            delattr(hydrogram, "filters")
        elif had_filters:
            hydrogram.filters = prev_filters
        if not had_cb and hasattr(h_types, "CallbackQuery"):
            delattr(h_types, "CallbackQuery")
        elif had_cb:
            h_types.CallbackQuery = prev_cb
        if not had_msg and hasattr(h_types, "Message"):
            delattr(h_types, "Message")
        elif had_msg:
            h_types.Message = prev_msg


def _import_user_handlers():
    import hydrogram  # type: ignore
    from hydrogram import types as h_types  # type: ignore

    had_filters = hasattr(hydrogram, "filters")
    prev_filters = getattr(hydrogram, "filters", None)
    had_cb = hasattr(h_types, "CallbackQuery")
    had_msg = hasattr(h_types, "Message")
    prev_cb = getattr(h_types, "CallbackQuery", None)
    prev_msg = getattr(h_types, "Message", None)

    if not had_filters:
        class _Filter:
            def __and__(self, other):
                return self

            def __rand__(self, other):
                return self

            def __or__(self, other):
                return self

            def __invert__(self):
                return self

        hydrogram.filters = SimpleNamespace(
            command=lambda *_a, **_kw: _Filter(),
            text=_Filter(),
            private=_Filter(),
            document=_Filter(),
            video=_Filter(),
            audio=_Filter(),
            photo=_Filter(),
            regex=lambda *_a, **_kw: _Filter(),
        )
    if not had_cb:
        h_types.CallbackQuery = object
    if not had_msg:
        h_types.Message = object

    try:
        from handlers import user_handlers as mod  # noqa: E402
        return mod
    finally:
        if not had_filters and hasattr(hydrogram, "filters"):
            delattr(hydrogram, "filters")
        elif had_filters:
            hydrogram.filters = prev_filters
        if not had_cb and hasattr(h_types, "CallbackQuery"):
            delattr(h_types, "CallbackQuery")
        elif had_cb:
            h_types.CallbackQuery = prev_cb
        if not had_msg and hasattr(h_types, "Message"):
            delattr(h_types, "Message")
        elif had_msg:
            h_types.Message = prev_msg


def _build_zipcrypto_archive(zip_path: Path, inner_name: str, payload: bytes, password: str) -> None:
    """Genera un archivo .zip real cifrado con ZipCrypto estándar (verificable por zipfile stdlib)."""
    # Primero creamos un ZIP almacenado para extraer cabecera exacta y luego aplicamos ZipCrypto PKZIP
    crc_table = []
    for n in range(256):
        c = n
        for _ in range(8):
            c = (0xEDB88320 ^ (c >> 1)) if (c & 1) else (c >> 1)
        crc_table.append(c)

    def _crc32_byte(crc: int, b: int) -> int:
        return crc_table[(crc ^ b) & 0xFF] ^ (crc >> 8)

    keys = [0x12345678, 0x23456789, 0x34567890]

    def _update_keys(b: int) -> None:
        keys[0] = _crc32_byte(keys[0], b)
        keys[1] = ((keys[1] + (keys[0] & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        keys[2] = _crc32_byte(keys[2], (keys[1] >> 24) & 0xFF)

    def _stream_byte() -> int:
        temp = (keys[2] | 2) & 0xFFFF
        return ((temp * (temp ^ 1)) >> 8) & 0xFF

    def _enc_byte(plain_b: int) -> int:
        k = _stream_byte()
        _update_keys(plain_b)
        return plain_b ^ k

    for ch in password.encode("utf-8"):
        _update_keys(ch)

    crc = binascii.crc32(payload) & 0xFFFFFFFF
    header_12 = bytearray(b"\x11\x22\x33\x44\x55\x66\x77\x88\x99\xaa")
    header_12.append((crc >> 16) & 0xFF)
    header_12.append((crc >> 24) & 0xFF)
    enc_data = bytes(_enc_byte(b) for b in bytes(header_12) + payload)

    fn_b = inner_name.encode("utf-8")
    flags = 0x0001  # Bit 0: encrypted
    comp_method = 0  # stored
    mod_time = 0
    mod_date = 0x5421
    local_hdr = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50,
        20,
        flags,
        comp_method,
        mod_time,
        mod_date,
        crc,
        len(enc_data),
        len(payload),
        len(fn_b),
        0,
    )
    cd_offset = len(local_hdr) + len(fn_b) + len(enc_data)
    cd_hdr = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        20,
        20,
        flags,
        comp_method,
        mod_time,
        mod_date,
        crc,
        len(enc_data),
        len(payload),
        len(fn_b),
        0,
        0,
        0,
        0,
        0,
        0,
    ) + fn_b
    eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        1,
        1,
        len(cd_hdr),
        cd_offset,
        0,
    )
    zip_path.write_bytes(local_hdr + fn_b + enc_data + cd_hdr + eocd)


class _RawPhoneNS:
    class functions:
        class phone:
            class CreateGroupCall:
                def __init__(self, **kw: Any) -> None:
                    self.kw = kw

            class GetGroupCallStreamRtmpUrl:
                def __init__(self, **kw: Any) -> None:
                    self.kw = kw

            class DiscardGroupCall:
                def __init__(self, **kw: Any) -> None:
                    self.kw = kw

            class ToggleGroupCallRecord:
                def __init__(self, **kw: Any) -> None:
                    self.kw = kw

        class channels:
            class GetFullChannel:
                def __init__(self, **kw: Any) -> None:
                    self.kw = kw

        class messages:
            class GetFullChat:
                def __init__(self, **kw: Any) -> None:
                    self.kw = kw


class TestTelegramNativeCloudRecording(unittest.IsolatedAsyncioTestCase):
    async def test_autorecord_backup_key_live_buttons_stop_order_and_forward(self) -> None:
        from core import futbollibre, rtmp_streamer
        from core.database import SAFE_BACKUP_SETTING_KEYS
        from handlers import futbol_handlers

        self.assertIn("futbol_tg_autorecord", SAFE_BACKUP_SETTING_KEYS)

        kb_off = futbol_handlers.build_futbol_live_keyboard("ag1", has_live_controls=True, tg_recording=False)
        kb_on = futbol_handlers.build_futbol_live_keyboard("ag1", has_live_controls=True, tg_recording=True)
        txt_off = [b.text for row in kb_off.inline_keyboard for b in row]
        txt_on = [b.text for row in kb_on.inline_keyboard for b in row]
        self.assertTrue(any("Grabar en Telegram" in t for t in txt_off))
        self.assertTrue(any("Detener grab. Telegram" in t for t in txt_on))
        for row in [*kb_off.inline_keyboard, *kb_on.inline_keyboard]:
            for btn in row:
                if btn.callback_data:
                    self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)

        futbol_handlers.pending_futbol_agendas.clear()
        registered_msgs: list[Any] = []
        registered_cbs: list[Any] = []
        sent_to_channel: list[tuple[int, str, dict[str, Any]]] = []
        copied_msgs: list[tuple[int, int, int]] = []
        replies: list[str] = []
        invoke_log: list[tuple[str, dict[str, Any]]] = []
        history_batches: list[list[Any]] = [
            [SimpleNamespace(id=50, video=None, document=None, text="old")],
            [SimpleNamespace(id=55, video=SimpleNamespace(file_id="vid_cloud_55"), document=None, caption="Grabación RTMP")],
        ]

        class _FakeApp:
            def on_message(self, _flt: Any) -> Any:
                def _dec(fn: Any) -> Any:
                    registered_msgs.append(fn)
                    return fn
                return _dec

            def on_callback_query(self, _flt: Any) -> Any:
                def _dec(fn: Any) -> Any:
                    registered_cbs.append(fn)
                    return fn
                return _dec

            async def send_message(self, chat_id: int, text: str, **kw: Any) -> None:
                sent_to_channel.append((chat_id, text, kw))

        class _FakeDB:
            def __init__(self) -> None:
                self.settings: dict[str, str] = {"futbol_tg_autorecord": "0"}

            async def is_authorized(self, uid: int, owner_id: int) -> bool:
                return uid == owner_id

            async def get_setting(self, key: str, default: str = "") -> str:
                return self.settings.get(key, default)

            async def set_setting(self, key: str, value: str) -> None:
                self.settings[key] = str(value)

            async def get_effective_output_channel(self, _uid: int, _def: int = 0) -> tuple[int, str]:
                return -100555666777, "Canal Futbol"

        class _UserClient:
            async def get_chat(self, cid: int) -> Any:
                return SimpleNamespace(id=cid, username="", title="Canal Futbol")

            async def resolve_peer(self, cid: Any) -> str:
                return f"peer:{cid}"

            async def invoke(self, fn_obj: Any) -> Any:
                cls_name = type(fn_obj).__name__
                invoke_log.append((cls_name, dict(getattr(fn_obj, "kw", {}))))
                if cls_name == "GetFullChannel":
                    return SimpleNamespace(full_chat=SimpleNamespace(call="active_call_1"))
                if cls_name == "GetGroupCallStreamRtmpUrl":
                    return SimpleNamespace(url="rtmps://dc4.rtmp.t.me/s/", key="stream_k_1")
                return True

            async def get_chat_history(self, _chat_id: Any, limit: int = 10):
                batch = history_batches.pop(0) if history_batches else []
                for item in batch[:limit]:
                    yield item

            async def copy_message(self, chat_id: int, from_chat_id: Any, message_id: int, **_kw: Any) -> Any:
                copied_msgs.append((chat_id, int(from_chat_id) if str(from_chat_id).lstrip("-").isdigit() else -1, message_id))
                return SimpleNamespace(id=888)

        class _FakeMsg:
            def __init__(self, text: str = "") -> None:
                self.text = text
                self.from_user = MagicMock(id=42, username="owner")
                self.chat = MagicMock(id=42)

            async def reply_text(self, txt: str, **_kw: Any) -> "_FakeMsg":
                replies.append(txt)
                return self

            async def edit_text(self, txt: str, **_kw: Any) -> "_FakeMsg":
                replies.append(txt)
                return self

        class _AliveProc:
            def __init__(self) -> None:
                self.pid = 7771
                self.returncode: int | None = None
                self._done = asyncio.Event()
                self.stderr = MagicMock()
                self.stderr.read = AsyncMock(side_effect=self._read_err)

            async def _read_err(self) -> bytes:
                await self._done.wait()
                return b""

            def terminate(self) -> None:
                self.returncode = 0
                self._done.set()

            def kill(self) -> None:
                self.returncode = -9
                self._done.set()

            async def wait(self) -> int:
                await self._done.wait()
                return int(self.returncode or 0)

        fake_cfg = SimpleNamespace(
            owner_id=42,
            bin_dir=Path(tempfile.gettempdir()),
            default_output_channel_id=-100555666777,
            default_output_channel_title="Canal Futbol",
        )
        fake_db = _FakeDB()
        user_sess = SimpleNamespace(is_connected=True, client=_UserClient())
        rtmp_mgr = rtmp_streamer.RtmpLiveManager(fake_cfg.bin_dir)
        futbol_handlers.register_futbol_handlers(
            _FakeApp(), fake_cfg, fake_db, MagicMock(), rtmp_mgr, user_session=user_sess
        )
        cmd_fn, cb_fn = registered_msgs[0], registered_cbs[0]

        fake_hydro = sys.modules["hydrogram"]
        orig_raw = getattr(fake_hydro, "raw", None)
        fake_hydro.raw = _RawPhoneNS
        try:
            match = futbollibre.FutbolMatch(
                match_id="m1",
                sport="FUTBOL",
                title="Arsenal vs Chelsea",
                time_str="15:00",
                channels=[futbollibre.FutbolChannelOption(name="ESPN", target_url="https://tv.test/1")],
                is_live=True,
            )
            stream = futbollibre.FutbolLiveStream(
                channel_name="ESPN",
                match_title="Arsenal vs Chelsea",
                page_url="https://futbol.test",
                embed_url="https://tv.test/1",
                stream_url="https://cdn.test/live.m3u8",
                headers={},
            )
            with patch.object(futbol_handlers, "fetch_futbol_agenda", AsyncMock(return_value=("https://futbol.test", [match], []))):
                await cmd_fn(None, _FakeMsg("/futbol"))

            agenda_id = next(iter(futbol_handlers.pending_futbol_agendas.keys()))
            # Toggle Auto-Grabación TG ON
            await cb_fn(
                None,
                SimpleNamespace(
                    data=f"fut:tgautorec:{agenda_id}",
                    from_user=MagicMock(id=42),
                    message=_FakeMsg(),
                    answer=AsyncMock(),
                ),
            )
            self.assertEqual(fake_db.settings["futbol_tg_autorecord"], "1")

            with (
                patch.object(futbol_handlers, "resolve_futbol_stream", AsyncMock(return_value=stream)),
                patch.object(rtmp_streamer, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", "")),
                patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_AliveProc())),
            ):
                await cb_fn(
                    None,
                    SimpleNamespace(
                        data=f"fut:play:{agenda_id}:0:0",
                        from_user=MagicMock(id=42),
                        message=_FakeMsg(),
                        answer=AsyncMock(),
                    ),
                )

            rec_starts = [kw for name, kw in invoke_log if name == "ToggleGroupCallRecord" and kw.get("start") is True]
            self.assertEqual(len(rec_starts), 1)
            self.assertEqual(rec_starts[0].get("video"), True)
            self.assertEqual(rec_starts[0].get("video_portrait"), False)
            st = rtmp_mgr.get_status()
            self.assertIsNotNone(st)
            assert st is not None
            self.assertTrue(st.tg_recording)

            # Detener live debe detener grabación antes de DiscardGroupCall y reenviar al canal destino
            with patch.object(asyncio, "sleep", AsyncMock(return_value=None)):
                await cb_fn(
                    None,
                    SimpleNamespace(
                        data=f"fut:stop:{agenda_id}",
                        from_user=MagicMock(id=42),
                        message=_FakeMsg(),
                        answer=AsyncMock(),
                    ),
                )
                for _t in list(asyncio.all_tasks()):
                    if _t is not asyncio.current_task() and "_collect_and_forward_tg_recording" in repr(_t.get_coro()):
                        await _t

            call_names = [name for name, _ in invoke_log]
            stop_rec_idx = max(
                i for i, (n, kw) in enumerate(invoke_log) if n == "ToggleGroupCallRecord" and kw.get("start") is False
            )
            discard_after_start = [
                i for i, n in enumerate(call_names) if n == "DiscardGroupCall" and i > call_names.index("CreateGroupCall")
            ]
            self.assertTrue(discard_after_start)
            self.assertLess(stop_rec_idx, discard_after_start[0])
            self.assertEqual(len(copied_msgs), 1)
            self.assertEqual(copied_msgs[0][0], -100555666777)
            self.assertEqual(copied_msgs[0][2], 55)
        finally:
            if futbol_handlers._ACTIVE_LIVE_WATCHER is not None:
                futbol_handlers._ACTIVE_LIVE_WATCHER.cancel()
                futbol_handlers._ACTIVE_LIVE_WATCHER = None
            for _t in list(asyncio.all_tasks()):
                if _t is not asyncio.current_task() and "_collect_and_forward_tg_recording" in repr(_t.get_coro()):
                    _t.cancel()
            if orig_raw is not None:
                fake_hydro.raw = orig_raw
            elif hasattr(fake_hydro, "raw"):
                delattr(fake_hydro, "raw")

    async def test_tg_record_missing_login_warns_without_dvr_fallback(self) -> None:
        from core import rtmp_streamer
        from handlers import futbol_handlers

        registered_cbs: list[Any] = []
        answered: list[tuple[str, bool]] = []

        class _FakeApp:
            def on_message(self, _flt: Any) -> Any:
                return lambda fn: fn

            def on_callback_query(self, _flt: Any) -> Any:
                def _dec(fn: Any) -> Any:
                    registered_cbs.append(fn)
                    return fn
                return _dec

        class _FakeDB:
            async def is_authorized(self, uid: int, owner_id: int) -> bool:
                return uid == owner_id

            async def get_setting(self, _k: str, d: str = "") -> str:
                return d

            async def set_setting(self, _k: str, _v: str) -> None:
                return None

            async def get_effective_output_channel(self, _uid: int, _def: int = 0) -> tuple[int, str]:
                return -100555666777, "Canal Futbol"

        class _Proc:
            pid = 9991
            returncode = None

            def __init__(self) -> None:
                self._ev = asyncio.Event()
                self.stderr = MagicMock(read=self._read_stderr)

            async def _read_stderr(self) -> bytes:
                await self._ev.wait()
                return b""

            def terminate(self) -> None:
                self.returncode = 0
                self._ev.set()

            def kill(self) -> None:
                self.returncode = -9
                self._ev.set()

            async def wait(self) -> int:
                await self._ev.wait()
                return int(self.returncode or 0)

        fake_cfg = SimpleNamespace(owner_id=42, bin_dir=Path(tempfile.gettempdir()), default_output_channel_id=-100555666777)
        rtmp_mgr = rtmp_streamer.RtmpLiveManager(fake_cfg.bin_dir)
        with (
            patch.object(rtmp_streamer, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", "")),
            patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_Proc())),
        ):
            await rtmp_mgr.start_stream(
                match_title="Test",
                channel_name="ESPN",
                hls_url="https://cdn.test/live.m3u8",
                rtmp_url="rtmps://dc4.rtmp.t.me/s/",
                stream_key="k1234",
                startup_verify_sec=0.05,
            )
        fake_queue = MagicMock()
        fake_queue.enqueue = AsyncMock()
        futbol_handlers.register_futbol_handlers(
            _FakeApp(),
            fake_cfg,
            _FakeDB(),
            fake_queue,
            rtmp_mgr,
            user_session=SimpleNamespace(is_connected=False, client=None),
        )
        cb_fn = registered_cbs[0]

        async def _ans(txt: str = "", show_alert: bool = False) -> None:
            answered.append((txt, bool(show_alert)))

        msg = SimpleNamespace(
            from_user=MagicMock(id=42),
            chat=MagicMock(id=42),
            reply_text=AsyncMock(),
            edit_text=AsyncMock(),
        )
        try:
            await cb_fn(
                None,
                SimpleNamespace(data="fut:ltgrec:ag1", from_user=MagicMock(id=42), message=msg, answer=_ans),
            )
            self.assertTrue(answered)
            self.assertIn("/login", answered[0][0])
            self.assertTrue(answered[0][1])
            self.assertEqual(fake_queue.enqueue.await_count, 0)
        finally:
            await rtmp_mgr.stop()


class TestGamezfullPasswordAndLsAutoUnlock(unittest.IsolatedAsyncioTestCase):
    def test_extracts_gamezfull_password_and_ignores_ui_button_noise(self) -> None:
        from core.compucalitv import extract_archive_passwords_from_text
        from core.gamezfull import parse_gamezfull_post_html

        pws = extract_archive_passwords_from_text("Password: Copiar\nContraseña RAR: www.gamezfull.com")
        self.assertNotIn("Copiar", pws)
        self.assertIn("www.gamezfull.com", pws)

        noisy_html = """
        <html><body>
        <h1>Mi Juego PC</h1>
        <div id="contenido-principal">
          <div id="contenedor"><button id="copiador">Contraseña</button><span id="enlace">Copiar</span></div>
        </div>
        </body></html>
        """
        post = parse_gamezfull_post_html(noisy_html, "https://www.gamezfull.com/mi-juego-pc/")
        self.assertNotIn("Copiar", post.passwords)
        self.assertEqual(post.passwords[0], "www.gamezfull.com")

    async def test_execute_extract_flow_auto_unlocks_zip_with_gamezfull_password(self) -> None:
        user_handlers = _import_user_handlers()
        from core.archive_tools import collect_candidate_archive_passwords

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_dir = root / "workspace"
            work_dir = root / "work"
            data_dir = root / "data"
            bin_dir = root / "bin"
            ws_dir.mkdir()
            work_dir.mkdir()
            data_dir.mkdir()
            bin_dir.mkdir()

            arc = ws_dir / "Juego_PC.zip"
            _build_zipcrypto_archive(arc, "readme_game.bin", b"GAME_OK_1234", "www.gamezfull.com")
            wrong_arc = ws_dir / "Secreto.zip"
            _build_zipcrypto_archive(wrong_arc, "secret.bin", b"SECRET", "clave_privada_unica_xyz_999")

            cands = collect_candidate_archive_passwords(arc)
            self.assertIn("www.gamezfull.com", cands)

            captured_msgs: list[str] = []

            class _FakeMsg:
                def __init__(self) -> None:
                    self.id = 10
                    self.chat = SimpleNamespace(id=77)
                    self.from_user = SimpleNamespace(id=42, username="owner")
                    self.reply_to_message = None

                async def edit_text(self, txt: str, **_kw: Any) -> "_FakeMsg":
                    captured_msgs.append(txt)
                    return self

                async def reply_text(self, txt: str, **_kw: Any) -> "_FakeMsg":
                    captured_msgs.append(txt)
                    return self

            class _FakeApp:
                def on_message(self, *_a: Any, **_kw: Any) -> Any:
                    return lambda fn: fn

                def on_callback_query(self, *_a: Any, **_kw: Any) -> Any:
                    return lambda fn: fn

                def on_inline_query(self, *_a: Any, **_kw: Any) -> Any:
                    return lambda fn: fn

            fake_cfg = SimpleNamespace(
                owner_id=42,
                workspace_dir=ws_dir,
                work_dir=work_dir,
                data_dir=data_dir,
                bin_dir=bin_dir,
                max_extract_gb=5.0,
                max_telegram_upload_bytes=2000 * 1024 * 1024,
            )
            fake_db = SimpleNamespace(is_authorized=AsyncMock(return_value=True), get_user=AsyncMock(return_value=None))
            fake_queue = SimpleNamespace(enqueue=AsyncMock())
            fake_usess = SimpleNamespace(is_connected=False, client=None)

            msg_cmd = _FakeMsg()
            msg_cmd.text = "/unzip Juego_PC.zip"
            handlers_captured: list[Any] = []

            class _CapApp:
                def on_message(self, *_a: Any, **_kw: Any) -> Any:
                    def _dec(fn: Any) -> Any:
                        handlers_captured.append(fn)
                        return fn
                    return _dec

                def on_callback_query(self, *_a: Any, **_kw: Any) -> Any:
                    return lambda fn: fn

                def on_inline_query(self, *_a: Any, **_kw: Any) -> Any:
                    return lambda fn: fn

            user_handlers.register_user_handlers(_CapApp(), fake_cfg, fake_db, fake_queue, fake_usess)
            cmd_unzip = next(fn for fn in handlers_captured if fn.__name__ in {"cmd_extract", "cmd_unzip"})

            await cmd_unzip(None, msg_cmd)
            self.assertTrue(any("Descomprimiendo" in m or "Archivo descomprimido" in m for m in captured_msgs))
            self.assertTrue(any("Desbloqueo automático" in m for m in captured_msgs))
            self.assertFalse(any("requiere contraseña" in m for m in captured_msgs))
            self.assertFalse(any("www.gamezfull.com" in m for m in captured_msgs))
            extracted_files = list((ws_dir / "Juego_PC").glob("readme_game.bin"))
            self.assertEqual(len(extracted_files), 1)
            self.assertEqual(extracted_files[0].read_bytes(), b"GAME_OK_1234")

            # Archivo con contraseña desconocida debe pedirla al usuario
            captured_msgs.clear()
            msg_wrong = _FakeMsg()
            msg_wrong.text = "/unzip Secreto.zip"
            await cmd_unzip(None, msg_wrong)
            self.assertTrue(any("requiere contraseña" in m for m in captured_msgs))


class TestDailyErrorDossier(unittest.IsolatedAsyncioTestCase):
    async def test_error_dossier_records_cause_procedure_and_redacts_secrets(self) -> None:
        from core.error_dossier import daily_error_log_path, read_daily_error_summary, record_error_entry
        from core.job_log_capture import start_job_capture, stop_job_capture
        from core.self_healer import SelfHealingSupervisor

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            fixed_day = date(2026, 12, 21)

            collector, tok = start_job_capture("job_err1")
            try:
                collector.add_step("Descargando desde URL", "Gamezfull")
                collector.add_step("Extrayendo juego")
                collector.add("WARNING", "core.uploader", "HTTP 403 en primer espejo")
                proc = list(collector.steps) + list(collector.entries) + ["FALLO en etapa 'Extrayendo juego'"]
            finally:
                stop_job_capture("job_err1", tok)

            prev_env = os.environ.get("GOFILE_TOKEN")
            os.environ["GOFILE_TOKEN"] = "gf_super_secret_token_98765"
            try:
                p = record_error_entry(
                    data_dir,
                    source="queue_job",
                    module="core.queue_manager",
                    exc_type="RuntimeError",
                    category="antibot",
                    error_text="HTTP 403 Forbidden desde https://cdn.example.com/file.rar?token=abc123&sig=zzz token=gf_super_secret_token_98765",
                    procedure=proc,
                    context={"trabajo": "job_err1", "archivo": "Juego.rar"},
                    traceback_tail="Traceback (most recent call last):\n  RuntimeError: HTTP 403",
                    day=fixed_day,
                    dedup_window_sec=0.0,
                )
            finally:
                if prev_env is None:
                    os.environ.pop("GOFILE_TOKEN", None)
                else:
                    os.environ["GOFILE_TOKEN"] = prev_env

            self.assertIsNotNone(p)
            assert p is not None
            self.assertEqual(p, daily_error_log_path(data_dir, day=fixed_day))
            content = p.read_text(encoding="utf-8")
            self.assertIn("[ERROR #1]", content)
            self.assertIn("Causa probable:", content)
            self.assertIn("403", content)
            self.assertIn("Procedimiento hasta el error:", content)
            self.assertIn("Descargando desde URL", content)
            self.assertIn("Extrayendo juego", content)
            # Credenciales y query tokens nunca deben quedar expuestos
            self.assertNotIn("gf_super_secret_token_98765", content)
            self.assertNotIn("?token=abc123", content)
            self.assertIn("?[REDACTED_QUERY]", content)

            _, count, summary = read_daily_error_summary(data_dir, day=fixed_day)
            self.assertEqual(count, 1)
            self.assertIn("Causa probable:", summary)

            # Probar SelfHealingSupervisor capturando un ERROR de logger fuera de QueueManager
            cfg = SimpleNamespace(data_dir=data_dir, base_dir=data_dir)
            sup = SelfHealingSupervisor(
                client=MagicMock(),
                config=cfg,
                db=MagicMock(),
                queue_mgr=MagicMock(),
                direct_store=MagicMock(),
                user_session=MagicMock(),
            )
            sup.install_logging_error_capture()
            root_logger = logging.getLogger()
            try:
                logging.getLogger("hydrocompress.test_err").error("Fallo de prueba DNS gaierror conectando")
                today_p = daily_error_log_path(data_dir)
                self.assertTrue(today_p.is_file())
                today_txt = today_p.read_text(encoding="utf-8")
                self.assertIn("DNS", today_txt)
                self.assertIn("Logger ERROR en hydrocompress.test_err", today_txt)
            finally:
                if sup._error_log_handler is not None:
                    root_logger.removeHandler(sup._error_log_handler)

    async def test_admin_logs_command_sends_daily_error_document(self) -> None:
        admin_handlers = _import_admin_handlers()
        from core.error_dossier import record_error_entry

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            record_error_entry(
                data_dir,
                source="queue_job",
                error_text="Archivo comprimido cifrado: contraseña incorrecta",
                procedure=["Iniciando trabajo", "Descomprimiendo archivo"],
                dedup_window_sec=0.0,
            )

            captured_msgs: list[Any] = []
            captured_cbs: list[Any] = []

            class _FakeApp:
                def on_message(self, *_a: Any, **_kw: Any) -> Any:
                    def _dec(fn: Any) -> Any:
                        captured_msgs.append(fn)
                        return fn
                    return _dec

                def on_callback_query(self, *_a: Any, **_kw: Any) -> Any:
                    def _dec(fn: Any) -> Any:
                        captured_cbs.append(fn)
                        return fn
                    return _dec

            fake_cfg = SimpleNamespace(
                owner_id=42,
                data_dir=data_dir,
                work_dir=data_dir,
                links_dir=data_dir,
                max_ram_gb=4.0,
                max_cpu_threads=2,
            )
            fake_db = SimpleNamespace(get_setting=AsyncMock(return_value="1"))
            fake_queue = SimpleNamespace(
                bot_start_time=0.0,
                concurrency_limit=3,
                active_job_pids=lambda: {},
                get_queue_snapshot=lambda: ([], []),
            )
            admin_handlers.register_admin_handlers(
                _FakeApp(), fake_cfg, fake_db, fake_queue, AsyncMock()
            )
            cmd_logs = next(fn for fn in captured_msgs if fn.__name__ == "cmd_logs")
            adm_cb = captured_cbs[0]

            sent_docs: list[str] = []
            edited_markups: list[Any] = []

            class _Msg:
                def __init__(self, text: str) -> None:
                    self.text = text
                    self.from_user = SimpleNamespace(id=42)
                    self.chat = SimpleNamespace(id=42)

                async def reply_document(self, path: str, **_kw: Any) -> None:
                    sent_docs.append(path)

                async def reply_text(self, _txt: str, **kw: Any) -> None:
                    if kw.get("reply_markup"):
                        edited_markups.append(kw["reply_markup"])

                async def edit_text(self, _txt: str, **kw: Any) -> None:
                    if kw.get("reply_markup"):
                        edited_markups.append(kw["reply_markup"])

            await cmd_logs(None, _Msg("/logs errdoc"))
            self.assertEqual(len(sent_docs), 1)
            self.assertIn("errors_", Path(sent_docs[0]).name)

            await adm_cb(
                None,
                SimpleNamespace(
                    data="adm:logs_err",
                    from_user=SimpleNamespace(id=42),
                    message=_Msg(""),
                    answer=AsyncMock(),
                ),
            )
            self.assertTrue(edited_markups)
            cbs = [b.callback_data for row in edited_markups[-1].inline_keyboard for b in row if b.callback_data]
            self.assertIn("adm:logs_errdoc", cbs)
            for cb in cbs:
                self.assertLessEqual(len(cb.encode("utf-8")), 64)


if __name__ == "__main__":
    unittest.main()
