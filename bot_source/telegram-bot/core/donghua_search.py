"""Buscador unificado para las 3 webs de donghua: SeriesDonghua, DonghuaLife y Xiansear."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import html as _html
from html.parser import HTMLParser
import logging
import re
import time
import unicodedata
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urlencode, urljoin, urlparse

import aiohttp

from core import net_guard
from core.ffmpeg_bootstrap import has_curl_cffi

logger = logging.getLogger("hydrocompress.donghua_search")

SERIESDONGHUA_BASE = "https://seriesdonghua.com"
OLD_DONGHUALIFE_BASE = "https://old.donghualife.com"
DONGHUALIFE_BASE = "https://donghualife.com"
XIANSEAR_BASE = "https://www.xiansear.net"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SEARCH_TTL_SEC = 180.0
_MAX_CACHE_ENTRIES = 80
_SEARCH_CACHE: dict[str, tuple[float, list[DonghuaSearchResult]]] = {}

_PREFIX_CLEAN_RE = re.compile(r"^\s*(?:ver(?:\s+donghua)?|donghua)\s+", re.IGNORECASE)
_SUFFIX_CLEAN_RE = re.compile(r"\s+(?:sub\.?\s*espa[ñn]ol|sub\.?\s*esp|hd|online)\s*$", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_XIANSEAR_TYPE_TOKENS = {"pelicula", "película", "serie", "donghua", "ova", "especial"}


@dataclass(slots=True)
class DonghuaSearchResult:
    source_site: str  # "seriesdonghua" | "donghualife" | "xiansear"
    post_id: str
    title: str
    url: str
    post_type: str = "donghua"  # "donghua" | "pelicula"
    year: str = ""
    poster_url: str = ""
    status: str = ""


def clear_donghua_search_cache() -> None:
    _SEARCH_CACHE.clear()


def _strip_accents(raw: str) -> str:
    norm = unicodedata.normalize("NFD", raw or "")
    return "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")


def _stable_id(url: str) -> str:
    return hashlib.sha1((url or "").encode("utf-8", errors="ignore")).hexdigest()[:8]


def _clean_title_fallback(raw: str) -> str:
    txt = " ".join(_html.unescape(raw or "").split()).strip()
    txt = _PREFIX_CLEAN_RE.sub("", txt).strip()
    txt = _SUFFIX_CLEAN_RE.sub("", txt).strip()
    return txt


def _unwrap_image_url(raw_src: str, base_url: str) -> str:
    clean = _html.unescape((raw_src or "").strip())
    if not clean or clean.startswith("data:"):
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    abs_u = urljoin(base_url, clean)
    parsed = urlparse(abs_u)
    if parsed.path.startswith("/_next/image"):
        qs = parse_qs(parsed.query)
        inner = (qs.get("url") or [""])[0].strip()
        if inner:
            inner_u = unquote(inner)
            return urljoin(base_url, inner_u)
    return abs_u


def _first_srcset_url(srcset: str, base_url: str) -> str:
    best = ""
    for part in (srcset or "").split(","):
        tok = part.strip().split(" ", 1)[0].strip()
        if tok:
            best = _unwrap_image_url(tok, base_url)
    return best


async def _fetch_text_http(url: str, *, referer: str = "", timeout_sec: float = 12.0) -> str:
    headers = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    if referer:
        headers["Referer"] = referer

    proxies_total = max(1, len(net_guard.get_net_guard().list_proxies()))
    for attempt in range(min(2, proxies_total)):
        cookies = net_guard.get_cookies_for_url(url)
        proxy = net_guard.get_active_proxy(url)
        await net_guard.acquire_domain_slot(url, min_delay_override=0.4)
        should_retry = False

        if has_curl_cffi():
            try:
                from curl_cffi.requests import AsyncSession

                async with AsyncSession(impersonate="chrome", timeout=timeout_sec) as sess:
                    kw: dict[str, Any] = {
                        "headers": headers,
                        "cookies": cookies or None,
                        "allow_redirects": True,
                    }
                    if proxy:
                        kw["proxy"] = proxy
                    resp = await sess.get(url, **kw)
                    if resp.status_code in {403, 429, 503}:
                        net_guard.report_domain_block(url, status_code=resp.status_code, reason="search block")
                        if proxy and attempt == 0:
                            net_guard.rotate_proxy(proxy, reason=f"HTTP {resp.status_code}")
                            should_retry = True
                        else:
                            return ""
                    elif resp.status_code >= 400:
                        return ""
                    else:
                        if resp.cookies:
                            net_guard.update_cookies(url, dict(resp.cookies.items()))
                        net_guard.report_domain_success(url)
                        return resp.text or ""
            except Exception as exc:
                logger.debug("curl_cffi error en búsqueda donghua (%s): %s", url[:80], exc)
                if proxy and attempt == 0:
                    net_guard.rotate_proxy(proxy, reason=str(exc))
                    continue

        aio_proxy = proxy if proxy and urlparse(proxy).scheme.lower() in {"http", "https"} else None
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with aiohttp.ClientSession(timeout=timeout, cookies=cookies or None) as sess:
                kw_aio: dict[str, Any] = {"headers": headers, "allow_redirects": True}
                if aio_proxy:
                    kw_aio["proxy"] = aio_proxy
                async with sess.get(url, **kw_aio) as resp:
                    if resp.status in {403, 429, 503}:
                        net_guard.report_domain_block(url, status_code=resp.status, reason="search block")
                        if proxy and attempt == 0:
                            net_guard.rotate_proxy(proxy, reason=f"HTTP {resp.status}")
                            should_retry = True
                        else:
                            return ""
                    elif resp.status >= 400:
                        return ""
                    else:
                        text = await resp.text(errors="replace")
                        net_guard.report_domain_success(url)
                        return text
        except Exception as exc:
            logger.debug("aiohttp error en búsqueda donghua (%s): %s", url[:80], exc)
            if proxy and attempt == 0:
                net_guard.rotate_proxy(proxy, reason=str(exc))
                continue
            return ""

        if not should_retry:
            break
    return ""


# ──────────────────────── 1. SERIESDONGHUA.COM ────────────────────────


class _SeriesDonghuaSearchParser(HTMLParser):
    """Extrae tarjetas <article class="donghua-card"> de seriesdonghua.com/buscar.php?s=..."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[DonghuaSearchResult] = []
        self._in_card = False
        self._article_depth = 0
        self._href = ""
        self._anchor_title = ""
        self._poster = ""
        self._in_h3 = False
        self._h3_parts: list[str] = []
        self._in_badge = False
        self._badge_parts: list[str] = []
        self._in_meta = False
        self._meta_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls = set(amap.get("class", "").lower().split())

        if t == "article" and "donghua-card" in cls:
            self._in_card = True
            self._article_depth = 1
            self._href = ""
            self._anchor_title = ""
            self._poster = ""
            self._h3_parts.clear()
            self._badge_parts.clear()
            self._meta_parts.clear()
            return

        if not self._in_card:
            return
        if t == "article":
            self._article_depth += 1
        elif t == "a" and not self._href:
            href = amap.get("href", "").strip()
            if href and not href.startswith("#"):
                self._href = urljoin(f"{SERIESDONGHUA_BASE}/", href)
                self._anchor_title = amap.get("title", "").strip()
        elif t == "img" and not self._poster:
            raw_img = amap.get("data-src") or amap.get("src") or ""
            img_u = _unwrap_image_url(raw_img, SERIESDONGHUA_BASE)
            if img_u:
                self._poster = img_u
        elif t == "h3":
            self._in_h3 = True
            self._h3_parts.clear()
        elif t == "span" and ("badge-tag" in cls or any(c.startswith("badge-") for c in cls)):
            self._in_badge = True
            self._badge_parts.clear()
        elif "card-meta" in cls:
            self._in_meta = True
            self._meta_parts.clear()

    def handle_data(self, data: str) -> None:
        if not self._in_card:
            return
        if self._in_h3:
            self._h3_parts.append(data)
        if self._in_badge:
            self._badge_parts.append(data)
        if self._in_meta:
            self._meta_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_card:
            return
        t = tag.lower()
        if t == "h3" and self._in_h3:
            self._in_h3 = False
        elif t == "span" and self._in_badge:
            self._in_badge = False
        elif t == "div" and self._in_meta:
            self._in_meta = False
        elif t == "article":
            self._article_depth -= 1
            if self._article_depth <= 0:
                self._finalize_card()
                self._in_card = False

    def _finalize_card(self) -> None:
        if not self._href:
            return
        p = urlparse(self._href)
        host = (p.hostname or "").lower()
        if "seriesdonghua.com" not in host:
            return
        h3_txt = " ".join("".join(self._h3_parts).split()).strip()
        title = h3_txt or _clean_title_fallback(self._anchor_title)
        if not title:
            return
        badge = " ".join("".join(self._badge_parts).split()).strip()
        meta_txt = " ".join("".join(self._meta_parts).split()).strip()
        m_y = _YEAR_RE.search(f"{title} {meta_txt}")
        year = m_y.group(1) if m_y else ""
        low_blob = f"{self._href} {meta_txt}".lower()
        ptype = "pelicula" if ("pelicula" in low_blob or "movie" in low_blob) else "donghua"
        self.results.append(
            DonghuaSearchResult(
                source_site="seriesdonghua",
                post_id=_stable_id(self._href),
                title=title,
                url=self._href,
                post_type=ptype,
                year=year,
                poster_url=self._poster,
                status=badge,
            )
        )


def _extract_max_page(html_text: str, param_name: str = "page", *, cap: int = 25) -> int:
    pages = [int(m) for m in re.findall(rf"(?:[?&]|&amp;){re.escape(param_name)}=(\d+)", html_text or "", re.IGNORECASE)]
    return min(max(pages), cap) if pages else 1


async def search_seriesdonghua(query: str, limit: int = 0) -> list[DonghuaSearchResult]:
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []
    max_results = int(limit or 0)
    search_url = f"{SERIESDONGHUA_BASE}/buscar.php?{urlencode({'s': clean_q})}"
    html_text = await _fetch_text_http(search_url, referer=f"{SERIESDONGHUA_BASE}/")
    if not html_text:
        return []

    def _parse_page(doc: str) -> list[DonghuaSearchResult]:
        p = _SeriesDonghuaSearchParser()
        p.feed(doc)
        p.close()
        return p.results

    all_parsed = _parse_page(html_text)
    max_pg = _extract_max_page(html_text, "page", cap=25)
    if max_pg > 1 and (max_results <= 0 or len(all_parsed) < max_results):
        sem = asyncio.Semaphore(5)

        async def _fetch_pg(pg: int) -> str:
            async with sem:
                u = f"{SERIESDONGHUA_BASE}/buscar.php?{urlencode({'s': clean_q, 'page': pg})}"
                return await _fetch_text_http(u, referer=search_url)

        extra_htmls = await asyncio.gather(*[_fetch_pg(pg) for pg in range(2, max_pg + 1)], return_exceptions=True)
        for doc in extra_htmls:
            if isinstance(doc, str) and doc:
                all_parsed.extend(_parse_page(doc))

    seen: set[str] = set()
    out: list[DonghuaSearchResult] = []
    for r in all_parsed:
        nu = r.url.rstrip("/").lower()
        if nu not in seen:
            seen.add(nu)
            out.append(r)
    return out[:max_results] if max_results > 0 else out


# ──────────────────────── 2. DONGHUALIFE.COM ────────────────────────


class _OldDonghuaLifeSearchParser(HTMLParser):
    """Extrae tarjetas dentro de div.view-id-search > div.view-content de old.donghualife.com."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[DonghuaSearchResult] = []
        self._div_depth = 0
        self._search_view_depth = -1
        self._content_depth = -1
        self._row_depth = -1

        self._href = ""
        self._img_alt = ""
        self._poster = ""
        self._in_title_div = False
        self._title_depth = -1
        self._title_parts: list[str] = []
        self._in_fecha_div = False
        self._fecha_depth = -1
        self._fecha_parts: list[str] = []
        self._in_a = False
        self._a_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls = set(amap.get("class", "").lower().split())

        if t == "div":
            self._div_depth += 1
            if self._search_view_depth < 0 and ("view-id-search" in cls or "view-search" in cls):
                self._search_view_depth = self._div_depth
            elif self._search_view_depth > 0 and self._content_depth < 0 and "view-content" in cls:
                self._content_depth = self._div_depth
            elif self._content_depth > 0 and self._row_depth < 0 and "views-row" in cls:
                self._row_depth = self._div_depth
                self._href = ""
                self._img_alt = ""
                self._poster = ""
                self._title_parts.clear()
                self._fecha_parts.clear()
                self._a_parts.clear()
            elif self._row_depth > 0 and "titulo" in cls:
                self._in_title_div = True
                self._title_depth = self._div_depth
                self._title_parts.clear()
            elif self._row_depth > 0 and "fecha" in cls:
                self._in_fecha_div = True
                self._fecha_depth = self._div_depth
                self._fecha_parts.clear()
            return

        if self._row_depth < 0:
            return

        if t == "a" and not self._href:
            href = amap.get("href", "").strip()
            if href and not href.startswith("#"):
                self._href = urljoin(f"{OLD_DONGHUALIFE_BASE}/", href)
                self._in_a = True
                self._a_parts.clear()
        elif t == "img" and not self._poster:
            raw_img = amap.get("data-src") or amap.get("src") or ""
            img_u = _unwrap_image_url(raw_img, OLD_DONGHUALIFE_BASE)
            if img_u:
                self._poster = img_u
            if not self._img_alt:
                self._img_alt = amap.get("alt", "").strip()

    def handle_data(self, data: str) -> None:
        if self._row_depth < 0:
            return
        if self._in_title_div:
            self._title_parts.append(data)
        if self._in_fecha_div:
            self._fecha_parts.append(data)
        if self._in_a:
            self._a_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "a" and self._in_a:
            self._in_a = False
        elif t == "div":
            if self._in_title_div and self._div_depth == self._title_depth:
                self._in_title_div = False
                self._title_depth = -1
            if self._in_fecha_div and self._div_depth == self._fecha_depth:
                self._in_fecha_div = False
                self._fecha_depth = -1
            if self._row_depth > 0 and self._div_depth == self._row_depth:
                self._finalize_row()
                self._row_depth = -1
            if self._content_depth > 0 and self._div_depth == self._content_depth:
                self._content_depth = -1
            if self._search_view_depth > 0 and self._div_depth == self._search_view_depth:
                self._search_view_depth = -1
            self._div_depth = max(0, self._div_depth - 1)

    def _finalize_row(self) -> None:
        if not self._href:
            return
        p = urlparse(self._href)
        if "donghualife.com" not in (p.hostname or "").lower():
            return
        if not any(seg in p.path.lower() for seg in ("/series/", "/movie/", "/anime/", "/pelicula/")):
            return
        title = (
            " ".join("".join(self._title_parts).split()).strip()
            or " ".join("".join(self._a_parts).split()).strip()
            or _clean_title_fallback(self._img_alt)
        )
        if not title:
            return
        fecha_txt = " ".join("".join(self._fecha_parts).split()).strip()
        m_y = _YEAR_RE.search(f"{fecha_txt} {title}")
        year = m_y.group(1) if m_y else ""
        low_path = p.path.lower()
        ptype = "pelicula" if ("/movie/" in low_path or "/pelicula/" in low_path) else "donghua"
        self.results.append(
            DonghuaSearchResult(
                source_site="donghualife",
                post_id=_stable_id(self._href),
                title=title,
                url=self._href,
                post_type=ptype,
                year=year,
                poster_url=self._poster,
            )
        )


class _NewDonghuaLifeSearchParser(HTMLParser):
    """Fallback para donghualife.com/series?q=... (<a class='poster-card ...'>)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[DonghuaSearchResult] = []
        self._in_card = False
        self._a_depth = 0
        self._href = ""
        self._poster = ""
        self._img_alt = ""
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls = set(amap.get("class", "").lower().split())

        if t == "a" and "poster-card" in cls:
            href = amap.get("href", "").strip()
            if href and any(seg in href.lower() for seg in ("/series/", "/peliculas/", "/movie/")):
                self._in_card = True
                self._a_depth = 1
                self._href = urljoin(f"{OLD_DONGHUALIFE_BASE}/", href)
                self._poster = ""
                self._img_alt = ""
                self._text_parts.clear()
                return

        if not self._in_card:
            return
        if t == "a":
            self._a_depth += 1
        elif t == "img" and not self._poster:
            self._img_alt = amap.get("alt", "").strip()
            raw_img = amap.get("src") or ""
            img_u = _unwrap_image_url(raw_img, DONGHUALIFE_BASE)
            if not img_u and amap.get("srcset"):
                img_u = _first_srcset_url(amap.get("srcset", ""), DONGHUALIFE_BASE)
            if img_u:
                self._poster = img_u

    def handle_data(self, data: str) -> None:
        if self._in_card:
            txt = " ".join(data.split()).strip()
            if txt:
                self._text_parts.append(txt)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_card:
            return
        if tag.lower() == "a":
            self._a_depth -= 1
            if self._a_depth <= 0:
                title = self._img_alt or (self._text_parts[0] if self._text_parts else "")
                if self._href and title:
                    low_p = urlparse(self._href).path.lower()
                    ptype = "pelicula" if ("/movie/" in low_p or "/pelicula" in low_p) else "donghua"
                    m_y = _YEAR_RE.search(title)
                    self.results.append(
                        DonghuaSearchResult(
                            source_site="donghualife",
                            post_id=_stable_id(self._href),
                            title=title,
                            url=self._href,
                            post_type=ptype,
                            year=m_y.group(1) if m_y else "",
                            poster_url=self._poster,
                        )
                    )
                self._in_card = False


async def search_donghualife(query: str, limit: int = 0) -> list[DonghuaSearchResult]:
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []
    max_results = int(limit or 0)
    old_url = f"{OLD_DONGHUALIFE_BASE}/search?{urlencode({'search_api_fulltext': clean_q})}"
    html_text = await _fetch_text_http(old_url, referer=f"{OLD_DONGHUALIFE_BASE}/")
    parsed_results: list[DonghuaSearchResult] = []
    if html_text:
        parser = _OldDonghuaLifeSearchParser()
        parser.feed(html_text)
        parser.close()
        parsed_results = list(parser.results)
        # Drupal usa paginación base 0 (page=1 es la página 2)
        old_pages = [int(m) for m in re.findall(r"(?:[?&]|&amp;)page=(\d+)", html_text, re.IGNORECASE)]
        max_old_pg = min(max(old_pages), 24) if old_pages else 0
        if max_old_pg >= 1 and (max_results <= 0 or len(parsed_results) < max_results):
            sem = asyncio.Semaphore(5)

            async def _fetch_old_pg(pg: int) -> str:
                async with sem:
                    u = f"{OLD_DONGHUALIFE_BASE}/search?{urlencode({'search_api_fulltext': clean_q, 'page': pg})}"
                    return await _fetch_text_http(u, referer=old_url)

            more_old = await asyncio.gather(*[_fetch_old_pg(pg) for pg in range(1, max_old_pg + 1)], return_exceptions=True)
            for doc in more_old:
                if isinstance(doc, str) and doc:
                    op = _OldDonghuaLifeSearchParser()
                    op.feed(doc)
                    op.close()
                    parsed_results.extend(op.results)

    if not parsed_results:
        new_url = f"{DONGHUALIFE_BASE}/series?q={quote_plus(clean_q)}"
        new_html = await _fetch_text_http(new_url, referer=f"{DONGHUALIFE_BASE}/")
        if new_html:
            np = _NewDonghuaLifeSearchParser()
            np.feed(new_html)
            np.close()
            parsed_results = list(np.results)
            max_new_pg = _extract_max_page(new_html, "page", cap=25)
            if max_new_pg > 1 and (max_results <= 0 or len(parsed_results) < max_results):
                sem = asyncio.Semaphore(5)

                async def _fetch_new_pg(pg: int) -> str:
                    async with sem:
                        u = f"{DONGHUALIFE_BASE}/series?q={quote_plus(clean_q)}&page={pg}"
                        return await _fetch_text_http(u, referer=new_url)

                more_new = await asyncio.gather(*[_fetch_new_pg(pg) for pg in range(2, max_new_pg + 1)], return_exceptions=True)
                for doc in more_new:
                    if isinstance(doc, str) and doc:
                        np2 = _NewDonghuaLifeSearchParser()
                        np2.feed(doc)
                        np2.close()
                        parsed_results.extend(np2.results)

    seen: set[str] = set()
    out: list[DonghuaSearchResult] = []
    for r in parsed_results:
        nu = r.url.rstrip("/").lower()
        if nu not in seen:
            seen.add(nu)
            out.append(r)
    return out[:max_results] if max_results > 0 else out


# ──────────────────────── 3. XIANSEAR.NET ────────────────────────


class _XiansearSearchParser(HTMLParser):
    """Extrae tarjetas <a class='xs-poster-card ...' href='/serie/...'> de xiansear.net/catalogo?q=..."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[DonghuaSearchResult] = []
        self._in_card = False
        self._a_depth = 0
        self._href = ""
        self._poster = ""
        self._in_p = False
        self._p_parts: list[str] = []
        self._p_texts: list[str] = []
        self._in_span = False
        self._span_parts: list[str] = []
        self._status = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls = set(amap.get("class", "").lower().split())

        if t == "a" and "xs-poster-card" in cls:
            href = amap.get("href", "").strip()
            if href and not href.startswith("#"):
                self._in_card = True
                self._a_depth = 1
                self._href = urljoin(f"{XIANSEAR_BASE}/", href)
                self._poster = ""
                self._p_texts.clear()
                self._status = ""
                return

        if not self._in_card:
            return
        if t == "a":
            self._a_depth += 1
        elif t == "img" and not self._poster:
            if amap.get("aria-hidden", "").lower() == "true":
                return
            raw_img = amap.get("src") or ""
            if "/adornos/" in raw_img.lower() or "/event/" in raw_img.lower():
                return
            img_u = _unwrap_image_url(raw_img, XIANSEAR_BASE)
            if not img_u and amap.get("srcset"):
                img_u = _first_srcset_url(amap.get("srcset", ""), XIANSEAR_BASE)
            if img_u:
                self._poster = img_u
        elif t == "p":
            self._in_p = True
            self._p_parts.clear()
        elif t == "span" and not self._status:
            if "uppercase" in cls or "rounded-full" in cls:
                self._in_span = True
                self._span_parts.clear()

    def handle_data(self, data: str) -> None:
        if not self._in_card:
            return
        if self._in_p:
            self._p_parts.append(data)
        if self._in_span:
            self._span_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_card:
            return
        t = tag.lower()
        if t == "p" and self._in_p:
            self._in_p = False
            txt = " ".join("".join(self._p_parts).split()).strip()
            if txt:
                self._p_texts.append(txt)
        elif t == "span" and self._in_span:
            self._in_span = False
            txt = " ".join("".join(self._span_parts).split()).strip()
            if txt and len(txt) <= 28:
                self._status = txt
        elif t == "a":
            self._a_depth -= 1
            if self._a_depth <= 0:
                self._finalize_card()
                self._in_card = False

    def _finalize_card(self) -> None:
        if not self._href:
            return
        p = urlparse(self._href)
        if "xiansear.net" not in (p.hostname or "").lower():
            return
        if not self._p_texts:
            return
        title = self._p_texts[0]
        kind_tok = self._p_texts[1].lower() if len(self._p_texts) > 1 else ""
        if kind_tok not in _XIANSEAR_TYPE_TOKENS:
            kind_tok = ""
        ptype = "pelicula" if "pelicula" in _strip_accents(kind_tok) else "donghua"
        m_y = _YEAR_RE.search(" ".join(self._p_texts))
        year = m_y.group(1) if m_y else ""
        self.results.append(
            DonghuaSearchResult(
                source_site="xiansear",
                post_id=_stable_id(self._href),
                title=title,
                url=self._href,
                post_type=ptype,
                year=year,
                poster_url=self._poster,
                status=self._status,
            )
        )


async def search_xiansear(query: str, limit: int = 0) -> list[DonghuaSearchResult]:
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []
    max_results = int(limit or 0)
    search_url = f"{XIANSEAR_BASE}/catalogo?{urlencode({'q': clean_q})}"
    html_text = await _fetch_text_http(search_url, referer=f"{XIANSEAR_BASE}/catalogo")
    if not html_text:
        return []
    parser = _XiansearSearchParser()
    parser.feed(html_text)
    parser.close()
    all_parsed = list(parser.results)
    max_pg = _extract_max_page(html_text, "page", cap=25)
    if max_pg > 1 and (max_results <= 0 or len(all_parsed) < max_results):
        sem = asyncio.Semaphore(5)

        async def _fetch_pg(pg: int) -> str:
            async with sem:
                u = f"{XIANSEAR_BASE}/catalogo?{urlencode({'q': clean_q, 'page': pg})}"
                return await _fetch_text_http(u, referer=search_url)

        more_htmls = await asyncio.gather(*[_fetch_pg(pg) for pg in range(2, max_pg + 1)], return_exceptions=True)
        for doc in more_htmls:
            if isinstance(doc, str) and doc:
                xp = _XiansearSearchParser()
                xp.feed(doc)
                xp.close()
                all_parsed.extend(xp.results)

    seen: set[str] = set()
    out: list[DonghuaSearchResult] = []
    for r in all_parsed:
        nu = r.url.rstrip("/").lower()
        if nu not in seen:
            seen.add(nu)
            out.append(r)
    return out[:max_results] if max_results > 0 else out


async def search_donghuas(
    query: str,
    *,
    site: str = "all",
    limit: int = 0,
) -> list[DonghuaSearchResult]:
    """Busca en paralelo en SeriesDonghua, DonghuaLife y Xiansear e intercala resultados."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []

    max_results = int(limit or 0)
    cache_key = f"{site}:{_strip_accents(clean_q).lower()}"
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _SEARCH_TTL_SEC:
        return cached[1][:max_results] if max_results > 0 else list(cached[1])

    want_sdh = site in {"all", "seriesdonghua"}
    want_dhl = site in {"all", "donghualife"}
    want_xs = site in {"all", "xiansear"}

    sdh_res, dhl_res, xs_res = await asyncio.gather(
        search_seriesdonghua(clean_q, limit=0) if want_sdh else asyncio.sleep(0, result=[]),
        search_donghualife(clean_q, limit=0) if want_dhl else asyncio.sleep(0, result=[]),
        search_xiansear(clean_q, limit=0) if want_xs else asyncio.sleep(0, result=[]),
        return_exceptions=True,
    )

    buckets: list[list[DonghuaSearchResult]] = []
    for label, res in (
        ("seriesdonghua", sdh_res),
        ("donghualife", dhl_res),
        ("xiansear", xs_res),
    ):
        if isinstance(res, list):
            buckets.append([r for r in res if isinstance(r, DonghuaSearchResult)])
        elif isinstance(res, Exception):
            logger.debug("Error buscando en %s (%s): %s", label, clean_q, res)

    merged: list[DonghuaSearchResult] = []
    seen_urls: set[str] = set()
    max_len = max((len(b) for b in buckets), default=0)
    for i in range(max_len):
        for b in buckets:
            if i < len(b):
                cand = b[i]
                nu = cand.url.rstrip("/").lower()
                if nu not in seen_urls:
                    seen_urls.add(nu)
                    merged.append(cand)

    if merged:
        if len(_SEARCH_CACHE) >= _MAX_CACHE_ENTRIES:
            _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)))
        _SEARCH_CACHE[cache_key] = (time.monotonic(), merged)
    return merged[:max_results] if max_results > 0 else merged
