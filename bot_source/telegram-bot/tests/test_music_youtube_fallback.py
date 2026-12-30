"""Pruebas de regresión para cookies, logs seguros y respaldos de YouTube en /musica."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import music_tools


class TestMusicYoutubeFallback(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_data_dir_cookies_and_safe_logging(self) -> None:
        secret_val = "ULTRA_SECRET_SESSION_COOKIE_12345"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = base / "app" / "bin"
            custom_data = base / "custom_data"
            bin_dir.mkdir(parents=True)
            custom_data.mkdir(parents=True)
            ck_file = custom_data / "youtube_cookies.txt"
            ck_file.write_text(
                f"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2000000000\tSAPISID\t{secret_val}\n",
                encoding="utf-8",
            )

            class _FakeProc:
                returncode = 0

                async def communicate(self):
                    return (b"", b"")

            mock_exec = AsyncMock(return_value=_FakeProc())
            with (
                patch.object(music_tools, "ensure_ytdlp", return_value="/usr/bin/yt-dlp"),
                patch.object(music_tools, "build_ytdlp_youtube_args", return_value=["--js-runtimes", "deno:/bin/deno"]),
                patch.object(music_tools, "get_ytdlp_version", return_value="2026.12.12"),
                patch.object(music_tools, "detect_js_runtime", return_value=("deno", "/bin/deno")),
                patch.object(music_tools, "get_js_runtime_version", return_value=("2.9.10", (2, 9, 10))),
                patch("asyncio.create_subprocess_exec", mock_exec),
                self.assertLogs("hydrocompress.music_tools", level=logging.INFO) as cm,
            ):
                rc, _, _ = await music_tools._run_ytdlp_cmd(
                    ["--no-playlist", "-f", "bestaudio/best", "https://www.youtube.com/watch?v=hLQl3WQQoQ0&token=SUPERSECRET"],
                    bin_dir,
                    data_dir=custom_data,
                )

            self.assertEqual(rc, 0)
            called_args = list(mock_exec.call_args.args)
            self.assertIn("--cookies", called_args)
            ck_idx = called_args.index("--cookies")
            self.assertEqual(Path(called_args[ck_idx + 1]).resolve(), ck_file.resolve())

            joined_logs = "\n".join(cm.output)
            self.assertIn("cookies=present", joined_logs)
            self.assertIn("cookie_bytes=", joined_logs)
            self.assertIn("ver=2026.12.12", joined_logs)
            self.assertIn("js=deno:2.9.10", joined_logs)
            self.assertNotIn(secret_val, joined_logs)
            self.assertNotIn("SUPERSECRET", joined_logs)

    async def test_public_assets_cookie_path_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = base / "bin"
            pub_dir = base / "public"
            bin_dir.mkdir(parents=True)
            pub_dir.mkdir(parents=True)
            bad_ck = pub_dir / "youtube_cookies.txt"
            bad_ck.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

            with patch.dict(os.environ, {"YOUTUBE_COOKIES_FILE": str(bad_ck)}, clear=False):
                resolved = music_tools._resolve_music_youtube_cookies(bin_dir, data_dir=base / "data")
            self.assertIsNone(resolved)

    async def test_download_retries_player_client_on_bot_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest_dir = base / "dest"
            bin_dir = base / "bin"
            dest_dir.mkdir()
            bin_dir.mkdir()
            track = music_tools.MusicTrack(
                track_id="hLQl3WQQoQ0",
                title="Someone Like You",
                artist="Adele",
                url="https://www.youtube.com/watch?v=hLQl3WQQoQ0",
                duration_sec=285,
                source="youtube",
            )
            calls: list[dict[str, object]] = []

            async def _fake_ytdlp(args, _bin_dir, timeout=45.0, **kwargs):
                calls.append({"args": list(args), **kwargs})
                if kwargs.get("youtube_player_client") == "android_vr":
                    out_tpl = args[args.index("-o") + 1]
                    Path(out_tpl.replace("%(ext)s", "m4a")).write_bytes(b"FAKEAUDIO")
                    return 0, "", ""
                return 1, "", "ERROR: [youtube] hLQl3WQQoQ0: Sign in to confirm you're not a bot."

            async def _fake_ffmpeg(_bin, *ff_args, **_kw):
                out_file = Path(ff_args[-1])
                out_file.write_bytes(b"MP3DATA")

                class _P:
                    returncode = 0

                    async def communicate(self):
                        return (b"", b"")

                return _P()

            with (
                patch.object(music_tools, "_run_ytdlp_cmd", side_effect=_fake_ytdlp),
                patch.object(music_tools, "_download_cover_art", AsyncMock(return_value=None)),
                patch.object(music_tools, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", None)),
                patch("asyncio.create_subprocess_exec", side_effect=_fake_ffmpeg),
            ):
                audio_path, _thumb, dur = await music_tools.download_and_tag_audio(
                    track,
                    dest_dir,
                    bin_dir,
                    fmt="mp3",
                    data_dir=base / "data",
                )

            self.assertTrue(audio_path.is_file())
            self.assertEqual(dur, 285)
            self.assertEqual(len(calls), 2)
            self.assertIsNone(calls[0].get("youtube_player_client"))
            self.assertEqual(calls[1].get("youtube_player_client"), "android_vr")
            self.assertEqual(calls[1].get("data_dir"), base / "data")

    async def test_download_tries_impersonate_and_cookieless_without_deleting_cookies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest_dir = base / "dest"
            bin_dir = base / "bin"
            data_dir = base / "data"
            dest_dir.mkdir()
            bin_dir.mkdir()
            data_dir.mkdir()
            ck_file = data_dir / "youtube_cookies.txt"
            ck_content = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2000000000\tSID\tKEEPME\n"
            ck_file.write_text(ck_content, encoding="utf-8")

            track = music_tools.MusicTrack(
                track_id="hLQl3WQQoQ0",
                title="Someone Like You",
                artist="Adele",
                url="https://www.youtube.com/watch?v=hLQl3WQQoQ0",
                duration_sec=285,
                source="youtube",
            )
            calls: list[dict[str, object]] = []

            async def _fake_ytdlp(args, _bin_dir, timeout=45.0, **kwargs):
                calls.append(dict(kwargs))
                if kwargs.get("use_cookies") is False:
                    out_tpl = args[args.index("-o") + 1]
                    Path(out_tpl.replace("%(ext)s", "m4a")).write_bytes(b"FAKEAUDIO")
                    return 0, "", ""
                return 1, "", "ERROR: [youtube] hLQl3WQQoQ0: The provided YouTube account cookies are no longer valid."

            async def _fake_ffmpeg(_bin, *ff_args, **_kw):
                Path(ff_args[-1]).write_bytes(b"MP3DATA")

                class _P:
                    returncode = 0

                    async def communicate(self):
                        return (b"", b"")

                return _P()

            with (
                patch.object(music_tools, "_run_ytdlp_cmd", side_effect=_fake_ytdlp),
                patch.object(music_tools, "ensure_curl_cffi", return_value=True),
                patch.object(music_tools, "_download_cover_art", AsyncMock(return_value=None)),
                patch.object(music_tools, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", None)),
                patch("asyncio.create_subprocess_exec", side_effect=_fake_ffmpeg),
            ):
                audio_path, _thumb, _dur = await music_tools.download_and_tag_audio(
                    track,
                    dest_dir,
                    bin_dir,
                    fmt="mp3",
                    data_dir=data_dir,
                )

            self.assertTrue(audio_path.is_file())
            self.assertTrue(any(c.get("impersonate") is True for c in calls))
            self.assertTrue(any(c.get("use_cookies") is False for c in calls))
            self.assertEqual(ck_file.read_text(encoding="utf-8"), ck_content)

    async def test_download_uses_cobalt_invidious_fallback_when_ytdlp_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest_dir = base / "dest"
            bin_dir = base / "bin"
            dest_dir.mkdir()
            bin_dir.mkdir()
            track = music_tools.MusicTrack(
                track_id="hLQl3WQQoQ0",
                title="Someone Like You",
                artist="Adele",
                url="https://www.youtube.com/watch?v=hLQl3WQQoQ0",
                duration_sec=285,
                source="youtube",
            )

            async def _fake_ytdlp(_args, _bin_dir, timeout=45.0, **_kwargs):
                return 1, "", "ERROR: [youtube] hLQl3WQQoQ0: Sign in to confirm you're not a bot."

            async def _fake_fb_dl(_url, out_path, _headers, timeout_sec=180.0):
                out_path.write_bytes(b"FALLBACKAUDIO")
                return out_path

            async def _fake_ffmpeg(_bin, *ff_args, **_kw):
                Path(ff_args[-1]).write_bytes(b"MP3DATA")

                class _P:
                    returncode = 0

                    async def communicate(self):
                        return (b"", b"")

                return _P()

            with (
                patch.object(music_tools, "_run_ytdlp_cmd", side_effect=_fake_ytdlp),
                patch.object(music_tools, "ensure_curl_cffi", return_value=False),
                patch.object(
                    music_tools,
                    "resolve_youtube_fallback_stream",
                    AsyncMock(return_value=("https://inv.example/audio.m4a", "invidious:inv.example", {})),
                ) as mock_fb,
                patch.object(music_tools, "_download_fallback_audio_stream", side_effect=_fake_fb_dl),
                patch.object(music_tools, "_download_cover_art", AsyncMock(return_value=None)),
                patch.object(music_tools, "ensure_ffmpeg", return_value=("/usr/bin/ffmpeg", None)),
                patch("asyncio.create_subprocess_exec", side_effect=_fake_ffmpeg),
            ):
                audio_path, _thumb, _dur = await music_tools.download_and_tag_audio(
                    track,
                    dest_dir,
                    bin_dir,
                    fmt="mp3",
                    data_dir=base / "data",
                )

            self.assertTrue(audio_path.is_file())
            mock_fb.assert_awaited_once()
            self.assertTrue(mock_fb.call_args.kwargs.get("audio_only"))

    async def test_non_youtube_error_does_not_loop_youtube_clients(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest_dir = base / "dest"
            bin_dir = base / "bin"
            dest_dir.mkdir()
            bin_dir.mkdir()
            track = music_tools.MusicTrack(
                track_id="sc1",
                title="Track",
                artist="Artist",
                url="https://soundcloud.com/artist/track",
                duration_sec=120,
                source="soundcloud",
            )
            mock_run = AsyncMock(return_value=(1, "", "HTTP Error 404: Not Found?token=SECRET123"))
            with patch.object(music_tools, "_run_ytdlp_cmd", mock_run):
                with self.assertRaises(RuntimeError) as ctx:
                    await music_tools.download_and_tag_audio(track, dest_dir, bin_dir, fmt="mp3")
            self.assertEqual(mock_run.await_count, 1)
            self.assertNotIn("SECRET123", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
