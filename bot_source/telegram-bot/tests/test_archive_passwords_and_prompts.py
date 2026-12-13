from __future__ import annotations

import asyncio
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs as _ensure_reg_stubs  # noqa: E402

_ensure_reg_stubs()
if "aiosqlite" not in sys.modules:
    try:
        import aiosqlite  # type: ignore  # noqa: F401
    except ImportError:
        aio_sq = types.ModuleType("aiosqlite")
        aio_sq.Connection = object  # type: ignore[attr-defined]
        sys.modules["aiosqlite"] = aio_sq

h_types = sys.modules.get("hydrogram.types")
if h_types is not None:
    for t_name in ("Message", "CallbackQuery", "InlineKeyboardButton", "InlineKeyboardMarkup"):
        if not hasattr(h_types, t_name):
            setattr(h_types, t_name, object)
h_err = sys.modules.get("hydrogram.errors")
if h_err is not None:
    for err_cls in (
        "PasswordHashInvalid",
        "PhoneCodeExpired",
        "PhoneCodeInvalid",
        "PhoneNumberInvalid",
        "SessionPasswordNeeded",
        "BadRequest",
        "FloodWait",
    ):
        if not hasattr(h_err, err_cls):
            setattr(h_err, err_cls, type(err_cls, (Exception,), {}))
if "hydrogram.file_id" not in sys.modules:
    m_fid = types.ModuleType("hydrogram.file_id")
    m_fid.FileId = object  # type: ignore[attr-defined]
    m_fid.FileType = object  # type: ignore[attr-defined]
    sys.modules["hydrogram.file_id"] = m_fid

from config import BotConfig  # noqa: E402
from core import archive_tools, compucalitv, uploader  # noqa: E402
from core.compucalitv import CompucaliDownloadSource, CompucaliPost  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from core.host_extractors import ExtractedHostLink  # noqa: E402
from core.queue_manager import CompressionJob, QueueManager  # noqa: E402


class ArchivePasswordsAndPromptsTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_archive_passwords_from_text_handles_html_and_ignores_noise(self) -> None:
        html_sample = """
        <div class="info">
            <p><strong>Contraseña:</strong> <code>ajinClave2025</code> (usar WinRAR 5)</p>
            <p>Pass: <b>www.compucalitv.pro</b></p>
            <p>Otro archivo: sin contraseña</p>
            <a href="https://example.com/file.rar">Descargar</a>
        </div>
        """
        found = compucalitv.extract_archive_passwords_from_text(html_sample)
        self.assertIn("ajinClave2025", found)
        self.assertIn("www.compucalitv.pro", found)
        self.assertFalse(any(p.startswith("http") for p in found))
        self.assertFalse(any("sin" in p.lower() for p in found))

    async def test_fetch_compucalitv_post_populates_passwords_from_api(self) -> None:
        async def _fake_api(path: str, params: dict, **_kw):
            if path == "/single":
                return {
                    "error": False,
                    "data": {
                        "_id": 910,
                        "title": "Ajin: Demi-Human (2017)",
                        "slug": "ajin-demi-human-2017",
                        "type": "movies",
                        "overview": "Película anime.\nContraseña: superClaveAjin",
                    },
                }
            if path == "/player":
                return {"error": False, "data": []}
            if path == "/downloads":
                return {
                    "error": False,
                    "data": [
                        {
                            "url": "https://www.mediafire.com/file/abc123/Ajin.rar/file",
                            "provider": "mediafire",
                            "quality": "1080p",
                            "note": "Pass: notaDownload99",
                        }
                    ],
                }
            return {"error": True}

        compucalitv._POST_CACHE.clear()
        with patch.object(compucalitv, "_fetch_api_json", side_effect=_fake_api):
            post = await compucalitv.fetch_compucalitv_post(
                "https://compucalitv.tv/peliculas/ajin-demi-human-2017",
                force_refresh=True,
            )
        self.assertIsNotNone(post)
        assert post is not None
        self.assertIn("superClaveAjin", post.passwords)
        self.assertIn("notaDownload99", post.passwords)

    async def test_probe_archive_status_classifies_corrupt_html_missing_and_encrypted_zip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_d = root / "bin"
            bin_d.mkdir()

            bad_rar = root / "broken.rar"
            bad_rar.write_bytes(b"not-a-rar-header-at-all")
            res_corrupt = await archive_tools.probe_archive_status(bad_rar, bin_d)
            self.assertEqual(res_corrupt.status, "corrupt")

            html_rar = root / "fake.rar"
            html_rar.write_bytes(b"<!DOCTYPE html><html><body>404</body></html>")
            res_html = await archive_tools.probe_archive_status(html_rar, bin_d)
            self.assertEqual(res_html.status, "html")

            part2 = root / "movie.part2.rar"
            part2.write_bytes(b"Rar!\x1a\x07\x01\x00part2data")
            res_vol = await archive_tools.probe_archive_status(part2, bin_d)
            self.assertEqual(res_vol.status, "missing_volume")

            bad_zip = root / "broken.zip"
            bad_zip.write_bytes(b"PK\x03\x04brokenzipbytes")
            res_bzip = await archive_tools.probe_archive_status(bad_zip, bin_d)
            self.assertEqual(res_bzip.status, "corrupt")

            enc_zip = root / "locked.zip"
            with zipfile.ZipFile(enc_zip, "w") as zf:
                zf.writestr("movie.txt", b"hello")
            raw = bytearray(enc_zip.read_bytes())
            # Bit 0 de flags en local file header y central directory simulando ZIP cifrado
            raw[6] |= 0x01
            cd_idx = raw.index(b"PK\x01\x02")
            raw[cd_idx + 8] |= 0x01
            enc_zip.write_bytes(bytes(raw))
            res_enc = await archive_tools.probe_archive_status(enc_zip, bin_d)
            self.assertEqual(res_enc.status, "needs_password")
            self.assertTrue(res_enc.is_encrypted)

    async def test_ccv_archive_uses_scraped_page_password_without_prompting(self) -> None:
        post = CompucaliPost(
            post_id=701,
            title="Ajin: Demi-Human (2017)",
            original_title="Ajin",
            slug="ajin",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/ajin",
            downloads=[
                CompucaliDownloadSource(
                    url="https://www.mediafire.com/file/xyz/gHuFWSidSSDQAjinlno17lcue1.rar/file",
                    provider="mediafire",
                    quality="1080p",
                    height=1080,
                )
            ],
        )
        tried_pwds: list[str | None] = []
        prompt_calls = 0

        async def _fake_resolve(_u: str):
            return ExtractedHostLink(
                host="mediafire",
                direct_url="https://dl.mediafire.com/gHuFWSidSSDQAjinlno17lcue1.rar",
                filename="gHuFWSidSSDQAjinlno17lcue1.rar",
                size_bytes=2048,
            )

        async def _fake_stream(_u, out_p, *_args, **_kw):
            out_p = Path(out_p)
            out_p.write_bytes(b"Rar!\x1a\x07\x01\x00encrypted")
            return out_p

        async def _fake_extract(_arc, ext_dir, _bin, password=None):
            tried_pwds.append(password)
            if password == "clavePagina2025":
                vid = Path(ext_dir) / "Ajin_1080p.mp4"
                vid.write_bytes(b"\x00\x00\x00\x18ftypmp42")
                return [vid]
            if password is None:
                raise RuntimeError("El archivo exige contraseña y no se proporcionó ninguna.")
            raise RuntimeError("La contraseña proporcionada es incorrecta o el archivo está dañado.")

        async def _fake_prompt(*_args, **_kw):
            nonlocal prompt_calls
            prompt_calls += 1
            return None

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            bin_d = dest / "bin"
            bin_d.mkdir()
            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=post)),
                patch.object(uploader, "resolve_host_link", side_effect=_fake_resolve),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream),
                patch.object(uploader, "extract_archive", side_effect=_fake_extract),
                patch.object(
                    uploader,
                    "probe_archive_status",
                    AsyncMock(return_value=archive_tools.ArchiveProbeResult("needs_password", "exige contraseña", True, "rar")),
                ),
                patch.object(uploader, "fetch_compucalitv_page_passwords", AsyncMock(return_value=["clavePagina2025"])),
            ):
                out_vid = await uploader.download_from_url(
                    post.url,
                    dest,
                    bin_d,
                    cancel_event=asyncio.Event(),
                    max_height=1080,
                    request_archive_password=_fake_prompt,
                )
        self.assertEqual(prompt_calls, 0)
        self.assertIn("clavePagina2025", tried_pwds)
        self.assertEqual(out_vid.name, "Ajin - Demi-Human (2017).mp4")

    async def test_ccv_archive_prompts_telegram_user_when_auto_passwords_fail(self) -> None:
        post = CompucaliPost(
            post_id=702,
            title="Ajin: Demi-Human (2017)",
            original_title="Ajin",
            slug="ajin",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/ajin",
            downloads=[
                CompucaliDownloadSource(
                    url="https://www.mediafire.com/file/xyz/gHuFWSidSSDQAjinlno17lcue1.rar/file",
                    provider="mediafire",
                    quality="1080p",
                    height=1080,
                )
            ],
        )
        prompt_attempts: list[tuple[str, int, int, bool]] = []

        async def _fake_resolve(_u: str):
            return ExtractedHostLink(
                host="mediafire",
                direct_url="https://dl.mediafire.com/gHuFWSidSSDQAjinlno17lcue1.rar",
                filename="gHuFWSidSSDQAjinlno17lcue1.rar",
                size_bytes=2048,
            )

        async def _fake_stream(_u, out_p, *_args, **_kw):
            out_p = Path(out_p)
            out_p.write_bytes(b"Rar!\x1a\x07\x01\x00encrypted")
            return out_p

        async def _fake_extract(_arc, ext_dir, _bin, password=None):
            if password == "claveCorrectaUser":
                vid = Path(ext_dir) / "Ajin_1080p.mkv"
                vid.write_bytes(b"\x1a\x45\xdf\xa3mkv")
                return [vid]
            if password is None:
                raise RuntimeError("El archivo exige contraseña.")
            raise RuntimeError("La contraseña proporcionada es incorrecta o el archivo está dañado.")

        async def _fake_prompt(arc_name: str, attempt: int, max_attempts: int, prev_wrong: bool) -> str | None:
            prompt_attempts.append((arc_name, attempt, max_attempts, prev_wrong))
            return "equivocada" if attempt == 1 else "claveCorrectaUser"

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            bin_d = dest / "bin"
            bin_d.mkdir()
            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=post)),
                patch.object(uploader, "resolve_host_link", side_effect=_fake_resolve),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream),
                patch.object(uploader, "extract_archive", side_effect=_fake_extract),
                patch.object(
                    uploader,
                    "probe_archive_status",
                    AsyncMock(return_value=archive_tools.ArchiveProbeResult("needs_password", "exige contraseña", True, "rar")),
                ),
                patch.object(uploader, "fetch_compucalitv_page_passwords", AsyncMock(return_value=[])),
            ):
                out_vid = await uploader.download_from_url(
                    post.url,
                    dest,
                    bin_d,
                    cancel_event=asyncio.Event(),
                    max_height=1080,
                    request_archive_password=_fake_prompt,
                )
        self.assertEqual(len(prompt_attempts), 2)
        self.assertFalse(prompt_attempts[0][3])
        self.assertTrue(prompt_attempts[1][3])
        self.assertEqual(out_vid.name, "Ajin - Demi-Human (2017).mkv")

    async def test_ccv_corrupt_archive_skips_prompt_and_falls_back_to_next_server(self) -> None:
        post = CompucaliPost(
            post_id=703,
            title="Ajin: Demi-Human (2017)",
            original_title="Ajin",
            slug="ajin",
            post_type="movies",
            url="https://compucalitv.tv/peliculas/ajin",
            downloads=[
                CompucaliDownloadSource(
                    url="https://www.mediafire.com/file/xyz/broken.rar/file",
                    provider="mediafire",
                    quality="1080p",
                    height=1080,
                ),
                CompucaliDownloadSource(
                    url="https://gofile.io/d/GoodMirror9",
                    provider="gofile",
                    quality="1080p",
                    height=1080,
                ),
            ],
        )
        prompt_calls = 0

        async def _fake_resolve(u: str):
            if "mediafire" in u:
                return ExtractedHostLink(
                    host="mediafire",
                    direct_url="https://dl.mediafire.com/broken.rar",
                    filename="broken.rar",
                    size_bytes=512,
                )
            return ExtractedHostLink(
                host="gofile",
                direct_url="https://store1.gofile.io/Ajin_1080p.mp4",
                filename="Ajin_1080p.mp4",
                size_bytes=4096,
            )

        async def _fake_stream(u, out_p, *_args, **_kw):
            out_p = Path(out_p)
            out_p.write_bytes(b"corrupt_data" if "mediafire" in u else b"\x00\x00\x00\x18ftypmp42")
            return out_p

        async def _fake_prompt(*_args, **_kw):
            nonlocal prompt_calls
            prompt_calls += 1
            return "nope"

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            bin_d = dest / "bin"
            bin_d.mkdir()
            with (
                patch.object(uploader, "fetch_compucalitv_post", AsyncMock(return_value=post)),
                patch.object(uploader, "resolve_host_link", side_effect=_fake_resolve),
                patch.object(uploader, "_stream_direct_http_or_curl", side_effect=_fake_stream),
                patch.object(uploader, "extract_archive", side_effect=RuntimeError("damaged")),
                patch.object(
                    uploader,
                    "probe_archive_status",
                    AsyncMock(return_value=archive_tools.ArchiveProbeResult("corrupt", "cabecera inválida", False, "rar")),
                ),
            ):
                out_vid = await uploader.download_from_url(
                    post.url,
                    dest,
                    bin_d,
                    cancel_event=asyncio.Event(),
                    max_height=1080,
                    request_archive_password=_fake_prompt,
                )
        self.assertEqual(prompt_calls, 0)
        self.assertEqual(out_vid.name, "Ajin - Demi-Human (2017).mp4")

    async def test_queue_manager_interactive_password_prompt_roundtrip_and_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = BotConfig(
                api_id=1,
                api_hash="hash",
                bot_token="123:abc",
                owner_id=42,
                data_dir=Path(td),
                work_dir=Path(td) / "work",
                links_dir=Path(td) / "links",
                bin_dir=Path(td) / "bin",
            )
            qm = QueueManager(
                client=None,
                config=cfg,
                db=SimpleNamespace(),
                direct_store=SimpleNamespace(),
                user_session=SimpleNamespace(),
            )
            job = CompressionJob(
                job_id="jobpw1",
                user_id=42,
                user_label="@owner",
                chat_id=42,
                status_message=None,
                filename="Ajin.mp4",
                options=CompressionOptions(),
            )

            async def _submit_soon() -> None:
                while not qm.has_pending_password_prompt(42):
                    await asyncio.sleep(0.01)
                self.assertTrue(qm.submit_password_input(42, "  miClaveSecreta  "))

            t = asyncio.create_task(_submit_soon())
            got = await qm.request_job_archive_password(job, "Ajin.rar", timeout_sec=3.0)
            await t
            self.assertEqual(got, "miClaveSecreta")
            self.assertFalse(qm.has_pending_password_prompt(42))

            async def _skip_soon() -> None:
                while not qm.has_pending_password_prompt(42):
                    await asyncio.sleep(0.01)
                self.assertTrue(qm.resolve_password_prompt_by_job("jobpw1", None))

            t2 = asyncio.create_task(_skip_soon())
            skipped = await qm.request_job_archive_password(job, "Ajin.rar", timeout_sec=3.0)
            await t2
            self.assertIsNone(skipped)


if __name__ == "__main__":
    unittest.main()
