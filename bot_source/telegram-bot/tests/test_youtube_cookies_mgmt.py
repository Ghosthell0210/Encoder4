"""Pruebas de validación, almacenamiento seguro y respaldo sin cookies en YouTube."""

from __future__ import annotations

import asyncio
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import sys
import types

# Bootstrap de stubs de dependencias opcionales (hydrogram, aiohttp, etc.)
import tests.test_regression  # noqa: F401

for _opt_mod in ("aiosqlite", "psutil"):
    if _opt_mod not in sys.modules:
        try:
            __import__(_opt_mod)
        except ImportError:
            _stub = types.ModuleType(_opt_mod)
            if _opt_mod == "aiosqlite":
                _stub.Connection = object  # type: ignore[attr-defined]
            sys.modules[_opt_mod] = _stub

from core import module_auditor, uploader, youtube_fallback


def _make_cookie_line(
    domain: str,
    name: str,
    value: str,
    expiry: int,
    *,
    http_only: bool = False,
) -> str:
    prefix = "#HttpOnly_" if http_only else ""
    flag = "TRUE" if domain.startswith(".") else "FALSE"
    return f"{prefix}{domain}\t{flag}\t/\tTRUE\t{expiry}\t{name}\t{value}"


class TestYouTubeCookiesManagement(unittest.IsolatedAsyncioTestCase):
    def test_inspect_netscape_cookies_text_states_and_redaction(self) -> None:
        now = 1_700_000_000.0
        secret_sid = "SECRET_SID_VALUE_DO_NOT_LEAK_999"
        secret_login = "SECRET_LOGIN_INFO_VALUE_888"

        valid_txt = "\n".join(
            [
                "# Netscape HTTP Cookie File",
                _make_cookie_line(".youtube.com", "SID", secret_sid, int(now + 30 * 86400)),
                _make_cookie_line(".youtube.com", "LOGIN_INFO", secret_login, int(now + 30 * 86400), http_only=True),
                _make_cookie_line(".example.com", "OTHER", "ignored", int(now + 30 * 86400)),
            ]
        )
        rep = youtube_fallback.inspect_netscape_cookies_text(valid_txt, now_ts=now)
        self.assertTrue(rep["valid"])
        self.assertFalse(rep["is_expired"])
        self.assertFalse(rep["expiring_soon"])
        self.assertEqual(rep["total_youtube_cookies"], 2)
        self.assertEqual(rep["active_youtube_cookies"], 2)
        self.assertIn("SID", rep["present_auth_names"])
        self.assertIn("LOGIN_INFO", rep["present_auth_names"])
        self.assertNotIn(secret_sid, repr(rep))
        self.assertNotIn(secret_login, repr(rep))

        soon_txt = "\n".join(
            [
                "# Netscape HTTP Cookie File",
                _make_cookie_line(".youtube.com", "SID", secret_sid, int(now + 2 * 86400)),
            ]
        )
        rep_soon = youtube_fallback.inspect_netscape_cookies_text(soon_txt, now_ts=now)
        self.assertTrue(rep_soon["valid"])
        self.assertTrue(rep_soon["expiring_soon"])

        expired_txt = "\n".join(
            [
                "# Netscape HTTP Cookie File",
                _make_cookie_line(".youtube.com", "SID", secret_sid, int(now - 60)),
                _make_cookie_line(".youtube.com", "__Secure-1PSID", "EXP_VAL", int(now - 10), http_only=True),
            ]
        )
        rep_exp = youtube_fallback.inspect_netscape_cookies_text(expired_txt, now_ts=now)
        self.assertFalse(rep_exp["valid"])
        self.assertTrue(rep_exp["is_expired"])
        self.assertNotIn(secret_sid, repr(rep_exp))

        malformed = youtube_fallback.inspect_netscape_cookies_text("not a netscape file\nfoo=bar", now_ts=now)
        self.assertFalse(malformed["valid"])

        non_yt = youtube_fallback.inspect_netscape_cookies_text(
            _make_cookie_line(".example.org", "SID", "abc", int(now + 3600)),
            now_ts=now,
        )
        self.assertFalse(non_yt["valid"])
        self.assertIn("youtube.com", non_yt["error_reason"])

        no_auth = youtube_fallback.inspect_netscape_cookies_text(
            _make_cookie_line(".youtube.com", "PREF", "hl=es", int(now + 3600)),
            now_ts=now,
        )
        self.assertFalse(no_auth["valid"])
        self.assertFalse(no_auth["is_expired"])

    def test_save_atomic_permissions_public_block_and_preserve_existing(self) -> None:
        now = 1_700_000_000.0
        good_bytes = (
            "# Netscape HTTP Cookie File\n"
            + _make_cookie_line(".youtube.com", "SID", "GOOD_SID_1", int(now + 15 * 86400))
            + "\n"
        ).encode("utf-8")
        expired_bytes = (
            "# Netscape HTTP Cookie File\n"
            + _make_cookie_line(".youtube.com", "SID", "OLD_SID_2", int(now - 120))
            + "\n"
        ).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "data" / "youtube_cookies.txt"

            ok, _, _ = youtube_fallback.save_youtube_cookies_atomic(good_bytes, target, now_ts=now)
            self.assertTrue(ok)
            self.assertTrue(target.is_file())
            mode = stat.S_IMODE(target.stat().st_mode)
            self.assertEqual(mode, 0o600)

            # Subida expirada no debe sobrescribir las cookies válidas existentes
            ok_exp, _, rep_exp = youtube_fallback.save_youtube_cookies_atomic(expired_bytes, target, now_ts=now)
            self.assertFalse(ok_exp)
            self.assertTrue(rep_exp["is_expired"])
            self.assertIn("GOOD_SID_1", target.read_text(encoding="utf-8"))

            # Rechazar binarios y tamaño excesivo
            ok_bin, _, _ = youtube_fallback.save_youtube_cookies_atomic(b"abc\x00def", target, now_ts=now)
            self.assertFalse(ok_bin)
            ok_big, _, _ = youtube_fallback.save_youtube_cookies_atomic(good_bytes, target, max_bytes=16, now_ts=now)
            self.assertFalse(ok_big)

            # Rechazar rutas públicas
            pub_path = root / "public" / "youtube_cookies.txt"
            assets_path = root / "assets" / "youtube_cookies.txt"
            self.assertFalse(youtube_fallback.is_safe_cookie_storage_path(pub_path))
            self.assertFalse(youtube_fallback.is_safe_cookie_storage_path(assets_path))
            ok_pub, _, _ = youtube_fallback.save_youtube_cookies_atomic(good_bytes, pub_path, now_ts=now)
            self.assertFalse(ok_pub)
            self.assertFalse(pub_path.exists())

            with patch.dict(os.environ, {"YOUTUBE_COOKIES_FILE": str(pub_path)}, clear=False):
                resolved = youtube_fallback.resolve_youtube_cookies_path(root / "data")
                self.assertEqual(resolved, root / "data" / "youtube_cookies.txt")

            ok_rm, _ = youtube_fallback.clear_youtube_cookies_file(target)
            self.assertTrue(ok_rm)
            self.assertFalse(target.exists())

    def test_blocked_message_mentions_command_without_paths_or_tokens(self) -> None:
        expired_msg = youtube_fallback.format_youtube_blocked_message("Provided cookies are no longer valid")
        self.assertIn("/setytcookies", expired_msg)
        self.assertNotIn("data/youtube_cookies.txt", expired_msg)

        challenge_msg = youtube_fallback.format_youtube_blocked_message(
            "ERROR: https://example.com/v?token=TOPSECRET Sign in to confirm you're not a bot"
        )
        self.assertIn("no demuestra por sí solo que la IP esté bloqueada", challenge_msg)
        self.assertNotIn("/setytcookies", challenge_msg)
        self.assertNotIn("data/youtube_cookies.txt", challenge_msg)
        self.assertNotIn("TOPSECRET", challenge_msg)

        login_msg = youtube_fallback.format_youtube_blocked_message("Login required to view this video")
        self.assertIn("verificación de edad o cuenta", login_msg)
        self.assertNotIn("/setytcookies", login_msg)
        self.assertNotIn("data/youtube_cookies.txt", login_msg)

    async def test_probe_url_info_tries_cookies_first_then_clean_cookieless_retry(self) -> None:
        calls: list[tuple[str | None, Path | None]] = []

        async def _fake_probe(*_a, **kw):
            ck = kw.get("cookies_file")
            cli = kw.get("youtube_player_client")
            calls.append((cli, ck))
            if ck is not None:
                return 1, None, "ERROR: [youtube] dQw4w9WgXcQ: The provided YouTube account cookies are no longer valid."
            return 1, None, "ERROR: [youtube] dQw4w9WgXcQ: Sign in to confirm you're not a bot."

        with tempfile.TemporaryDirectory() as td:
            ck_path = Path(td) / "youtube_cookies.txt"
            ck_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            with (
                patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                patch.object(uploader, "ensure_curl_cffi", return_value=False),
                patch.object(uploader, "_head_direct_url", AsyncMock(return_value=(False, 0, ""))),
                patch.object(uploader, "_find_youtube_cookies_file", return_value=ck_path),
                patch.object(uploader, "_run_ytdlp_json_probe", side_effect=_fake_probe),
                patch.object(uploader, "maybe_update_ytdlp", return_value=(True, "updated")),
                patch.object(uploader, "probe_youtube_fallback_info", AsyncMock(return_value=None)),
            ):
                with self.assertRaises(RuntimeError):
                    await uploader.probe_url_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ", Path(td))

        # Primero intenta con cookies en cadena normal
        self.assertEqual(calls[0], (None, ck_path))
        self.assertTrue(all(ck == ck_path for _, ck in calls[: 1 + len(uploader._YOUTUBE_FALLBACK_CLIENTS)]))
        # Al detectar cookies expiradas: una pasada sin cookies y post-update TAMBIÉN sin cookies
        tail = calls[1 + len(uploader._YOUTUBE_FALLBACK_CLIENTS) :]
        self.assertEqual(tail, [("android_vr", None), ("android_vr", None)])

    async def test_download_from_url_tries_cookies_first_and_retries_cookieless_on_expired(self) -> None:
        calls: list[tuple[str | None, Path | None]] = []

        async def _fake_dl(*_a, **kw):
            ck = kw.get("cookies_file")
            cli = kw.get("youtube_player_client")
            calls.append((cli, ck))
            if ck is not None:
                return 1, None, "ERROR: The provided YouTube account cookies are no longer valid."
            return 1, None, "ERROR: Sign in to confirm you're not a bot."

        async def _fake_stream(_url, out_path, *_a, **_kw):
            out_path.write_bytes(b"ok")
            return out_path

        with tempfile.TemporaryDirectory() as td:
            ck_path = Path(td) / "youtube_cookies.txt"
            ck_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            with (
                patch.object(uploader, "ensure_ytdlp", return_value="yt-dlp"),
                patch.object(uploader, "ensure_curl_cffi", return_value=False),
                patch.object(uploader, "_head_direct_url", AsyncMock(return_value=(False, 0, ""))),
                patch.object(uploader, "_find_youtube_cookies_file", return_value=ck_path),
                patch.object(uploader, "_run_ytdlp_download", side_effect=_fake_dl),
                patch.object(uploader, "maybe_update_ytdlp", return_value=(True, "updated")),
                patch.object(
                    uploader,
                    "resolve_youtube_fallback_stream",
                    AsyncMock(return_value=("https://cdn.example/v.webm", "invidious:inv.example", {})),
                ),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream),
                patch.object(uploader, "sniff_web_media", AsyncMock()),
            ):
                out_f = await uploader.download_from_url(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    Path(td),
                    Path(td) / "bin",
                    asyncio.Event(),
                )
            self.assertTrue(out_f.is_file())

        self.assertEqual(calls[0], (None, ck_path))
        tail = calls[1 + len(uploader._YOUTUBE_FALLBACK_CLIENTS) :]
        # Comparación controlada sin cookies usa cliente por defecto (None);
        # el reintento post-update usa android_vr sin cookies expiradas.
        self.assertEqual(tail, [(None, None), ("android_vr", None)])

    def test_doctor_report_includes_youtube_cookies_status_redacted(self) -> None:
        doc = {
            "python": "3.11.9",
            "tmpdir": "/home/container/tmp",
            "tmp_outside_ram": True,
            "disk_writable": True,
            "ffmpeg": True,
            "ytdlp": True,
            "sevenzip": True,
            "tgcrypto": True,
            "curl_cffi": True,
            "mega_crypto": True,
            "playwright_pkg": True,
            "chromium_exe": "/opt/chrome",
            "missing_so": [],
            "yt_cookies": {
                "path_safe": True,
                "exists": True,
                "valid": True,
                "is_expired": False,
                "expiring_soon": True,
                "earliest_expiry_ts": int(__import__("time").time() + 3 * 86400),
            },
        }
        txt = module_auditor.format_doctor_report(doc)
        self.assertIn("YouTube Cookies", txt)
        self.assertIn("expiran pronto", txt)


if __name__ == "__main__":
    unittest.main()
