"""Pruebas de regresión para Auto-Live RTMP de /futbol."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import futbollibre, rtmp_streamer
from handlers import futbol_handlers


class _FakeRawNS:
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

        class channels:
            class GetFullChannel:
                def __init__(self, **kw: Any) -> None:
                    self.kw = kw


class _FakeMsg:
    def __init__(self, text: str, replies: list[str]) -> None:
        self.text = text
        self.from_user = MagicMock(id=42, username="owner")
        self.chat = MagicMock(id=42)
        self._replies = replies

    async def reply_text(self, txt: str, **kwargs: Any) -> "_FakeMsg":
        self._replies.append(txt)
        return self

    async def edit_text(self, txt: str, **kwargs: Any) -> "_FakeMsg":
        self._replies.append(txt)
        return self


def _make_match() -> futbollibre.FutbolMatch:
    return futbollibre.FutbolMatch(
        match_id="m1",
        sport="FUTBOL",
        title="Real vs Barca",
        time_str="16:00",
        channels=[
            futbollibre.FutbolChannelOption(name="ESPN 1", target_url="https://tvf90.com/1.php?stream=espn1"),
        ],
        is_live=True,
    )


def _make_stream() -> futbollibre.FutbolLiveStream:
    return futbollibre.FutbolLiveStream(
        channel_name="ESPN 1",
        match_title="Real vs Barca",
        page_url="https://futbollibretvhd.org",
        embed_url="https://tvf90.com/1.php?stream=espn1",
        stream_url="https://stream-cdn.example.net/live/mono.m3u8",
        headers={"Referer": "https://tvf90.com/1.php?stream=espn1"},
    )


class FutbolAutoLiveFixTests(unittest.IsolatedAsyncioTestCase):
    async def _setup_handler(
        self,
        *,
        db_settings: dict[str, str] | None = None,
        effective_channel: tuple[int | None, str] = (-100555666777, "Canal Resultados"),
        default_channel_id: int = -100999888777,
        user_client: Any = None,
    ) -> tuple[Any, Any, list[str], list[tuple[int, str, dict[str, Any]]], rtmp_streamer.RtmpLiveManager]:
        futbol_handlers.pending_futbol_agendas.clear()
        registered_msgs: list[Any] = []
        registered_cbs: list[Any] = []
        sent_to_channel: list[tuple[int, str, dict[str, Any]]] = []
        replies: list[str] = []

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
                self.settings = dict(db_settings or {})
                self.last_default_arg: Any = "UNSET"

            async def is_authorized(self, uid: int, owner_id: int) -> bool:
                return uid == owner_id

            async def get_setting(self, key: str, default: str = "") -> str:
                return self.settings.get(key, default)

            async def set_setting(self, key: str, value: str) -> None:
                self.settings[key] = str(value)

            async def get_effective_output_channel(self, uid: int, default_channel_id: int = 0) -> tuple[int | None, str]:
                # Exact signature check: must be int, not BotConfig!
                if not isinstance(default_channel_id, int):
                    raise TypeError(f"default_channel_id debe ser int, recibido {type(default_channel_id).__name__}")
                self.last_default_arg = default_channel_id
                return effective_channel

        fake_cfg = SimpleNamespace(
            owner_id=42,
            bin_dir=Path(tempfile.gettempdir()),
            default_output_channel_id=default_channel_id,
            default_output_channel_title="Canal Global",
        )
        fake_db = _FakeDB()
        fake_user_session = (
            SimpleNamespace(is_connected=True, client=user_client)
            if user_client is not None
            else SimpleNamespace(is_connected=False, client=None)
        )
        rtmp_mgr = rtmp_streamer.RtmpLiveManager(fake_cfg.bin_dir)
        futbol_handlers.register_futbol_handlers(
            _FakeApp(), fake_cfg, fake_db, MagicMock(), rtmp_mgr, user_session=fake_user_session
        )
        return (registered_msgs[0], registered_cbs[0]), fake_db, replies, sent_to_channel, rtmp_mgr

    async def test_auto_live_passes_int_default_cid_prioritizes_canal_discards_old_and_announces(self) -> None:
        calls: list[str] = []
        get_chat_called = False
        full_count = 0

        class _UserClient:
            async def get_chat(self, cid: int) -> Any:
                nonlocal get_chat_called
                get_chat_called = True
                return SimpleNamespace(id=cid, username="", title="Canal Resultados Real")

            async def resolve_peer(self, cid: int) -> str:
                return f"peer:{cid}"

            async def invoke(self, fn_obj: Any) -> Any:
                nonlocal full_count
                cls_name = type(fn_obj).__name__
                calls.append(cls_name)
                if cls_name == "GetFullChannel":
                    full_count += 1
                    return SimpleNamespace(full_chat=SimpleNamespace(call="old_call" if full_count == 1 else "new_call"))
                if cls_name == "GetGroupCallStreamRtmpUrl":
                    return SimpleNamespace(url="rtmps://dc4-1.rtmp.t.me/s/", key="new_auto_key_9999")
                return True

        class _AliveProc:
            def __init__(self) -> None:
                self.pid = 8881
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

        (cmd_fn, cb_fn), fake_db, replies, sent, rtmp_mgr = await self._setup_handler(
            db_settings={
                "futbol_rtmp_url": "rtmps://stale.rtmp.t.me/s/",
                "futbol_rtmp_key": "stale_manual_key_1234",
            },
            effective_channel=(-100555666777, "Canal Resultados"),
            default_channel_id=-100999888777,
            user_client=_UserClient(),
        )

        fake_hydro = sys.modules["hydrogram"]
        orig_raw = getattr(fake_hydro, "raw", None)
        fake_hydro.raw = _FakeRawNS
        try:
            with patch.object(futbol_handlers, "fetch_futbol_agenda", AsyncMock(return_value=("https://futbollibretvhd.org", [_make_match()], []))):
                await cmd_fn(None, _FakeMsg("/futbol", replies))
            self.assertEqual(fake_db.last_default_arg, -100999888777)

            agenda_id = next(iter(futbol_handlers.pending_futbol_agendas.keys()))
            cq = SimpleNamespace(
                data=f"fut:play:{agenda_id}:0:0",
                from_user=MagicMock(id=42, username="owner"),
                message=_FakeMsg("", replies),
                answer=AsyncMock(),
            )
            with (
                patch.object(futbol_handlers, "resolve_futbol_stream", AsyncMock(return_value=_make_stream())),
                patch.object(rtmp_streamer, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", "")),
                patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_AliveProc())),
            ):
                await cb_fn(None, cq)

            self.assertTrue(get_chat_called)
            # Must discard old call BEFORE creating new RTMP call
            self.assertLess(calls.index("DiscardGroupCall"), calls.index("CreateGroupCall"))
            self.assertIn("GetGroupCallStreamRtmpUrl", calls)
            st = rtmp_mgr.get_status()
            self.assertIsNotNone(st)
            assert st is not None
            self.assertTrue(st.active)
            # Must announce with ?videochat link in channel
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], -100555666777)
            self.assertIn("https://t.me/c/555666777?videochat", sent[0][1])
            self.assertIn("Canal Resultados Real", replies[-1])
            self.assertIn("EN VIVO", replies[-1])
            await cmd_fn(None, _FakeMsg("/futbol stop", replies))
        finally:
            if futbol_handlers._ACTIVE_LIVE_WATCHER is not None:
                futbol_handlers._ACTIVE_LIVE_WATCHER.cancel()
                try:
                    await futbol_handlers._ACTIVE_LIVE_WATCHER
                except asyncio.CancelledError:
                    pass
            if orig_raw is None:
                delattr(fake_hydro, "raw")
            else:
                fake_hydro.raw = orig_raw

    async def test_ffmpeg_early_crash_prevents_fake_live_cleans_call_and_masks_key(self) -> None:
        calls: list[str] = []
        secret_key = "SUPER_SECRET_STREAM_KEY_987654"

        class _UserClient:
            async def get_chat(self, cid: int) -> Any:
                return SimpleNamespace(id=cid, username="micanalfutbol", title="Mi Canal")

            async def resolve_peer(self, cid: int) -> str:
                return f"peer:{cid}"

            async def invoke(self, fn_obj: Any) -> Any:
                cls_name = type(fn_obj).__name__
                calls.append(cls_name)
                if cls_name == "GetFullChannel":
                    # No call before CreateGroupCall, active after
                    created = "CreateGroupCall" in calls
                    return SimpleNamespace(full_chat=SimpleNamespace(call="call_obj" if created else None))
                if cls_name == "GetGroupCallStreamRtmpUrl":
                    return SimpleNamespace(url="rtmps://dc4-1.rtmp.t.me/s/", key=secret_key)
                return True

        class _CrashingProc:
            def __init__(self) -> None:
                self.pid = 9991
                self.returncode = 1
                self.stderr = MagicMock()
                self.stderr.read = AsyncMock(return_value=f"rtmps://dc4-1.rtmp.t.me/s/{secret_key}: Connection refused".encode())

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            async def wait(self) -> int:
                return 1

        (cmd_fn, cb_fn), _fake_db, replies, sent, rtmp_mgr = await self._setup_handler(
            effective_channel=(-100555666777, "Mi Canal"),
            user_client=_UserClient(),
        )
        fake_hydro = sys.modules["hydrogram"]
        orig_raw = getattr(fake_hydro, "raw", None)
        fake_hydro.raw = _FakeRawNS
        try:
            with patch.object(futbol_handlers, "fetch_futbol_agenda", AsyncMock(return_value=("https://futbollibretvhd.org", [_make_match()], []))):
                await cmd_fn(None, _FakeMsg("/futbol", replies))
            agenda_id = next(iter(futbol_handlers.pending_futbol_agendas.keys()))
            cq = SimpleNamespace(
                data=f"fut:play:{agenda_id}:0:0",
                from_user=MagicMock(id=42, username="owner"),
                message=_FakeMsg("", replies),
                answer=AsyncMock(),
            )
            with (
                patch.object(futbol_handlers, "resolve_futbol_stream", AsyncMock(return_value=_make_stream())),
                patch.object(rtmp_streamer, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", "")),
                patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=_CrashingProc())),
            ):
                await cb_fn(None, cq)

            self.assertFalse(rtmp_mgr.is_active())
            self.assertEqual(len(sent), 0)
            self.assertIn("DiscardGroupCall", calls)
            self.assertIn("Error iniciando directo RTMP", replies[-1])
            self.assertNotIn(secret_key, replies[-1])
        finally:
            if orig_raw is None:
                delattr(fake_hydro, "raw")
            else:
                fake_hydro.raw = orig_raw

    async def test_create_group_call_permission_error_is_reported(self) -> None:
        class _UserClient:
            async def get_chat(self, cid: int) -> Any:
                return SimpleNamespace(id=cid, username="micanal", title="Mi Canal")

            async def resolve_peer(self, cid: int) -> str:
                return f"peer:{cid}"

            async def invoke(self, fn_obj: Any) -> Any:
                cls_name = type(fn_obj).__name__
                if cls_name == "GetFullChannel":
                    return SimpleNamespace(full_chat=SimpleNamespace(call=None))
                if cls_name == "CreateGroupCall":
                    raise RuntimeError("[403 CHAT_ADMIN_REQUIRED]")
                return True

        (cmd_fn, cb_fn), _fake_db, replies, sent, rtmp_mgr = await self._setup_handler(
            effective_channel=(-100555666777, "Mi Canal"),
            user_client=_UserClient(),
        )
        fake_hydro = sys.modules["hydrogram"]
        orig_raw = getattr(fake_hydro, "raw", None)
        fake_hydro.raw = _FakeRawNS
        try:
            with patch.object(futbol_handlers, "fetch_futbol_agenda", AsyncMock(return_value=("https://futbollibretvhd.org", [_make_match()], []))):
                await cmd_fn(None, _FakeMsg("/futbol", replies))
            agenda_id = next(iter(futbol_handlers.pending_futbol_agendas.keys()))
            cq = SimpleNamespace(
                data=f"fut:play:{agenda_id}:0:0",
                from_user=MagicMock(id=42, username="owner"),
                message=_FakeMsg("", replies),
                answer=AsyncMock(),
            )
            with patch.object(futbol_handlers, "resolve_futbol_stream", AsyncMock(return_value=_make_stream())):
                await cb_fn(None, cq)

            self.assertFalse(rtmp_mgr.is_active())
            self.assertEqual(len(sent), 0)
            self.assertIn("Gestionar videochats", replies[-1])
        finally:
            if orig_raw is None:
                delattr(fake_hydro, "raw")
            else:
                fake_hydro.raw = orig_raw


if __name__ == "__main__":
    unittest.main()
