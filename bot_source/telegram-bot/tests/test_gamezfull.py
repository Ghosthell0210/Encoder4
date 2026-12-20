"""Tests unitarios y de flujo completo para Gamezfull y /pcgames."""

from __future__ import annotations

import asyncio
import base64
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from tests import test_regression  # noqa: E402  # Garantiza stubs de aiohttp/hydrogram/psutil/dotenv

test_regression._ensure_external_stubs()


def _import_pcgames_handlers():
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

        hydrogram.filters = types.SimpleNamespace(
            command=lambda *_a, **_kw: _Filter(),
            text=_Filter(),
            private=_Filter(),
            regex=lambda *_a, **_kw: _Filter(),
        )
    if not had_cb:
        h_types.CallbackQuery = object
    if not had_msg:
        h_types.Message = object

    try:
        from handlers import pcgames_handlers as mod  # noqa: E402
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


from core import gamezfull  # noqa: E402
from core.gamezfull import (  # noqa: E402
    build_gamezfull_filename,
    clear_gamezfull_cache,
    fetch_gamezfull_post,
    is_gamezfull_url,
    parse_gamezfull_post_html,
    parse_gamezfull_search_html,
    parse_paste_container_html,
)
from core.host_extractors import identify_file_host  # noqa: E402
pcgames_handlers = _import_pcgames_handlers()
from handlers.pcgames_handlers import (  # noqa: E402
    build_pcgames_details_keyboard,
    format_pcgames_ficha_caption,
    pending_pcgames_details,
    pending_pcgames_searches,
    register_pcgames_handlers,
)
from sites.gamezfull_site import GamezfullHandler  # noqa: E402


SAMPLE_LIVE_SEARCH_HTML = """
<html><body>
<nav>
  <a href="https://www.gamezfull.com/recomps/">RECOMPS</a>
  <a href="https://www.gamezfull.com/news/noticias-gaming/">Noticias</a>
</nav>
<main id="primary">
  <div class="gaming-grid" id="search-results">
    <div class="gaming-card">
      <a href="https://www.gamezfull.com/grand-theft-auto-the-trilogy-2021-pc-full-espanol-mg/" class="gaming-thumbnail">
        <img src="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%3E%3C/svg%3E"
             data-lazy-src="https://www.gamezfull.com/wp-content/uploads/2021/11/gta-trilogy.webp"
             alt="GTA Trilogy">
      </a>
      <div class="gaming-content">
        <a href="https://www.gamezfull.com/grand-theft-auto-the-trilogy-2021-pc-full-espanol-mg/" class="gaming-title">
          GTA The Trilogy The Definitive Edition PC Full Español
        </a>
        <div class="gaming-meta"><span>11 Nov 2021</span><span>99 Comentarios</span></div>
      </div>
    </div>
    <div class="gaming-card">
      <a href="https://www.gamezfull.com/news/nuevo-parche/" class="gaming-title">Noticia Falsa</a>
    </div>
  </div>
</main>
</body></html>
"""

SAMPLE_LIVE_POST_HTML = """
<html>
<head>
  <meta property="og:title" content="Descargar GTA The Trilogy PC Español Gratis" />
  <meta property="og:image" content="https://www.gamezfull.com/wp-content/uploads/gta-cover.webp" />
</head>
<body>
<h1>GTA The Trilogy PC Full Español</h1>
<div id="contenido-principal">
  <div class="gameboxinfo">
    <div id="game-cover"><img class="imgcover" src="https://www.gamezfull.com/wp-content/uploads/gta-cover.webp" /></div>
    <table>
      <tr><td><strong>Título:</strong></td><td>GTA The Trilogy - The Definitive Edition MULTi13 - ElAmigos</td></tr>
      <tr><td><strong>Género:</strong></td><td><div class="gf-genero"><span class="gf-badge"><a href="#">Juegos PC</a></span><span class="gf-badge"><a href="#">Acción</a></span></div></td></tr>
      <tr><td><strong>Idiomas / Sub:</strong></td><td class="imgtextos"><img alt="Español ES" src="data:image/svg+xml,..." /><img alt="Inglés" src="data:image/svg+xml,..." /></td></tr>
      <tr><td><strong>Tamaño / Formato:</strong></td><td>29.09GB (RAR/ISO)</td></tr>
    </table>
  </div>
  <p>Juega a los clásicos que definieron todo un género actualizados con mejoras gráficas y controles modernos en PC.</p>
  <ul>
    <li><strong>SO:</strong> Windows 10</li>
    <li><strong>Procesador:</strong> Intel Core i5-6600K</li>
    <li><strong>Memoria:</strong> 8 GB de RAM</li>
  </ul>
  <div class="downloadbt">
    <div class="download-buttons">
      <a target="_blank" href="https://www.gamezfull.com/exit.php?url=https%3A%2F%2Fwww.gratispaste.com%2F%3Fv%3D12406">MediaFire</a>
      <a target="_blank" href="https://www.gamezfull.com/exit.php?url=https%3A%2F%2Fwww.gratispaste.com%2F%3Fv%3D12406">Mega</a>
    </div>
    <div id="contenedor"><button id="copiador">Contraseña</button><span id="enlace">www.gamezfull.com</span></div>
  </div>
</div>
<div class="botonesads"><a href="https://example-ad.com/promo.exe">Descargar Gratis</a></div>
<div class="programasuti2"><a href="https://www.todo4pc.com/winrar/">WinRAR</a></div>
</body></html>
"""

_B64_MF = base64.b64encode(
    b"https://www.mediafire.com/file/aaa111/GTAT2021.part2.rar/file\n"
    b"https://www.mediafire.com/file/bbb222/GTAT2021.part1.rar/file\n"
).decode("ascii")

SAMPLE_GRATISPASTE_HTML = f"""
<html><body>
<ul class="tabs nav nav-tabs">
  <li class="tab"><div class="tab-link" href="#tab1"><span class="hidden-xs">Mediafire</span></div></li>
  <li class="tab"><div class="tab-link" href="#tab2"><span class="hidden-xs">1 Link</span></div></li>
</ul>
<div id="tab1" class="tab_content" data-gp-links="{_B64_MF}">
  <a target="_blank" href="https://www.mediafire.com/file/aaa111/GTAT2021.part2.rar/file">Part 2</a>
  <a target="_blank" href="https://www.mediafire.com/file/bbb222/GTAT2021.part1.rar/file">Part 1</a>
</div>
<div id="tab2" class="tab_content">
  <span><strong>Vikingfile</strong></span> <a target="_blank" href="https://vikingfile.com/f/libHXGNxZC">https://vikingfile.com/f/libHXGNxZC</a>
  <span><strong>1fichier</strong></span> <a target="_blank" href="https://1fichier.com/?8fp424255qd68hdoe07s">https://1fichier.com/?8fp424255qd68hdoe07s</a>
</div>
</body></html>
"""


class TestGamezfullEngine(unittest.TestCase):
    def setUp(self) -> None:
        clear_gamezfull_cache()
        pending_pcgames_searches.clear()
        pending_pcgames_details.clear()
        pcgames_handlers.awaiting_pcgames_search_users.clear()

    def test_is_gamezfull_url_and_host_detection(self) -> None:
        self.assertTrue(is_gamezfull_url("https://www.gamezfull.com/resident-evil-4-remake-pc-espanol/"))
        self.assertTrue(is_gamezfull_url("https://gamezfull.com/?s=gta"))
        self.assertFalse(is_gamezfull_url("https://example.com/gamezfull"))
        self.assertFalse(is_gamezfull_url(""))
        self.assertEqual(identify_file_host("https://vikingfile.com/f/libHXGNxZC"), "vikingfile")

    def test_build_gamezfull_filename(self) -> None:
        fn = build_gamezfull_filename("Grand Theft Auto V", release_tag="ElAmigos", ext="rar")
        self.assertEqual(fn, "Grand Theft Auto V [ElAmigos].rar")

    def test_parse_search_gaming_card_and_skip_news(self) -> None:
        results = parse_gamezfull_search_html(SAMPLE_LIVE_SEARCH_HTML)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "GTA The Trilogy The Definitive Edition")
        self.assertEqual(results[0].url, "https://www.gamezfull.com/grand-theft-auto-the-trilogy-2021-pc-full-espanol-mg/")
        self.assertEqual(results[0].poster_url, "https://www.gamezfull.com/wp-content/uploads/2021/11/gta-trilogy.webp")

    def test_parse_post_and_parallel_gratispaste(self) -> None:
        post_url = "https://www.gamezfull.com/grand-theft-auto-the-trilogy-2021-pc-full-espanol-mg/"
        parsed_only = parse_gamezfull_post_html(SAMPLE_LIVE_POST_HTML, post_url)
        self.assertEqual(parsed_only.release_tag, "ElAmigos")
        self.assertEqual(parsed_only.size_text, "29.09 GB")
        self.assertEqual(parsed_only.genres, ["Acción"])
        self.assertEqual(parsed_only.languages, ["Español ES", "Inglés"])
        self.assertIn("www.gamezfull.com", parsed_only.passwords)
        self.assertEqual(parsed_only.paste_urls, ["https://www.gratispaste.com/?v=12406"])

        paste_links = parse_paste_container_html(SAMPLE_GRATISPASTE_HTML, "https://www.gratispaste.com/?v=12406")
        self.assertTrue(any("vikingfile.com" in u for u, _ in paste_links))

        async def _run():
            with (
                patch.object(gamezfull, "_fetch_gamezfull_html", new=AsyncMock(return_value=SAMPLE_LIVE_POST_HTML)),
                patch.object(gamezfull, "_fetch_external_paste_html", new=AsyncMock(return_value=SAMPLE_GRATISPASTE_HTML)),
            ):
                return await fetch_gamezfull_post(post_url)

        full_post = asyncio.run(_run())
        self.assertIsNotNone(full_post)
        assert full_post is not None
        by_prov = {opt.provider: opt for opt in full_post.downloads}
        self.assertIn("mediafire", by_prov)
        self.assertEqual(by_prov["mediafire"].kind, "multipart")
        self.assertEqual(by_prov["mediafire"].part_count, 2)
        self.assertIn("part1.rar", by_prov["mediafire"].urls[0])
        self.assertIn("part2.rar", by_prov["mediafire"].urls[1])
        self.assertIn("vikingfile", by_prov)
        self.assertEqual(by_prov["vikingfile"].kind, "single")
        self.assertIn("1fichier", by_prov)

    def test_ficha_formatting_and_keyboard_with_release_tag(self) -> None:
        post = gamezfull.GamezfullPost(
            title="GTA V <Edición>",
            url="https://www.gamezfull.com/gta-v/",
            size_text="95.0 GB",
            release_tag="ElAmigos",
            genres=["Acción"],
            languages=["Español"],
            passwords=["www.gamezfull.com"],
            downloads=[
                gamezfull.GamezfullDownloadOption(
                    option_id="abc123",
                    provider="mediafire",
                    label="🔥 MediaFire · 10 partes",
                    kind="multipart",
                    urls=["https://www.mediafire.com/file/1/p1.rar/file"],
                    part_count=10,
                )
            ],
        )
        caption = format_pcgames_ficha_caption(post)
        self.assertIn("ElAmigos", caption)
        self.assertIn("GTA V &lt;Edición&gt;", caption)
        kb = build_pcgames_details_keyboard("pgd_1", post.downloads, search_id="", fallback_size=post.size_text)
        self.assertIn("95.0 GB", kb.inline_keyboard[0][0].text)

    def test_pcgames_callbacks_sel_dl_dest_with_photo_card(self) -> None:
        class FakeApp:
            def __init__(self) -> None:
                self.message_handlers = []
                self.callback_handlers = []

            def on_message(self, *_a, **_kw):
                def _dec(fn):
                    self.message_handlers.append(fn)
                    return fn
                return _dec

            def on_callback_query(self, *_a, **_kw):
                def _dec(fn):
                    self.callback_handlers.append(fn)
                    return fn
                return _dec

        class FakeMsg:
            def __init__(self, *, has_photo: bool = False) -> None:
                self.chat = types.SimpleNamespace(id=777)
                self.photo = object() if has_photo else None
                self.caption = "cap" if has_photo else None
                self.deleted = False
                self.edited_texts = []
                self.edited_captions = []
                self.replied_photos = []
                self.replied_texts = []

            async def reply_photo(self, **kw):
                m = FakeMsg(has_photo=True)
                self.replied_photos.append((kw, m))
                return m

            async def reply_text(self, text, **kw):
                m = FakeMsg(has_photo=False)
                self.replied_texts.append((text, kw, m))
                return m

            async def edit_text(self, text, **kw):
                self.edited_texts.append((text, kw))

            async def edit_caption(self, **kw):
                self.edited_captions.append(kw)

            async def edit_reply_markup(self, *_a, **_kw):
                return None

            async def delete(self):
                self.deleted = True

        fake_app = FakeApp()
        fake_db = types.SimpleNamespace(
            is_authorized=AsyncMock(return_value=True),
            get_user=AsyncMock(return_value=None),
            get_default_options=AsyncMock(return_value={}),
        )
        enqueued_jobs = []

        async def _fake_enqueue(job):
            enqueued_jobs.append(job)
            return len(enqueued_jobs)

        fake_queue = types.SimpleNamespace(enqueue=_fake_enqueue)
        fake_cfg = types.SimpleNamespace(owner_id=1)

        register_pcgames_handlers(fake_app, fake_cfg, fake_db, fake_queue)
        cb_handler = fake_app.callback_handlers[0]

        search_id = "pgs_test1"
        post_url = "https://www.gamezfull.com/grand-theft-auto-the-trilogy-2021-pc-full-espanol-mg/"
        pending_pcgames_searches[search_id] = {
            "ts": 9e12,
            "query": "gta",
            "results": [gamezfull.GamezfullSearchResult(title="GTA Trilogy", url=post_url)],
            "page": 0,
            "user_id": 1,
        }

        async def _run_flow():
            list_msg = FakeMsg(has_photo=False)
            cb_sel = types.SimpleNamespace(
                data=f"pcgames:sel:{search_id}:0",
                from_user=types.SimpleNamespace(id=1, username="tester", first_name="Tester"),
                message=list_msg,
                answer=AsyncMock(),
            )
            with (
                patch.object(gamezfull, "_fetch_gamezfull_html", new=AsyncMock(return_value=SAMPLE_LIVE_POST_HTML)),
                patch.object(gamezfull, "_fetch_external_paste_html", new=AsyncMock(return_value=SAMPLE_GRATISPASTE_HTML)),
            ):
                await cb_handler(fake_app, cb_sel)

            self.assertEqual(len(list_msg.replied_photos), 1)
            self.assertTrue(list_msg.deleted)
            self.assertEqual(len(pending_pcgames_details), 1)
            details_id = next(iter(pending_pcgames_details))
            photo_msg = list_msg.replied_photos[0][1]

            cb_dl = types.SimpleNamespace(
                data=f"pcgames:dl:{details_id}:0",
                from_user=types.SimpleNamespace(id=1, username="tester", first_name="Tester"),
                message=photo_msg,
                answer=AsyncMock(),
            )
            await cb_handler(fake_app, cb_dl)
            self.assertEqual(len(photo_msg.edited_captions), 1)

            cb_dest = types.SimpleNamespace(
                data=f"pcgames:dest:{details_id}:0:ls",
                from_user=types.SimpleNamespace(id=1, username="tester", first_name="Tester"),
                message=photo_msg,
                answer=AsyncMock(),
            )
            await cb_handler(fake_app, cb_dest)
            self.assertEqual(len(enqueued_jobs), 1)
            job = enqueued_jobs[0]
            self.assertEqual(job.source_url, post_url)
            self.assertTrue(job.save_to_server)
            self.assertFalse(job.expect_video)
            self.assertEqual(job.preferred_provider, "mediafire")

        asyncio.run(_run_flow())

    def test_gamezfull_site_handler(self) -> None:
        handler = GamezfullHandler()
        self.assertEqual(handler.name, "gamezfull")
        self.assertFalse(handler.handles_download)
        self.assertTrue(handler.matches("https://www.gamezfull.com/game-pc/"))
        self.assertFalse(handler.matches("https://example.com/"))

    def test_gamezfull_download_bypasses_site_handler_and_uses_dedicated_flow(self) -> None:
        import tempfile
        from core import uploader
        from sites import registry

        post_url = "https://www.gamezfull.com/spider-man-2001-pc/"
        fake_post = gamezfull.GamezfullPost(
            title="Spider-Man (2001)",
            url=post_url,
            release_tag="",
            downloads=[
                gamezfull.GamezfullDownloadOption(
                    option_id="opt_pd",
                    provider="pixeldrain",
                    label="💧 Pixeldrain · 1 Link",
                    kind="single",
                    urls=["https://pixeldrain.com/u/EAzxK5AT"],
                )
            ],
        )

        async def _run() -> Path:
            with tempfile.TemporaryDirectory() as td:
                dest_dir = Path(td)
                out_bin = dest_dir / "Spider-Man (2001).iso"
                out_bin.write_bytes(b"ISO_DATA")

                handler = GamezfullHandler()
                registry.register_site_handler(handler)
                try:
                    with (
                        patch.object(uploader, "fetch_gamezfull_post", new=AsyncMock(return_value=fake_post)),
                        patch.object(
                            uploader,
                            "_download_with_site_handler",
                            new=AsyncMock(side_effect=AssertionError("No debe usar SiteHandler genérico")),
                        ),
                        patch.object(
                            uploader,
                            "resolve_host_link",
                            new=AsyncMock(
                                return_value=types.SimpleNamespace(
                                    host="pixeldrain",
                                    direct_url="https://pixeldrain.com/api/file/EAzxK5AT?download",
                                    filename="SM2001.iso",
                                    headers={},
                                    size_bytes=8,
                                )
                            ),
                        ) as m_resolve,
                        patch.object(uploader, "_head_direct_url", new=AsyncMock(return_value=(False, 8, "SM2001.iso"))),
                        patch.object(uploader, "_stream_direct_http_or_curl", new=AsyncMock(return_value=out_bin)),
                    ):
                        res = await uploader.download_from_url(
                            post_url,
                            dest_dir,
                            dest_dir,
                            asyncio.Event(),
                        )
                        self.assertEqual(m_resolve.await_count, 1)
                        return res
                finally:
                    registry.unregister_site_handler(handler)

        res_path = asyncio.run(_run())
        self.assertEqual(res_path.suffix.lower(), ".iso")

    def test_buzzheavier_and_megaup_403_escalate_to_browser(self) -> None:
        from core import host_extractors

        async def _run() -> None:
            with patch.object(
                host_extractors,
                "_http_get_text",
                new=AsyncMock(return_value=(403, "cf challenge", {}, "https://buzzheavier.com/abc/download")),
            ):
                with self.assertRaises(host_extractors.BrowserDownloadRequiredError):
                    await host_extractors._extract_buzzheavier("https://buzzheavier.com/abc")
                with self.assertRaises(host_extractors.BrowserDownloadRequiredError):
                    await host_extractors._extract_megaup("https://megaup.net/abc/file.rar")

        asyncio.run(_run())

    def test_transfer_it_decrypts_filename_without_colon_in_key(self) -> None:
        import base64
        import json
        from core import host_extractors, mega_dl

        raw_key = bytes(range(32))
        key_b64 = base64.urlsafe_b64encode(raw_key).decode("ascii").rstrip("=")
        expected_f_key, _ = mega_dl.fold_file_key(raw_key)
        plain = b"MEGA" + json.dumps({"n": "SM2001.GF.COM.rar"}).encode("utf-8")
        plain += b"\x00" * ((16 - (len(plain) % 16)) % 16)

        try:
            from Cryptodome.Cipher import AES  # type: ignore[import-not-found]

            at_bytes = AES.new(expected_f_key, AES.MODE_CBC, iv=b"\x00" * 16).encrypt(plain)
            use_real_aes = True
        except ImportError:
            at_bytes = plain
            use_real_aes = False

        at_b64 = base64.urlsafe_b64encode(at_bytes).decode("ascii").rstrip("=")
        fake_f = [{"f": [{"h": "node123", "t": 0, "s": 1024, "a": at_b64, "k": key_b64}]}]
        fake_g = [{"g": "https://cdn.transfer.it/dl/node123", "s": 1024}]

        class _FakeResp:
            def __init__(self, status: int, payload: object) -> None:
                self.status = status
                self._payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def json(self, content_type=None):
                return self._payload

        class _FakeSess:
            def __init__(self, *a, **kw) -> None:
                self._n = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            def post(self, *a, **kw):
                self._n += 1
                return _FakeResp(200, fake_f if self._n == 1 else fake_g)

        async def _run():
            if use_real_aes:
                with patch.object(host_extractors.aiohttp, "ClientSession", _FakeSess):
                    return await host_extractors._extract_transfer_it("https://transfer.it/t/vD7aXfJjlLjS")
            fake_backend = types.SimpleNamespace(
                cbc_decrypt=lambda key, data: data if key == expected_f_key else b""
            )
            with (
                patch.object(host_extractors.aiohttp, "ClientSession", _FakeSess),
                patch.object(mega_dl, "_load_backend", return_value=fake_backend),
            ):
                return await host_extractors._extract_transfer_it("https://transfer.it/t/vD7aXfJjlLjS")

        res = asyncio.run(_run())
        self.assertEqual(res.filename, "SM2001.GF.COM.rar")
        self.assertEqual(res.direct_url, "https://cdn.transfer.it/dl/node123")

    def test_mega_gdrive_multipart_grouping_and_crack_bundling(self) -> None:
        html_paste = """
        <a class="tab-link" href="#tab1">Mediafire</a>
        <a class="tab-link" href="#tab2">MEGA</a>
        <a class="tab-link" href="#tab3">GDrive</a>
        <a class="tab-link" href="#tab4">1 Link</a>
        <div id="tab1" class="tab_content">
          <div class="inner-box">
            <a href="https://www.mediafire.com/file/aaa/Game.part1.rar/file">p1</a>
            <a href="https://www.mediafire.com/file/bbb/Game.part2.rar/file">p2</a>
            <a href="https://www.mediafire.com/file/ccc/Crack+by+voices38.rar/file">crack</a>
          </div>
        </div>
        <div id="tab2" class="tab_content">
          <a href="https://mega.nz/file/ZZZ1#key1">m1</a>
          <a href="https://mega.nz/file/AAA2#key2">m2</a>
          <a href="https://mega.nz/file/BBB3#key3">m3</a>
        </div>
        <div id="tab3" class="tab_content">
          <a href="https://drive.google.com/file/d/ZZZid1/view">g1</a>
          <a href="https://drive.google.com/file/d/AAAid2/view">g2</a>
        </div>
        <div id="tab4" class="tab_content">
          <strong>1fichier</strong> <a href="https://1fichier.com/?one">1f</a>
        </div>
        """
        links = parse_paste_container_html(html_paste, "https://www.gratispaste.com/?v=999")
        opts = gamezfull._group_download_links(links, default_size="40 GB", default_release="ElAmigos")
        by_prov = {(o.provider, o.kind): o for o in opts}
        self.assertNotIn(("mediafire", "single"), by_prov)
        mf = by_prov[("mediafire", "multipart")]
        self.assertEqual(mf.part_count, 3)
        self.assertTrue(mf.urls[-1].endswith("Crack+by+voices38.rar/file"))

        mg = by_prov[("mega", "multipart")]
        self.assertEqual(mg.part_count, 3)
        self.assertEqual(mg.urls[0], "https://mega.nz/file/ZZZ1#key1")

        gd = by_prov[("gdrive", "multipart")]
        self.assertEqual(gd.part_count, 2)
        self.assertEqual(gd.urls[0], "https://drive.google.com/file/d/ZZZid1/view")
        self.assertIn(("1fichier", "single"), by_prov)

    def test_net_guard_build_aiohttp_connector_exists(self) -> None:
        from core import net_guard

        self.assertTrue(callable(getattr(net_guard, "build_aiohttp_connector", None)))
        conn = net_guard.build_aiohttp_connector(limit=6)
        # In test stubs TCPConnector returns a SimpleNamespace, in prod aiohttp.TCPConnector
        self.assertIsNotNone(conn)

    def test_megaup_single_quoted_download_url_extracted(self) -> None:
        from core import host_extractors

        html_mu = (
            "<script>$('.download-timer').html("
            "\"<a class='btn btn--primary' href='https://download.megaup.net/?url=abc123xyz+token'>Download</a>\");</script>"
        )

        async def _run():
            with patch.object(
                host_extractors,
                "_http_get_text",
                new=AsyncMock(
                    return_value=(
                        200,
                        html_mu,
                        {},
                        "https://megaup.net/9d3d/Game.part01.rar",
                    )
                ),
            ):
                return await host_extractors._extract_megaup("https://megaup.net/9d3d/Game.part01.rar")

        res = asyncio.run(_run())
        self.assertEqual(res.host, "megaup")
        self.assertEqual(res.direct_url, "https://download.megaup.net/?url=abc123xyz+token")
        self.assertEqual(res.filename, "Game.part01.rar")

    def test_update_and_crackfix_classified_as_aux_and_vip_tab_skipped(self) -> None:
        paste_html = """
        <a class="tab-link" href="#tab1">Mediafire</a>
        <a class="tab-link" href="#tab2">1 Link</a>
        <a class="tab-link" href="#tab3">Backup Accounts:</a>
        <div id="tab1" class="tab_content">
          <a href="https://www.mediafire.com/file/u1/+Updates+2026-Game.rar/file">upd</a>
          <a href="https://www.mediafire.com/file/p1/Game.part01.rar/file">p1</a>
          <a href="https://www.mediafire.com/file/p2/Game.part02.rar/file">p2</a>
        </div>
        <div id="tab2" class="tab_content">
          <a href="https://pixeldrain.com/u/fix1">CrackFix-Game.rar</a>
        </div>
        <div id="tab3" class="tab_content">
          <div class="gp-vip-locked"><a href="https://www.mediafire.com/file/vip1/vip.rar/file">VIP</a></div>
        </div>
        """
        links = parse_paste_container_html(paste_html, "https://www.gratispaste.com/?v=777")
        self.assertFalse(any("vip1" in u for u, _ in links))
        opts = gamezfull._group_download_links(links, default_size="96.48 GB", default_release="ElAmigos")
        pd_opts = [o for o in opts if o.provider == "pixeldrain"]
        self.assertEqual(len(pd_opts), 1)
        self.assertIn("Update / Crack", pd_opts[0].label)
        self.assertEqual(pd_opts[0].size_text, "")
        mf_opts = [o for o in opts if o.provider == "mediafire"]
        self.assertEqual(len(mf_opts), 1)
        self.assertEqual(mf_opts[0].kind, "multipart")

    def test_gamezfull_multipart_uses_bounded_head_read_and_attempted_urls(self) -> None:
        import tempfile
        from core import uploader

        post_url = "https://www.gamezfull.com/big-game-pc/"
        part_urls = [f"https://megaup.net/id{i}/BigGame.part{i:02d}.rar" for i in range(1, 20)]
        fake_post = gamezfull.GamezfullPost(
            title="Big Game",
            url=post_url,
            downloads=[
                gamezfull.GamezfullDownloadOption(
                    option_id="opt_19",
                    provider="megaup",
                    label="⬆️ MegaUp · 19 partes",
                    kind="multipart",
                    urls=part_urls,
                    part_count=19,
                )
            ],
        )

        async def _run_ok() -> Path:
            with tempfile.TemporaryDirectory() as td:
                dest_dir = Path(td)

                async def _fake_resolve(u: str):
                    fn = Path(u).name
                    return types.SimpleNamespace(
                        host="megaup",
                        direct_url=f"https://download.megaup.net/?url={fn}",
                        filename=fn,
                        headers={},
                        size_bytes=71,
                    )

                async def _fake_stream(_u, out_file, *_a, **_kw):
                    out_file.write_bytes(b"Rar!\x1a\x07\x00" + b"0" * 64)
                    return out_file

                with (
                    patch.object(uploader, "fetch_gamezfull_post", new=AsyncMock(return_value=fake_post)),
                    patch.object(uploader, "resolve_host_link", new=AsyncMock(side_effect=_fake_resolve)),
                    patch.object(uploader, "_head_direct_url", new=AsyncMock(return_value=(False, 71, ""))),
                    patch.object(uploader, "_stream_direct_http_or_curl", new=AsyncMock(side_effect=_fake_stream)),
                    patch.object(uploader, "extract_archive", new=AsyncMock(side_effect=lambda _a, ed, _b, password=None: (ed / "Big Game.iso").write_bytes(b"ISO"))),
                    patch.object(Path, "read_bytes", side_effect=AssertionError("No debe cargar archivos grandes con read_bytes()")),
                ):
                    return await uploader.download_from_url(
                        post_url,
                        dest_dir,
                        dest_dir,
                        asyncio.Event(),
                        preferred_source_url="opt_19",
                    )

        res = asyncio.run(_run_ok())
        self.assertTrue(res.name.endswith(".iso"))

        async def _run_fail() -> None:
            with tempfile.TemporaryDirectory() as td:
                dest_dir = Path(td)
                with (
                    patch.object(uploader, "fetch_gamezfull_post", new=AsyncMock(return_value=fake_post)),
                    patch.object(uploader, "resolve_host_link", new=AsyncMock(side_effect=RuntimeError("HTTP 404"))),
                ):
                    with self.assertRaises(RuntimeError) as ctx:
                        await uploader.download_from_url(
                            post_url,
                            dest_dir,
                            dest_dir,
                            asyncio.Event(),
                            preferred_source_url="opt_19",
                        )
                    self.assertIn("opt_19", getattr(ctx.exception, "attempted_urls", []))

        asyncio.run(_run_fail())

    def test_gamezfull_transfer_it_folder_expands_all_parts(self) -> None:
        import tempfile
        from core import uploader

        post_url = "https://www.gamezfull.com/re4-pc/"
        tf_url = "https://transfer.it/t/fOgzZJ8H3ZbZ"
        fake_post = gamezfull.GamezfullPost(
            title="RE4",
            url=post_url,
            downloads=[
                gamezfull.GamezfullDownloadOption(
                    option_id="opt_tf",
                    provider="transferit",
                    label="🔁 Transfer.it · 1 Link",
                    kind="single",
                    urls=[tf_url],
                    part_count=1,
                )
            ],
        )
        fake_folder = types.SimpleNamespace(
            host="transfer",
            title="Transfer.it",
            items=[
                types.SimpleNamespace(name="RE4.part01.rar", size=100, url=f"{tf_url}#n1", rel_path="RE4.part01.rar"),
                types.SimpleNamespace(name="RE4.part02.rar", size=100, url=f"{tf_url}#n2", rel_path="RE4.part02.rar"),
            ],
        )

        async def _run() -> Path:
            with tempfile.TemporaryDirectory() as td:
                dest_dir = Path(td)
                dl_urls: list[str] = []

                async def _fake_resolve(part_u: str):
                    dl_urls.append(part_u)
                    fn = "RE4.part01.rar" if part_u.endswith("#n1") else "RE4.part02.rar"
                    return types.SimpleNamespace(
                        host="transfer",
                        direct_url=f"https://cdn.transfer.it/dl/{fn}",
                        filename=fn,
                        headers={},
                        size_bytes=39,
                    )

                async def _fake_stream(_u, out_file, *_a, **_kw):
                    out_file.write_bytes(b"Rar!\x1a\x07\x00" + b"0" * 32)
                    return out_file

                with (
                    patch.object(uploader, "fetch_gamezfull_post", new=AsyncMock(return_value=fake_post)),
                    patch.object(uploader, "expand_host_folder", new=AsyncMock(return_value=fake_folder)),
                    patch.object(uploader, "resolve_host_link", new=AsyncMock(side_effect=_fake_resolve)),
                    patch.object(uploader, "_head_direct_url", new=AsyncMock(return_value=(False, 39, ""))),
                    patch.object(uploader, "_stream_direct_http_or_curl", new=AsyncMock(side_effect=_fake_stream)),
                    patch.object(uploader, "extract_archive", new=AsyncMock(side_effect=lambda _a, ed, _b, password=None: (ed / "RE4.iso").write_bytes(b"ISO"))),
                ):
                    out = await uploader.download_from_url(post_url, dest_dir, dest_dir, asyncio.Event())
                self.assertEqual(dl_urls, [f"{tf_url}#n1", f"{tf_url}#n2"])
                return out

        out_p = asyncio.run(_run())
        self.assertTrue(out_p.name.endswith(".iso"))


if __name__ == "__main__":
    unittest.main()

