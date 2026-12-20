"""Tests para release_notes.json en español, /musica + /letra (LRCLIB) y /social (TikWM)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from core import git_updater
from core.music_tools import (
    MusicTrack,
    build_ffmpeg_audio_args,
    clean_track_title_and_artist,
    is_music_platform_url,
    is_spotify_url,
    parse_lrclib_entry,
    parse_spotify_oembed_payload,
    parse_ytdlp_music_entries,
    pick_best_lrclib_result,
    sanitize_audio_filename,
)
from core.self_healer import SelfHealingSupervisor
from core.social_downloader import (
    MAX_GALLERY_ITEMS,
    identify_social_platform,
    is_social_url,
    parse_tikwm_response,
    sanitize_social_filename,
)
from core.ui_helpers import format_help_card
from handlers.music_handlers import (
    build_lyrics_keyboard,
    build_music_search_keyboard,
    build_music_track_keyboard,
)
from handlers.social_handlers import build_social_keyboard


def _assert_all_callbacks_fit(markup) -> None:
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.callback_data is not None:
                assert len(btn.callback_data.encode("utf-8")) <= 64, (
                    f"callback_data excede 64 bytes: {btn.callback_data!r}"
                )


class TestBundledSpanishReleaseNotes(unittest.TestCase):
    def test_repo_release_notes_json_is_valid_spanish(self) -> None:
        note = git_updater.load_bundled_release_notes(BOT_ROOT)
        self.assertIsNotNone(note)
        assert note is not None
        self.assertTrue(note["release_id"])
        self.assertTrue(note["novedades"] or note["mejoras"] or note["correcciones"] or note["eliminaciones"])
        msg = git_updater.format_bundled_release_announcement(note)
        self.assertIn("🚀 Actualización del bot", msg)
        if note["novedades"]:
            self.assertIn("✨ Novedades", msg)
        if note["mejoras"]:
            self.assertIn("⚡ Mejoras", msg)
        if note["correcciones"]:
            self.assertIn("🛠 Correcciones", msg)
        if note["eliminaciones"]:
            self.assertIn("🗑 Eliminaciones", msg)
        self.assertIn(f'📦 Versión: "{note["release_id"]}"', msg)
        self.assertIn("🟢 Bot actualizado y operativo.", msg)
        self.assertNotIn(".py", msg)
        self.assertNotIn("improve file extraction", msg.lower())

    def test_format_update_strips_version_meta_and_english_commit(self) -> None:
        bad_summary = (
            "• 📌 Versión `f65aa40` · 14 archivo(s) (gamezfull.py, gofile_browser.py, host_extractors.py +11)\n"
            "• 🔧 improve file extraction, caching, and host parsing\n"
        )
        msg = git_updater.format_update_channel_announcement(bad_summary)
        self.assertNotIn("gamezfull.py", msg)
        self.assertNotIn("gofile_browser.py", msg)
        self.assertNotIn("archivo(s)", msg)
        self.assertNotIn("improve file extraction", msg.lower())
        self.assertIn('📦 Versión: "f65aa40"', msg)
        self.assertIn("📁 Cambios: 14 archivos modificados.", msg)
        self.assertIn("🟢 Bot actualizado y operativo.", msg)

    def test_preformatted_announcement_passes_through_unchanged(self) -> None:
        prebuilt = (
            "🚀 Actualización del bot\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "✨ Novedades\n"
            "• Nuevo comando /musica\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            '📦 Versión: "2026.12.20-1"\n\n'
            "🟢 Bot actualizado y operativo."
        )
        self.assertEqual(git_updater.format_update_channel_announcement(prebuilt), prebuilt)


class TestSelfHealerBundledReleaseAnnouncement(unittest.IsolatedAsyncioTestCase):
    async def test_announces_bundled_release_once_per_release_id(self) -> None:
        sent_messages: list[tuple[int, str]] = []

        class _FakeDB:
            def __init__(self) -> None:
                self.settings = {
                    "pending_post_update_audit": "",
                    "pending_update_channel_notice": "",
                    "last_announced_git_sha": "abc123",
                    "last_announced_release_id": "",
                }

            async def get_setting(self, key: str, default: str = "") -> str:
                return self.settings.get(key, default)

            async def set_setting(self, key: str, val: str) -> None:
                self.settings[key] = val

            async def get_effective_output_channel(self, *_args):
                return (-100999888777, "Canal Oficial")

        with tempfile.TemporaryDirectory() as tmp:
            rn_path = Path(tmp) / "release_notes.json"
            rn_path.write_text(
                json.dumps(
                    {
                        "latest": {
                            "release_id": "2026.12.20-test",
                            "novedades": ["Se agregó /musica con carátula y letras."],
                            "mejoras": ["Avisos de actualización más claros en español."],
                            "correcciones": ["Arreglada la descarga de Gamezfull."],
                            "eliminaciones": [],
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            cfg = SimpleNamespace(data_dir=Path(tmp), base_dir=Path(tmp), owner_id=42)
            db = _FakeDB()
            sup = SelfHealingSupervisor(
                client=SimpleNamespace(),
                config=cfg,
                db=db,
                queue_mgr=SimpleNamespace(),
                direct_store=SimpleNamespace(),
                user_session=SimpleNamespace(),
            )
            auditor = SimpleNamespace(
                run_full_audit=AsyncMock(
                    return_value=SimpleNamespace(overall_ok=True, ok_count=4, warn_count=0, results=[])
                )
            )

            async def fake_send(_cli, chat_id, text, **_kw):
                sent_messages.append((int(chat_id), text))

            with (
                patch("core.self_healer.asyncio.sleep", AsyncMock()),
                patch("core.self_healer.safe_send_message", side_effect=fake_send),
                patch("core.git_updater.get_current_git_sha", AsyncMock(return_value="abc123")),
                patch("core.module_auditor.format_audit_report", return_value="AUDIT OK"),
            ):
                # Primer arranque con nuevo release_id -> publica una vez.
                await sup.handle_startup_notices(auditor)
                # Segundo arranque con mismo release_id -> NO repite el anuncio.
                await sup.handle_startup_notices(auditor)

        channel_msgs = [t for cid, t in sent_messages if cid == -100999888777]
        self.assertEqual(len(channel_msgs), 1)
        self.assertIn("Se agregó /musica con carátula y letras.", channel_msgs[0])
        self.assertIn("Arreglada la descarga de Gamezfull.", channel_msgs[0])
        self.assertEqual(db.settings["last_announced_release_id"], "2026.12.20-test")


class TestMusicTools(unittest.TestCase):
    def test_platform_detection(self) -> None:
        self.assertTrue(is_spotify_url("https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"))
        self.assertTrue(is_music_platform_url("https://soundcloud.com/artist/track"))
        self.assertTrue(is_music_platform_url("https://music.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertFalse(is_music_platform_url("https://example.com/video.mp4"))

    def test_clean_title_and_artist(self) -> None:
        t, a = clean_track_title_and_artist("Daft Punk - Instant Crush (Official Video)", "DaftPunkVEVO")
        self.assertEqual(a, "Daft Punk")
        self.assertEqual(t, "Instant Crush")

    def test_spotify_oembed_and_og_parsing(self) -> None:
        title, artist, thumb = parse_spotify_oembed_payload(
            {"title": "De Música Ligera", "thumbnail_url": "https://i.scdn.co/image/abc"},
            '<meta property="og:description" content="Soda Stereo · Canción · 1990" />',
        )
        self.assertEqual(title, "De Música Ligera")
        self.assertEqual(artist, "Soda Stereo")
        self.assertEqual(thumb, "https://i.scdn.co/image/abc")

    def test_parse_ytdlp_music_entries(self) -> None:
        stdout = "\n".join(
            [
                json.dumps(
                    {
                        "id": "abc123def45",
                        "title": "Soda Stereo - Persiana Americana (Audio Oficial)",
                        "uploader": "SodaStereoVEVO",
                        "duration": 292,
                        "url": "https://www.youtube.com/watch?v=abc123def45",
                    }
                )
            ]
        )
        tracks = parse_ytdlp_music_entries(stdout)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0].artist, "Soda Stereo")
        self.assertEqual(tracks[0].title, "Persiana Americana")
        self.assertEqual(tracks[0].duration_text, "4:52")

    def test_lrclib_parsing_and_best_match(self) -> None:
        best = pick_best_lrclib_result(
            [
                {
                    "trackName": "Song",
                    "artistName": "Other",
                    "duration": 300,
                    "plainLyrics": "wrong",
                },
                {
                    "trackName": "Song",
                    "artistName": "Exact Artist",
                    "duration": 200,
                    "syncedLyrics": "[00:01.00] Hello world\n[00:04.00] Second line",
                },
            ],
            duration_sec=201,
            artist_hint="Exact Artist",
        )
        self.assertIsNotNone(best)
        assert best is not None
        self.assertEqual(best.artist_name, "Exact Artist")
        self.assertIn("Hello world", best.plain_lyrics)
        self.assertTrue(best.synced_lyrics.startswith("[00:01.00]"))

    def test_ffmpeg_audio_args_and_filenames(self) -> None:
        args = build_ffmpeg_audio_args(
            Path("in.webm"),
            Path("out.mp3"),
            "mp3",
            cover_path=Path("cover.jpg"),
            title="Test",
            artist="Artist",
        )
        self.assertIn("libmp3lame", args)
        self.assertIn("320k", args)
        self.assertIn("attached_pic", args)
        self.assertEqual(sanitize_audio_filename('A/B: "C"', "Art", "mp3"), "Art - A B C.mp3")

    def test_music_keyboards_callback_limits(self) -> None:
        tr = MusicTrack("id1", "Título Largo", "Artista", 180, "https://www.youtube.com/watch?v=abcdefghijk")
        _assert_all_callbacks_fit(build_music_search_keyboard("abcd1234", [tr] * 7, page=0))
        _assert_all_callbacks_fit(build_music_track_keyboard("abcd1234"))
        _assert_all_callbacks_fit(build_lyrics_keyboard("abcd1234", True))


class TestSocialDownloader(unittest.TestCase):
    def test_identify_social_platforms(self) -> None:
        self.assertEqual(identify_social_platform("https://www.tiktok.com/@user/video/123"), "tiktok")
        self.assertEqual(identify_social_platform("https://vm.tiktok.com/ZM1234/"), "tiktok")
        self.assertEqual(identify_social_platform("https://www.instagram.com/reel/abc/"), "instagram")
        self.assertEqual(identify_social_platform("https://x.com/user/status/999"), "twitter")
        self.assertEqual(identify_social_platform("https://fb.watch/abc123/"), "facebook")
        self.assertEqual(identify_social_platform("https://pin.it/123abc"), "pinterest")
        self.assertEqual(identify_social_platform("https://www.reddit.com/r/videos/comments/abc/"), "reddit")
        self.assertFalse(is_social_url("https://example.com/file.zip"))

    def test_parse_tikwm_hd_no_watermark(self) -> None:
        res = parse_tikwm_response(
            {
                "code": 0,
                "data": {
                    "title": "Clip viral",
                    "duration": 18,
                    "play": "/video/nowm.mp4",
                    "hdplay": "https://cdn.example/hd_nowm.mp4",
                    "wmplay": "https://cdn.example/WATERMARK.mp4",
                    "music": "/music/sound.mp3",
                    "origin_cover": "https://cdn.example/cover.jpg",
                    "author": {"unique_id": "creador"},
                },
            },
            "https://www.tiktok.com/@creador/video/123",
        )
        self.assertEqual(res.best_video_url, "https://cdn.example/hd_nowm.mp4")
        self.assertEqual(res.video_url, "https://www.tikwm.com/video/nowm.mp4")
        self.assertEqual(res.audio_url, "https://www.tikwm.com/music/sound.mp3")
        self.assertEqual(res.author, "@creador")
        self.assertNotIn("WATERMARK", res.best_video_url)

    def test_parse_tikwm_gallery_capped_at_ten(self) -> None:
        res = parse_tikwm_response(
            {
                "code": 0,
                "data": {
                    "title": "Carrusel",
                    "images": [f"https://cdn.example/i{i}.jpg" for i in range(15)],
                    "music": "https://cdn.example/m.mp3",
                },
            },
            "https://www.tiktok.com/@u/photo/1",
        )
        self.assertEqual(len(res.images), MAX_GALLERY_ITEMS)
        self.assertFalse(res.has_video)
        self.assertTrue(res.has_gallery)
        _assert_all_callbacks_fit(build_social_keyboard("abcd1234", res))

    def test_help_mentions_new_commands(self) -> None:
        txt = format_help_card("search")
        self.assertIn("/musica", txt)
        self.assertIn("/letra", txt)
        self.assertIn("/social", txt)
        self.assertEqual(sanitize_social_filename("Mi:Video?", "tiktok", "mp4"), "Mi Video.mp4")

    def test_user_handlers_excludes_new_commands_from_on_text_message(self) -> None:
        src = (BOT_ROOT / "handlers" / "user_handlers.py").read_text(encoding="utf-8")
        for cmd in ('"musica"', '"music"', '"letra"', '"lyrics"', '"social"', '"pack"', '"zip"', '"rar"', '"7z"'):
            self.assertIn(cmd, src)


class TestSyncBootstrapRegression(unittest.IsolatedAsyncioTestCase):
    async def test_music_and_social_run_sync_ensure_ytdlp_without_await_error(self) -> None:
        from core import music_tools, social_downloader

        class _FakeProc:
            returncode = 0

            async def communicate(self):
                return (b"", b"")

        mock_exec = AsyncMock(return_value=_FakeProc())
        with (
            patch.object(music_tools, "ensure_ytdlp", return_value="/usr/local/bin/python -m yt_dlp"),
            patch.object(social_downloader, "ensure_ytdlp", return_value="/usr/local/bin/python -m yt_dlp"),
            patch("asyncio.create_subprocess_exec", mock_exec),
        ):
            rc1, _, _ = await music_tools._run_ytdlp_cmd(["--version"], Path("."))
            rc2, _, _ = await social_downloader._run_ytdlp_social(["--version"], Path("."))
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(len(mock_exec.call_args_list), 2)
        self.assertEqual(list(mock_exec.call_args_list[0].args[:3]), ["/usr/local/bin/python", "-m", "yt_dlp"])
        self.assertEqual(list(mock_exec.call_args_list[1].args[:3]), ["/usr/local/bin/python", "-m", "yt_dlp"])

    async def test_social_song_detection_metadata_shazam_and_flac_keyboard(self) -> None:
        from core.social_downloader import (
            SocialMediaResult,
            _clean_detected_song_meta,
            identify_song_in_social_media,
            parse_shazam_response,
        )

        # Ignorar etiquetas genéricas de audio original.
        self.assertEqual(_clean_detected_song_meta("Audio original - user", "user"), ("", ""))
        self.assertEqual(_clean_detected_song_meta("Original Sound", "x"), ("", ""))
        self.assertEqual(_clean_detected_song_meta("In the End", "Linkin Park"), ("In the End", "Linkin Park"))

        # Parseo de respuesta ShazamIO.
        parsed = parse_shazam_response(
            {
                "track": {
                    "title": "Numb",
                    "subtitle": "Linkin Park",
                    "images": {"coverarthq": "https://cdn.example/numb.jpg"},
                    "sections": [{"metadata": [{"title": "Album", "text": "Meteora"}]}],
                }
            }
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["title"], "Numb")
        self.assertEqual(parsed["artist"], "Linkin Park")
        self.assertEqual(parsed["album"], "Meteora")
        self.assertEqual(parsed["source"], "shazam")

        # Si el video de Facebook/Instagram ya trae metadatos, no necesita descargar audio.
        fb_item = SocialMediaResult(
            platform="facebook",
            url="https://www.facebook.com/reel/123",
            title="Reel demo",
            video_url="https://cdn.example/v.mp4",
            track_name="In the End",
            track_artist="Linkin Park",
        )
        detected = await identify_song_in_social_media(fb_item, Path("."))
        self.assertIsNotNone(detected)
        assert detected is not None
        self.assertEqual(detected["source"], "metadata")
        self.assertEqual(detected["title"], "In the End")

        # Teclado de /social incluye FLAC y Buscar canción del video (<= 64 bytes UTF-8).
        kb = build_social_keyboard("abcd1234", fb_item)
        labels = [btn.text for row in kb.inline_keyboard for btn in row]
        self.assertIn("💿 Audio FLAC", labels)
        self.assertIn("🎶 Buscar canción del video", labels)
        _assert_all_callbacks_fit(kb)

        # Teclado de /musica incluye Guardar FLAC /ls.
        mkb = build_music_track_keyboard("abcd1234")
        mlabels = [btn.text for row in mkb.inline_keyboard for btn in row]
        self.assertIn("💿 FLAC", mlabels)
        self.assertIn("💾 Guardar FLAC /ls", mlabels)
        _assert_all_callbacks_fit(mkb)


if __name__ == "__main__":
    unittest.main()
