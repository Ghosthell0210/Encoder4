"""Tests unitarios para el buscador multifuente de libros y los manejadores /libros."""

from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

BOT_ROOT = Path(__file__).resolve().parent.parent
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_external_stubs() -> None:
    if "aiohttp" not in sys.modules:
        try:
            importlib.import_module("aiohttp")
        except ImportError:
            aio = types.ModuleType("aiohttp")
            aio.web = types.SimpleNamespace()
            aio.ClientTimeout = lambda **kw: types.SimpleNamespace(**kw)
            aio.TCPConnector = lambda **kw: types.SimpleNamespace(**kw)
            aio.ClientSession = object
            sys.modules["aiohttp"] = aio

    if "aiosqlite" not in sys.modules:
        try:
            importlib.import_module("aiosqlite")
        except ImportError:
            asql = types.ModuleType("aiosqlite")
            asql.Connection = object
            asql.Row = object
            sys.modules["aiosqlite"] = asql

    if "dotenv" not in sys.modules:
        try:
            importlib.import_module("dotenv")
        except ImportError:
            d = types.ModuleType("dotenv")
            d.load_dotenv = lambda *a, **kw: None
            sys.modules["dotenv"] = d

    if "psutil" not in sys.modules:
        try:
            importlib.import_module("psutil")
        except ImportError:
            ps = types.ModuleType("psutil")
            ps.Error = Exception
            ps.NoSuchProcess = Exception
            ps.AccessDenied = Exception
            ps.ZombieProcess = Exception
            ps.cpu_percent = lambda interval=None: 10.0
            ps.virtual_memory = lambda: types.SimpleNamespace(used=2 * 1024**3, total=8 * 1024**3)
            ps.Process = lambda: types.SimpleNamespace(
                pid=1,
                memory_info=lambda: types.SimpleNamespace(rss=128 * 1024**2),
                children=lambda recursive=True: [],
                cpu_percent=lambda interval=None: 5.0,
            )
            sys.modules["psutil"] = ps

    if "hydrogram" not in sys.modules:
        try:
            importlib.import_module("hydrogram")
        except ImportError:
            h = types.ModuleType("hydrogram")
            h.__path__ = []
            h.Client = object
            sys.modules["hydrogram"] = h

    h_mod = sys.modules.get("hydrogram")
    if h_mod is not None and not getattr(getattr(h_mod, "__spec__", None), "origin", None):
        if not hasattr(h_mod, "idle"):
            h_mod.idle = lambda *a, **kw: asyncio.sleep(0)
        if not hasattr(h_mod, "filters"):
            class _FilterExpr:
                def __init__(self, kind: str = "", val=None) -> None:
                    self.kind = kind
                    self.val = val

                def __and__(self, _other):
                    return self

                def __invert__(self):
                    return self

                def __or__(self, _other):
                    return self

            class _Filters:
                private = _FilterExpr("private")
                text = _FilterExpr("text")
                video = _FilterExpr("video")
                document = _FilterExpr("document")
                animation = _FilterExpr("animation")
                photo = _FilterExpr("photo")

                @staticmethod
                def command(cmds):
                    fe = _FilterExpr("command", cmds)
                    fe.commands = list(cmds) if isinstance(cmds, (list, tuple, set)) else [cmds]
                    return fe

                @staticmethod
                def regex(pat):
                    fe = _FilterExpr("regex", pat)
                    fe.pattern = pat
                    return fe

            h_mod.filters = _Filters()

    if "hydrogram.enums" not in sys.modules:
        try:
            importlib.import_module("hydrogram.enums")
        except ImportError:
            h_enums = types.ModuleType("hydrogram.enums")
            h_enums.ParseMode = types.SimpleNamespace(MARKDOWN="markdown", HTML="html", DISABLED="disabled")
            h_enums.ChatType = types.SimpleNamespace(
                PRIVATE="private", BOT="bot", GROUP="group", SUPERGROUP="supergroup", CHANNEL="channel"
            )
            sys.modules["hydrogram.enums"] = h_enums

    if "hydrogram.errors" not in sys.modules:
        try:
            importlib.import_module("hydrogram.errors")
        except ImportError:
            h_err = types.ModuleType("hydrogram.errors")
            h_err.FloodWait = type("FloodWait", (Exception,), {})
            h_err.BadRequest = type("BadRequest", (Exception,), {})
            h_err.MessageNotModified = type("MessageNotModified", (Exception,), {})
            h_err.PasswordHashInvalid = type("PasswordHashInvalid", (Exception,), {})
            h_err.PhoneCodeExpired = type("PhoneCodeExpired", (Exception,), {})
            h_err.PhoneCodeInvalid = type("PhoneCodeInvalid", (Exception,), {})
            h_err.PhoneNumberInvalid = type("PhoneNumberInvalid", (Exception,), {})
            h_err.SessionPasswordNeeded = type("SessionPasswordNeeded", (Exception,), {})
            sys.modules["hydrogram.errors"] = h_err

    if "hydrogram.types" not in sys.modules:
        try:
            importlib.import_module("hydrogram.types")
        except ImportError:
            h_types = types.ModuleType("hydrogram.types")
            h_types.InlineKeyboardButton = lambda *a, **kw: types.SimpleNamespace(
                text=a[0] if a else kw.get("text", ""),
                callback_data=kw.get("callback_data"),
                url=kw.get("url"),
            )
            h_types.InlineKeyboardMarkup = lambda rows, *a, **kw: types.SimpleNamespace(inline_keyboard=rows)
            h_types.Message = object
            h_types.CallbackQuery = object
            sys.modules["hydrogram.types"] = h_types

    ht_mod = sys.modules.get("hydrogram.types")
    if ht_mod is not None and not getattr(getattr(ht_mod, "__spec__", None), "origin", None):
        if not hasattr(ht_mod, "BotCommand"):
            ht_mod.BotCommand = lambda command, description: types.SimpleNamespace(command=command, description=description)
        if not hasattr(ht_mod, "BotCommandScopeDefault"):
            ht_mod.BotCommandScopeDefault = lambda: types.SimpleNamespace()
        if not hasattr(ht_mod, "BotCommandScopeChat"):
            ht_mod.BotCommandScopeChat = lambda **kw: types.SimpleNamespace(**kw)

    if "hydrogram.file_id" not in sys.modules:
        try:
            importlib.import_module("hydrogram.file_id")
        except ImportError:
            h_fid = types.ModuleType("hydrogram.file_id")
            h_fid.FileId = object
            h_fid.FileType = object
            sys.modules["hydrogram.file_id"] = h_fid

    if "hydrogram.raw" not in sys.modules:
        try:
            importlib.import_module("hydrogram.raw")
        except ImportError:
            h_raw = types.ModuleType("hydrogram.raw")
            h_raw.__path__ = []
            h_raw_fn = types.ModuleType("hydrogram.raw.functions")
            h_raw_fn.__path__ = []
            h_raw_up = types.ModuleType("hydrogram.raw.functions.upload")
            for cls_name in ("GetFile", "SaveBigFilePart", "SaveFilePart"):
                setattr(
                    h_raw_up,
                    cls_name,
                    type(cls_name, (), {"__init__": lambda self, **kw: self.__dict__.update(kw)}),
                )
            h_raw_ty = types.ModuleType("hydrogram.raw.types")

            class _InputFileBase:
                def __init__(self, **kw) -> None:
                    self.__dict__.update(kw)

            h_raw_ty.InputDocumentFileLocation = _InputFileBase
            h_raw_ty.InputFileBig = type("InputFileBig", (_InputFileBase,), {})
            h_raw_ty.InputFile = type("InputFile", (_InputFileBase,), {})

            h_sess = types.ModuleType("hydrogram.session")
            h_sess.Session = object

            sys.modules["hydrogram.raw"] = h_raw
            sys.modules["hydrogram.raw.functions"] = h_raw_fn
            sys.modules["hydrogram.raw.functions.upload"] = h_raw_up
            sys.modules["hydrogram.raw.types"] = h_raw_ty
            sys.modules["hydrogram.session"] = h_sess


_ensure_external_stubs()

from core import books_search, queue_manager, ui_helpers  # noqa: E402
from core.ffmpeg_engine import CompressionOptions  # noqa: E402
from handlers import books_handlers  # noqa: E402


class _FakeApp:
    def __init__(self) -> None:
        self.message_handlers: list[tuple[object, object]] = []
        self.callback_handlers: list[tuple[object, object]] = []

    def on_message(self, flt, group: int = 0):
        def _dec(fn):
            self.message_handlers.append(((flt, group), fn))
            return fn
        return _dec

    def on_callback_query(self, flt):
        def _dec(fn):
            self.callback_handlers.append((flt, fn))
            return fn
        return _dec


class _FakeMsg:
    def __init__(self, text: str = "", user_id: int = 42, chat_id: int = 42, *, photo=None) -> None:
        self.text = text
        self.caption = text if photo else None
        self.photo = photo
        self.from_user = types.SimpleNamespace(id=user_id, username="lector", first_name="Lector")
        self.chat = types.SimpleNamespace(id=chat_id)
        self.replies: list[dict] = []
        self.edits: list[dict] = []
        self.deleted = False
        self.propagation_stopped = False

    async def reply_text(self, text: str, **kwargs):
        sent = _FakeMsg(text, user_id=self.from_user.id, chat_id=self.chat.id)
        self.replies.append({"kind": "text", "text": text, **kwargs, "msg": sent})
        return sent

    async def reply_photo(self, photo: str, caption: str = "", **kwargs):
        sent = _FakeMsg(caption, user_id=self.from_user.id, chat_id=self.chat.id, photo=photo)
        self.replies.append({"kind": "photo", "photo": photo, "caption": caption, **kwargs, "msg": sent})
        return sent

    async def edit_text(self, text: str, **kwargs):
        self.text = text
        self.edits.append({"kind": "text", "text": text, **kwargs})
        return self

    async def edit_caption(self, caption: str = "", **kwargs):
        self.caption = caption
        self.edits.append({"kind": "caption", "caption": caption, **kwargs})
        return self

    async def edit_reply_markup(self, markup):
        self.edits.append({"kind": "markup", "reply_markup": markup})
        return self

    async def delete(self):
        self.deleted = True

    async def stop_propagation(self):
        self.propagation_stopped = True


class _FakeCallbackQuery:
    def __init__(self, data: str, message: _FakeMsg, user_id: int = 42) -> None:
        self.data = data
        self.message = message
        self.from_user = types.SimpleNamespace(id=user_id, username="lector", first_name="Lector")
        self.answers: list[tuple[str, bool]] = []

    async def answer(self, text: str = "", *, show_alert: bool = False):
        self.answers.append((text, show_alert))


class _FakeQueueMgr:
    def __init__(self) -> None:
        self.jobs: list = []

    async def enqueue(self, job) -> int:
        self.jobs.append(job)
        return len(self.jobs)


class TestBooksSearchAndHandlers(unittest.TestCase):
    def setUp(self) -> None:
        books_search.clear_books_cache()
        books_handlers.pending_books_searches.clear()
        books_handlers.pending_books_details.clear()
        books_handlers.awaiting_books_search_users.clear()

    def test_parse_book_query_prefixes(self) -> None:
        self.assertEqual(books_search.parse_book_query("Don Quijote"), ("all", "Don Quijote"))
        self.assertEqual(books_search.parse_book_query("titulo: Cien años de soledad"), ("title", "Cien años de soledad"))
        self.assertEqual(books_search.parse_book_query("TÍTULO:El Principito"), ("title", "El Principito"))
        self.assertEqual(books_search.parse_book_query("autor:Miguel de Cervantes"), ("author", "Miguel de Cervantes"))
        self.assertEqual(books_search.parse_book_query("tema:ciencia ficción"), ("subject", "ciencia ficción"))
        self.assertEqual(books_search.parse_book_query("temática: astronomía"), ("subject", "astronomía"))

    def test_search_books_spanish_only_dedup_and_free_priority(self) -> None:
        requested_urls: list[str] = []

        async def _fake_fetch_json(url: str, *, timeout_sec: float = 12.0):
            requested_urls.append(url)
            if "gutendex.com" in url:
                return {
                    "results": [
                        {
                            "id": 2000,
                            "title": "Don Quijote",
                            "authors": [{"name": "Cervantes Saavedra, Miguel de"}],
                            "languages": ["es"],
                            "subjects": ["Novela española"],
                            "formats": {
                                "application/epub+zip": "https://www.gutenberg.org/ebooks/2000.epub3.images",
                                "text/html": "https://www.gutenberg.org/ebooks/2000.html.images",
                                "image/jpeg": "https://www.gutenberg.org/cache/epub/2000/pg2000.cover.medium.jpg",
                            },
                        },
                        {
                            "id": 996,
                            "title": "Don Quixote",
                            "authors": [{"name": "Cervantes Saavedra, Miguel de"}],
                            "languages": ["en"],
                            "formats": {"application/epub+zip": "https://www.gutenberg.org/ebooks/996.epub3.images"},
                        },
                    ]
                }
            if "openlibrary.org/search.json" in url:
                return {
                    "docs": [
                        {
                            "key": "/works/OL1W",
                            "title": "Don Quijote",
                            "author_name": ["Miguel de Cervantes"],
                            "language": ["spa"],
                            "cover_i": 12345,
                            "first_publish_year": 1605,
                            "ebook_access": "public",
                            "has_fulltext": True,
                            "ia": ["donquijote1605"],
                            "first_sentence": ["En un lugar de la Mancha..."],
                        },
                        {
                            "key": "/works/OL2W",
                            "title": "Spanish Grammar in English",
                            "author_name": ["John Doe"],
                            "language": ["eng"],
                            "cover_i": 54321,
                        },
                    ]
                }
            if "googleapis.com/books/v1/volumes" in url:
                return {
                    "items": [
                        {
                            "id": "gb_paid_es",
                            "volumeInfo": {
                                "title": "Comentarios al Quijote",
                                "authors": ["Crítico Literario"],
                                "language": "es",
                                "publishedDate": "2020",
                                "description": "Ensayo de pago con vista previa parcial.",
                                "imageLinks": {"thumbnail": "http://books.google.com/books/content?id=1"},
                                "infoLink": "http://books.google.com/books?id=1",
                            },
                            "accessInfo": {"viewability": "PARTIAL", "publicDomain": False},
                            "saleInfo": {"saleability": "FOR_SALE"},
                        },
                        {
                            "id": "gb_en",
                            "volumeInfo": {
                                "title": "Don Quixote Companion",
                                "authors": ["Author En"],
                                "language": "en",
                            },
                            "accessInfo": {"viewability": "ALL_PAGES", "publicDomain": True},
                        },
                    ]
                }
            if "archive.org/advancedsearch.php" in url:
                return {
                    "response": {
                        "docs": [
                            {
                                "identifier": "novelas_ejemplares_es",
                                "title": "Novelas ejemplares",
                                "creator": "Miguel de Cervantes",
                                "language": "Spanish",
                                "year": "1910",
                                "format": ["EPUB", "Text PDF"],
                            },
                            {
                                "identifier": "english_only_ia",
                                "title": "English Tales",
                                "creator": "Someone",
                                "language": "English",
                                "format": ["EPUB"],
                            },
                        ]
                    }
                }
            return None

        with mock.patch.object(books_search, "_fetch_json_get", side_effect=_fake_fetch_json):
            mode, clean_q, results, errs = asyncio.run(books_search.search_books("autor:Cervantes"))

        self.assertEqual(mode, "author")
        self.assertEqual(clean_q, "Cervantes")
        self.assertEqual(errs, [])

        # Verifica filtros de idioma español en las peticiones
        self.assertTrue(any("languages=es" in u for u in requested_urls))
        self.assertTrue(any("langRestrict=es" in u for u in requested_urls))
        self.assertTrue(any("language%3ASpanish" in u for u in requested_urls))
        self.assertTrue(any("inauthor%3ACervantes" in u for u in requested_urls))

        # Solo libros en español
        titles = [b.title for b in results]
        self.assertNotIn("Don Quixote", titles)
        self.assertNotIn("Spanish Grammar in English", titles)
        self.assertNotIn("Don Quixote Companion", titles)
        self.assertNotIn("English Tales", titles)

        # Don Quijote debe haberse fusionado (Gutenberg + Open Library) y quedar arriba del libro de pago
        dq = next(b for b in results if "Quijote" in b.title and "Comentarios" not in b.title)
        self.assertIn("gutenberg", dq.sources)
        self.assertIn("openlibrary", dq.sources)
        self.assertTrue(dq.has_direct_ebook)
        self.assertEqual(dq.year, "1605")
        self.assertLess(results.index(dq), next(i for i, b in enumerate(results) if "Comentarios" in b.title))

    def test_fetch_book_details_ia_excludes_drm_and_enriches_ol_description(self) -> None:
        item = books_search.BookItem(
            book_id="bk_test",
            title="Novelas ejemplares",
            authors=["Miguel de Cervantes"],
            language="es",
            primary_source="openlibrary",
            sources=["openlibrary", "internet_archive"],
            work_key="/works/OL999W",
            ia_id="novelas_ejemplares_es",
            is_free=True,
        )

        async def _fake_fetch_json(url: str, *, timeout_sec: float = 12.0):
            if "openlibrary.org/works/OL999W.json" in url:
                return {
                    "description": {"value": "Colección de doce novelas cortas escritas por Miguel de Cervantes entre 1590 y 1612."},
                    "subjects": ["Ficción española", "Clásicos"],
                }
            if "archive.org/metadata/novelas_ejemplares_es" in url:
                return {
                    "metadata": {"title": "Novelas ejemplares"},
                    "files": [
                        {"name": "secret.epub", "format": "EPUB", "private": "true", "size": "1000"},
                        {"name": "drm.lcpl", "format": "LCP Encrypted EPUB", "size": "2000"},
                        {"name": "novelas.epub", "format": "EPUB", "source": "derivative", "size": "1048576"},
                        {"name": "novelas.pdf", "format": "Text PDF", "source": "original", "size": "2097152"},
                    ],
                }
            return None

        with mock.patch.object(books_search, "_fetch_json_get", side_effect=_fake_fetch_json):
            enriched = asyncio.run(books_search.fetch_book_details(item))

        self.assertIn("doce novelas cortas", enriched.description)
        urls = [lk.url for lk in enriched.links]
        self.assertFalse(any("secret.epub" in u or "drm.lcpl" in u for u in urls))
        self.assertTrue(any(u.endswith("/novelas.epub") for u in urls))
        self.assertTrue(any(u.endswith("/novelas.pdf") for u in urls))
        epub_lk = next(lk for lk in enriched.links if lk.url.endswith("/novelas.epub"))
        self.assertEqual(epub_lk.size_text, "1.00 MB")
        self.assertTrue(epub_lk.direct_download)

    def test_pagination_5_per_page_ficha_and_queue_enqueue(self) -> None:
        fake_app = _FakeApp()
        fake_q = _FakeQueueMgr()
        books_handlers.register_books_handlers(
            fake_app, config=types.SimpleNamespace(owner_id=999), queue_mgr=fake_q
        )

        cmd_libros_fn = next(fn for (_flt, fn) in fake_app.message_handlers if getattr(_flt[0], "val", None) == ["libros", "libro"])
        text_input_fn = next(fn for ((flt, grp), fn) in fake_app.message_handlers if grp == -1)
        cb_fn = fake_app.callback_handlers[0][1]

        sample_books = [
            books_search.BookItem(
                book_id=f"bk_{i}",
                title=f"Libro Español {i}",
                authors=[f"Autor {i}"],
                language="es",
                year=str(1900 + i),
                description=f"Descripción detallada del libro {i} en español.",
                cover_url=f"https://covers.openlibrary.org/b/id/{100 + i}-L.jpg",
                primary_source="gutenberg",
                sources=["gutenberg"],
                is_free=True,
                has_direct_ebook=True,
                links=[
                    books_search.BookActionLink(
                        link_id="l0",
                        kind="download_epub",
                        label="EPUB (Gutenberg)",
                        url=f"https://www.gutenberg.org/ebooks/{100 + i}.epub3.images",
                        source="gutenberg",
                        fmt="EPUB",
                        direct_download=True,
                    ),
                    books_search.BookActionLink(
                        link_id="l1",
                        kind="read_online",
                        label="Leer HTML",
                        url=f"https://www.gutenberg.org/ebooks/{100 + i}.html.images",
                        source="gutenberg",
                    ),
                ],
                details_loaded=True,
            )
            for i in range(1, 13)
        ]

        async def _fake_search(raw_q, *, mode_override=None, only_spanish=True, limit=30):
            return (mode_override or "all"), raw_q, sample_books, []

        async def _fake_details(b):
            return b

        async def _scenario() -> None:
            # 1) /libros sin args pone al usuario en espera
            m1 = _FakeMsg("/libros")
            await cmd_libros_fn(fake_app, m1)
            self.assertIn(42, books_handlers.awaiting_books_search_users)
            self.assertIn("HYDROCOMPRESS · BUSCADOR DE LIBROS", m1.replies[0]["text"])

            # 2) El usuario envía consulta en texto plano (grupo -1)
            with mock.patch.object(books_handlers, "search_books", side_effect=_fake_search):
                m2 = _FakeMsg("Cervantes")
                await text_input_fn(fake_app, m2)

            self.assertNotIn(42, books_handlers.awaiting_books_search_users)
            self.assertTrue(m2.propagation_stopped)
            status_msg = m2.replies[0]["msg"]
            last_edit = status_msg.edits[-1]
            self.assertIn("Página 1 de 3 · 12 resultados", last_edit["text"])

            # Página 1 debe tener exactamente 5 botones de libros (callbacks books:sel:...)
            rows = last_edit["reply_markup"].inline_keyboard
            sel_btns_p1 = [b for r in rows for b in r if (b.callback_data or "").startswith("books:sel:")]
            self.assertEqual(len(sel_btns_p1), 5)
            nav_cbs_p1 = [b.callback_data for r in rows for b in r if (b.callback_data or "").startswith("books:page:")]
            self.assertEqual(len(nav_cbs_p1), 1)
            self.assertTrue(nav_cbs_p1[0].endswith(":1"))

            # 3) Avanzar a página 2 (de 0-index 1) y verificar botones Anterior + Siguiente
            search_id = nav_cbs_p1[0].split(":")[2]
            cb_p2 = _FakeCallbackQuery(f"books:page:{search_id}:1", status_msg)
            await cb_fn(fake_app, cb_p2)
            rows_p2 = status_msg.edits[-1]["reply_markup"].inline_keyboard
            nav_cbs_p2 = [b.callback_data for r in rows_p2 for b in r if (b.callback_data or "").startswith("books:page:")]
            self.assertEqual(len(nav_cbs_p2), 2)
            self.assertIn("Página 2 de 3", status_msg.edits[-1]["text"])

            # 4) Seleccionar libro #6 -> ficha con portada + botones URL legales + descarga EPUB
            with mock.patch.object(books_handlers, "fetch_book_details", side_effect=_fake_details):
                cb_sel = _FakeCallbackQuery(f"books:sel:{search_id}:5", status_msg)
                await cb_fn(fake_app, cb_sel)

            photo_replies = [r for r in status_msg.replies if r["kind"] == "photo"]
            self.assertEqual(len(photo_replies), 1)
            self.assertEqual(photo_replies[0]["photo"], "https://covers.openlibrary.org/b/id/106-L.jpg")
            self.assertIn("Libro Español 6", photo_replies[0]["caption"])
            self.assertIn("Descripción detallada", photo_replies[0]["caption"])

            ficha_rows = photo_replies[0]["reply_markup"].inline_keyboard
            dl_btn = next(b for r in ficha_rows for b in r if (b.callback_data or "").startswith("books:dl:"))
            url_btns = [b for r in ficha_rows for b in r if getattr(b, "url", None)]
            self.assertGreaterEqual(len(url_btns), 2)

            # 5) Pulsar descargar -> elegir Enviar a Telegram -> encola CompressionJob EPUB
            ficha_msg = photo_replies[0]["msg"]
            cb_dl = _FakeCallbackQuery(dl_btn.callback_data, ficha_msg)
            await cb_fn(fake_app, cb_dl)
            dest_rows = ficha_msg.edits[-1]["reply_markup"].inline_keyboard
            tg_btn = next(b for r in dest_rows for b in r if (b.callback_data or "").endswith(":tg"))

            cb_dest = _FakeCallbackQuery(tg_btn.callback_data, ficha_msg)
            await cb_fn(fake_app, cb_dest)

            self.assertEqual(len(fake_q.jobs), 1)
            job = fake_q.jobs[0]
            self.assertEqual(job.action_kind, "leech")
            self.assertFalse(job.expect_video)
            self.assertFalse(job.save_to_server)
            self.assertTrue(job.filename.endswith(".epub"))
            self.assertEqual(job.media_meta["category"], "book")
            self.assertEqual(job.media_meta["book_authors"], "Autor 6")

        asyncio.run(_scenario())

    def test_delivery_caption_for_book_and_menu_wiring(self) -> None:
        import ast

        bot_src = (BOT_ROOT / "bot.py").read_text(encoding="utf-8")
        self.assertIn('BotCommand("libros"', bot_src)
        self.assertIn("register_books_handlers(", bot_src)
        ast.parse(bot_src, filename="bot.py")

        menu_kb = ui_helpers.build_main_menu_keyboard(is_owner=False)
        cbs = [b.callback_data for row in menu_kb.inline_keyboard for b in row]
        self.assertIn("menu:libros", cbs)

        with tempfile.TemporaryDirectory() as td:
            epub_p = Path(td) / "Don Quijote - Miguel de Cervantes.epub"
            epub_p.write_bytes(b"epub")
            job = queue_manager.CompressionJob(
                job_id="bk1",
                user_id=1,
                user_label="u",
                chat_id=1,
                status_message=None,
                filename=epub_p.name,
                options=CompressionOptions(send_as_document=True),
                action_kind="leech",
                expect_video=False,
                media_meta={
                    "title": "Don Quijote de la Mancha",
                    "category": "book",
                    "book_authors": "Miguel de Cervantes",
                    "book_source": "Project Gutenberg",
                    "book_language": "Español",
                    "book_format": "EPUB",
                    "overview": "Clásico universal de la literatura en español.",
                },
            )
            cap = queue_manager._build_delivery_caption(
                job,
                action_label="Leech (Sin recodificar)",
                res_lbl="Documento / Archivo",
                in_size=1024 * 1024,
                out_size=1024 * 1024,
                elapsed=4.0,
                output_path=epub_p,
            )
            self.assertIn("📚 **Don Quijote de la Mancha**", cap)
            self.assertIn("• **Autor:** `Miguel de Cervantes`", cap)
            self.assertIn("• **Formato:** `EPUB` · **Idioma:** `Español`", cap)
            self.assertIn("• **Fuente:** `Project Gutenberg`", cap)

    def test_inflight_search_coalescing_and_cache_hit(self) -> None:
        calls: list[str] = []

        async def _fake_fetch(url: str, *, timeout_sec: float = 12.0):
            calls.append(url)
            await asyncio.sleep(0.02)
            if "gutendex.com" in url:
                return {
                    "results": [
                        {
                            "id": 2000,
                            "title": "Don Quijote",
                            "authors": [{"name": "Cervantes, Miguel de"}],
                            "languages": ["es"],
                            "formats": {"application/epub+zip": "https://www.gutenberg.org/ebooks/2000.epub3.images"},
                        }
                    ]
                }
            return {}

        async def _scenario() -> None:
            with mock.patch.object(books_search, "_fetch_json_get", side_effect=_fake_fetch):
                r1, r2 = await asyncio.gather(
                    books_search.search_books("Don Quijote"),
                    books_search.search_books("Don Quijote"),
                )
                first_wave = len(calls)
                self.assertEqual(first_wave, 5)
                self.assertEqual(len(r1[2]), 1)
                self.assertEqual(len(r2[2]), 1)
                r3 = await books_search.search_books("Don Quijote")
                self.assertEqual(len(calls), first_wave)
                self.assertEqual(len(r3[2]), 1)

        asyncio.run(_scenario())

    def test_ia_stopword_pruning_and_openlibrary_cover_default_false(self) -> None:
        from urllib.parse import unquote

        captured_urls: list[str] = []

        async def _fake_fetch(url: str, *, timeout_sec: float = 12.0):
            captured_urls.append(url)
            if "openlibrary.org/search.json" in url:
                return {
                    "docs": [
                        {
                            "key": "/works/OL77W",
                            "title": "Don Quijote de la Mancha",
                            "author_name": ["Miguel de Cervantes"],
                            "language": ["spa"],
                            "cover_i": 98765,
                        }
                    ]
                }
            return {}

        with mock.patch.object(books_search, "_fetch_json_get", side_effect=_fake_fetch):
            _, _, results, _ = asyncio.run(books_search.search_books("Don Quijote de la Mancha"))

        ia_url = next(u for u in captured_urls if "archive.org/advancedsearch.php" in u)
        ia_decoded = unquote(ia_url)
        self.assertIn('"Don"', ia_decoded)
        self.assertIn('"Quijote"', ia_decoded)
        self.assertIn('"Mancha"', ia_decoded)
        self.assertNotIn("de AND", ia_decoded)
        self.assertNotIn("la AND", ia_decoded)

        ol_item = next(b for b in results if "Quijote" in b.title)
        self.assertEqual(ol_item.cover_url, "https://covers.openlibrary.org/b/id/98765-L.jpg?default=false")

    def test_fetch_book_details_short_circuits_without_network(self) -> None:
        item = books_search.BookItem(
            book_id="bk_local_only",
            title="Cuentos Cortos",
            authors=["Autor Prueba"],
            language="es",
            primary_source="google_books",
            sources=["google_books"],
            is_free=True,
        )

        async def _fail_fetch(_url: str, *, timeout_sec: float = 12.0):
            raise AssertionError("No debería consultar red si no hay work_key ni ia_id")

        with mock.patch.object(books_search, "_fetch_json_get", side_effect=_fail_fetch):
            out = asyncio.run(books_search.fetch_book_details(item))

        self.assertTrue(out.details_loaded)

    def test_handlers_cleanup_bounds_pending_caches_and_bot_shutdown(self) -> None:
        for i in range(books_handlers._MAX_PENDING_SEARCHES + 15):
            books_handlers.pending_books_searches[f"s_{i}"] = {"ts": float(10_000_000_000 + i)}
        for i in range(books_handlers._MAX_PENDING_DETAILS + 15):
            books_handlers.pending_books_details[f"d_{i}"] = {"ts": float(10_000_000_000 + i)}

        books_handlers._cleanup_books_caches()

        self.assertEqual(len(books_handlers.pending_books_searches), books_handlers._MAX_PENDING_SEARCHES)
        self.assertEqual(len(books_handlers.pending_books_details), books_handlers._MAX_PENDING_DETAILS)
        self.assertNotIn("s_0", books_handlers.pending_books_searches)
        self.assertIn(f"s_{books_handlers._MAX_PENDING_SEARCHES + 14}", books_handlers.pending_books_searches)
        self.assertNotIn("d_0", books_handlers.pending_books_details)
        self.assertIn(f"d_{books_handlers._MAX_PENDING_DETAILS + 14}", books_handlers.pending_books_details)

        bot_src = (BOT_ROOT / "bot.py").read_text(encoding="utf-8")
        self.assertIn("await close_shared_books_sessions()", bot_src)


if __name__ == "__main__":
    unittest.main()
