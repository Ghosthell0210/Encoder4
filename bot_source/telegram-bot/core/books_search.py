"""Buscador multifuente de libros legales (Open Library, Google Books, Gutenberg e Internet Archive)."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import html as _html
import json
import logging
import os
import re
import time
import unicodedata
import weakref
from typing import Any, Literal, TypeVar
from urllib.parse import quote, urlencode, urlparse

import aiohttp

from core import net_guard
from core.ui_helpers import human_size
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.books_search")

OPENLIBRARY_SEARCH_URL = "https://openlibrary.org/search.json"
OPENLIBRARY_BASE_URL = "https://openlibrary.org"
GOOGLE_BOOKS_VOLUMES_URL = "https://www.googleapis.com/books/v1/volumes"
GUTENDEX_BOOKS_URL = "https://gutendex.com/books"
ARCHIVE_SEARCH_URL = "https://archive.org/advancedsearch.php"
ARCHIVE_METADATA_URL = "https://archive.org/metadata"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_T = TypeVar("_T")

_SEARCH_CACHE: OrderedDict[str, tuple[float, list[BookItem]]] = OrderedDict()
_DETAILS_CACHE: OrderedDict[str, tuple[float, BookItem]] = OrderedDict()
_INFLIGHT_SEARCHES: dict[str, asyncio.Task[tuple[str, list[BookItem], list[str]]]] = {}
_INFLIGHT_DETAILS: dict[str, asyncio.Task[BookItem]] = {}
_SEARCH_TTL_SEC = 240.0
_DETAILS_TTL_SEC = 600.0
_MAX_CACHE_ENTRIES = 80

_RE_HTML_TAGS = re.compile(r"<[^>]+>")
_RE_FILENAME_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_RE_PARENS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_RE_NON_ALNUM = re.compile(r"[^a-z0-9\s]")
_RE_WORD_TOKENS = re.compile(r"[a-z0-9]+")
_RE_IA_TERMS = re.compile(r"[\wáéíóúüñÁÉÍÓÚÜÑ]+")
_RE_YEAR = re.compile(r"(\d{4})")

_QUERY_STOP_WORDS = frozenset({
    "el", "la", "los", "las", "un", "una", "unos", "unas",
    "de", "del", "al", "y", "e", "o", "u", "en", "con", "por", "para",
    "the", "of", "and",
})

_SHARED_AIOHTTP_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)

BookSearchMode = Literal["all", "title", "author", "subject"]
BookLinkKind = Literal["download_epub", "download_pdf", "read_online", "external_page"]

_SPANISH_LANG_TOKENS = frozenset({
    "es",
    "spa",
    "esp",
    "spanish",
    "espanol",
    "español",
    "castellano",
    "castilian",
})

_SOURCE_LABELS = {
    "gutenberg": "Project Gutenberg",
    "internet_archive": "Internet Archive",
    "openlibrary": "Open Library",
    "google_books": "Google Books",
}

_SOURCE_ICONS = {
    "gutenberg": "🏛️",
    "internet_archive": "🗄️",
    "openlibrary": "📖",
    "google_books": "📚",
}

_MODE_PREFIXES: tuple[tuple[tuple[str, ...], BookSearchMode], ...] = (
    (("titulo:", "título:", "title:"), "title"),
    (("autor:", "author:"), "author"),
    (("tema:", "tematica:", "temática:", "subject:", "categoria:", "categoría:"), "subject"),
)


@dataclass(slots=True)
class BookActionLink:
    """Enlace legal de lectura o descarga para un libro."""

    link_id: str
    kind: BookLinkKind
    label: str
    url: str
    source: str
    fmt: str = ""
    direct_download: bool = False
    size_text: str = ""


@dataclass(slots=True)
class BookItem:
    """Ficha unificada de un libro encontrado en APIs públicas."""

    book_id: str
    title: str
    authors: list[str] = field(default_factory=list)
    language: str = "es"
    languages: list[str] = field(default_factory=list)
    year: str = ""
    subjects: list[str] = field(default_factory=list)
    description: str = ""
    cover_url: str = ""
    primary_source: str = ""
    sources: list[str] = field(default_factory=list)
    is_free: bool = False
    has_direct_ebook: bool = False
    isbn: str = ""
    work_key: str = ""
    ia_id: str = ""
    links: list[BookActionLink] = field(default_factory=list)
    score: float = 0.0
    details_loaded: bool = False


def clear_books_cache() -> None:
    _SEARCH_CACHE.clear()
    _DETAILS_CACHE.clear()
    _INFLIGHT_SEARCHES.clear()
    _INFLIGHT_DETAILS.clear()


def _cache_get(
    cache: OrderedDict[str, tuple[float, _T]],
    key: str,
    ttl_sec: float,
    now: float | None = None,
) -> _T | None:
    entry = cache.get(key)
    if entry is None:
        return None
    cur_now = time.time() if now is None else now
    if (cur_now - entry[0]) > ttl_sec:
        cache.pop(key, None)
        return None
    cache.move_to_end(key)
    return entry[1]


def _cache_put(
    cache: OrderedDict[str, tuple[float, _T]],
    key: str,
    value: _T,
    ttl_sec: float,
    now: float | None = None,
) -> None:
    cur_now = time.time() if now is None else now
    if len(cache) >= _MAX_CACHE_ENTRIES:
        expired = [k for k, (ts, _) in cache.items() if (cur_now - ts) > ttl_sec]
        for k in expired:
            cache.pop(k, None)
        while len(cache) >= _MAX_CACHE_ENTRIES:
            cache.popitem(last=False)
    cache[key] = (cur_now, value)
    cache.move_to_end(key)


def source_display_name(source: str) -> str:
    return _SOURCE_LABELS.get((source or "").strip().lower(), (source or "Fuente").title())


def source_icon(source: str) -> str:
    return _SOURCE_ICONS.get((source or "").strip().lower(), "📘")


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def _clean_text(text: str) -> str:
    if not text:
        return ""
    unesc = _html.unescape(str(text))
    no_tags = _RE_HTML_TAGS.sub(" ", unesc)
    return " ".join(no_tags.split()).strip()


def _normalize_lang(raw: str) -> str:
    clean = _strip_accents((raw or "").strip().lower()).replace("_", "-")
    if not clean:
        return ""
    base = clean.split("-", 1)[0]
    if clean in _SPANISH_LANG_TOKENS or base in _SPANISH_LANG_TOKENS:
        return "es"
    if len(base) == 2:
        return base
    if base == "eng":
        return "en"
    if base == "fre" or base == "fra":
        return "fr"
    if base == "por":
        return "pt"
    if base == "ita":
        return "it"
    if base == "ger" or base == "deu":
        return "de"
    return base


def _is_spanish_lang(raw: Any) -> bool:
    if isinstance(raw, (list, tuple, set)):
        return any(_is_spanish_lang(v) for v in raw)
    return _normalize_lang(str(raw or "")) == "es"


def _normalize_author_name(name: str) -> str:
    clean = _clean_text(name)
    if not clean:
        return ""
    if "," in clean:
        parts = [p.strip() for p in clean.split(",") if p.strip()]
        if len(parts) == 2 and not any(ch.isdigit() for ch in parts[1]):
            return f"{parts[1]} {parts[0]}".strip()
    return clean


def _safe_http_url(raw_url: str, *, force_https_hosts: tuple[str, ...] = ()) -> str:
    clean = (raw_url or "").strip()
    if not clean:
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    if clean.startswith("http://"):
        host = (urlparse(clean).hostname or "").lower()
        if any(host == h or host.endswith(f".{h}") for h in force_https_hosts):
            clean = f"https://{clean[7:]}"
    try:
        return _validate_external_url(clean)
    except ValueError:
        return ""


def parse_book_query(raw_query: str) -> tuple[BookSearchMode, str]:
    """Extrae modo opcional ('titulo:', 'autor:', 'tema:') y consulta limpia."""
    clean = " ".join((raw_query or "").split()).strip()
    if not clean:
        return "all", ""
    low = clean.lower()
    low_no_acc = _strip_accents(low)
    for prefixes, mode in _MODE_PREFIXES:
        for pref in prefixes:
            pref_no_acc = _strip_accents(pref)
            if low.startswith(pref):
                return mode, clean[len(pref) :].strip()
            if low_no_acc.startswith(pref_no_acc):
                return mode, clean[len(pref) :].strip()
    return "all", clean


def build_book_filename(title: str, authors: list[str] | None = None, ext: str = ".epub") -> str:
    """Construye un nombre de archivo seguro para descargar libros."""
    clean_ext = ext if str(ext or "").startswith(".") else f".{ext}"
    if clean_ext.lower() not in {".epub", ".pdf", ".txt", ".mobi"}:
        clean_ext = ".epub"
    t = _RE_FILENAME_BAD.sub(" ", _clean_text(title) or "Libro")
    t = " ".join(t.split()).strip(" .")[:90] or "Libro"
    first_author = _clean_text((authors or [""])[0])
    if first_author:
        a = _RE_FILENAME_BAD.sub(" ", first_author)
        a = " ".join(a.split()).strip(" .")[:40]
        if a and a.lower() not in t.lower():
            return f"{t} - {a}{clean_ext}"
    return f"{t}{clean_ext}"


def _is_real_aiohttp_client_session() -> bool:
    cls = getattr(aiohttp, "ClientSession", None)
    return bool(cls is not None and getattr(cls, "__module__", "").startswith("aiohttp"))


async def _get_shared_aiohttp_session() -> aiohttp.ClientSession | None:
    if not _is_real_aiohttp_client_session():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sess = _SHARED_AIOHTTP_SESSIONS.get(loop)
    if sess is not None and not getattr(sess, "closed", True):
        return sess
    connector = net_guard.build_aiohttp_connector(limit=12)
    sess = aiohttp.ClientSession(
        connector=connector,
        timeout=aiohttp.ClientTimeout(total=16, connect=8, sock_read=12),
    )
    _SHARED_AIOHTTP_SESSIONS[loop] = sess
    return sess


async def close_shared_books_sessions() -> None:
    for loop in list(_SHARED_AIOHTTP_SESSIONS.keys()):
        sess = _SHARED_AIOHTTP_SESSIONS.pop(loop, None)
        if sess is not None and not getattr(sess, "closed", True):
            try:
                await sess.close()
            except Exception as exc:
                logger.debug("Error cerrando sesión aiohttp de libros: %s", exc)


async def _fetch_json_get(url: str, *, timeout_sec: float = 12.0) -> dict[str, Any] | list[Any] | None:
    """Ejecuta GET JSON público tolerando proxies del bot y validando URL externa."""
    safe_url = _validate_external_url(url)
    sess = await _get_shared_aiohttp_session()
    if sess is None:
        return None
    headers = {
        "User-Agent": _UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.6",
    }
    active_proxy = net_guard.get_active_proxy(safe_url)
    req_kw: dict[str, Any] = {
        "headers": headers,
        "timeout": aiohttp.ClientTimeout(total=timeout_sec),
        "allow_redirects": True,
    }
    if active_proxy and urlparse(active_proxy).scheme.lower() in {"http", "https"}:
        req_kw["proxy"] = active_proxy

    try:
        async with sess.get(safe_url, **req_kw) as resp:
            if resp.status != 200:
                logger.debug(
                    "API libros %s devolvió HTTP %s",
                    safe_url.split("?", 1)[0][:70],
                    resp.status,
                )
                return None
            raw_text = await resp.text(encoding="utf-8", errors="replace")
            if not raw_text.strip():
                return None
            return json.loads(raw_text)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "Fallo consultando API de libros (%s): %s",
            safe_url.split("?", 1)[0][:70],
            exc,
        )
        return None


def _make_book_id(source: str, seed: str) -> str:
    digest = hashlib.sha1(f"{source}:{seed}".encode("utf-8", errors="ignore")).hexdigest()[:10]
    return f"bk_{digest}"


def _norm_dedup_title(title: str) -> str:
    clean = _strip_accents(_clean_text(title).lower())
    clean = _RE_PARENS.sub(" ", clean)
    clean = clean.split(":", 1)[0]
    clean = _RE_NON_ALNUM.sub(" ", clean)
    words = [w for w in clean.split() if w not in {"el", "la", "los", "las", "un", "una", "the", "a", "an"}]
    return " ".join(words)[:80]


_AUTHOR_STOP_WORDS = frozenset({"de", "del", "la", "las", "los", "el", "y", "van", "von", "da", "do", "dos"})


def _author_tokens(authors: list[str]) -> set[str]:
    out: set[str] = set()
    for a in authors[:2]:
        clean = _strip_accents(_normalize_author_name(a).lower())
        clean = _RE_NON_ALNUM.sub(" ", clean)
        for tok in clean.split():
            if len(tok) >= 3 and tok not in _AUTHOR_STOP_WORDS:
                out.add(tok)
    return out


def _query_match_bonus(item: BookItem, query: str, mode: BookSearchMode) -> float:
    q_norm = _strip_accents(_clean_text(query).lower())
    q_tokens = [t for t in _RE_WORD_TOKENS.findall(q_norm) if len(t) >= 2]
    if not q_tokens:
        return 0.0

    title_norm = _strip_accents(item.title.lower())
    authors_norm = _strip_accents(" ".join(item.authors).lower())
    subj_norm = _strip_accents(" ".join(item.subjects).lower())
    desc_norm = _strip_accents(item.description.lower())

    def _ratio(haystack: str) -> float:
        if not haystack:
            return 0.0
        if q_norm in haystack:
            return 1.35
        hits = sum(1 for tok in q_tokens if tok in haystack)
        return hits / len(q_tokens)

    if mode == "title":
        return _ratio(title_norm) * 45.0 + _ratio(authors_norm) * 5.0
    if mode == "author":
        return _ratio(authors_norm) * 45.0 + _ratio(title_norm) * 6.0
    if mode == "subject":
        return _ratio(subj_norm) * 35.0 + _ratio(title_norm) * 14.0 + _ratio(desc_norm) * 8.0
    return _ratio(title_norm) * 32.0 + _ratio(authors_norm) * 24.0 + _ratio(subj_norm) * 10.0


def _rank_book_item(item: BookItem, query: str, mode: BookSearchMode) -> float:
    score = _query_match_bonus(item, query, mode)
    if item.language == "es":
        score += 35.0
    if item.has_direct_ebook:
        score += 28.0
    elif item.is_free:
        score += 14.0
    if item.cover_url:
        score += 4.0
    if item.description:
        score += 4.0
    if len(item.sources) > 1:
        score += 3.0 * (len(item.sources) - 1)
    return round(score, 2)


async def _search_openlibrary(
    query: str,
    mode: BookSearchMode,
    *,
    only_spanish: bool = True,
    limit: int = 0,
) -> list[BookItem]:
    if mode == "title":
        q_expr = f"title:({query})"
    elif mode == "author":
        q_expr = f"author:({query})"
    elif mode == "subject":
        q_expr = f"subject:({query})"
    else:
        q_expr = query
    if only_spanish:
        q_expr = f"{q_expr} language:spa"

    max_results = int(limit or 0)
    page_size = 50 if max_results <= 0 else max(5, min(50, max_results))
    docs: list[dict[str, Any]] = []
    for pg in range(1, 7):
        params: dict[str, Any] = {
            "q": q_expr,
            "limit": page_size,
            "page": pg,
            "fields": "key,title,author_name,first_publish_year,language,cover_i,isbn,ia,subject,ebook_access,has_fulltext,first_sentence",
        }
        if only_spanish:
            params["lang"] = "es"
        url = f"{OPENLIBRARY_SEARCH_URL}?{urlencode(params)}"
        payload = await _fetch_json_get(url, timeout_sec=9.5)
        if not isinstance(payload, dict):
            break
        batch = payload.get("docs") or []
        if not isinstance(batch, list) or not batch:
            break
        docs.extend(d for d in batch if isinstance(d, dict))
        num_found = int(payload.get("numFound") or payload.get("num_found") or len(docs))
        if len(batch) < page_size or len(docs) >= num_found:
            break
        if max_results > 0 and len(docs) >= max_results:
            break

    out: list[BookItem] = []
    for doc in (docs[:max_results] if max_results > 0 else docs):
        if not isinstance(doc, dict):
            continue
        title = _clean_text(str(doc.get("title") or ""))
        if not title:
            continue
        raw_langs = doc.get("language") or []
        norm_langs = [lg for lg in (_normalize_lang(str(x)) for x in raw_langs) if lg]
        if only_spanish and raw_langs and "es" not in norm_langs:
            continue

        authors = [_normalize_author_name(str(a)) for a in (doc.get("author_name") or []) if str(a).strip()][:4]
        work_key = str(doc.get("key") or "").strip()
        if work_key and not work_key.startswith("/"):
            work_key = f"/{work_key}"

        isbn_list = [str(x).strip() for x in (doc.get("isbn") or []) if str(x).strip()]
        isbn = isbn_list[0] if isbn_list else ""
        cover_i = doc.get("cover_i")
        ia_list = [str(x).strip() for x in (doc.get("ia") or []) if str(x).strip()]
        ia_id = ia_list[0] if ia_list else ""

        cover_url = ""
        if cover_i:
            cover_url = f"https://covers.openlibrary.org/b/id/{cover_i}-L.jpg?default=false"
        elif isbn:
            cover_url = f"https://covers.openlibrary.org/b/isbn/{quote(isbn)}-L.jpg?default=false"
        elif ia_id:
            cover_url = f"https://archive.org/services/img/{quote(ia_id)}"

        first_sentence = doc.get("first_sentence")
        desc = ""
        if isinstance(first_sentence, list) and first_sentence:
            desc = _clean_text(str(first_sentence[0]))
        elif isinstance(first_sentence, dict):
            desc = _clean_text(str(first_sentence.get("value") or ""))
        elif isinstance(first_sentence, str):
            desc = _clean_text(first_sentence)

        ebook_access = str(doc.get("ebook_access") or "").strip().lower()
        has_full = bool(doc.get("has_fulltext"))
        is_free = ebook_access == "public" or (bool(ia_id) and has_full and ebook_access != "borrowable")

        links: list[BookActionLink] = []
        if is_free and ia_id:
            ia_page = _safe_http_url(f"https://archive.org/details/{quote(ia_id)}")
            if ia_page:
                links.append(
                    BookActionLink(
                        link_id="ol_read",
                        kind="read_online",
                        label="Leer en Internet Archive",
                        url=ia_page,
                        source="openlibrary",
                    )
                )
        if work_key:
            ol_page = _safe_http_url(f"{OPENLIBRARY_BASE_URL}{work_key}")
            if ol_page:
                links.append(
                    BookActionLink(
                        link_id="ol_page",
                        kind="external_page",
                        label="Ficha en Open Library",
                        url=ol_page,
                        source="openlibrary",
                    )
                )

        subjects = [_clean_text(str(s)) for s in (doc.get("subject") or [])[:5] if str(s).strip()]
        yr = str(doc.get("first_publish_year") or "").strip()
        lang_main = "es" if ("es" in norm_langs or only_spanish) else (norm_langs[0] if norm_langs else "")

        out.append(
            BookItem(
                book_id=_make_book_id("openlibrary", work_key or title),
                title=title,
                authors=authors,
                language=lang_main,
                languages=norm_langs or ([lang_main] if lang_main else []),
                year=yr,
                subjects=subjects,
                description=desc,
                cover_url=_safe_http_url(cover_url),
                primary_source="openlibrary",
                sources=["openlibrary"],
                is_free=is_free,
                has_direct_ebook=False,
                isbn=isbn,
                work_key=work_key,
                ia_id=ia_id if is_free else "",
                links=links,
            )
        )
    return out


async def _search_google_books(
    query: str,
    mode: BookSearchMode,
    *,
    only_spanish: bool = True,
    limit: int = 0,
) -> list[BookItem]:
    if mode == "title":
        q_expr = f"intitle:{query}"
    elif mode == "author":
        q_expr = f"inauthor:{query}"
    elif mode == "subject":
        q_expr = f"subject:{query}"
    else:
        q_expr = query

    max_results = int(limit or 0)
    api_key = os.getenv("GOOGLE_BOOKS_API_KEY", "").strip()

    def _build_url(free_only: bool, max_res: int, start_idx: int = 0) -> str:
        params: dict[str, Any] = {
            "q": q_expr,
            "maxResults": max(5, min(40, max_res)),
            "startIndex": max(0, int(start_idx)),
            "printType": "books",
        }
        if only_spanish:
            params["langRestrict"] = "es"
        if free_only:
            params["filter"] = "free-ebooks"
        if api_key:
            params["key"] = api_key
        return f"{GOOGLE_BOOKS_VOLUMES_URL}?{urlencode(params)}"

    first_max = 40 if max_results <= 0 else min(40, max_results)
    raw_all, raw_free = await asyncio.gather(
        _fetch_json_get(_build_url(False, first_max, 0), timeout_sec=8.5),
        _fetch_json_get(_build_url(True, min(40, first_max), 0), timeout_sec=8.5),
        return_exceptions=True,
    )

    seen_vol_ids: set[str] = set()
    raw_items: list[dict[str, Any]] = []
    for batch in (raw_free, raw_all):
        if isinstance(batch, BaseException) or not isinstance(batch, dict):
            continue
        for v in batch.get("items") or []:
            if not isinstance(v, dict):
                continue
            vid = str(v.get("id") or "").strip()
            if vid and vid in seen_vol_ids:
                continue
            if vid:
                seen_vol_ids.add(vid)
            raw_items.append(v)

    if isinstance(raw_all, dict):
        all_list = raw_all.get("items") or []
        total_items = int(raw_all.get("totalItems") or len(all_list))
        if len(all_list) >= 40 and total_items > 40 and (max_results <= 0 or len(raw_items) < max_results):
            for start_idx in range(40, min(total_items, 200), 40):
                more_batch = await _fetch_json_get(_build_url(False, 40, start_idx), timeout_sec=8.5)
                if not isinstance(more_batch, dict):
                    break
                more_items = more_batch.get("items") or []
                if not more_items:
                    break
                added = 0
                for v in more_items:
                    if not isinstance(v, dict):
                        continue
                    vid = str(v.get("id") or "").strip()
                    if vid and vid in seen_vol_ids:
                        continue
                    if vid:
                        seen_vol_ids.add(vid)
                    raw_items.append(v)
                    added += 1
                if len(more_items) < 40 or added == 0 or (max_results > 0 and len(raw_items) >= max_results):
                    break

    out: list[BookItem] = []
    for vol in (raw_items[:max_results] if max_results > 0 else raw_items):
        vi = vol.get("volumeInfo") or {}
        ai = vol.get("accessInfo") or {}
        si = vol.get("saleInfo") or {}
        if not isinstance(vi, dict):
            continue

        title = _clean_text(str(vi.get("title") or ""))
        if not title:
            continue
        lang = _normalize_lang(str(vi.get("language") or ""))
        if only_spanish and lang != "es":
            continue

        authors = [_normalize_author_name(str(a)) for a in (vi.get("authors") or []) if str(a).strip()][:4]
        pub_date = str(vi.get("publishedDate") or "").strip()
        m_yr = _RE_YEAR.match(pub_date)
        yr = m_yr.group(1) if m_yr else ""
        desc = _clean_text(str(vi.get("description") or ""))
        subjects = [_clean_text(str(c)) for c in (vi.get("categories") or [])[:5] if str(c).strip()]

        img_links = vi.get("imageLinks") or {}
        cover_raw = ""
        if isinstance(img_links, dict):
            for key in ("extraLarge", "large", "medium", "thumbnail", "smallThumbnail"):
                if img_links.get(key):
                    cover_raw = str(img_links[key])
                    break
        cover_url = _safe_http_url(cover_raw, force_https_hosts=("books.google.com", "googleusercontent.com"))

        isbn = ""
        for ident in vi.get("industryIdentifiers") or []:
            if isinstance(ident, dict) and ident.get("identifier"):
                isbn = str(ident["identifier"]).strip()
                if str(ident.get("type") or "").upper() == "ISBN_13":
                    break

        viewability = str(ai.get("viewability") or "").upper() if isinstance(ai, dict) else ""
        pub_domain = bool(ai.get("publicDomain")) if isinstance(ai, dict) else False
        sale_free = str(si.get("saleability") or "").upper() == "FREE" if isinstance(si, dict) else False

        links: list[BookActionLink] = []
        has_direct = False
        if isinstance(ai, dict):
            epub_info = ai.get("epub") or {}
            if isinstance(epub_info, dict) and epub_info.get("isAvailable"):
                dl_epub = _safe_http_url(
                    str(epub_info.get("downloadLink") or ""),
                    force_https_hosts=("books.google.com",),
                )
                if dl_epub:
                    has_direct = True
                    links.append(
                        BookActionLink(
                            link_id="gb_epub",
                            kind="download_epub",
                            label="EPUB (Google Books)",
                            url=dl_epub,
                            source="google_books",
                            fmt="EPUB",
                            direct_download=True,
                        )
                    )
            pdf_info = ai.get("pdf") or {}
            if isinstance(pdf_info, dict) and pdf_info.get("isAvailable"):
                dl_pdf = _safe_http_url(
                    str(pdf_info.get("downloadLink") or ""),
                    force_https_hosts=("books.google.com",),
                )
                if dl_pdf:
                    has_direct = True
                    links.append(
                        BookActionLink(
                            link_id="gb_pdf",
                            kind="download_pdf",
                            label="PDF (Google Books)",
                            url=dl_pdf,
                            source="google_books",
                            fmt="PDF",
                            direct_download=True,
                        )
                    )
            web_reader = _safe_http_url(
                str(ai.get("webReaderLink") or ""),
                force_https_hosts=("play.google.com", "books.google.com"),
            )
            if web_reader:
                links.append(
                    BookActionLink(
                        link_id="gb_read",
                        kind="read_online",
                        label="Leer en Google Books" if (pub_domain or sale_free or viewability == "ALL_PAGES") else "Vista previa en Google",
                        url=web_reader,
                        source="google_books",
                    )
                )

        info_link = _safe_http_url(
            str(vi.get("infoLink") or vi.get("canonicalVolumeLink") or ""),
            force_https_hosts=("books.google.com",),
        )
        if info_link:
            links.append(
                BookActionLink(
                    link_id="gb_info",
                    kind="external_page",
                    label="Ficha en Google Books",
                    url=info_link,
                    source="google_books",
                )
            )

        is_free = bool(has_direct or pub_domain or sale_free or viewability == "ALL_PAGES")
        vol_id = str(vol.get("id") or title)

        out.append(
            BookItem(
                book_id=_make_book_id("google_books", vol_id),
                title=title,
                authors=authors,
                language=lang or ("es" if only_spanish else ""),
                languages=[lang] if lang else [],
                year=yr,
                subjects=subjects,
                description=desc,
                cover_url=cover_url,
                primary_source="google_books",
                sources=["google_books"],
                is_free=is_free,
                has_direct_ebook=has_direct,
                isbn=isbn,
                links=links,
            )
        )
    return out


async def _search_gutenberg(
    query: str,
    mode: BookSearchMode,
    *,
    only_spanish: bool = True,
    limit: int = 0,
) -> list[BookItem]:
    max_results = int(limit or 0)
    params: dict[str, Any] = {}
    if only_spanish:
        params["languages"] = "es"
    if mode == "subject":
        params["topic"] = query
    else:
        params["search"] = query

    next_url: str = f"{GUTENDEX_BOOKS_URL}?{urlencode(params)}"
    raw_recs: list[dict[str, Any]] = []
    seen_next: set[str] = set()
    for _pg in range(6):
        if not next_url or next_url in seen_next:
            break
        seen_next.add(next_url)
        payload = await _fetch_json_get(next_url, timeout_sec=10.0)
        if not isinstance(payload, dict):
            break
        batch = payload.get("results") or []
        if not isinstance(batch, list) or not batch:
            break
        raw_recs.extend(r for r in batch if isinstance(r, dict))
        if max_results > 0 and len(raw_recs) >= max_results:
            break
        cand_next = str(payload.get("next") or "").strip()
        next_url = cand_next if cand_next.startswith(GUTENDEX_BOOKS_URL) else ""
    if not raw_recs:
        return []

    q_norm = _strip_accents(_clean_text(query).lower())
    q_words = _RE_WORD_TOKENS.findall(q_norm)
    q_match_tokens = [t for t in q_words if len(t) >= 3 and t not in _QUERY_STOP_WORDS] or [t for t in q_words if len(t) >= 2]
    out: list[BookItem] = []
    for rec in raw_recs:
        if not isinstance(rec, dict):
            continue
        title = _clean_text(str(rec.get("title") or ""))
        if not title:
            continue
        langs = [_normalize_lang(str(x)) for x in (rec.get("languages") or []) if str(x).strip()]
        if only_spanish and "es" not in langs:
            continue

        authors = [
            _normalize_author_name(str(a.get("name") or ""))
            for a in (rec.get("authors") or [])
            if isinstance(a, dict) and str(a.get("name") or "").strip()
        ][:4]

        if mode == "author" and authors and q_match_tokens:
            auth_blob = _strip_accents(" ".join(authors).lower())
            if not any(tok in auth_blob for tok in q_match_tokens):
                continue
        elif mode == "title" and q_match_tokens:
            title_blob = _strip_accents(title.lower())
            if not any(tok in title_blob for tok in q_match_tokens):
                continue

        formats = rec.get("formats") or {}
        if not isinstance(formats, dict):
            formats = {}

        cover_url = _safe_http_url(str(formats.get("image/jpeg") or ""))
        links: list[BookActionLink] = []
        has_direct = False

        epub_url = ""
        pdf_url = ""
        html_url = ""
        for mime, f_url in formats.items():
            m_low = str(mime or "").lower()
            u_str = _safe_http_url(str(f_url or ""))
            if not u_str or u_str.lower().endswith(".zip"):
                continue
            if "application/epub+zip" in m_low and not epub_url:
                epub_url = u_str
            elif "application/pdf" in m_low and not pdf_url:
                pdf_url = u_str
            elif m_low.startswith("text/html") and not html_url:
                html_url = u_str

        if epub_url:
            has_direct = True
            links.append(
                BookActionLink(
                    link_id="gt_epub",
                    kind="download_epub",
                    label="EPUB (Gutenberg)",
                    url=epub_url,
                    source="gutenberg",
                    fmt="EPUB",
                    direct_download=True,
                )
            )
        if pdf_url:
            has_direct = True
            links.append(
                BookActionLink(
                    link_id="gt_pdf",
                    kind="download_pdf",
                    label="PDF (Gutenberg)",
                    url=pdf_url,
                    source="gutenberg",
                    fmt="PDF",
                    direct_download=True,
                )
            )
        if html_url:
            links.append(
                BookActionLink(
                    link_id="gt_read",
                    kind="read_online",
                    label="Leer HTML en Gutenberg",
                    url=html_url,
                    source="gutenberg",
                    fmt="HTML",
                )
            )

        gid = str(rec.get("id") or "").strip()
        if gid:
            gut_page = _safe_http_url(f"https://www.gutenberg.org/ebooks/{quote(gid)}")
            if gut_page:
                links.append(
                    BookActionLink(
                        link_id="gt_page",
                        kind="external_page",
                        label="Ficha en Gutenberg",
                        url=gut_page,
                        source="gutenberg",
                    )
                )

        summaries = [_clean_text(str(s)) for s in (rec.get("summaries") or []) if str(s).strip()]
        subjects = [_clean_text(str(s)) for s in (rec.get("subjects") or [])[:5] if str(s).strip()]
        shelves = [_clean_text(str(s)) for s in (rec.get("bookshelves") or [])[:3] if str(s).strip()]
        desc = summaries[0] if summaries else ""
        if not desc and (subjects or shelves):
            tags = subjects[:3] or shelves[:3]
            desc = f"Edición de dominio público en Project Gutenberg. Temas: {', '.join(tags)}."

        out.append(
            BookItem(
                book_id=_make_book_id("gutenberg", gid or title),
                title=title,
                authors=authors,
                language="es" if "es" in langs else (langs[0] if langs else "es"),
                languages=langs or ["es"],
                subjects=subjects,
                description=desc,
                cover_url=cover_url,
                primary_source="gutenberg",
                sources=["gutenberg"],
                is_free=True,
                has_direct_ebook=has_direct,
                links=links,
            )
        )
        if max_results > 0 and len(out) >= max_results:
            break
    return out


async def _search_internet_archive(
    query: str,
    mode: BookSearchMode,
    *,
    only_spanish: bool = True,
    limit: int = 0,
) -> list[BookItem]:
    raw_terms = [t for t in _RE_IA_TERMS.findall(query) if t]
    safe_terms = [
        t for t in raw_terms
        if len(t) >= 3 and _strip_accents(t.lower()) not in _QUERY_STOP_WORDS
    ] or raw_terms
    term_expr = " AND ".join(f'"{t}"' if len(t) > 2 else t for t in safe_terms[:6]) or f'"{query}"'
    if mode == "title":
        field_expr = f"title:({term_expr})"
    elif mode == "author":
        field_expr = f"creator:({term_expr})"
    elif mode == "subject":
        field_expr = f"subject:({term_expr})"
    else:
        field_expr = f"({term_expr})"

    clauses = ["mediatype:texts", field_expr]
    if only_spanish:
        clauses.append("(language:Spanish OR language:spa OR language:es OR language:español OR language:castellano)")
    q_expr = " AND ".join(clauses)

    max_results = int(limit or 0)
    rows_per_page = 50 if max_results <= 0 else max(5, min(50, max_results))
    docs: list[dict[str, Any]] = []
    for pg in range(1, 6):
        query_parts = [
            ("q", q_expr),
            ("output", "json"),
            ("rows", str(rows_per_page)),
            ("page", str(pg)),
            ("sort[]", "downloads desc"),
        ]
        for fl in ("identifier", "title", "creator", "language", "year", "date", "subject", "description", "format"):
            query_parts.append(("fl[]", fl))

        url = f"{ARCHIVE_SEARCH_URL}?{urlencode(query_parts)}"
        payload = await _fetch_json_get(url, timeout_sec=9.5)
        if not isinstance(payload, dict):
            break
        resp_obj = payload.get("response") or {}
        batch = (resp_obj.get("docs") or []) if isinstance(resp_obj, dict) else []
        if not isinstance(batch, list) or not batch:
            break
        docs.extend(d for d in batch if isinstance(d, dict))
        num_found = int(resp_obj.get("numFound") or len(docs)) if isinstance(resp_obj, dict) else len(docs)
        if len(batch) < rows_per_page or len(docs) >= num_found:
            break
        if max_results > 0 and len(docs) >= max_results:
            break

    out: list[BookItem] = []
    for doc in (docs[:max_results] if max_results > 0 else docs):
        if not isinstance(doc, dict):
            continue
        ia_id = str(doc.get("identifier") or "").strip()
        raw_title = doc.get("title")
        if isinstance(raw_title, list):
            raw_title = raw_title[0] if raw_title else ""
        title = _clean_text(str(raw_title or ""))
        if not ia_id or not title:
            continue

        raw_lang = doc.get("language")
        if only_spanish and raw_lang and not _is_spanish_lang(raw_lang):
            continue
        if isinstance(raw_lang, list):
            norm_langs = [lg for lg in (_normalize_lang(str(x)) for x in raw_lang) if lg]
        elif raw_lang:
            lg_one = _normalize_lang(str(raw_lang))
            norm_langs = [lg_one] if lg_one else []
        else:
            norm_langs = ["es"] if only_spanish else []

        raw_creator = doc.get("creator")
        if isinstance(raw_creator, str):
            authors = [_normalize_author_name(raw_creator)] if raw_creator.strip() else []
        elif isinstance(raw_creator, list):
            authors = [_normalize_author_name(str(a)) for a in raw_creator if str(a).strip()][:4]
        else:
            authors = []

        raw_desc = doc.get("description")
        if isinstance(raw_desc, list):
            raw_desc = " ".join(str(x) for x in raw_desc if x)
        desc = _clean_text(str(raw_desc or ""))

        raw_subj = doc.get("subject")
        if isinstance(raw_subj, str):
            subjects = [_clean_text(raw_subj)] if raw_subj.strip() else []
        elif isinstance(raw_subj, list):
            subjects = [_clean_text(str(s)) for s in raw_subj[:5] if str(s).strip()]
        else:
            subjects = []

        raw_yr = str(doc.get("year") or doc.get("date") or "").strip()
        m_yr = _RE_YEAR.match(raw_yr)
        yr = m_yr.group(1) if m_yr else ""

        raw_formats = doc.get("format") or []
        if isinstance(raw_formats, str):
            raw_formats = [raw_formats]
        fmt_lows = [str(f).strip().lower() for f in raw_formats if str(f).strip()]
        has_lcp_only = any("lcp" in f or "encrypted" in f for f in fmt_lows) and not any(
            f in {"epub", "text pdf", "pdf", "additional text pdf"} for f in fmt_lows
        )
        has_open_ebook = (not has_lcp_only) and any(
            f in {"epub", "text pdf", "pdf", "additional text pdf"} for f in fmt_lows
        )

        cover_url = _safe_http_url(f"https://archive.org/services/img/{quote(ia_id)}")
        details_url = _safe_http_url(f"https://archive.org/details/{quote(ia_id)}")
        links: list[BookActionLink] = []
        if details_url:
            links.append(
                BookActionLink(
                    link_id="ia_read",
                    kind="read_online",
                    label="Leer en Internet Archive",
                    url=details_url,
                    source="internet_archive",
                )
            )

        out.append(
            BookItem(
                book_id=_make_book_id("internet_archive", ia_id),
                title=title,
                authors=authors,
                language="es" if "es" in norm_langs else (norm_langs[0] if norm_langs else "es"),
                languages=norm_langs or ["es"],
                year=yr,
                subjects=subjects,
                description=desc,
                cover_url=cover_url,
                primary_source="internet_archive",
                sources=["internet_archive"],
                is_free=not has_lcp_only,
                has_direct_ebook=has_open_ebook,
                ia_id=ia_id if not has_lcp_only else "",
                links=links,
            )
        )
    return out


def _merge_book_items(existing: BookItem, incoming: BookItem) -> None:
    for src in incoming.sources:
        if src not in existing.sources:
            existing.sources.append(src)
    if not existing.authors and incoming.authors:
        existing.authors = list(incoming.authors)
    if not existing.year and incoming.year:
        existing.year = incoming.year
    if not existing.isbn and incoming.isbn:
        existing.isbn = incoming.isbn
    if not existing.work_key and incoming.work_key:
        existing.work_key = incoming.work_key
    if not existing.ia_id and incoming.ia_id:
        existing.ia_id = incoming.ia_id
    if not existing.cover_url and incoming.cover_url:
        existing.cover_url = incoming.cover_url
    elif existing.cover_url and "services/img/" in existing.cover_url and incoming.cover_url and "covers.openlibrary.org" in incoming.cover_url:
        existing.cover_url = incoming.cover_url
    if len(incoming.description) > len(existing.description):
        existing.description = incoming.description
    for subj in incoming.subjects:
        if subj not in existing.subjects and len(existing.subjects) < 6:
            existing.subjects.append(subj)
    for lg in incoming.languages:
        if lg not in existing.languages:
            existing.languages.append(lg)
    if incoming.language == "es":
        existing.language = "es"
    existing.is_free = existing.is_free or incoming.is_free
    existing.has_direct_ebook = existing.has_direct_ebook or incoming.has_direct_ebook

    seen_urls = {lk.url for lk in existing.links}
    for lk in incoming.links:
        if lk.url not in seen_urls:
            seen_urls.add(lk.url)
            existing.links.append(lk)

    if incoming.has_direct_ebook and existing.primary_source != "gutenberg":
        if incoming.primary_source in {"gutenberg", "internet_archive", "google_books"}:
            existing.primary_source = incoming.primary_source


def _sort_book_links(links: list[BookActionLink]) -> list[BookActionLink]:
    kind_prio = {
        "download_epub": 0,
        "download_pdf": 1,
        "read_online": 2,
        "external_page": 3,
    }
    ordered = sorted(
        links,
        key=lambda lk: (kind_prio.get(lk.kind, 9), 0 if lk.direct_download else 1, lk.source),
    )
    for idx, lk in enumerate(ordered):
        lk.link_id = f"l{idx}"
    return ordered


def _merge_and_rank_books(
    buckets: list[list[BookItem]],
    query: str,
    mode: BookSearchMode,
    *,
    limit: int = 30,
) -> list[BookItem]:
    by_title: dict[str, list[tuple[set[str], BookItem]]] = {}
    ranked: list[BookItem] = []
    for items in buckets:
        for item in items:
            t_key = _norm_dedup_title(item.title)
            if not t_key:
                continue
            a_toks = _author_tokens(item.authors)
            candidates = by_title.setdefault(t_key, [])
            matched_entry: tuple[set[str], BookItem] | None = None
            for existing_toks, existing_item in candidates:
                if (not a_toks and not existing_toks) or (a_toks & existing_toks):
                    matched_entry = (existing_toks, existing_item)
                    break
            if matched_entry is not None:
                _merge_book_items(matched_entry[1], item)
                matched_entry[0].update(a_toks)
            else:
                candidates.append((set(a_toks), item))
                ranked.append(item)
    for item in ranked:
        item.links = _sort_book_links(item.links)
        item.score = _rank_book_item(item, query, mode)

    ranked.sort(
        key=lambda b: (
            1 if b.language == "es" else 0,
            1 if b.has_direct_ebook else 0,
            1 if b.is_free else 0,
            b.score,
        ),
        reverse=True,
    )
    return ranked[:limit] if (limit and limit > 0) else ranked


async def search_books(
    raw_query: str,
    *,
    mode_override: BookSearchMode | None = None,
    only_spanish: bool = True,
    limit: int = 0,
) -> tuple[BookSearchMode, str, list[BookItem], list[str]]:
    """Busca libros en paralelo en Open Library, Google Books, Gutenberg e Internet Archive."""
    parsed_mode, clean_query = parse_book_query(raw_query)
    eff_mode: BookSearchMode = mode_override or parsed_mode
    if not clean_query:
        return eff_mode, "", [], []

    max_results = int(limit or 0)
    now = time.time()
    cache_key = f"{eff_mode}:{'es' if only_spanish else 'all'}:{clean_query.lower()}"
    cached_list = _cache_get(_SEARCH_CACHE, cache_key, _SEARCH_TTL_SEC, now)
    if cached_list is not None:
        out_cached = list(cached_list)[:max_results] if max_results > 0 else list(cached_list)
        return eff_mode, clean_query, out_cached, []

    inflight = _INFLIGHT_SEARCHES.get(cache_key)
    if inflight is not None and not inflight.done():
        eff_q, shared_res, shared_errs = await asyncio.shield(inflight)
        out_shared = list(shared_res)[:max_results] if max_results > 0 else list(shared_res)
        return eff_mode, eff_q, out_shared, list(shared_errs)

    async def _run_search_once() -> tuple[str, list[BookItem], list[str]]:
        cur_task = asyncio.current_task()
        try:
            tasks = [
                _search_gutenberg(clean_query, eff_mode, only_spanish=only_spanish, limit=0),
                _search_internet_archive(clean_query, eff_mode, only_spanish=only_spanish, limit=0),
                _search_openlibrary(clean_query, eff_mode, only_spanish=only_spanish, limit=0),
                _search_google_books(clean_query, eff_mode, only_spanish=only_spanish, limit=0),
            ]
            source_names = ["Gutenberg", "Internet Archive", "Open Library", "Google Books"]
            raw_results = await asyncio.gather(*tasks, return_exceptions=True)

            buckets: list[list[BookItem]] = []
            errs: list[str] = []
            for s_name, res in zip(source_names, raw_results):
                if isinstance(res, BaseException):
                    logger.warning("Fuente de libros %s falló (%s): %s", s_name, clean_query[:40], res)
                    errs.append(f"{s_name}: {str(res)[:70]}")
                elif isinstance(res, list):
                    buckets.append(res)

            merged = _merge_and_rank_books(buckets, clean_query, eff_mode, limit=0)
            if merged:
                ts_now = time.time()
                _cache_put(_SEARCH_CACHE, cache_key, merged, _SEARCH_TTL_SEC, ts_now)
                for book_item in merged:
                    _cache_put(_DETAILS_CACHE, book_item.book_id, book_item, _DETAILS_TTL_SEC, ts_now)
            return clean_query, merged, errs
        finally:
            if _INFLIGHT_SEARCHES.get(cache_key) is cur_task:
                _INFLIGHT_SEARCHES.pop(cache_key, None)

    search_task = asyncio.create_task(_run_search_once())
    _INFLIGHT_SEARCHES[cache_key] = search_task
    eff_q, final_res, final_errs = await asyncio.shield(search_task)
    out_final = list(final_res)[:max_results] if max_results > 0 else list(final_res)
    return eff_mode, eff_q, out_final, list(final_errs)


async def fetch_book_details(item: BookItem) -> BookItem:
    """Completa bajo demanda sinopsis (Open Library) y archivos EPUB/PDF sin DRM (Internet Archive)."""
    now = time.time()
    cached_item = _cache_get(_DETAILS_CACHE, item.book_id, _DETAILS_TTL_SEC, now)
    if cached_item is not None and cached_item.details_loaded:
        return cached_item

    need_ol = bool(item.work_key and len(item.description) < 120)
    need_ia = bool(item.ia_id)
    if not need_ol and not need_ia:
        item.links = _sort_book_links(item.links)
        item.details_loaded = True
        _cache_put(_DETAILS_CACHE, item.book_id, item, _DETAILS_TTL_SEC, now)
        return item

    inflight = _INFLIGHT_DETAILS.get(item.book_id)
    if inflight is not None and not inflight.done():
        return await asyncio.shield(inflight)

    async def _enrich_openlibrary() -> None:
        if not item.work_key or len(item.description) >= 120:
            return
        wk = item.work_key if item.work_key.startswith("/") else f"/{item.work_key}"
        data = await _fetch_json_get(f"{OPENLIBRARY_BASE_URL}{wk}.json", timeout_sec=10.0)
        if not isinstance(data, dict):
            return
        raw_desc = data.get("description")
        if isinstance(raw_desc, dict):
            raw_desc = raw_desc.get("value")
        clean_desc = _clean_text(str(raw_desc or ""))
        if len(clean_desc) > len(item.description):
            item.description = clean_desc
        for s in (data.get("subjects") or [])[:5]:
            cs = _clean_text(str(s))
            if cs and cs not in item.subjects and len(item.subjects) < 6:
                item.subjects.append(cs)

    async def _enrich_archive() -> None:
        if not item.ia_id:
            return
        data = await _fetch_json_get(f"{ARCHIVE_METADATA_URL}/{quote(item.ia_id)}", timeout_sec=12.0)
        if not isinstance(data, dict):
            return
        meta = data.get("metadata") or {}
        if isinstance(meta, dict):
            if not item.description and meta.get("description"):
                rd = meta.get("description")
                if isinstance(rd, list):
                    rd = " ".join(str(x) for x in rd if x)
                item.description = _clean_text(str(rd or ""))
            if not item.cover_url:
                item.cover_url = _safe_http_url(f"https://archive.org/services/img/{quote(item.ia_id)}")

        files = data.get("files") or []
        if not isinstance(files, list):
            return

        seen_urls = {lk.url for lk in item.links}
        best_epub: tuple[int, int, str, str] | None = None
        best_pdf: tuple[int, int, str, str] | None = None

        for f in files:
            if not isinstance(f, dict):
                continue
            fname = str(f.get("name") or "").strip()
            if not fname:
                continue
            low_name = fname.lower()
            fmt_str = str(f.get("format") or "").strip()
            fmt_low = fmt_str.lower()

            if str(f.get("private") or "").lower() in {"true", "1"}:
                continue
            if low_name.endswith((".lcpl", ".acsm")) or "lcp" in fmt_low or "encrypted" in fmt_low or "drm" in fmt_low:
                continue

            try:
                sz_bytes = int(f.get("size") or 0)
            except (TypeError, ValueError):
                sz_bytes = 0
            cmp_sz = sz_bytes if sz_bytes > 0 else 10**9
            # Evitar archivos escaneados enormes si existe una edición más ligera
            if low_name.endswith(".epub") or fmt_low == "epub":
                prio = 0 if str(f.get("source") or "").lower() == "original" else 1
                if best_epub is None or (prio, cmp_sz) < (best_epub[0], best_epub[1]):
                    best_epub = (prio, cmp_sz, fname, human_size(sz_bytes) if sz_bytes > 0 else "")
            elif (low_name.endswith(".pdf") and not low_name.endswith("_bw.pdf")) or fmt_low in {"text pdf", "pdf", "additional text pdf"}:
                prio = 0 if "text pdf" in fmt_low else 1
                if best_pdf is None or (prio, cmp_sz) < (best_pdf[0], best_pdf[1]):
                    best_pdf = (prio, cmp_sz, fname, human_size(sz_bytes) if sz_bytes > 0 else "")

        if best_epub is not None:
            epub_u = _safe_http_url(f"https://archive.org/download/{quote(item.ia_id)}/{quote(best_epub[2])}")
            if epub_u and epub_u not in seen_urls:
                seen_urls.add(epub_u)
                item.has_direct_ebook = True
                item.is_free = True
                item.links.append(
                    BookActionLink(
                        link_id="ia_epub",
                        kind="download_epub",
                        label="EPUB (Internet Archive)",
                        url=epub_u,
                        source="internet_archive",
                        fmt="EPUB",
                        direct_download=True,
                        size_text=best_epub[3],
                    )
                )
        if best_pdf is not None:
            pdf_u = _safe_http_url(f"https://archive.org/download/{quote(item.ia_id)}/{quote(best_pdf[2])}")
            if pdf_u and pdf_u not in seen_urls:
                seen_urls.add(pdf_u)
                item.has_direct_ebook = True
                item.is_free = True
                item.links.append(
                    BookActionLink(
                        link_id="ia_pdf",
                        kind="download_pdf",
                        label="PDF (Internet Archive)",
                        url=pdf_u,
                        source="internet_archive",
                        fmt="PDF",
                        direct_download=True,
                        size_text=best_pdf[3],
                    )
                )

    async def _run_details_once() -> BookItem:
        cur_task = asyncio.current_task()
        try:
            enrich_tasks = []
            if need_ol:
                enrich_tasks.append(_enrich_openlibrary())
            if need_ia:
                enrich_tasks.append(_enrich_archive())
            if enrich_tasks:
                await asyncio.gather(*enrich_tasks, return_exceptions=True)
            item.links = _sort_book_links(item.links)
            item.details_loaded = True
            _cache_put(_DETAILS_CACHE, item.book_id, item, _DETAILS_TTL_SEC)
            return item
        finally:
            if _INFLIGHT_DETAILS.get(item.book_id) is cur_task:
                _INFLIGHT_DETAILS.pop(item.book_id, None)

    details_task = asyncio.create_task(_run_details_once())
    _INFLIGHT_DETAILS[item.book_id] = details_task
    return await asyncio.shield(details_task)
