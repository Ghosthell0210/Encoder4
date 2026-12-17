"""Cliente, buscador, extractor de capítulos y empaquetador para Olympus Scanlation (olympusbiblioteca.com), sin Cloudflare."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import html as html_lib
import logging
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse
import weakref

import aiohttp

from core import net_guard
from core.submanhwa import (
    SubmanhwaChapter,
    SubmanhwaChapterImages,
    SubmanhwaManga,
    SubmanhwaSearchResult,
    detect_image_extension,
)
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.olympus")

OLYMPUS_BASE = "https://olympusbiblioteca.com"
OLYMPUS_HOSTS: frozenset[str] = frozenset({
    "olympusbiblioteca.com",
    "www.olympusbiblioteca.com",
    "olympusxyz.com",
    "www.olympusxyz.com",
})

_OLYMPUS_SERIES_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_OLYMPUS_MANGA_CACHE: dict[str, tuple[float, SubmanhwaManga]] = {}
_OLYMPUS_CATALOG_TTL_SEC = 900.0
_OLYMPUS_MANGA_TTL_SEC = 450.0

_SHARED_AIOHTTP_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)


def clear_olympus_cache() -> None:
    _OLYMPUS_SERIES_CACHE.clear()
    _OLYMPUS_MANGA_CACHE.clear()


async def close_shared_olympus_sessions() -> None:
    for loop in list(_SHARED_AIOHTTP_SESSIONS.keys()):
        sess = _SHARED_AIOHTTP_SESSIONS.pop(loop, None)
        if sess is not None and not getattr(sess, "closed", True):
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Error cerrando sesión aiohttp de Olympus: %s", exc)


def is_olympus_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if host not in OLYMPUS_HOSTS:
        return False
    path = (parsed.path or "").lower().rstrip("/")
    return bool(path)


def is_olympus_chapter_url(url: str) -> bool:
    if not is_olympus_url(url):
        return False
    path = (urlparse(url).path or "").lower().strip("/")
    return "/capitulo/" in f"/{path}/" or "/chapter/" in f"/{path}/" or bool(re.search(r"capitulo/\w+", path))


def is_olympus_series_url(url: str) -> bool:
    if not is_olympus_url(url):
        return False
    if is_olympus_chapter_url(url):
        return False
    path = (urlparse(url).path or "").lower().strip("/")
    parts = [p for p in path.split("/") if p]
    if not parts:
        return False
    return parts[0] in {"series", "comic", "manga", "manhwa"} or any(p.startswith("comic-") for p in parts)


async def _get_shared_aiohttp_session() -> aiohttp.ClientSession:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    sess = _SHARED_AIOHTTP_SESSIONS.get(loop)
    if sess is not None and not getattr(sess, "closed", True):
        return sess
    connector = net_guard.build_aiohttp_connector(limit=10)
    sess = aiohttp.ClientSession(
        connector=connector,
        timeout=aiohttp.ClientTimeout(total=22, connect=10, sock_read=15),
    )
    _SHARED_AIOHTTP_SESSIONS[loop] = sess
    return sess


async def _fetch_olympus_json(url: str) -> dict[str, Any] | list[Any] | None:
    safe_u = _validate_external_url(url)
    await net_guard.acquire_domain_slot(safe_u, min_delay_override=0.2)
    sess = await _get_shared_aiohttp_session()
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Referer": OLYMPUS_BASE,
    }
    try:
        async with sess.get(safe_u, headers=hdrs, allow_redirects=True) as resp:
            if resp.status == 200:
                net_guard.report_domain_success(safe_u)
                return await resp.json(content_type=None)
    except Exception as exc:
        logger.debug("Olympus JSON GET %s falló: %s", safe_u[:80], exc)
    return None


async def _fetch_olympus_html(url: str) -> str:
    safe_u = _validate_external_url(url)
    await net_guard.acquire_domain_slot(safe_u, min_delay_override=0.25)
    sess = await _get_shared_aiohttp_session()
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Referer": OLYMPUS_BASE,
    }
    try:
        async with sess.get(safe_u, headers=hdrs, allow_redirects=True) as resp:
            if resp.status == 200:
                net_guard.report_domain_success(safe_u)
                return (await resp.read()).decode("utf-8", errors="replace")
    except Exception as exc:
        logger.debug("Olympus HTML GET %s falló: %s", safe_u[:80], exc)
    return ""


async def _fetch_all_olympus_series() -> list[dict[str, Any]]:
    cached = _OLYMPUS_SERIES_CACHE.get("all")
    if cached is not None and time.monotonic() - cached[0] < _OLYMPUS_CATALOG_TTL_SEC:
        return cached[1]

    first_page = await _fetch_olympus_json(f"{OLYMPUS_BASE}/api/series?direction=asc&type=comic&page=1")
    if not isinstance(first_page, dict):
        return []

    data_obj = first_page.get("data", {})
    series_meta = data_obj.get("series", {}) if isinstance(data_obj, dict) else {}
    last_page = int(series_meta.get("last_page", 1) or 1)
    items: list[dict[str, Any]] = list(series_meta.get("data", []) or [])

    if last_page > 1:
        sem = asyncio.Semaphore(8)

        async def _fetch_p(p: int) -> list[dict[str, Any]]:
            async with sem:
                res = await _fetch_olympus_json(f"{OLYMPUS_BASE}/api/series?direction=asc&type=comic&page={p}")
                if isinstance(res, dict):
                    d2 = res.get("data", {})
                    s2 = d2.get("series", {}) if isinstance(d2, dict) else {}
                    return list(s2.get("data", []) or [])
                return []

        tasks = [_fetch_p(p) for p in range(2, min(last_page + 1, 65))]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, list):
                items.extend(r)

    if items:
        _OLYMPUS_SERIES_CACHE["all"] = (time.monotonic(), items)
    return items


def _clean_text(raw: str) -> str:
    txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    return " ".join(txt.split()).strip()


def _norm_ascii_tokens(raw: str) -> list[str]:
    import unicodedata
    norm = unicodedata.normalize("NFD", raw or "")
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return [tok for tok in re.split(r"[^a-z0-9]+", stripped.lower()) if tok]


async def search_olympus(query: str, *, limit: int = 0) -> list[SubmanhwaSearchResult]:
    """Busca obras en Olympus Scanlation por similitud de tokens ASCII."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []

    all_series = await _fetch_all_olympus_series()
    if not all_series:
        return []

    q_tokens = _norm_ascii_tokens(clean_q)
    if not q_tokens:
        return []

    scored: list[tuple[int, SubmanhwaSearchResult]] = []
    for s in all_series:
        name = str(s.get("name") or "")
        slug = str(s.get("slug") or "")
        if not name or not slug:
            continue
        name_tokens = set(_norm_ascii_tokens(name))
        slug_tokens = set(_norm_ascii_tokens(slug))
        combined = name_tokens | slug_tokens

        hits = sum(1 for tok in q_tokens if tok in combined or any(tok in st or st in tok for st in combined))
        if hits <= 0:
            continue
        score = hits * 20
        if all(tok in combined for tok in q_tokens):
            score += 50
        if clean_q.lower() in name.lower():
            score += 40

        cover_rel = str(s.get("cover") or "")
        cover_url = f"{OLYMPUS_BASE}{cover_rel}" if cover_rel.startswith("/") else cover_rel
        if not cover_url.startswith(("http://", "https://")):
            cover_url = f"{OLYMPUS_BASE}/img/240/{slug}.jpg"

        status_obj = s.get("status")
        status_txt = str(status_obj.get("name", "Activo") if isinstance(status_obj, dict) else "Activo")
        ch_count = int(s.get("chapter_count", 0) or 0)
        latest_str = f"Capítulos: {ch_count}" if ch_count > 0 else ""

        series_url = f"{OLYMPUS_BASE}/series/comic-{slug}"
        scored.append((
            score,
            SubmanhwaSearchResult(
                title=name,
                url=series_url,
                slug=slug,
                poster_url=cover_url,
                latest_chapter=latest_str,
                status=status_txt,
                source_site="olympus",
            ),
        ))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    results = [item for _, item in scored]
    max_l = int(limit or 0)
    return results[:max_l] if max_l > 0 else results


async def fetch_olympus_manga(url: str) -> SubmanhwaManga:
    """Obtiene la ficha completa y todos los capítulos ordenados de una obra en Olympus."""
    safe_u = _validate_external_url(url)
    parsed = urlparse(safe_u)
    path = parsed.path.strip("/")
    slug = ""
    for seg in path.split("/"):
        if seg.startswith("comic-"):
            slug = seg.replace("comic-", "", 1)
            break
    if not slug:
        parts = [p for p in path.split("/") if p]
        slug = parts[-1] if parts else ""

    api_slug = slug.removeprefix("comic-")
    canonical_url = f"{OLYMPUS_BASE}/series/comic-{api_slug}" if (api_slug and is_olympus_chapter_url(safe_u)) else safe_u
    cache_key = canonical_url.rstrip("/").lower()

    now = time.monotonic()
    for stale_k in [k for k, (ts, _) in _OLYMPUS_MANGA_CACHE.items() if now - ts >= _OLYMPUS_MANGA_TTL_SEC]:
        _OLYMPUS_MANGA_CACHE.pop(stale_k, None)
    cached = _OLYMPUS_MANGA_CACHE.get(cache_key)
    if cached is not None and (now - cached[0]) < _OLYMPUS_MANGA_TTL_SEC:
        return cached[1]

    html_text = await _fetch_olympus_html(canonical_url)
    title = ""
    overview = ""
    poster_url = ""
    author = ""
    status = ""
    genres: list[str] = []

    if html_text:
        m_title = re.search(r"<h1[^>]*>([^<]+)</h1>", html_text, re.IGNORECASE)
        if m_title:
            title = _clean_text(m_title.group(1))
        m_og_t = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
        if not title and m_og_t:
            raw_og = _clean_text(m_og_t.group(1).split("|")[0])
            title = re.sub(r"\s*[-–|·]\s*(?:Capítulo|Cap|Chapter|Episodio|Ep).*$", "", raw_og, flags=re.IGNORECASE).strip()
        m_desc = re.search(r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
        if m_desc:
            overview = _clean_text(m_desc.group(1))
        m_img = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
        if m_img:
            poster_url = str(m_img.group(1)).strip()

    if not title:
        title = slug.replace("-", " ").title()

    # Obtener capítulos desde la API paginada de Olympus
    api_slug = slug.replace("comic-", "", 1)
    first_ch_page = await _fetch_olympus_json(f"{OLYMPUS_BASE}/api/series/{api_slug}/chapters?page=1&direction=asc&type=comic")
    raw_chapters: list[dict[str, Any]] = []
    last_ch_page = 1

    if isinstance(first_ch_page, dict):
        meta_obj = first_ch_page.get("meta", {})
        if isinstance(meta_obj, dict):
            last_ch_page = int(meta_obj.get("last_page", 1) or 1)
        data_ch = first_ch_page.get("data", [])
        if isinstance(data_ch, list):
            raw_chapters.extend(data_ch)

    if last_ch_page > 1:
        sem = asyncio.Semaphore(8)

        async def _fetch_cp(p: int) -> list[dict[str, Any]]:
            async with sem:
                res = await _fetch_olympus_json(f"{OLYMPUS_BASE}/api/series/{api_slug}/chapters?page={p}&direction=asc&type=comic")
                if isinstance(res, dict):
                    d2 = res.get("data", [])
                    return list(d2 if isinstance(d2, list) else [])
                return []

        tasks = [_fetch_cp(p) for p in range(2, min(last_ch_page + 1, 100))]
        res_list = await asyncio.gather(*tasks, return_exceptions=True)
        for r in res_list:
            if isinstance(r, list):
                raw_chapters.extend(r)

    chapters: list[SubmanhwaChapter] = []
    seen_ch_nums: set[float] = set()
    for idx, ch_item in enumerate(raw_chapters, start=1):
        if not isinstance(ch_item, dict):
            continue
        ch_name = str(ch_item.get("name") or ch_item.get("chapter") or str(idx))
        ch_num = None
        try:
            ch_num = float(ch_name.replace(",", "."))
        except ValueError:
            m_num = re.search(r"(\d+(?:\.\d+)?)", ch_name)
            if m_num:
                try:
                    ch_num = float(m_num.group(1))
                except ValueError:
                    pass
        if ch_num is not None and ch_num in seen_ch_nums:
            continue
        if ch_num is not None:
            seen_ch_nums.add(ch_num)

        ch_label = f"Capítulo {ch_name}" if not ch_name.lower().startswith("cap") else ch_name
        ch_url = f"{OLYMPUS_BASE}/series/comic-{api_slug}/capitulo/{ch_name}"
        rel_date = str(ch_item.get("published_at") or "")[:10]

        chapters.append(
            SubmanhwaChapter(
                index=idx,
                label=ch_label,
                url=ch_url,
                chapter_num=ch_num,
                title=ch_label,
                release_date=rel_date,
            )
        )

    chapters.sort(key=lambda c: (c.chapter_num if c.chapter_num is not None else float(c.index)))
    for i, c in enumerate(chapters, start=1):
        c.index = i

    manga = SubmanhwaManga(
        title=title,
        url=canonical_url,
        slug=api_slug or slug,
        poster_url=poster_url,
        overview=overview,
        status=status or "En emisión",
        author=author,
        genres=genres,
        chapters=chapters,
        source_site="olympus",
    )
    _OLYMPUS_MANGA_CACHE[cache_key] = (time.monotonic(), manga)
    return manga


async def fetch_olympus_chapter_images(chapter_url: str) -> SubmanhwaChapterImages:
    """Extrae las imágenes directas del CDN para un capítulo de Olympus Scanlation."""
    safe_u = _validate_external_url(chapter_url)
    html_text = await _fetch_olympus_html(safe_u)
    if not html_text:
        raise RuntimeError(f"No se pudo cargar el capítulo de Olympus: {safe_u[:80]}")

    m_title = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
    full_title = _clean_text(m_title.group(1)) if m_title else "Manga Olympus"
    manga_title = full_title.split(" - ")[0].strip() if " - " in full_title else full_title
    chapter_label = full_title.split(" - ")[-1].strip() if " - " in full_title else "Capítulo"

    # Extraer imágenes del CDN desde el HTML SSR (etiquetas img con ruta /comics/)
    raw_imgs = re.findall(r'<img[^>]+src=["\'](https?://[^"\']+/comics/[^"\']+)["\']', html_text, re.IGNORECASE)
    if not raw_imgs:
        raw_imgs = re.findall(r'https?://[^\s<>"\']+/comics/[^\s<>"\']+\.(?:webp|jpg|jpeg|png)', html_text, re.IGNORECASE)

    images: list[str] = []
    seen: set[str] = set()
    for img_u in raw_imgs:
        clean_i = html_lib.unescape(img_u.strip())
        low = clean_i.lower()
        if any(tok in low for tok in ("logo", "avatar", "favicon", "icon", "thumb")):
            continue
        if clean_i not in seen:
            seen.add(clean_i)
            images.append(clean_i)

    ch_num = None
    m_num = re.search(r"(?:capitulo|chapter|ch)[/\-_]?(\d+(?:\.\d+)?)", safe_u, re.IGNORECASE)
    if m_num:
        try:
            ch_num = float(m_num.group(1))
        except ValueError:
            pass

    manga_url = ""
    m_series = re.search(r"(https?://[^/]+/series/comic-[^/?#]+)", safe_u, re.IGNORECASE)
    if m_series:
        manga_url = m_series.group(1)

    return SubmanhwaChapterImages(
        manga_title=manga_title or "Manga Olympus",
        manga_url=manga_url,
        chapter_label=chapter_label or "Capítulo",
        chapter_url=safe_u,
        chapter_num=ch_num,
        images=images,
    )
