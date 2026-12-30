"""Pruebas de descargas de YouTube sin cookies: rotación en sondeo, auto-update, PO Token y respaldo."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

# Bootstrap de stubs de dependencias opcionales (hydrogram, aiohttp, etc.)
import tests.test_regression  # noqa: F401

from core import error_dossier, ffmpeg_bootstrap, uploader, youtube_fallback


class TestYouTubeCookielessFallback(unittest.IsolatedAsyncioTestCase):
    def test_extract_youtube_video_id_variants(self) -> None:
        self.assertEqual(youtube_fallback.extract_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(youtube_fallback.extract_youtube_video_id("https://youtu.be/dQw4w9WgXcQ?t=12"), "dQw4w9WgXcQ")
        self.assertEqual(youtube_fallback.extract_youtube_video_id("https://www.youtube.com/shorts/abc123DEF45"), "abc123DEF45")
        self.assertEqual(youtube_fallback.extract_youtube_video_id("https://www.youtube.com/live/xyz987LMN01"), "xyz987LMN01")
        self.assertEqual(youtube_fallback.extract_youtube_video_id("https://music.youtube.com/watch?v=dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertIsNone(youtube_fallback.extract_youtube_video_id("https://example.com/watch?v=dQw4w9WgXcQ"))
        self.assertIsNone(youtube_fallback.extract_youtube_video_id("https://www.youtube.com/watch?v=short"))

    def test_invidious_stream_selection_preserves_vp9_tiebreaker(self) -> None:
        data = {
            "formatStreams": [
                {"url": "https://cdn.example/720.mp4", "qualityLabel": "720p", "fps": 30, "type": "video/mp4; codecs=\"avc1\""},
                {"url": "https://cdn.example/720.webm", "qualityLabel": "720p", "fps": 30, "type": "video/webm; codecs=\"vp9\""},
            ]
        }
        chosen = youtube_fallback._select_best_invidious_stream(data, max_height=720)
        self.assertEqual(chosen, ("https://cdn.example/720.webm", "muxed"))

        # Mayor resolución debe ganar sobre VP9 de menor resolución
        data_higher = {
            "formatStreams": [
                {"url": "https://cdn.example/720.webm", "qualityLabel": "720p", "fps": 30, "type": "video/webm; codecs=\"vp9\""},
                {"url": "https://cdn.example/1080.mp4", "qualityLabel": "1080p", "fps": 30, "type": "video/mp4; codecs=\"avc1\""},
            ]
        }
        chosen_hi = youtube_fallback._select_best_invidious_stream(data_higher, max_height=1080)
        self.assertEqual(chosen_hi, ("https://cdn.example/1080.mp4", "muxed"))

    def test_get_cobalt_api_urls_empty_by_default_and_filters_schemes(self) -> None:
        with patch.dict(os.environ, {"COBALT_API_URLS": ""}, clear=False):
            self.assertEqual(youtube_fallback.get_cobalt_api_urls(), [])
        with patch.dict(
            os.environ,
            {"COBALT_API_URLS": "https://cobalt.example.org, http://insecure.example.org, http://127.0.0.1:9000/"},
            clear=False,
        ):
            self.assertEqual(
                youtube_fallback.get_cobalt_api_urls(),
                ["https://cobalt.example.org", "http://127.0.0.1:9000"],
            )

    async def test_resolve_fallback_rejects_unsafe_stream_urls(self) -> None:
        def _strict_validator(u: str) -> str:
            if "169.254." in u or "127.0.0.1" in u:
                raise ValueError("SSRF bloqueado")
            return u

        with (
            patch.dict(os.environ, {"COBALT_API_URLS": "https://cobalt.example.org"}, clear=False),
            patch.object(youtube_fallback, "_request_cobalt_sync", return_value="http://169.254.169.254/latest/meta-data"),
            patch.object(youtube_fallback, "get_invidious_api_urls", return_value=["https://inv.example.org"]),
            patch.object(
                youtube_fallback,
                "_request_invidious_video_sync",
                return_value={"formatStreams": [{"url": "https://video.example.org/ok.webm", "qualityLabel": "720p", "type": "video/webm"}]},
            ),
        ):
            res = await youtube_fallback.resolve_youtube_fallback_stream(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                max_height=720,
                validate_url_fn=_strict_validator,
            )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res[0], "https://video.example.org/ok.webm")
        self.assertEqual(res[1], "invidious:inv.example.org")

    def test_detect_js_runtime_and_bgutil_pot_args(self) -> None:
        with patch.object(ffmpeg_bootstrap.shutil, "which", side_effect=lambda n: "/usr/bin/deno" if n == "deno" else None):
            self.assertEqual(ffmpeg_bootstrap.detect_js_runtime(), ("deno", "/usr/bin/deno"))

        with patch.dict(os.environ, {"YTDLP_POT_SERVER_URL": "http://127.0.0.1:4416/"}, clear=False):
            self.assertEqual(
                ffmpeg_bootstrap.detect_bgutil_pot_args(),
                ["--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"],
            )

        with patch.dict(os.environ, {"YTDLP_POT_SERVER_URL": "http://127.0.0.1:4416?token=secret"}, clear=False):
            with patch.object(ffmpeg_bootstrap, "_has_bgutil_pot_plugin", return_value=False):
                self.assertEqual(ffmpeg_bootstrap.detect_bgutil_pot_args(), [])

    def test_youtube_cookie_lookup_honors_configured_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            custom_data = Path(td) / "private_data"
            custom_data.mkdir()
            cookie_file = custom_data / "youtube_cookies.txt"
            cookie_file.write_text("# Netscape HTTP Cookie File\\n", encoding="utf-8")

            # /setytcookies guarda bajo DATA_DIR; el uploader debe leer esa misma ruta.
            with patch.dict(os.environ, {"DATA_DIR": str(custom_data)}, clear=True):
                found = uploader._find_youtube_cookies_file(Path(td) / "bin")

            self.assertEqual(found, cookie_file.resolve())

    def test_maybe_update_ytdlp_cooldown_and_public_path_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            data_dir = root / "data"
            bin_dir.mkdir()
            fake_bin = bin_dir / "yt-dlp"
            fake_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

            fake_res = MagicMock(returncode=0, stdout="yt-dlp is up to date", stderr="")
            with (
                patch.object(ffmpeg_bootstrap, "_detect_ytdlp", return_value=str(fake_bin)),
                patch.object(ffmpeg_bootstrap.subprocess, "run", return_value=fake_res) as run_mock,
            ):
                ok1, _ = ffmpeg_bootstrap.maybe_update_ytdlp(bin_dir, data_dir=data_dir, cooldown_sec=86400)
                ok2, detail2 = ffmpeg_bootstrap.maybe_update_ytdlp(bin_dir, data_dir=data_dir, cooldown_sec=86400)
            self.assertTrue(ok1)
            self.assertFalse(ok2)
            self.assertIn("cooldown", detail2)
            self.assertEqual(run_mock.call_count, 1)
            self.assertTrue((data_dir / "ytdlp_update_state.json").is_file())

            # Nunca debe guardar marcadores dentro de public/ o assets/
            pub_dir = root / "public"
            self.assertIsNone(ffmpeg_bootstrap._ytdlp_update_marker_path(bin_dir, data_dir=pub_dir))
            assets_dir = root / "assets"
            self.assertIsNone(ffmpeg_bootstrap._ytdlp_update_marker_path(bin_dir, data_dir=assets_dir))

    async def test_probe_url_info_rotates_youtube_clients_and_uses_invidious_fallback(self) -> None:
        seen_clients: list[str | None] = []

        async def _fake_probe(*_a, **kw):
            seen_clients.append(kw.get("youtube_player_client"))
            return 1, None, "ERROR: [youtube] dQw4w9WgXcQ: Sign in to confirm you're not a bot."

        fake_inv_info = {
            "id": "dQw4w9WgXcQ",
            "title": "Demo Fallback Video",
            "duration": 120,
            "extractor_key": "YoutubeInvidiousFallback",
            "formats": [{"format_id": "22", "ext": "mp4", "height": 720, "vcodec": "avc1", "acodec": "mp4a"}],
            "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        }
        with tempfile.TemporaryDirectory() as td:
            with (
                patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                patch.object(uploader, "ensure_curl_cffi", return_value=False),
                patch.object(uploader, "_head_direct_url", AsyncMock(return_value=(False, 0, ""))),
                patch.object(uploader, "_find_youtube_cookies_file", return_value=None),
                patch.object(uploader, "_run_ytdlp_json_probe", side_effect=_fake_probe),
                patch.object(uploader, "maybe_update_ytdlp", return_value=(False, "cooldown")),
                patch.object(uploader, "probe_youtube_fallback_info", AsyncMock(return_value=fake_inv_info)),
            ):
                res = await uploader.probe_url_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ", Path(td))

        self.assertEqual(res.title, "Demo Fallback Video")
        self.assertEqual(seen_clients[0], None)
        self.assertEqual(seen_clients[1:], list(uploader._YOUTUBE_FALLBACK_CLIENTS))
        self.assertIn("android_vr", uploader._YOUTUBE_FALLBACK_CLIENTS)
        self.assertIn("tv", uploader._YOUTUBE_FALLBACK_CLIENTS)

    async def test_download_from_url_youtube_bot_check_compares_cookie_modes(self) -> None:
        seen_cookie_modes: list[bool] = []

        async def _fake_dl(*_a, **kw):
            has_cookies = kw.get("cookies_file") is not None
            seen_cookie_modes.append(has_cookies)
            if not has_cookies:
                out = Path(td) / "without_cookies.webm"
                out.write_bytes(b"video-bytes")
                return 0, out, "ok"
            return 1, None, "ERROR: Sign in to confirm you're not a bot"

        with tempfile.TemporaryDirectory() as td:
            cookie_path = Path(td) / "youtube_cookies.txt"
            cookie_path.write_text("# mocked cookie file\\n", encoding="utf-8")
            with (
                patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                patch.object(uploader, "ensure_curl_cffi", return_value=False),
                patch.object(uploader, "_head_direct_url", AsyncMock(return_value=(False, 0, ""))),
                patch.object(uploader, "_find_youtube_cookies_file", return_value=cookie_path),
                patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_dl),
                patch.object(uploader, "maybe_update_ytdlp", return_value=(True, "updated")) as upd_mock,
                patch.object(
                    uploader,
                    "resolve_youtube_fallback_stream",
                    AsyncMock(return_value=None),
                ) as fallback_mock,
                patch.object(uploader, "sniff_web_media", AsyncMock()) as sniff_mock,
            ):
                out_file = await uploader.download_from_url(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    Path(td),
                    Path(td) / "bin",
                    asyncio.Event(),
                )
            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.suffix, ".webm")
            self.assertTrue(seen_cookie_modes[0])
            self.assertIn(False, seen_cookie_modes)
            upd_mock.assert_not_called()
            fallback_mock.assert_not_awaited()
            sniff_mock.assert_not_awaited()

    async def test_run_ytdlp_download_attaches_js_runtime_and_preserves_vp9(self) -> None:
        captured: list[str] = []

        class _FakeStdout:
            async def readline(self) -> bytes:
                return b""

        class _FakeProc:
            stdout = _FakeStdout()
            returncode = 0

            async def wait(self) -> int:
                return 0

        async def _fake_exec(*cmd, **_kw):
            captured.extend(str(c) for c in cmd)
            out_idx = captured.index("-o") + 1
            (Path(captured[out_idx]).parent / "clip.webm").write_bytes(b"ok")
            return _FakeProc()

        with tempfile.TemporaryDirectory() as td:
            with (
                patch.object(uploader, "detect_js_runtime", return_value=("deno", "/usr/bin/deno")),
                patch.object(uploader, "detect_bgutil_pot_args", return_value=["--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"]),
                patch.object(uploader.asyncio, "create_subprocess_exec", side_effect=_fake_exec),
            ):
                rc, f_out, _ = await uploader._run_ytdlp_download(
                    "yt-dlp",
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    Path(td),
                    asyncio.Event(),
                    1080,
                    {},
                )
        self.assertEqual(rc, 0)
        self.assertIsNotNone(f_out)
        self.assertIn("--js-runtimes", captured)
        self.assertIn("deno:/usr/bin/deno", captured)
        self.assertIn("youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416", captured)
        self.assertIn("res,fps,vcodec:vp9", captured)

    def test_error_dossier_and_message_classification_without_secrets(self) -> None:
        self.assertEqual(youtube_fallback.classify_youtube_error("Sign in to confirm you're not a bot"), "sign_in_challenge")
        self.assertEqual(youtube_fallback.classify_youtube_error("HTTP Error 429: Too Many Requests"), "ip_or_rate_limited")
        challenge_msg = youtube_fallback.format_youtube_blocked_message("Sign in to confirm you're not a bot")
        self.assertIn("no demuestra por sí solo que la IP esté bloqueada", challenge_msg)
        self.assertEqual(youtube_fallback.classify_youtube_error("Missing a PO Token for client"), "po_token_required")
        self.assertEqual(youtube_fallback.classify_youtube_error("nsig extraction failed"), "outdated_ytdlp")
        no_formats_error = "No video formats found!; please report this issue on https://github.com/yt-dlp/yt-dlp/issues"
        self.assertEqual(youtube_fallback.classify_youtube_error(no_formats_error), "no_formats")
        self.assertTrue(uploader._is_youtube_bot_check_error(no_formats_error))
        self.assertEqual(youtube_fallback.classify_youtube_error("Provided cookies are no longer valid"), "cookies_expired")

        msg = youtube_fallback.format_youtube_blocked_message(
            "ERROR: https://example.com/v?token=SUPERSECRET123 not a bot"
        )
        self.assertIn("YouTube no permitió completar la descarga", msg)
        self.assertNotIn("SUPERSECRET123", msg)
        self.assertNotIn("data/youtube_cookies.txt", msg)

        self.assertIn("PO Token", error_dossier.classify_error_cause("Missing a PO Token"))
        self.assertIn("yt-dlp", error_dossier.classify_error_cause("nsig extraction failed"))
        self.assertIn("YouTube", error_dossier.classify_error_cause("Sign in to confirm you're not a bot"))
        self.assertIn("expiraron", error_dossier.classify_error_cause("cookies are no longer valid"))


if __name__ == "__main__":
    unittest.main()
