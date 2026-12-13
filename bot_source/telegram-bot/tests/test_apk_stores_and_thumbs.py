"""Pruebas unitarias e integración para /apk (Uptodown y APKPure) y normalización de miniaturas."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from tests.test_regression import _ensure_external_stubs

_ensure_external_stubs()

from config import BotConfig
from core.apk_stores import (
    ApkAppDetails,
    ApkDownloadTarget,
    ApkSearchResult,
    ApkVersionOption,
    build_apk_filename,
    clean_apk_version,
    clear_apk_store_cache,
    fetch_apkpure_details,
    fetch_uptodown_details,
    is_apk_store_url,
    is_apkpure_url,
    is_uptodown_url,
    resolve_apkpure_download,
    resolve_uptodown_download,
    search_apk_stores,
    search_apkpure,
    search_uptodown,
)
from core.archive_tools import unique_workspace_path
from core.fast_transfer import FastTransferPool
from core.ffmpeg_engine import CompressionOptions, JobCancelledError
from core.queue_manager import (
    POSTER_CARD_VF,
    POSTER_THUMB_VF,
    CompressionJob,
    QueueManager,
    _build_delivery_caption,
    _download_poster_thumb,
)
from core.ui_helpers import (
    build_apk_details_keyboard,
    build_apk_search_keyboard,
    build_apk_versions_keyboard,
    build_channel_download_keyboard,
    build_main_menu_keyboard,
    format_apk_ficha_caption,
    format_channel_release_card,
    format_workspace_saved_card,
)
from core.uploader import (
    DirectLinkStore,
    HtmlInsteadOfFileError,
    download_from_url,
    is_non_video_file,
    probe_url_info,
)
from core.user_session import UserSessionManager


_UPTODOWN_SEARCH_HTML = """
<html><body>
  <div class="item">
    <a href="https://whatsapp-messenger.en.uptodown.com/android" title="WhatsApp Messenger">
      <img data-src="https://img.utdstc.com/icon/whatsapp.png" />
    </a>
    <div class="name"><a href="https://whatsapp-messenger.en.uptodown.com/android">WhatsApp Messenger</a></div>
    <div class="description">Mensajería rápida y segura</div>
  </div>
  <div class="item">
    <a href="https://telegram.en.uptodown.com/android">
      <img src="https://img.utdstc.com/icon/telegram.png" />
    </a>
    <div class="name"><a href="https://telegram.en.uptodown.com/android">Telegram</a></div>
    <div class="description">Chat en la nube</div>
  </div>
</body></html>
"""

_UPTODOWN_APP_HTML = """
<html>
<head>
  <meta property="og:image" content="https://img.utdstc.com/icon/whatsapp_hd.png" />
</head>
<body>
  <h1 id="detail-app-name" data-code="12345">WhatsApp Messenger</h1>
  <div class="version">2.25.10.72</div>
  <a id="author-link">WhatsApp LLC</a>
  <span id="rating-inner-text">4.6</span>
  <img id="detail-app-icon" src="https://img.utdstc.com/icon/whatsapp_hd.png" />
  <div id="detail-description">Conecta con tus amigos al instante con llamadas cifradas de extremo a extremo.</div>
  <a href="https://whatsapp-messenger.en.uptodown.com/android/download">Descargar</a>
  <table>
    <tr><td>Package Name</td><td>com.whatsapp</td></tr>
    <tr><td>Size</td><td>84.5 MB</td></tr>
    <tr><td>Requires</td><td>Android 5.0 o superior</td></tr>
  </table>
</body></html>
"""

_UPTODOWN_DL_HTML = """
<html><body>
  <button id="detail-download-button" data-url="abcTOKENxyz123">Descargar</button>
  <span>84.5 MB</span>
</body></html>
"""

_APKPURE_SEARCH_HTML = """
<html><body>
  <li class="search-dl" data-dt-app="com.activision.callofduty.shooter">
    <a href="https://apkpure.com/call-of-duty-mobile/com.activision.callofduty.shooter" title="Call of Duty: Mobile">
      <img data-original="https://image.winudf.com/codm.png" />
      <p class="p1">Call of Duty: Mobile</p>
      <p class="p2">Activision Publishing, Inc.</p>
    </a>
  </li>
</body></html>
"""

_APKPURE_APP_HTML = """
<html>
<head><meta property="og:image" content="https://image.winudf.com/codm_hd.png" /></head>
<body>
  <div class="title-like"><h1>Call of Duty: Mobile</h1></div>
  <div class="details-sdk"><span itemprop="version">1.0.48</span></div>
  <div class="developer"><a href="/developer/activision">Activision Publishing, Inc.</a></div>
  <span class="star">4.7</span>
  <div class="description">Shooter multijugador táctico en Android con modos Battle Royale.</div>
  <a class="da" href="https://apkpure.com/call-of-duty-mobile/com.activision.callofduty.shooter/download">Download XAPK (2.4 GB)</a>
  <div class="additional">
    <ul>
      <li>Package Name</li><li>com.activision.callofduty.shooter</li>
      <li>Requires Android</li><li>Android 5.1+</li>
    </ul>
  </div>
</body></html>
"""

_APKPURE_VERSIONS_HTML = """
<html><body>
  <ul class="ver-wrap">
    <li>
      <a class="ver_download_link" href="https://apkpure.com/call-of-duty-mobile/com.activision.callofduty.shooter/download?versionCode=1048">
        <span class="ver-item-n">1.0.48</span>
        <span class="ver-item-t">XAPK</span>
        <span class="ver-item-s">2.4 GB</span>
        <span class="update-on">2026-11-01</span>
      </a>
    </li>
    <li>
      <a class="ver_download_link" href="https://apkpure.com/call-of-duty-mobile/com.activision.callofduty.shooter/download?versionCode=1047">
        <span class="ver-item-n">1.0.47</span>
        <span class="ver-item-t">XAPK</span>
        <span class="ver-item-s">2.3 GB</span>
        <span class="update-on">2026-09-15</span>
      </a>
    </li>
  </ul>
</body></html>
"""


class ApkStoresAndThumbsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        clear_apk_store_cache()

    def test_url_matching_and_filename_helpers(self) -> None:
        self.assertTrue(is_uptodown_url("https://whatsapp-messenger.en.uptodown.com/android"))
        self.assertFalse(is_uptodown_url("https://dw.uptodown.net/dwn/abc123"))
        self.assertTrue(is_apkpure_url("https://apkpure.com/whatsapp/com.whatsapp"))
        self.assertFalse(is_apkpure_url("https://d.apkpure.com/b/APK/com.whatsapp?version=latest"))
        self.assertTrue(is_apk_store_url("https://telegram.es.uptodown.com/android"))
        self.assertTrue(is_apk_store_url("https://apkpure.com/telegram/org.telegram.messenger"))

        fn_apk = build_apk_filename("WhatsApp: Messenger", version="v2.25.1", package_id="com.whatsapp", package_type="APK")
        self.assertEqual(fn_apk, "WhatsApp Messenger v2.25.1 [com.whatsapp].apk")
        fn_xapk = build_apk_filename("Call of Duty Mobile", version="1.0.48", package_id="com.codm", package_type="XAPK")
        self.assertEqual(fn_xapk, "Call of Duty Mobile v1.0.48 [com.codm].xapk")

        self.assertTrue(is_non_video_file("game.xapk"))
        self.assertTrue(is_non_video_file("app.apkm"))
        self.assertTrue(is_non_video_file("split.apks"))
        self.assertTrue(is_non_video_file("", "", "application/vnd.android.package-archive"))
        self.assertTrue(is_non_video_file("", "", "application/xapk"))

    async def test_uptodown_search_details_versions_and_download_target(self) -> None:
        async def _fake_html(url: str, **_kw):
            if "search" in url:
                return _UPTODOWN_SEARCH_HTML
            if url.endswith("/download"):
                return _UPTODOWN_DL_HTML
            return _UPTODOWN_APP_HTML

        async def _fake_json(url: str, **_kw):
            return {
                "data": [
                    {"version": "2.25.10.72", "versionURL": "https://whatsapp-messenger.en.uptodown.com/android/download", "size": "84.5 MB", "kind": "APK"},
                    {"version": "2.25.9.50", "versionURL": "https://whatsapp-messenger.en.uptodown.com/android/download/998877", "size": "83.1 MB", "kind": "APK"},
                ]
            }

        with patch("core.apk_stores._fetch_store_html", side_effect=_fake_html), patch(
            "core.apk_stores._fetch_store_json", side_effect=_fake_json
        ):
            results = await search_uptodown("whatsapp")
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0].store, "uptodown")
            self.assertEqual(results[0].title, "WhatsApp Messenger")

            details = await fetch_uptodown_details(results[0].url)
            self.assertIsNotNone(details)
            assert details is not None
            self.assertEqual(details.package_id, "com.whatsapp")
            self.assertEqual(details.version, "2.25.10.72")
            self.assertEqual(details.developer, "WhatsApp LLC")
            self.assertEqual(len(details.versions), 2)
            self.assertEqual(details.versions[1].version, "2.25.9.50")

            target = await resolve_uptodown_download(details.url)
            self.assertEqual(target.download_url, "https://dw.uptodown.net/dwn/abcTOKENxyz123")
            self.assertEqual(target.package_type, "APK")
            self.assertTrue(target.filename.endswith(".apk"))

    async def test_apkpure_search_details_xapk_and_unified_merge(self) -> None:
        async def _fake_html(url: str, **_kw):
            if "apkpure.com/search" in url:
                return _APKPURE_SEARCH_HTML
            if "uptodown.com" in url and "search" in url:
                return _UPTODOWN_SEARCH_HTML
            if url.endswith("/versions"):
                return _APKPURE_VERSIONS_HTML
            if "/download" in url:
                return '<a id="download_link" href="https://d.apkpure.com/b/XAPK/com.activision.callofduty.shooter?version=latest">DL</a>'
            return _APKPURE_APP_HTML

        with patch("core.apk_stores._fetch_store_html", side_effect=_fake_html), patch(
            "core.apk_stores._probe_binary_redirect",
            new=AsyncMock(return_value=("https://d.apkpure.com/b/XAPK/com.activision.callofduty.shooter?version=latest", 2500000000, 'attachment; filename="codm.xapk"')),
        ):
            ap_res = await search_apkpure("call of duty")
            self.assertEqual(len(ap_res), 1)
            self.assertEqual(ap_res[0].package_id, "com.activision.callofduty.shooter")

            det = await fetch_apkpure_details(ap_res[0].url)
            self.assertIsNotNone(det)
            assert det is not None
            self.assertEqual(det.package_type, "XAPK")
            self.assertEqual(len(det.versions), 2)
            self.assertEqual(det.versions[1].version, "1.0.47")

            dl = await resolve_apkpure_download(det.versions[1].url, title=det.title, version="1.0.47", package_id=det.package_id, package_type="XAPK")
            self.assertEqual(dl.package_type, "XAPK")
            self.assertTrue(dl.filename.endswith(".xapk"))

            merged = await search_apk_stores("call")
            stores = {r.store for r in merged}
            self.assertEqual(stores, {"uptodown", "apkpure"})

    async def test_uploader_probe_and_download_rejects_html_and_preserves_xapk(self) -> None:
        sample_details = ApkAppDetails(
            store="apkpure",
            title="Genshin Impact",
            url="https://apkpure.com/genshin/com.miHoYo.GenshinImpact",
            package_id="com.miHoYo.GenshinImpact",
            developer="COGNOSPHERE",
            version="5.3.0",
            size_text="450 MB",
            size_bytes=450 * 1024 * 1024,
            package_type="XAPK",
            android_req="Android 8.0+",
            icon_url="https://image.winudf.com/genshin.png",
            overview="RPG de mundo abierto.",
        )

        with patch("core.uploader.fetch_apk_app_details", new=AsyncMock(return_value=sample_details)):
            probe = await probe_url_info(sample_details.url, Path("/tmp"))
            self.assertTrue(probe.is_direct_file)
            self.assertTrue(probe.is_non_video)
            self.assertEqual(probe.extractor_key, "apkpure")
            self.assertEqual(probe.extra_meta["apk_package"], "com.miHoYo.GenshinImpact")
            self.assertTrue(probe.filename.endswith(".xapk"))

        dl_target = ApkDownloadTarget(
            download_url="https://d.apkpure.com/b/XAPK/com.miHoYo.GenshinImpact?version=latest",
            filename="Genshin Impact v5.3.0 [com.miHoYo.GenshinImpact].xapk",
            package_type="XAPK",
            size_bytes=4096,
            headers={"Referer": sample_details.url},
        )
        with tempfile.TemporaryDirectory() as td:
            dest_dir = Path(td)
            cancel = asyncio.Event()

            async def _fake_stream_pk(_u, out_p: Path, *_a, **_kw):
                out_p.write_bytes(b"PK\x03\x04" + b"\x00" * 512)
                return out_p

            with patch("core.uploader.resolve_apk_download_target", new=AsyncMock(return_value=dl_target)), patch(
                "core.uploader._stream_direct_http_or_curl", side_effect=_fake_stream_pk
            ):
                out_file = await download_from_url(
                    sample_details.url,
                    dest_dir,
                    dest_dir,
                    cancel,
                    filename_hint="Genshin Impact.xapk",
                )
                self.assertTrue(out_file.is_file())
                self.assertEqual(out_file.suffix.lower(), ".xapk")

            async def _fake_stream_html(_u, out_p: Path, *_a, **_kw):
                out_p.write_bytes(b"<!DOCTYPE html><html><body>Cloudflare Challenge</body></html>")
                return out_p

            with patch("core.uploader.resolve_apk_download_target", new=AsyncMock(return_value=dl_target)), patch(
                "core.uploader._stream_direct_http_or_curl", side_effect=_fake_stream_html
            ), patch("core.uploader.is_playwright_available", return_value=False):
                with self.assertRaises(HtmlInsteadOfFileError):
                    await download_from_url(sample_details.url, dest_dir, dest_dir, cancel)

    def test_ui_helpers_ficha_filters_and_versions(self) -> None:
        menu = build_main_menu_keyboard(is_owner=False)
        flat_menu = [btn.callback_data for row in menu.inline_keyboard for btn in row]
        self.assertIn("menu:apk", flat_menu)

        details = ApkAppDetails(
            store="uptodown",
            title="Minecraft: Bedrock Edition",
            url="https://minecraft.en.uptodown.com/android",
            package_id="com.mojang.minecraftpe",
            developer="Mojang",
            version="1.21.50",
            size_text="812 MB",
            package_type="XAPK",
            android_req="Android 8.0+",
            rating="4.8",
            overview="Construye y explora mundos infinitos.",
            versions=[
                ApkVersionOption("v1", "1.21.50", "https://u/1", "XAPK", "812 MB", date_text="2026-12-01"),
                ApkVersionOption("v2", "1.21.40", "https://u/2", "APK", "790 MB", date_text="2026-11-10"),
            ],
        )
        cap = format_apk_ficha_caption(details)
        self.assertIn("com.mojang.minecraftpe", cap)
        self.assertIn("XAPK", cap)
        self.assertIn("🟢 Uptodown", cap)
        self.assertIn("812 MB", cap)

        s_kb = build_apk_search_keyboard(
            "s1",
            [
                ApkSearchResult("uptodown", "i1", "App A", "https://a.uptodown.com/android", package_id="com.a"),
                ApkSearchResult("apkpure", "i2", "App B", "https://apkpure.com/b/com.b", package_id="com.b"),
            ],
            active_store="apkpure",
        )
        all_cbs = [btn.callback_data for row in s_kb.inline_keyboard for btn in row]
        self.assertIn("apk:pick:s1:i2", all_cbs)
        self.assertNotIn("apk:pick:s1:i1", all_cbs)

        d_kb = build_apk_details_keyboard("c1", details, has_back_to_search=True)
        d_cbs = [btn.callback_data for row in d_kb.inline_keyboard for btn in row]
        self.assertIn("apk:dl:c1", d_cbs)
        self.assertIn("apk:ls:c1", d_cbs)
        self.assertIn("apk:vers:c1:0", d_cbs)
        self.assertIn("apk:backsrc:c1", d_cbs)

        v_kb = build_apk_versions_keyboard("c1", details.versions, save_to_server=True)
        v_cbs = [btn.callback_data for row in v_kb.inline_keyboard for btn in row]
        self.assertIn("apk:vdl:c1:0", v_cbs)
        self.assertIn("apk:vdl:c1:1", v_cbs)
        self.assertIn("apk:vficha:c1", v_cbs)

    def test_poster_thumb_filter_fixes_vertical_green_bar(self) -> None:
        # Asegura techo <=320 en AMBOS ejes y conversión explícita rgb24 -> yuvj420p
        self.assertIn("min(320,iw)", POSTER_THUMB_VF)
        self.assertIn("min(320,ih)", POSTER_THUMB_VF)
        self.assertIn("force_original_aspect_ratio=decrease", POSTER_THUMB_VF)
        self.assertIn("format=rgb24,format=yuvj420p", POSTER_THUMB_VF)
        self.assertIn("min(1280,iw)", POSTER_CARD_VF)
        self.assertIn("min(1280,ih)", POSTER_CARD_VF)

    async def test_channel_apk_delivery_sends_icon_first_and_ls_fallback_above_limit(self) -> None:
        job = CompressionJob(
            job_id="apk1",
            user_id=101,
            user_label="@tester",
            chat_id=101,
            status_message=None,
            filename="Game [com.game].xapk",
            preserve_filename=True,
            options=CompressionOptions(send_as_document=True),
            action_kind="leech",
            poster_url="https://example.com/icon.png",
            media_meta={
                "title": "Cool Game",
                "apk_package": "com.game",
                "apk_version": "2.1.0",
                "apk_format": "XAPK",
                "apk_store": "apkpure",
                "apk_developer": "Studio",
                "overview": "Juego completo con OBB.",
            },
        )
        cap = _build_delivery_caption(
            job,
            action_label="Leech",
            res_lbl="Original",
            in_size=120 * 1024 * 1024,
            out_size=120 * 1024 * 1024,
            elapsed=12.0,
            output_path=Path("Game [com.game].xapk"),
        )
        self.assertIn("Cool Game", cap)
        self.assertIn("com.game", cap)
        self.assertIn("XAPK", cap)
        self.assertIn("🔵 APKPure", cap)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = BotConfig(
                api_id=1,
                api_hash="h",
                bot_token="123:abc",
                owner_id=101,
                work_dir=root / "work",
                data_dir=root / "data",
                bin_dir=root / "bin",
                links_dir=root / "links",
                workspace_dir=root / "ws",
                large_file_uploader="buzzheavier",
            )
            for p in (cfg.work_dir, cfg.data_dir, cfg.bin_dir, cfg.links_dir, cfg.workspace_dir):
                p.mkdir(parents=True, exist_ok=True)

            client = MagicMock()
            client.send_photo = AsyncMock()
            client.send_message = AsyncMock()
            client.send_document = AsyncMock()

            db = MagicMock()
            db.get_effective_output_channel = AsyncMock(return_value=(-1009999999999, "Mi Canal"))
            db.get_setting = AsyncMock(return_value="buzzheavier")

            qm = QueueManager(
                client=client,
                db=db,
                config=cfg,
                user_session=MagicMock(is_connected=False, is_premium=False, client=None),
                direct_store=DirectLinkStore(cfg),
            )
            icon_jpg = root / "icon.jpg"
            icon_jpg.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)
            xapk_file = root / "work" / "Game [com.game].xapk"
            xapk_file.write_bytes(b"PK\x03\x04" + b"\x00" * 2048)

            updater = MagicMock()
            updater.update = AsyncMock()

            # Caso 1: tamaño normal <= límite -> manda foto con ficha y luego send_document al canal
            with patch("core.queue_manager._download_poster_thumb", new=AsyncMock(return_value=icon_jpg)):
                await qm._deliver_raw_stream_parts(
                    job,
                    [xapk_file],
                    cap,
                    icon_jpg,
                    0,
                    0,
                    0,
                    updater,
                )
            self.assertEqual(client.send_photo.await_count, 1)
            self.assertEqual(client.send_photo.await_args.kwargs["chat_id"], -1009999999999)
            self.assertEqual(client.send_document.await_count, 1)
            self.assertEqual(client.send_document.await_args.kwargs["chat_id"], -1009999999999)

            # Caso 2: supera límite Telegram -> enlace externo en canal + respaldo guardado en /ls
            client.send_photo.reset_mock()
            client.send_message.reset_mock()
            job2 = CompressionJob(
                job_id="apk2",
                user_id=101,
                user_label="@tester",
                chat_id=101,
                status_message=None,
                filename="BigGame.xapk",
                preserve_filename=True,
                options=CompressionOptions(send_as_document=True),
                action_kind="leech",
                poster_url="https://example.com/icon.png",
                media_meta={"title": "BigGame", "apk_package": "com.biggame", "apk_format": "XAPK"},
            )
            big_xapk = root / "work" / "BigGame.xapk"
            big_xapk.write_bytes(b"PK\x03\x04" + b"\x00" * 4096)
            with patch("core.queue_manager.TELEGRAM_MAX_UPLOAD_BYTES", 512), patch(
                "core.queue_manager._download_poster_thumb", new=AsyncMock(return_value=icon_jpg)
            ), patch("core.queue_manager.upload_to_buzzheavier", new=AsyncMock(return_value="https://buzz.test/abc")):
                delivered_link = await qm._deliver_raw_stream_parts(
                    job2,
                    [big_xapk],
                    cap,
                    icon_jpg,
                    0,
                    0,
                    0,
                    updater,
                )
            self.assertTrue(delivered_link)
            self.assertTrue((cfg.workspace_dir / "BigGame.xapk").is_file())
            self.assertGreaterEqual(client.send_photo.await_count, 1)

            # En /canal no deben aparecer textos/controles privados de /ls cuando el paquete va a servidor
            ch_photo_cap = client.send_photo.await_args.kwargs.get("caption", "")
            self.assertNotIn("/ls", ch_photo_cap)
            self.assertNotIn("48 horas", ch_photo_cap)
            self.assertNotIn("Borrar ahora", ch_photo_cap)
            ch_kb = client.send_photo.await_args.kwargs.get("reply_markup")
            ch_btn_texts = [b.text for row in getattr(ch_kb, "inline_keyboard", []) for b in row] if ch_kb else []
            self.assertFalse(any("Borrar" in t or "/ls" in t for t in ch_btn_texts))

            # El chat privado sí recibe la tarjeta de gestión /ls
            private_msgs = [
                c
                for c in client.send_message.await_args_list
                if (c.kwargs.get("chat_id") if "chat_id" in c.kwargs else (c.args[0] if c.args else None)) == job2.chat_id
            ]
            self.assertTrue(private_msgs)
            priv_texts = "\n".join(
                (m.kwargs.get("text") or (m.args[1] if len(m.args) > 1 else "")) for m in private_msgs
            )
            self.assertIn("Guardado en Servidor", priv_texts)

    def test_clean_apk_version_and_filename_no_duplicates_or_double_underscores(self) -> None:
        self.assertEqual(clean_apk_version("Telegram 12.10.0", "Telegram Messenger"), "12.10.0")
        self.assertEqual(clean_apk_version("Call of Duty: Mobile 1.0.60", "Call of Duty®: Mobile"), "1.0.60")
        fn_tg = build_apk_filename(
            "Telegram Messenger",
            version="Telegram 12.10.0",
            package_id="org.telegram.messenger",
            package_type="APK",
        )
        self.assertEqual(fn_tg, "Telegram Messenger v12.10.0 [org.telegram.messenger].apk")

        fn_cod = build_apk_filename(
            "Call of Duty®: Mobile",
            version="Call of Duty: Mobile 1.0.60",
            package_id="com.activision.callofduty.shooter",
            package_type="XAPK",
        )
        self.assertEqual(fn_cod, "Call of Duty Mobile v1.0.60 [com.activision.callofduty.shooter].xapk")
        self.assertNotIn("__", fn_cod)

        with tempfile.TemporaryDirectory() as td:
            ws_path = unique_workspace_path(Path(td), fn_cod)
            self.assertEqual(ws_path.name, fn_cod)
            self.assertNotIn("__", ws_path.name)

    async def test_uptodown_prefers_square_icon_over_banner_og_image(self) -> None:
        html_with_banner_og = """
        <html>
        <head>
          <meta property="og:image" content="https://img.utdstc.com/screen/android/desc/codm-banner-16x9.jpg" />
        </head>
        <body>
          <h1 id="detail-app-name" data-code="777">Call of Duty: Mobile</h1>
          <div class="version">Call of Duty: Mobile 1.0.60</div>
          <img id="detail-app-icon" data-src="https://img.utdstc.com/icon/f9e/4c1/call-of-duty-mobile-200.png" />
          <table><tr><td>Package Name</td><td>com.activision.callofduty.shooter</td></tr></table>
        </body></html>
        """
        with patch("core.apk_stores._fetch_store_html", new=AsyncMock(return_value=html_with_banner_og)), patch(
            "core.apk_stores._fetch_store_json", new=AsyncMock(return_value={"data": []})
        ):
            details = await fetch_uptodown_details("https://call-of-duty-mobile.en.uptodown.com/android")
        self.assertIsNotNone(details)
        assert details is not None
        self.assertEqual(details.version, "1.0.60")
        self.assertIn("/icon/", details.icon_url)
        self.assertNotIn("/screen/", details.icon_url)

    async def test_download_poster_thumb_reads_all_chunks_and_rejects_truncated(self) -> None:
        class _ChunkedContent:
            def __init__(self, chunks: list[bytes]) -> None:
                self._chunks = list(chunks)

            async def read(self, _n: int = -1) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

        class _FakeResp:
            def __init__(self, chunks: list[bytes], content_length: int) -> None:
                self.status = 200
                self.headers = {"Content-Type": "image/jpeg", "Content-Length": str(content_length)}
                self.content = _ChunkedContent(chunks)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _FakeSession:
            def __init__(self, resp_factory) -> None:
                self._rf = resp_factory

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def get(self, *_a, **_kw):
                return self._rf()

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "thumb.jpg"

            # 1) Respuesta truncada (solo llega la mitad de Content-Length) -> debe rechazar sin llamar FFmpeg
            fake_aiohttp = MagicMock()
            fake_aiohttp.ClientTimeout = lambda **_kw: None
            fake_aiohttp.ClientSession = lambda **_kw: _FakeSession(
                lambda: _FakeResp([b"\xff\xd8\xff\xe0" + b"\x00" * 300], content_length=2000)
            )
            with patch.dict(sys.modules, {"aiohttp": fake_aiohttp}), patch(
                "core.queue_manager._validate_external_url", side_effect=lambda u: u
            ):
                res_trunc = await _download_poster_thumb("https://cdn.example/icon.jpg", dest, for_photo_card=True)
            self.assertIsNone(res_trunc)

            # 2) Respuesta en múltiples chunks hasta EOF -> escribe archivo completo y corre FFmpeg
            full_bytes = b"\xff\xd8\xff\xe0" + b"\x11" * 600 + b"\xff\xd9"
            captured_raw: dict[str, bytes] = {}

            async def _fake_exec(*cmd, **_kw):
                raw_in = Path(cmd[cmd.index("-i") + 1])
                captured_raw["bytes"] = raw_in.read_bytes()
                out_p = Path(cmd[-1])
                out_p.write_bytes(full_bytes)
                proc = MagicMock()
                proc.returncode = 0
                proc.communicate = AsyncMock(return_value=(b"", b""))
                return proc

            fake_aiohttp_ok = MagicMock()
            fake_aiohttp_ok.ClientTimeout = lambda **_kw: None
            fake_aiohttp_ok.ClientSession = lambda **_kw: _FakeSession(
                lambda: _FakeResp([full_bytes[:150], full_bytes[150:350], full_bytes[350:]], content_length=len(full_bytes))
            )
            with patch.dict(sys.modules, {"aiohttp": fake_aiohttp_ok}), patch(
                "core.queue_manager._validate_external_url", side_effect=lambda u: u
            ), patch("core.queue_manager.asyncio.create_subprocess_exec", side_effect=_fake_exec):
                res_ok = await _download_poster_thumb("https://cdn.example/icon.jpg", dest, for_photo_card=True)
            self.assertEqual(res_ok, dest)
            self.assertEqual(captured_raw.get("bytes"), full_bytes)
            self.assertFalse(dest.with_suffix(".raw_img").exists())

    async def test_channel_release_card_hides_ls_and_workspace_card_preserves_package(self) -> None:
        ch_kb = build_channel_download_keyboard(
            download_url="https://example.com/dl/app.xapk",
            package_type="XAPK",
            size_bytes=int(2.26 * 1024 ** 3),
        )
        self.assertIsNotNone(ch_kb)
        assert ch_kb is not None
        self.assertEqual(ch_kb.inline_keyboard[0][0].url, "https://example.com/dl/app.xapk")
        self.assertIn("XAPK", ch_kb.inline_keyboard[0][0].text)

        ch_cap = format_channel_release_card(
            caption="🎮 **Call of Duty: Mobile**\n├ **Paquete:** `com.activision.callofduty.shooter`\n└ **Versión:** `1.0.60` (`XAPK`)",
            filename="Call of Duty Mobile v1.0.60 [com.activision.callofduty.shooter].xapk",
            size_bytes=int(2.26 * 1024 ** 3),
            download_url="https://example.com/dl/app.xapk",
            package_type="XAPK",
            has_button=True,
        )
        self.assertIn("Call of Duty: Mobile", ch_cap)
        self.assertIn("com.activision.callofduty.shooter", ch_cap)
        self.assertNotIn("/ls", ch_cap)
        self.assertNotIn("48 horas", ch_cap)
        self.assertNotIn("🗑️", ch_cap)

        ws_card = format_workspace_saved_card(
            filename="Call of Duty Mobile v1.0.60 [com.activision.callofduty.shooter].xapk",
            size_bytes=int(2.26 * 1024 ** 3),
            download_url="https://example.com/dl/app.xapk",
            ttl_hours=48,
        )
        self.assertIn("[com.activision.callofduty.shooter].xapk", ws_card)

    async def test_fast_transfer_cancel_has_no_unretrieved_loop_exceptions_and_spawns_sockets(self) -> None:
        loop = asyncio.get_running_loop()
        loop_exceptions: list[dict] = []
        old_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _l, ctx: loop_exceptions.append(ctx))

        try:
            with tempfile.TemporaryDirectory() as td:
                f_path = Path(td) / "big.bin"
                f_path.write_bytes(b"A" * (12 * 1024 * 1024))

                sess_obj = MagicMock()
                sess_obj.auth_key = b"\x01" * 256
                sess_obj.dc_id = 4
                sess_obj.test_mode = False
                sess_obj.is_connected = True

                async def _slow_invoke(_req, **_kw):
                    await asyncio.sleep(0.05)
                    return True

                sess_obj.invoke = AsyncMock(side_effect=_slow_invoke)

                client = MagicMock()
                client.is_connected = True
                client.session = sess_obj
                client.media_sessions = {4: sess_obj}
                client.storage = MagicMock()
                client.storage.dc_id = AsyncMock(return_value=4)
                client.storage.test_mode = AsyncMock(return_value=False)

                pool = FastTransferPool(client, workers=6, max_sockets=3)

                class _FakeSessionCls:
                    def __init__(self, *_a, **_kw) -> None:
                        self.is_connected = True
                        self.auth_key = b"\x01" * 256
                        self.dc_id = 4
                        self.test_mode = False

                    async def start(self) -> None:
                        self.is_connected = True

                    async def stop(self) -> None:
                        self.is_connected = False

                    async def invoke(self, _req, **_kw):
                        await asyncio.sleep(0.05)
                        return True

                with patch("core.fast_transfer.Session", _FakeSessionCls):
                    sockets = await pool._acquire_sessions(4, client)
                self.assertEqual(len(sockets), 3)

                cancel_evt = asyncio.Event()
                prog_calls = 0

                async def _prog(_done: int, _total: int) -> None:
                    nonlocal prog_calls
                    prog_calls += 1
                    cancel_evt.set()
                    raise JobCancelledError("Subida cancelada.")

                with self.assertRaises((asyncio.CancelledError, JobCancelledError)):
                    await pool.upload_file_fast(
                        f_path,
                        client=client,
                        cancel_event=cancel_evt,
                        on_progress=_prog,
                    )
                await asyncio.sleep(0.05)
                self.assertGreaterEqual(prog_calls, 1)
                unretrieved = [
                    c for c in loop_exceptions if "never retrieved" in str(c.get("message", "")).lower()
                ]
                self.assertEqual(unretrieved, [])
        finally:
            loop.set_exception_handler(old_handler)

    def test_channel_update_announcement_pretty_spanish_sections(self) -> None:
        from core.git_updater import format_update_channel_announcement, summarize_update_changes

        summary = summarize_update_changes(
            commit_subjects=[
                "feat: buscador /apk en Uptodown y APKPure",
                "remove: quitar texto privado de /ls del canal público",
                "fix: descarga completa de miniaturas e iconos",
            ],
            changed_files=["core/apk_stores.py", "core/queue_manager.py", "core/ui_helpers.py"],
            commit_sha="a1b2c3d4e5",
        )
        card = format_update_channel_announcement(summary)
        self.assertIn("Actualización del bot", card)
        self.assertIn("✨ Novedades", card)
        self.assertIn("🛠 Correcciones", card)
        self.assertIn("🗑 Eliminaciones", card)
        self.assertIn("📦 Versión:", card)
        self.assertIn("a1b2c3d", card)
        self.assertIn("🟢 Bot actualizado y operativo.", card)


if __name__ == "__main__":
    unittest.main()
