"""Tests reales con FFmpeg/FFprobe para limpieza de pistas y remux sin recodificar."""

from __future__ import annotations

import asyncio
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from tests import test_regression  # noqa: E402,F401

# Asegurar que los botones inline existan en el stub de hydrogram
hg = sys.modules.get("hydrogram")
if hg is not None and hasattr(hg, "types"):
    if not hasattr(hg.types, "InlineKeyboardButton"):
        class _InlineKeyboardButton:
            def __init__(self, text: str, callback_data: str | None = None, url: str | None = None, **_kw) -> None:
                self.text = text
                self.callback_data = callback_data
                self.url = url

        class _InlineKeyboardMarkup:
            def __init__(self, inline_keyboard) -> None:
                self.inline_keyboard = inline_keyboard

        hg.types.InlineKeyboardButton = _InlineKeyboardButton
        hg.types.InlineKeyboardMarkup = _InlineKeyboardMarkup


def _mp4_moov_before_mdat(path: Path) -> bool:
    """Lee las cajas top-level de un MP4 real y verifica que moov aparezca antes que mdat."""
    moov_pos = -1
    mdat_pos = -1
    with path.open("rb") as fp:
        pos = 0
        size_total = path.stat().st_size
        while pos + 8 <= size_total:
            fp.seek(pos)
            header = fp.read(8)
            if len(header) < 8:
                break
            box_size, box_type = struct.unpack(">I4s", header)
            if box_type == b"moov" and moov_pos < 0:
                moov_pos = pos
            elif box_type == b"mdat" and mdat_pos < 0:
                mdat_pos = pos
            if box_size == 1:
                ext = fp.read(8)
                if len(ext) < 8:
                    break
                box_size = struct.unpack(">Q", ext)[0]
            elif box_size == 0:
                break
            pos += max(8, box_size)
    return moov_pos >= 0 and mdat_pos >= 0 and moov_pos < mdat_pos


def _build_multitrack_mkv(out_path: Path, sub_ext: str = "srt") -> None:
    """Genera un MKV sintético real con 1 video H.264, 2 audios AAC (spa/eng) y 2 subs."""
    td = out_path.parent
    sub_es = td / f"es.{sub_ext}"
    sub_en = td / f"en.{sub_ext}"
    if sub_ext == "ass":
        ass_tpl = (
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 320\nPlayResY: 240\n\n"
            "[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,"
            "Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,"
            "MarginL,MarginR,MarginV,Encoding\n"
            "Style: Default,Arial,18,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n\n"
            "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
            "Dialogue: 0,0:00:00.00,0:00:01.50,Default,,0,0,0,,{txt}\n"
        )
        sub_es.write_text(ass_tpl.format(txt="Hola mundo"), encoding="utf-8")
        sub_en.write_text(ass_tpl.format(txt="Hello world"), encoding="utf-8")
    else:
        sub_es.write_text("1\n00:00:00,000 --> 00:00:01,500\nHola mundo\n", encoding="utf-8")
        sub_en.write_text("1\n00:00:00,000 --> 00:00:01,500\nHello world\n", encoding="utf-8")

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
        "-i", str(sub_es),
        "-i", str(sub_en),
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0", "-map", "3:s:0", "-map", "4:s:0",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k",
        "-c:s", "ass" if sub_ext == "ass" else "srt",
        "-metadata:s:a:0", "language=spa", "-metadata:s:a:0", "title=Latino",
        "-metadata:s:a:1", "language=eng", "-metadata:s:a:1", "title=English",
        "-metadata:s:s:0", "language=spa", "-metadata:s:s:0", "title=Español",
        "-metadata:s:s:1", "language=eng", "-metadata:s:s:1", "title=English",
        "-disposition:a:0", "0", "-disposition:a:1", "default",
        str(out_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"No se pudo crear MKV sintético: {res.stderr[:300]}")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requiere ffmpeg y ffprobe")
class TestRemuxPlannerRealFFmpeg(unittest.IsolatedAsyncioTestCase):
    async def test_spanish_only_remux_to_mp4_preserves_codecs_and_faststart(self) -> None:
        from core.media_probe import probe_media
        from core.media_tools import remux_container
        from core.remux_planner import (
            RemuxPlan,
            apply_spanish_only_preset,
            build_default_remux_plan,
            build_remux_ffmpeg_cmd,
            build_remux_keyboard,
            format_remux_action_label,
            format_remux_summary,
        )

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "sample_multi.mkv"
            out = Path(td) / "sample_es.mp4"
            _build_multitrack_mkv(src, sub_ext="srt")

            info = await probe_media(src)
            self.assertEqual(len(info.video_streams), 1)
            self.assertEqual(len(info.audio_streams), 2)
            self.assertEqual(len(info.subtitle_streams), 2)

            plan = build_default_remux_plan(info)
            self.assertEqual(plan.container, "mp4")

            es_plan, a_es, s_es = apply_spanish_only_preset(info, plan)
            self.assertEqual(a_es, 1)
            self.assertEqual(s_es, 1)
            self.assertEqual(len(es_plan.audio_indices), 1)
            self.assertEqual(len(es_plan.subtitle_indices), 1)

            # Serialización roundtrip
            restored = RemuxPlan.from_dict(es_plan.to_dict())
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(restored.audio_indices, es_plan.audio_indices)
            self.assertEqual(restored.subtitle_indices, es_plan.subtitle_indices)

            # Verificar UI y longitud de callback_data <= 64 bytes
            txt = format_remux_summary(info, es_plan, src.name)
            self.assertIn("MP4", txt)
            self.assertIn("1/2", txt)
            kb = build_remux_keyboard("abcd1234", info, es_plan)
            for row in kb.inline_keyboard:
                for btn in row:
                    self.assertLessEqual(len((btn.callback_data or "").encode("utf-8")), 64)

            cmd, compat = build_remux_ffmpeg_cmd(src, out, info, es_plan)
            self.assertTrue(compat.ok)
            self.assertIn("copy", cmd)
            self.assertIn("mov_text", cmd)
            self.assertIn("+faststart", cmd)
            self.assertIn("1A · 1S", format_remux_action_label(es_plan))

            result = await remux_container(src, out, ffmpeg_cmd=cmd)
            self.assertTrue(result.is_file())
            self.assertTrue(_mp4_moov_before_mdat(result))

            out_info = await probe_media(result)
            self.assertEqual(out_info.video_streams[0].codec, "h264")
            self.assertEqual(len(out_info.audio_streams), 1)
            self.assertEqual(out_info.audio_streams[0].codec, "aac")
            self.assertEqual(out_info.audio_streams[0].language, "spa")
            self.assertTrue(out_info.audio_streams[0].is_default)
            self.assertEqual(len(out_info.subtitle_streams), 1)
            self.assertEqual(out_info.subtitle_streams[0].codec, "mov_text")
            self.assertEqual(out_info.subtitle_streams[0].language, "spa")

    async def test_ass_subtitle_in_mp4_is_blocked_and_defaults_to_mkv(self) -> None:
        from core.media_probe import probe_media
        from core.media_tools import remux_container
        from core.remux_planner import (
            RemuxPlan,
            build_default_remux_plan,
            build_remux_ffmpeg_cmd,
            check_remux_compatibility,
        )

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "anime_ass.mkv"
            _build_multitrack_mkv(src, sub_ext="ass")

            info = await probe_media(src)
            default_plan = build_default_remux_plan(info)
            # Como ASS no cabe en MP4, el plan por defecto recomienda MKV automáticamente
            self.assertEqual(default_plan.container, "mkv")

            # Si el usuario fuerza MP4 manteniendo ASS, debe bloquear con aviso claro
            forced_mp4 = RemuxPlan(
                container="mp4",
                video_indices=[info.video_streams[0].index],
                audio_indices=[st.index for st in info.audio_streams],
                subtitle_indices=[st.index for st in info.subtitle_streams],
            )
            compat = check_remux_compatibility(info, forced_mp4)
            self.assertFalse(compat.ok)
            self.assertEqual(len(compat.incompatible_sub_indices), 2)
            with self.assertRaises(ValueError):
                build_remux_ffmpeg_cmd(src, Path(td) / "bad.mp4", info, forced_mp4)

            # Al quitar subtítulos incompatibles, remux a MP4 sí funciona y deja 0 subs
            clean_mp4 = RemuxPlan(
                container="mp4",
                video_indices=[info.video_streams[0].index],
                audio_indices=[info.audio_streams[1].index],
                default_audio_index=info.audio_streams[1].index,
                subtitle_indices=[],
            )
            out_mp4 = Path(td) / "clean_eng.mp4"
            cmd, compat_ok = build_remux_ffmpeg_cmd(src, out_mp4, info, clean_mp4)
            self.assertTrue(compat_ok.ok)
            await remux_container(src, out_mp4, ffmpeg_cmd=cmd)
            out_info = await probe_media(out_mp4)
            self.assertEqual(len(out_info.audio_streams), 1)
            self.assertEqual(out_info.audio_streams[0].language, "eng")
            self.assertEqual(len(out_info.subtitle_streams), 0)

    def test_vp9_opus_in_mp4_emits_soft_warning_and_ui_button_exists(self) -> None:
        from core.ffmpeg_engine import CompressionOptions
        from core.media_probe import AudioStreamInfo, MediaInfo, VideoStreamInfo
        from core.remux_planner import RemuxPlan, check_remux_compatibility
        from core.ui_helpers import build_compress_options_keyboard

        fake_info = MediaInfo(
            path=Path("clip.webm"),
            video_streams=[VideoStreamInfo(index=0, codec="vp9", width=1280, height=720)],
            audio_streams=[AudioStreamInfo(index=1, codec="opus", channels=2, language="spa")],
        )
        plan = RemuxPlan(container="mp4", video_indices=[0], audio_indices=[1])
        compat = check_remux_compatibility(fake_info, plan)
        self.assertTrue(compat.ok)
        self.assertGreaterEqual(len(compat.warnings), 2)

        kb = build_compress_options_keyboard("job99", CompressionOptions())
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn("opt:remux_ui:job99", callbacks)
        self.assertIn("opt:remux_mp4:job99", callbacks)

    async def test_remux_container_cancellation_cleans_output(self) -> None:
        from core.media_tools import remux_container

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "in.mkv"
            out = Path(td) / "out.mp4"
            _build_multitrack_mkv(src, sub_ext="srt")
            ev = asyncio.Event()
            ev.set()
            with self.assertRaises(asyncio.CancelledError):
                await remux_container(src, out, cancel_event=ev)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
