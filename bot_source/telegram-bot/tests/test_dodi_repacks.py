"""Tests unitarios y de flujo completo para DODI Repacks (dodi-repacks.pro), datanodes.to y búsqueda unificada /pcgames."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from tests import test_regression  # noqa: E402
from tests.test_gamezfull import _import_pcgames_handlers  # noqa: E402

test_regression._ensure_external_stubs()
pcgames_handlers = _import_pcgames_handlers()

from core import dodi_repacks, gamezfull, host_extractors, uploader  # noqa: E402
from core.dodi_repacks import (  # noqa: E402
    build_dodi_filename,
    clear_dodi_cache,
    fetch_dodi_post,
    is_dodi_url,
    parse_dodi_post_html,
    parse_dodi_search_html,
)
from core.error_classify import HostLinkError  # noqa: E402
from handlers.pcgames_handlers import (  # noqa: E402
    build_pcgames_search_keyboard,
    format_pcgames_ficha_caption,
    pending_pcgames_details,
    pending_pcgames_searches,
    register_pcgames_handlers,
)
from sites import registry  # noqa: E402
from sites.dodi_site import DodiRepacksHandler  # noqa: E402


SAMPLE_DODI_SEARCH_HTML = """
<html><body>
<main id="main">
  <article id="post-489" class="post-489 post type-post">
    <header class="entry-header">
      <h2 class="entry-title"><a href="https://dodi-repacks.pro/the-witcher-3-wild-hunt-free-download/" rel="bookmark">The Witcher 3: Wild Hunt Complete Edition Free Download (v5.01)</a></h2>
    </header>
    <div class="entry-summary">
      <p>Title: The Witcher 3: Wild Hunt — Complete Edition [DODI Repack] Files Size: 38.7 GB</p>
    </div>
  </article>
  <article id="post-10" class="post-10 post type-post">
    <header class="entry-header">
      <h2 class="entry-title"><a href="https://dodi-repacks.pro/category/rpg/">RPG Category</a></h2>
    </header>
  </article>
</main>
</body></html>
"""

SAMPLE_DODI_POST_HTML = """
<html>
<head>
  <meta property="og:title" content="The Witcher 3: Wild Hunt Complete Edition Free Download (v5.01)" />
</head>
<body>
<h1 class="entry-title">The Witcher 3: Wild Hunt Complete Edition Free Download (v5.01)</h1>
<div class="entry-content">
  <div class="wp-block-image"><figure class="aligncenter">
    <img src="https://dodi-repacks.pro/wp-content/uploads/2026/12/The-Witcher-3-Wild-Hunt-Complete-Edition-Dodi-Repacks-1.jpg" />
  </figure></div>
  <h3 class="wp-block-heading"><strong>Games Information</strong></h3>
  <p class="wp-block-paragraph">
    <strong>Title</strong>: The Witcher 3: Wild Hunt — Remastered — Complete Edition (v5.01 + MULTi18) [DODI Repack]<br>
    <strong>Genre:</strong> RPG<br>
    <strong>Developer:</strong> <a href="https://www.cdprojektred.com/en">CD PROJEKT RED</a><br>
    <strong>Languages:</strong> English, French, Italian, German, Spanish, Etc …<br>
    <strong>Files Size:</strong> 38.7 GB / Single Link Compressed
  </p>
  <h3 class="wp-block-heading"><strong>About The Witcher 3</strong></h3>
  <p>The Witcher 3 invites players into a richly crafted open world as Geralt of Rivia searching for Ciri.</p>
  <h3 class="wp-block-heading"><strong>System Requirements</strong></h3>
  <p><strong>OS:</strong> 64-bit Windows 10<br><strong>Memory:</strong> 8 GB RAM</p>
  <h3 class="wp-block-heading"><strong>Download Links</strong></h3>
  <p><strong><mark>DATANODES –</mark> <a href="https://datanodes.to/zjl0ykorgxcu/The-Witcher-3-Wild-Hunt.zip">Click Here</a></strong></p>
  <p><strong><mark>1FICHIER –</mark> <a href="https://1fichier.com/?ev1ppsut82kgm5v4r1yt">Click Here</a></strong></p>
  <p><strong><mark>BAD –</mark> <a href="https://datanodes.to/download">Click Here</a></strong></p>
  <div class="code-block code-block-2">
    <a href="javascript:void(0)" class="xdl-download-now"><button type="button">DOWNLOAD NOW</button></a>
    <script src="https://edgeload.cyou/?k=abc&amp;v=download-now"></script>
  </div>
</div>
<footer class="entry-footer"></footer>
</body></html>
"""


class TestDodiRepacksEngine(unittest.TestCase):
    def setUp(self) -> None:
        clear_dodi_cache()
        gamezfull.clear_gamezfull_cache()
        pending_pcgames_searches.clear()
        pending_pcgames_details.clear()
        pcgames_handlers.awaiting_pcgames_search_users.clear()

    def test_is_dodi_url_and_site_handler(self) -> None:
        self.assertTrue(is_dodi_url("https://dodi-repacks.pro/the-witcher-3-wild-hunt-free-download/"))
        self.assertTrue(is_dodi_url("https://dodi-repacks.pro/?s=witcher"))
        self.assertFalse(is_dodi_url("https://dodi-repacks.pro/"))
        self.assertFalse(is_dodi_url("https://www.gamezfull.com/gta-v/"))

        h = DodiRepacksHandler()
        self.assertEqual(h.name, "dodi")
        self.assertFalse(h.handles_download)
        self.assertTrue(h.matches("https://dodi-repacks.pro/half-life-2-pc-free-download/"))
        self.assertEqual(host_extractors.identify_file_host("https://datanodes.to/zjl0ykorgxcu/Game.zip"), "datanodes")

    def test_parse_search_and_build_filename(self) -> None:
        items = parse_dodi_search_html(SAMPLE_DODI_SEARCH_HTML)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source_site, "dodi")
        self.assertEqual(items[0].title, "The Witcher 3: Wild Hunt Complete Edition (v5.01)")
        self.assertEqual(items[0].size_text, "38.7 GB")
        fn = build_dodi_filename("The Witcher 3: Wild Hunt", release_tag="DODI Repack", ext=".rar")
        self.assertEqual(fn, "The Witcher 3 Wild Hunt [DODI Repack].rar")

    def test_parse_post_filters_fake_ads_and_bare_datanodes(self) -> None:
        post_url = "https://dodi-repacks.pro/the-witcher-3-wild-hunt-free-download/"
        post = parse_dodi_post_html(SAMPLE_DODI_POST_HTML, post_url)
        self.assertEqual(post.source_site, "dodi")
        self.assertEqual(post.release_tag, "DODI Repack")
        self.assertEqual(post.size_text, "38.7 GB")
        self.assertEqual(post.genres, ["RPG"])
        self.assertIn("Spanish", post.languages)
        self.assertEqual(
            post.poster_url,
            "https://dodi-repacks.pro/wp-content/uploads/2026/12/The-Witcher-3-Wild-Hunt-Complete-Edition-Dodi-Repacks-1.jpg",
        )
        urls_flat = [u for opt in post.downloads for u in opt.urls]
        self.assertEqual(
            urls_flat,
            [
                "https://1fichier.com/?ev1ppsut82kgm5v4r1yt",
                "https://datanodes.to/zjl0ykorgxcu/The-Witcher-3-Wild-Hunt.zip",
            ],
        )

    def test_datanodes_extractor_404_403_and_post_form(self) -> None:
        async def _run() -> None:
            with self.assertRaises(HostLinkError):
                await host_extractors._extract_datanodes("https://datanodes.to/download")

            with patch.object(
                host_extractors,
                "_http_get_text",
                new=AsyncMock(return_value=(404, "Not Found", {}, "https://datanodes.to/abc123/Game.rar")),
            ):
                with self.assertRaises(HostLinkError):
                    await host_extractors._extract_datanodes("https://datanodes.to/abc123/Game.rar")

            with patch.object(
                host_extractors,
                "_http_get_text",
                new=AsyncMock(return_value=(403, "Forbidden", {}, "https://datanodes.to/abc123/Game.rar")),
            ):
                with self.assertRaises(host_extractors.BrowserDownloadRequiredError):
                    await host_extractors._extract_datanodes("https://datanodes.to/abc123/Game.rar")

            form_html = '<form method="post" action="https://datanodes.to/abc123"><input name="op" value="download1"><input name="id" value="abc123"></form>'
            with (
                patch.object(
                    host_extractors,
                    "_http_get_text",
                    new=AsyncMock(return_value=(200, form_html, {}, "https://datanodes.to/abc123/Game.rar")),
                ),
                patch.object(
                    host_extractors,
                    "_http_post_form_text",
                    new=AsyncMock(
                        return_value=(
                            302,
                            "",
                            {"location": "https://cdn01.datanodes.to/files/Game.rar"},
                            "https://cdn01.datanodes.to/files/Game.rar",
                        )
                    ),
                ),
            ):
                res = await host_extractors.resolve_host_link("https://datanodes.to/abc123/Game.rar")
                self.assertIsNotNone(res)
                assert res is not None
                self.assertEqual(res.host, "datanodes")
                self.assertEqual(res.direct_url, "https://cdn01.datanodes.to/files/Game.rar")
                self.assertEqual(res.filename, "Game.rar")

        asyncio.run(_run())

    def test_uploader_probe_and_download_use_dodi_pipeline(self) -> None:
        post_url = "https://dodi-repacks.pro/half-life-2-pc-free-download/"
        fake_post = dodi_repacks.DodiPost(
            title="Half-Life 2",
            url=post_url,
            size_text="4.2 GB",
            downloads=[
                dodi_repacks.DodiDownloadOption(
                    option_id="opt_gf",
                    provider="gofile",
                    label="⚡ GoFile · 1 Link",
                    kind="single",
                    urls=["https://gofile.io/d/7voc4S"],
                )
            ],
        )

        async def _run() -> tuple[object, Path]:
            with tempfile.TemporaryDirectory() as td:
                dest_dir = Path(td)
                out_bin = dest_dir / "Half-Life-2.iso"
                out_bin.write_bytes(b"ISO_DODI")
                handler = DodiRepacksHandler()
                registry.register_site_handler(handler)
                try:
                    with (
                        patch.object(uploader, "fetch_dodi_post", new=AsyncMock(return_value=fake_post)),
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
                                    host="gofile",
                                    direct_url="https://store1.gofile.io/download/web/HL2.iso",
                                    filename="HL2.iso",
                                    headers={},
                                    size_bytes=8,
                                )
                            ),
                        ),
                        patch.object(uploader, "_head_direct_url", new=AsyncMock(return_value=(True, 8, "HL2.iso"))),
                        patch.object(uploader, "_stream_direct_http_or_curl", new=AsyncMock(return_value=out_bin)),
                    ):
                        probe = await uploader.probe_url_info(post_url, dest_dir)
                        dl = await uploader.download_from_url(post_url, dest_dir, dest_dir, asyncio.Event())
                        return probe, dl
                finally:
                    registry.unregister_site_handler(handler)

        probe, dl = asyncio.run(_run())
        self.assertEqual(probe.extractor_key, "dodi")
        self.assertTrue(probe.is_non_video)
        self.assertEqual(dl.name, "Half-Life 2 [DODI Repack].iso")

    def test_pcgames_unified_search_and_dodi_callbacks(self) -> None:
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
            def __init__(self, text: str = "", *, has_photo: bool = False) -> None:
                self.chat = types.SimpleNamespace(id=555)
                self.from_user = types.SimpleNamespace(id=1, username="tester", first_name="Tester")
                self.text = text
                self.photo = object() if has_photo else None
                self.caption = "cap" if has_photo else None
                self.replied_photos = []
                self.replied_texts = []
                self.edited_texts = []
                self.edited_captions = []

            async def reply_photo(self, **kw):
                m = FakeMsg(has_photo=True)
                self.replied_photos.append((kw, m))
                return m

            async def reply_text(self, text, **kw):
                m = FakeMsg(text=text)
                self.replied_texts.append((text, kw, m))
                return m

            async def edit_text(self, text, **kw):
                self.edited_texts.append((text, kw))

            async def edit_caption(self, **kw):
                self.edited_captions.append(kw)

            async def edit_reply_markup(self, *_a, **_kw):
                return None

            async def delete(self):
                return None

        fake_app = FakeApp()
        fake_db = types.SimpleNamespace(
            is_authorized=AsyncMock(return_value=True),
            get_user=AsyncMock(return_value=None),
            get_default_options=AsyncMock(return_value={}),
        )
        enqueued_jobs = []
        fake_queue = types.SimpleNamespace(enqueue=AsyncMock(side_effect=lambda j: enqueued_jobs.append(j) or len(enqueued_jobs)))
        register_pcgames_handlers(fake_app, types.SimpleNamespace(owner_id=1), fake_db, fake_queue)

        cmd_handler = fake_app.message_handlers[0]
        cb_handler = fake_app.callback_handlers[0]

        async def _run() -> None:
            msg = FakeMsg("/pcgames witcher")
            gz_res = [gamezfull.GamezfullSearchResult(title="Witcher 3 GZ", url="https://www.gamezfull.com/w3/")]
            dodi_res = parse_dodi_search_html(SAMPLE_DODI_SEARCH_HTML)
            with (
                patch.object(pcgames_handlers, "search_gamezfull", new=AsyncMock(return_value=gz_res)),
                patch.object(pcgames_handlers, "search_dodi_repacks", new=AsyncMock(return_value=dodi_res)),
            ):
                await cmd_handler(fake_app, msg)

            self.assertEqual(len(pending_pcgames_searches), 1)
            sid = next(iter(pending_pcgames_searches))
            ctx = pending_pcgames_searches[sid]
            self.assertEqual(len(ctx["results"]), 2)

            kb_all = build_pcgames_search_keyboard(sid, ctx["results"], page=0, active_filter="all")
            self.assertEqual(len(kb_all.inline_keyboard[0]), 3)  # Todos | Gamezfull | DODI

            cb_flt = types.SimpleNamespace(
                data=f"pcgames:flt:{sid}:dodi",
                from_user=msg.from_user,
                message=msg.replied_texts[0][2],
                answer=AsyncMock(),
            )
            await cb_handler(fake_app, cb_flt)
            self.assertEqual(ctx["filter"], "dodi")

            # Seleccionar índice global 1 (el resultado de DODI)
            with patch.object(dodi_repacks, "_fetch_dodi_html", new=AsyncMock(return_value=SAMPLE_DODI_POST_HTML)):
                cb_sel = types.SimpleNamespace(
                    data=f"pcgames:sel:{sid}:1",
                    from_user=msg.from_user,
                    message=msg.replied_texts[0][2],
                    answer=AsyncMock(),
                )
                await cb_handler(fake_app, cb_sel)

            self.assertEqual(len(pending_pcgames_details), 1)
            did = next(iter(pending_pcgames_details))
            photo_msg = msg.replied_texts[0][2].replied_photos[0][1]

            await cb_handler(
                fake_app,
                types.SimpleNamespace(
                    data=f"pcgames:dest:{did}:0:tg",
                    from_user=msg.from_user,
                    message=photo_msg,
                    answer=AsyncMock(),
                ),
            )
            self.assertEqual(len(enqueued_jobs), 1)
            self.assertEqual(enqueued_jobs[0].media_meta["source_site"], "dodi")
            self.assertEqual(enqueued_jobs[0].source_url, "https://dodi-repacks.pro/the-witcher-3-wild-hunt-free-download/")

        asyncio.run(_run())

    def test_user_handlers_imports_build_compucali_search_keyboard(self) -> None:
        from handlers import user_handlers  # noqa: E402

        self.assertTrue(callable(getattr(user_handlers, "build_compucali_search_keyboard", None)))


if __name__ == "__main__":
    unittest.main()
