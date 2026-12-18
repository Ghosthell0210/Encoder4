"""Cliente optimizado para AnimeFLV (búsqueda, series, episodios y descarga en animeflv.at)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import html as _html
import json
import logging
import re
import time
import unicodedata
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import aiohttp

from core.ffmpeg_bootstrap import has_curl_cffi
from core.host_extractors import identify_file_host
from core.web_sniffer import _validate_external_url

if TYPE_CHECKING:
    from core.series_extractor import SeriesCatalog

logger = logging.getLogger("hydrocompress.animeflv")

ANIMEFLV_BASE = "https://animeflv.at"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SEARCH_CACHE: dict[str, tuple[float, list[AnimeFLVSearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, AnimeFLVPost]] = {}
_SEARCH_TTL_SEC = 180.0
_POST_TTL_SEC = 600.0
_MAX_CACHE_ENTRIES = 64

_AUDIO_LANG_ORDER: dict[str, int] = {
    "sub": 0,
    "lat": 1,
    "cast": 2,
}

_AUDIO_LANG_LABELS: dict[str, str] = {
    "sub": "Sub Español",
    "lat": "Latino",
    "cast": "Castellano",
}

# Prioridad para AnimeFLV: excluir 1Fichier y priorizar Mega, Transfer.it y hosts directos saludables
_DIRECT_HOST_PRIO: dict[str, int] = {
    "mega": 0,
    "transfer": 1,
    "pixeldrain": 2,
    "gofile": 3,
    "mediafire": 4,
    "buzzheavier": 5,
    "gdrive": 6,
    "dropbox": 7,
    "krakenfiles": 8,
    "megaup": 9,
}

_IGNORED_EXTERNAL_HOSTS = (
    "animeflv.at",
    "linktr.ee",
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "tiktok.com",
    "discord.gg",
    "discord.com",
    "t.me",
    "telegram.me",
    "youtube.com",
    "youtu.be",
    "google.com",
    "googletagmanager.com",
    "cloudflare.com",
    "disqus.com",
    "gravatar.com",
    "wordpress.org",
    "w3.org",
)


@dataclass(slots=True)
class AnimeFLVSearchResult:
    post_id: str
    title: str
    slug: str
    url: str
    post_type: str = ""
    year: str = ""
    rating: str = ""
    overview: str = ""
    poster_url: str = ""


@dataclass(slots=True)
class AnimeFLVPlayerSource:
    url: str
    quality: str = ""
    height: int = 0
    label: str = ""
    audio_lang: str = ""
    audio_label: str = ""
    is_direct: bool = False


@dataclass(slots=True)
class AnimeFLVDownloadSource:
    url: str
    quality: str = ""
    size_bytes: int = 0
    provider: str = ""
    height: int = 0
    audio_lang: str = ""
    audio_label: str = ""


@dataclass(slots=True)
class AnimeFLVEpisodeInfo:
    title: str
    slug: str
    episode_number: int
    url: str
    season_number: int = 1
    poster_url: str = ""


@dataclass(slots=True)
class AnimeFLVPost:
    post_id: str
    title: str
    slug: str
    url: str
    overview: str = ""
    rating: str = ""
    player_sources: list[AnimeFLVPlayerSource] = field(default_factory=list)
    downloads: list[AnimeFLVDownloadSource] = field(default_factory=list)
    episodes: list[AnimeFLVEpisodeInfo] = field(default_factory=list)
    post_type: str = ""
    audio_options: list[tuple[str, str]] = field(default_factory=list)
    poster_url: str = ""
    parent_series_url: str = ""
    year: str = ""
    genres: list[str] = field(default_factory=list)


def clear_animeflv_cache() -> None:
    _SEARCH_CACHE.clear()
    _POST_CACHE.clear()


def is_animeflv_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host == "animeflv.at" or host.endswith(".animeflv.at")


def parse_animeflv_url(url: str) -> tuple[str, str]:
    parsed = urlparse((url or "").strip())
    segs = [s.strip() for s in parsed.path.split("/") if s.strip()]
    if not segs:
        return "", ""
    if len(segs) >= 2 and segs[0].lower() in {"anime", "ver"}:
        return segs[0].lower(), segs[1]
    return "", segs[-1]


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")


def _clean_url_attr(raw: str, base_url: str = ANIMEFLV_BASE) -> str:
    clean = re.sub(r"[\r\n\t]+", "", (raw or "")).strip()
    if not clean:
        return ""
    low = clean.lower()
    if low in {"about:blank", "#"} or low.startswith(("javascript:", "data:", "mailto:")):
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    return urljoin(base_url, clean)


def _clean_animeflv_title(raw: str) -> str:
    txt = " ".join(_html.unescape(raw or "").split()).strip()
    if not txt:
        return ""
    txt = re.sub(r"\s*[-–|·]\s*AnimeFLV(?:\.[a-z]+)?\s*$", "", txt, flags=re.IGNORECASE).strip()
    txt = re.sub(r"^Ver\s+", "", txt, flags=re.IGNORECASE).strip()
    txt = re.sub(r"\s+Sub\s+Espa[ñn]ol\s*$", "", txt, flags=re.IGNORECASE).strip()
    txt = re.sub(r"\s+Online\s+HD\s*$", "", txt, flags=re.IGNORECASE).strip()
    return txt.strip(" -–|·")


def _stable_post_id(url: str, raw_id: object = None) -> str:
    sid = str(raw_id or "").strip()
    if sid.isdigit():
        return sid
    norm = (url or "").strip().rstrip("/").lower()
    return hashlib.md5(norm.encode("utf-8")).hexdigest()[:10]


def _parse_resolution_height(quality_lbl: str = "") -> int:
    low = (quality_lbl or "").lower()
    if "4k" in low or "2160" in low:
        return 2160
    if "1440" in low or "2k" in low:
        return 1440
    if "1080" in low or "fhd" in low:
        return 1080
    if "720" in low or "hd" in low:
        return 720
    if "480" in low or "sd" in low:
        return 480
    if "360" in low:
        return 360
    m = re.search(r"(\d{3,4})\s*p", low)
    if m:
        return int(m.group(1))
    return 0


def _normalize_audio_lang(raw: str) -> tuple[str, str]:
    low = _strip_accents(raw or "").lower().strip()
    if not low:
        return "", ""
    if "lat" in low:
        return "lat", _AUDIO_LANG_LABELS["lat"]
    if "cast" in low or "espana" in low:
        return "cast", _AUDIO_LANG_LABELS["cast"]
    if "sub" in low or "jap" in low:
        return "sub", _AUDIO_LANG_LABELS["sub"]
    return low[:12], (raw or "").strip()[:24]


def _is_direct_video_url(url: str) -> bool:
    path_low = urlparse((url or "").strip()).path.lower()
    return any(path_low.endswith(ext) for ext in (".mp4", ".mkv", ".webm", ".mov", ".m4v"))


def _is_1fichier_url(url: str, provider: str = "") -> bool:
    if (provider or "").strip().lower() == "1fichier":
        return True
    fhost = identify_file_host(url)
    if fhost == "1fichier":
        return True
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return "1fichier." in host


def _extract_iframe_src(raw_code: str, base_url: str = ANIMEFLV_BASE) -> str:
    txt = _html.unescape(raw_code or "").strip()
    if not txt:
        return ""
    m_src = re.search(r'<iframe[^>]+(?:data-src|src)=["\']([^"\']+)["\']', txt, re.IGNORECASE)
    if m_src:
        return _clean_url_attr(m_src.group(1), base_url)
    if txt.startswith(("http://", "https://", "//", "/")):
        return _clean_url_attr(txt, base_url)
    return ""


def is_direct_animeflv_player_url(url: str, post: AnimeFLVPost | None = None) -> bool:
    norm = (url or "").strip()
    if not norm:
        return False
    if post is not None:
        for ps in post.player_sources:
            if ps.url == norm and ps.is_direct:
                return True
    return _is_direct_video_url(norm)


async def _fetch_text_http(
    url: str,
    *,
    referer: str = f"{ANIMEFLV_BASE}/",
    timeout_sec: float = 18.0,
) -> str:
    val_url = _validate_external_url(url)
    hdrs = {"User-Agent": _UA, "Referer": referer}

    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=timeout_sec) as sess:
                resp = await sess.get(val_url, headers=hdrs, allow_redirects=True)
                if resp.status_code < 400 and resp.text:
                    return resp.text
        except Exception as exc:
            logger.debug("curl_cffi GET AnimeFLV falló (%s): %s", val_url[:80], exc)

    try:
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
            async with sess.get(val_url, allow_redirects=True) as resp:
                if resp.status < 400:
                    return await resp.text(errors="replace")
    except Exception as exc:
        logger.debug("aiohttp GET AnimeFLV falló (%s): %s", val_url[:80], exc)
    return ""


def _parse_animeflv_json_search(raw_json: str) -> list[AnimeFLVSearchResult]:
    txt = (raw_json or "").strip()
    if not txt or txt.startswith("<"):
        return []
    try:
        payload = json.loads(txt)
    except ValueError:
        return []

    rows: list[Any] = []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in ("items", "results", "data"):
            cand = payload.get(key)
            if isinstance(cand, list):
                rows = cand
                break

    out: list[AnimeFLVSearchResult] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        item_url = _clean_url_attr(str(item.get("url") or item.get("link") or ""), ANIMEFLV_BASE)
        if not item_url or not is_animeflv_url(item_url):
            continue
        title = _clean_animeflv_title(str(item.get("title") or ""))
        if not title:
            continue
        segs = [s for s in urlparse(item_url).path.split("/") if s]
        slug = str(item.get("slug") or (segs[-1] if segs else "")).strip()
        raw_type = _strip_accents(
            f"{item.get('type') or ''} {item.get('type_label') or ''}"
        ).lower()
        if "pelicula" in raw_type or "movie" in raw_type:
            ptype = "pelicula"
        elif "ova" in raw_type or "especial" in raw_type:
            ptype = "ova"
        else:
            ptype = "tv"
        poster = _clean_url_attr(str(item.get("cover") or item.get("image") or item.get("poster") or ""), ANIMEFLV_BASE)
        year_m = re.search(r"\b((?:19|20)\d{2})\b", f"{title} {item.get('year') or ''}")
        out.append(
            AnimeFLVSearchResult(
                post_id=_stable_post_id(item_url, item.get("id")),
                title=title,
                slug=slug,
                url=item_url,
                post_type=ptype,
                year=year_m.group(1) if year_m else "",
                rating=str(item.get("rating") or "").strip(),
                poster_url=poster,
            )
        )
    return out


class _AnimeFLVSearchHTMLParser(HTMLParser):
    """Parser HTML de respaldo para `https://animeflv.at/?s=...`."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[AnimeFLVSearchResult] = []
        self._in_card = False
        self._card_tag = ""
        self._card_depth = 0
        self._card_url = ""
        self._title = ""
        self._alt_title = ""
        self._poster_url = ""
        self._ptype = ""
        self._rating = ""
        self._overview = ""
        self._in_h = False
        self._h_parts: list[str] = []
        self._in_type = False
        self._type_parts: list[str] = []
        self._in_vts = False
        self._vts_parts: list[str] = []
        self._in_desc = False
        self._desc_parts: list[str] = []

    def _reset(self) -> None:
        self._card_url = ""
        self._title = ""
        self._alt_title = ""
        self._poster_url = ""
        self._ptype = ""
        self._rating = ""
        self._overview = ""
        self._in_h = False
        self._h_parts.clear()
        self._in_type = False
        self._type_parts.clear()
        self._in_vts = False
        self._vts_parts.clear()
        self._in_desc = False
        self._desc_parts.clear()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        cls_low = attr_map.get("class", "").lower()

        if self._card_depth == 0:
            if t == "article" and ("anime" in cls_low or "post" in cls_low):
                self._card_tag = t
                self._card_depth = 1
                self._reset()
            return

        if t == self._card_tag:
            self._card_depth += 1

        if t == "a":
            href = _clean_url_attr(attr_map.get("href", ""), ANIMEFLV_BASE)
            if href and is_animeflv_url(href) and "/anime/" in urlparse(href).path.lower():
                if not self._card_url:
                    self._card_url = href
        elif t == "img":
            img = _clean_url_attr(attr_map.get("data-src") or attr_map.get("src") or "", ANIMEFLV_BASE)
            if img and not self._poster_url:
                self._poster_url = img
            alt = " ".join((attr_map.get("alt") or "").split()).strip()
            if alt and not self._alt_title:
                self._alt_title = alt
        elif t in {"h2", "h3"}:
            self._in_h = True
            self._h_parts.clear()
        elif t == "span" and "type" in cls_low.split():
            self._in_type = True
            self._type_parts.clear()
        elif t == "span" and "vts" in cls_low:
            self._in_vts = True
            self._vts_parts.clear()
        elif t == "div" and "description" in cls_low:
            self._in_desc = True
            self._desc_parts.clear()

    def handle_endtag(self, tag: str) -> None:
        if self._card_depth <= 0:
            return
        t = tag.lower()
        if t in {"h2", "h3"} and self._in_h:
            self._in_h = False
            txt = " ".join("".join(self._h_parts).split()).strip()
            if txt and not self._title:
                self._title = txt
        elif t == "span" and self._in_type:
            self._in_type = False
            self._ptype = _strip_accents("".join(self._type_parts)).strip().lower()
        elif t == "span" and self._in_vts:
            self._in_vts = False
            self._rating = " ".join("".join(self._vts_parts).split()).replace("★", "").strip()
        elif t == "div" and self._in_desc:
            self._in_desc = False
            self._overview = " ".join("".join(self._desc_parts).split()).strip()[:300]

        if t == self._card_tag:
            self._card_depth -= 1
            if self._card_depth == 0:
                title = _clean_animeflv_title(self._title or self._alt_title)
                if self._card_url and title:
                    segs = [s for s in urlparse(self._card_url).path.split("/") if s]
                    slug = segs[-1] if segs else ""
                    pt = "pelicula" if "pelicula" in self._ptype or "movie" in self._ptype else "tv"
                    ym = re.search(r"\b((?:19|20)\d{2})\b", title)
                    self.results.append(
                        AnimeFLVSearchResult(
                            post_id=_stable_post_id(self._card_url),
                            title=title,
                            slug=slug,
                            url=self._card_url,
                            post_type=pt,
                            year=ym.group(1) if ym else "",
                            rating=self._rating,
                            overview=self._overview,
                            poster_url=self._poster_url,
                        )
                    )
                self._card_tag = ""

    def handle_data(self, data: str) -> None:
        if self._card_depth <= 0:
            return
        if self._in_h:
            self._h_parts.append(data)
        if self._in_type:
            self._type_parts.append(data)
        if self._in_vts:
            self._vts_parts.append(data)
        if self._in_desc:
            self._desc_parts.append(data)


async def search_animeflv(query: str, limit: int = 0) -> list[AnimeFLVSearchResult]:
    clean_q = " ".join((query or "").split()).strip()
    if not clean_q:
        return []
    max_results = int(limit or 0)
    cache_key = _strip_accents(clean_q).lower()
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _SEARCH_TTL_SEC:
        return cached[1][:max_results] if max_results > 0 else list(cached[1])

    parsed_results: list[AnimeFLVSearchResult] = []
    req_limit = max(100, max_results) if max_results > 0 else 100
    json_url = f"{ANIMEFLV_BASE}/wp-json/animeflv/v1/search?{urlencode({'q': clean_q, 'limit': req_limit})}"
    browse_url = f"{ANIMEFLV_BASE}/browse/?{urlencode({'q': clean_q})}"
    raw_json, browse_html = await asyncio.gather(
        _fetch_text_http(json_url, referer=f"{ANIMEFLV_BASE}/", timeout_sec=12.0),
        _fetch_text_http(browse_url, referer=f"{ANIMEFLV_BASE}/", timeout_sec=14.0),
        return_exceptions=True,
    )
    if isinstance(raw_json, str) and raw_json:
        parsed_results.extend(_parse_animeflv_json_search(raw_json))

    if isinstance(browse_html, str) and browse_html:
        parser = _AnimeFLVSearchHTMLParser()
        parser.feed(browse_html)
        parser.close()
        parsed_results.extend(parser.results)

        pg_nums = [int(m) for m in re.findall(r"(?:[?&]|&amp;|&#038;)page=(\d+)", browse_html, re.IGNORECASE)]
        max_pg = min(max(pg_nums), 25) if pg_nums else 1
        if max_pg > 1 and (max_results <= 0 or len(parsed_results) < max_results):
            sem = asyncio.Semaphore(5)

            async def _fetch_pg(pg: int) -> str:
                async with sem:
                    u = f"{ANIMEFLV_BASE}/browse/?{urlencode({'q': clean_q, 'page': pg})}"
                    return await _fetch_text_http(u, referer=browse_url, timeout_sec=14.0)

            more_htmls = await asyncio.gather(*[_fetch_pg(pg) for pg in range(2, max_pg + 1)], return_exceptions=True)
            for doc in more_htmls:
                if isinstance(doc, str) and doc:
                    p2 = _AnimeFLVSearchHTMLParser()
                    p2.feed(doc)
                    p2.close()
                    parsed_results.extend(p2.results)

    if not parsed_results:
        search_url = f"{ANIMEFLV_BASE}/?{urlencode({'s': clean_q})}"
        html = await _fetch_text_http(search_url, referer=f"{ANIMEFLV_BASE}/")
        if html:
            parser = _AnimeFLVSearchHTMLParser()
            parser.feed(html)
            parser.close()
            parsed_results = parser.results

    seen: set[str] = set()
    unique: list[AnimeFLVSearchResult] = []
    for r in parsed_results:
        nu = r.url.rstrip("/").lower()
        if nu not in seen:
            seen.add(nu)
            unique.append(r)

    if unique:
        from core.imdb_meta import _norm_text as _imdb_norm, significant_query_tokens

        q_norm = _imdb_norm(clean_q)
        q_toks = significant_query_tokens(clean_q)
        if q_toks:
            exact_or_all: list[tuple[int, AnimeFLVSearchResult]] = []
            partials: list[tuple[int, AnimeFLVSearchResult]] = []
            min_partial = 1 if len(q_toks) <= 2 else max(2, (len(q_toks) + 1) // 2)
            for it in unique:
                hay = f"{_imdb_norm(it.title)} {_imdb_norm(it.url)}"
                full_hit = q_norm in hay
                hits = sum(1 for tok in q_toks if tok in hay)
                score = (60 if full_hit else 0) + (40 if hits == len(q_toks) else 0) + hits * 15
                if full_hit or hits == len(q_toks):
                    exact_or_all.append((score, it))
                elif hits >= min_partial:
                    partials.append((score, it))
            chosen = exact_or_all if exact_or_all else partials
            if chosen:
                chosen.sort(key=lambda pair: pair[0], reverse=True)
                unique = [it for _, it in chosen]

    if unique:
        if len(_SEARCH_CACHE) >= _MAX_CACHE_ENTRIES:
            _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)))
        _SEARCH_CACHE[cache_key] = (time.monotonic(), unique)
    return unique[:max_results] if max_results > 0 else unique


def _decode_js_assignment(html_text: str, var_name: str, expected_types: type | tuple[type, ...]) -> Any:
    """Extrae un literal JSON asignado a una variable JS (ej. `var videos = {...};`)."""
    for m in re.finditer(rf"\b(?:var|let|const)?\s*{re.escape(var_name)}\s*=\s*", html_text or ""):
        start = m.end()
        while start < len(html_text) and html_text[start].isspace():
            start += 1
        if start >= len(html_text):
            continue
        try:
            parsed, _ = json.JSONDecoder().raw_decode(html_text, start)
        except ValueError:
            continue
        if isinstance(parsed, expected_types):
            return parsed
    return None


class _AnimeFLVPostHTMLParser(HTMLParser):
    """Extrae título, metadatos, tabla de descargas `<table class=\"Dwnl\">`, serie padre y episodios."""

    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.h1_title = ""
        self.doc_title = ""
        self.overview = ""
        self.poster_url = ""
        self.rating = ""
        self.genres: list[str] = []
        self.parent_series_url = ""
        self.downloads: list[AnimeFLVDownloadSource] = []
        self.episodes: list[AnimeFLVEpisodeInfo] = []

        self._seen_downloads: set[str] = set()
        self._seen_episodes: set[str] = set()

        self._in_h1 = False
        self._h1_parts: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._in_desc = False
        self._desc_parts: list[str] = []
        self._in_rating = False
        self._rating_parts: list[str] = []
        self._in_genres = 0
        self._in_genre_a = False
        self._genre_parts: list[str] = []

        self._in_dwnl_table = False
        self._dwnl_depth = 0
        self._in_tr = False
        self._td_idx = -1
        self._td_texts: list[str] = []
        self._cur_td_parts: list[str] = []
        self._tr_links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        cls_low = attr_map.get("class", "").lower()

        if t == "h1" and not self.h1_title:
            self._in_h1 = True
            self._h1_parts.clear()
        elif t == "title" and not self.doc_title:
            self._in_title = True
            self._title_parts.clear()
        elif t == "meta":
            m_prop = (attr_map.get("property") or attr_map.get("name") or "").strip().lower()
            m_content = (attr_map.get("content") or "").strip()
            if m_content:
                if m_prop in {"og:image", "twitter:image"} and not self.poster_url:
                    iu = _clean_url_attr(m_content, self.page_url)
                    if iu.startswith(("http://", "https://")):
                        self.poster_url = iu
                elif m_prop in {"og:description", "description"} and not self.overview:
                    self.overview = " ".join(_html.unescape(m_content).split()).strip()[:320]
        elif t == "div" and "description" in cls_low and not self.overview:
            self._in_desc = True
            self._desc_parts.clear()
        elif t in {"span", "div"} and ("votes_prmd" in attr_map.get("id", "").lower() or "vtprmd" in cls_low):
            self._in_rating = True
            self._rating_parts.clear()
        elif t == "nav" and "nvgnrs" in cls_low:
            self._in_genres += 1
        elif self._in_genres > 0:
            if t == "a":
                self._in_genre_a = True
                self._genre_parts.clear()
        elif t == "table" and "dwnl" in cls_low:
            self._in_dwnl_table = True
            self._dwnl_depth = 1
        elif self._in_dwnl_table:
            if t == "table":
                self._dwnl_depth += 1
            elif t == "tr":
                self._in_tr = True
                self._td_idx = -1
                self._td_texts = []
                self._cur_td_parts = []
                self._tr_links = []
            elif t == "td" and self._in_tr:
                self._td_idx += 1
                self._cur_td_parts = []
            elif t == "a" and self._in_tr:
                href = _clean_url_attr(attr_map.get("href", ""), self.page_url)
                if href.startswith(("http://", "https://")):
                    self._tr_links.append(href)
        elif t == "a":
            href = _clean_url_attr(attr_map.get("href", ""), self.page_url)
            if href and is_animeflv_url(href):
                path_low = urlparse(href).path.lower().rstrip("/")
                segs = [s for s in path_low.split("/") if s]
                if len(segs) >= 2 and segs[0] == "anime" and not self.parent_series_url:
                    self.parent_series_url = href
                elif len(segs) >= 2 and segs[0] == "ver" and href.rstrip("/").lower() != self.page_url.rstrip("/").lower():
                    norm_u = href.rstrip("/").lower()
                    if norm_u not in self._seen_episodes:
                        self._seen_episodes.add(norm_u)
                        m_ep = re.search(r"[-_]0*(\d{1,4})$", segs[-1])
                        ep_n = int(m_ep.group(1)) if m_ep else (len(self.episodes) + 1)
                        self.episodes.append(
                            AnimeFLVEpisodeInfo(
                                title=attr_map.get("title") or f"Episodio {ep_n}",
                                slug=segs[-1],
                                episode_number=ep_n,
                                url=href,
                            )
                        )

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "h1" and self._in_h1:
            self._in_h1 = False
            txt = " ".join("".join(self._h1_parts).split()).strip()
            if txt:
                self.h1_title = txt
        elif t == "title" and self._in_title:
            self._in_title = False
            txt = " ".join("".join(self._title_parts).split()).strip()
            if txt:
                self.doc_title = txt
        elif t == "div" and self._in_desc:
            self._in_desc = False
            txt = " ".join("".join(self._desc_parts).split()).strip()
            if txt and not self.overview:
                self.overview = txt[:320]
        elif t in {"span", "div"} and self._in_rating:
            self._in_rating = False
            txt = " ".join("".join(self._rating_parts).split()).strip()
            if txt and not self.rating:
                self.rating = txt
        elif t == "nav" and self._in_genres > 0:
            self._in_genres -= 1
        elif t == "a" and self._in_genre_a:
            self._in_genre_a = False
            g = " ".join("".join(self._genre_parts).split()).strip()
            if g and g not in self.genres:
                self.genres.append(g)
        elif self._in_dwnl_table:
            if t == "td" and self._in_tr:
                self._td_texts.append(" ".join("".join(self._cur_td_parts).split()).strip())
            elif t == "tr" and self._in_tr:
                self._in_tr = False
                for dl_u in self._tr_links:
                    host = (urlparse(dl_u).hostname or "").lower()
                    if any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_EXTERNAL_HOSTS):
                        continue
                    fhost = identify_file_host(dl_u)
                    row_blob = " ".join(self._td_texts)
                    srv_txt = self._td_texts[0] if self._td_texts else ""
                    if _is_1fichier_url(dl_u, srv_txt):
                        continue
                    prov = fhost or srv_txt.strip().lower()
                    h_val = _parse_resolution_height(row_blob or dl_u)
                    audio_c, audio_l = _normalize_audio_lang(row_blob)
                    if audio_c not in {"sub", "lat", "cast"}:
                        audio_c, audio_l = ("", "")
                    if dl_u not in self._seen_downloads:
                        self._seen_downloads.add(dl_u)
                        self.downloads.append(
                            AnimeFLVDownloadSource(
                                url=dl_u,
                                quality=f"{h_val}p" if h_val else (self._td_texts[1] if len(self._td_texts) > 1 else "HD"),
                                provider=prov,
                                height=h_val,
                                audio_lang=audio_c,
                                audio_label=audio_l,
                            )
                        )
            elif t == "table":
                self._dwnl_depth -= 1
                if self._dwnl_depth <= 0:
                    self._in_dwnl_table = False

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self._h1_parts.append(data)
        if self._in_title:
            self._title_parts.append(data)
        if self._in_desc:
            self._desc_parts.append(data)
        if self._in_rating:
            self._rating_parts.append(data)
        if self._in_genre_a:
            self._genre_parts.append(data)
        if self._in_tr and self._td_idx >= 0:
            self._cur_td_parts.append(data)


def _extract_js_episodes(html_text: str, series_url: str, slug: str) -> list[AnimeFLVEpisodeInfo]:
    raw_eps = _decode_js_assignment(html_text, "episodes", list) or []
    out: list[AnimeFLVEpisodeInfo] = []
    seen: set[str] = set()
    for row in raw_eps:
        ep_num = 0
        ep_url = ""
        thumb = ""
        if isinstance(row, (list, tuple)) and row:
            try:
                ep_num = int(float(row[0]))
            except (TypeError, ValueError):
                ep_num = 0
            if len(row) >= 3 and isinstance(row[2], str):
                ep_url = _clean_url_attr(row[2], ANIMEFLV_BASE)
            if len(row) >= 4 and isinstance(row[3], str):
                thumb = _clean_url_attr(row[3], ANIMEFLV_BASE)
        elif isinstance(row, dict):
            try:
                ep_num = int(float(row.get("number") or row.get("episode") or 0))
            except (TypeError, ValueError):
                ep_num = 0
            ep_url = _clean_url_attr(str(row.get("url") or ""), ANIMEFLV_BASE)
            thumb = _clean_url_attr(str(row.get("thumb") or row.get("image") or ""), ANIMEFLV_BASE)

        if not ep_url and slug and ep_num > 0:
            ep_url = f"{ANIMEFLV_BASE}/ver/{slug}-{ep_num}/"
        if not ep_url or not is_animeflv_url(ep_url):
            continue
        nu = ep_url.rstrip("/").lower()
        if nu in seen:
            continue
        seen.add(nu)
        out.append(
            AnimeFLVEpisodeInfo(
                title=f"Episodio {ep_num}" if ep_num > 0 else "Episodio",
                slug=f"{slug}-{ep_num}" if ep_num > 0 else "",
                episode_number=ep_num or (len(out) + 1),
                url=ep_url,
                season_number=1,
                poster_url=thumb,
            )
        )
    out.sort(key=lambda e: (e.episode_number, e.url))
    return out


def _extract_js_videos(
    html_text: str, page_url: str
) -> tuple[list[AnimeFLVPlayerSource], list[AnimeFLVDownloadSource], list[tuple[str, str]]]:
    raw_videos = _decode_js_assignment(html_text, "videos", (dict, list))
    players: list[AnimeFLVPlayerSource] = []
    downloads: list[AnimeFLVDownloadSource] = []
    audio_options: list[tuple[str, str]] = []
    seen_audio: set[str] = set()
    seen_p: set[str] = set()
    seen_d: set[str] = set()

    def _add_audio(code: str, lbl: str) -> None:
        if code and code not in seen_audio:
            seen_audio.add(code)
            audio_options.append((code, lbl or _AUDIO_LANG_LABELS.get(code, code)))

    groups: list[tuple[str, list[Any]]] = []
    if isinstance(raw_videos, dict):
        for k, v in raw_videos.items():
            if isinstance(v, list):
                groups.append((str(k), v))
    elif isinstance(raw_videos, list):
        groups.append(("", raw_videos))

    for grp_key, items in groups:
        a_code, a_lbl = _normalize_audio_lang(grp_key)
        if a_code not in {"sub", "lat", "cast"}:
            a_code, a_lbl = ("", "")
        if a_code and items:
            _add_audio(a_code, a_lbl)

        for item in items:
            if not isinstance(item, dict):
                continue
            raw_code = str(item.get("code") or "").strip()
            raw_url = str(item.get("url") or "").strip()
            target_u = _clean_url_attr(raw_url, page_url) or _extract_iframe_src(raw_code, page_url)
            if not target_u or not target_u.startswith(("http://", "https://")):
                continue
            srv = str(item.get("title") or item.get("server") or "Embed").strip()
            if _is_1fichier_url(target_u, srv):
                continue
            host = (urlparse(target_u).hostname or "").lower()
            if any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_EXTERNAL_HOSTS):
                continue

            fhost = identify_file_host(target_u)
            q_raw = str(item.get("quality") or item.get("resolution") or srv or "")
            h_val = _parse_resolution_height(q_raw) or 720

            # Mega embed (`mega.nz/embed/...`) o archivo directo (`mega.nz/file/...`, `transfer.it/t/...`)
            if fhost in {"mega", "transfer", "pixeldrain", "gofile", "mediafire", "buzzheavier", "gdrive", "krakenfiles"}:
                dl_u = re.sub(r"https?://mega\.nz/embed/", "https://mega.nz/file/", target_u, flags=re.IGNORECASE)
                dk = f"{a_code}|{dl_u}"
                if dk not in seen_d:
                    seen_d.add(dk)
                    downloads.append(
                        AnimeFLVDownloadSource(
                            url=dl_u,
                            quality=f"{h_val}p",
                            provider=fhost,
                            height=h_val,
                            audio_lang=a_code,
                            audio_label=a_lbl,
                        )
                    )
                # Conservar también el embed original si es URL /embed/
                if "/embed/" in target_u.lower():
                    pk = f"{a_code}|{target_u}"
                    if pk not in seen_p:
                        seen_p.add(pk)
                        players.append(
                            AnimeFLVPlayerSource(
                                url=target_u,
                                quality=f"{h_val}p",
                                height=h_val,
                                label=srv or fhost.title(),
                                audio_lang=a_code,
                                audio_label=a_lbl,
                                is_direct=False,
                            )
                        )
                continue

            pk = f"{a_code}|{target_u}"
            if pk not in seen_p:
                seen_p.add(pk)
                players.append(
                    AnimeFLVPlayerSource(
                        url=target_u,
                        quality=f"{h_val}p",
                        height=h_val,
                        label=srv or "Embed",
                        audio_lang=a_code,
                        audio_label=a_lbl,
                        is_direct=_is_direct_video_url(target_u),
                    )
                )

    audio_options.sort(key=lambda item: _AUDIO_LANG_ORDER.get(item[0], 99))
    return players, downloads, audio_options


async def fetch_animeflv_post(url: str) -> AnimeFLVPost | None:
    if not is_animeflv_url(url):
        return None

    cache_key = url.strip().rstrip("/").lower()
    cached = _POST_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _POST_TTL_SEC:
        return cached[1]

    val_url = _validate_external_url(url)
    html = await _fetch_text_http(val_url, referer=f"{ANIMEFLV_BASE}/")
    if not html:
        return None

    parser = _AnimeFLVPostHTMLParser(val_url)
    parser.feed(html)
    parser.close()

    url_kind, slug = parse_animeflv_url(val_url)
    slug = slug or "anime"
    anime_info = _decode_js_assignment(html, "anime_info", list)
    raw_info_id = anime_info[0] if isinstance(anime_info, list) and anime_info else None
    post_id = _stable_post_id(val_url, raw_info_id)

    raw_title = (
        (str(anime_info[1]).strip() if isinstance(anime_info, list) and len(anime_info) > 1 and anime_info[1] else "")
        or parser.h1_title
        or parser.doc_title
        or slug.replace("-", " ").title()
    )
    title = _clean_animeflv_title(raw_title) or slug.replace("-", " ").title()

    episodes: list[AnimeFLVEpisodeInfo] = []
    if url_kind == "anime":
        episodes = _extract_js_episodes(html, val_url, slug)
        if not episodes and parser.episodes:
            episodes = sorted(parser.episodes, key=lambda e: (e.episode_number, e.url))

    js_players, js_downloads, audio_opts = _extract_js_videos(html, val_url)
    merged_downloads: list[AnimeFLVDownloadSource] = list(js_downloads)
    seen_dl_keys = {f"{d.audio_lang}|{d.url}" for d in merged_downloads}
    for pd in parser.downloads:
        if _is_1fichier_url(pd.url, pd.provider):
            continue
        k = f"{pd.audio_lang}|{pd.url}"
        if k not in seen_dl_keys:
            seen_dl_keys.add(k)
            merged_downloads.append(pd)

    year_m = re.search(r"\b((?:19|20)\d{2})\b", f"{title} {parser.doc_title}")
    post = AnimeFLVPost(
        post_id=post_id,
        title=title,
        slug=slug,
        url=val_url,
        overview=parser.overview,
        rating=parser.rating,
        player_sources=js_players,
        downloads=merged_downloads,
        episodes=episodes,
        post_type="ver" if url_kind == "ver" else ("anime" if url_kind == "anime" else ""),
        audio_options=audio_opts,
        poster_url=parser.poster_url,
        parent_series_url=parser.parent_series_url if url_kind == "ver" else "",
        year=year_m.group(1) if year_m else "",
        genres=list(parser.genres),
    )

    if len(_POST_CACHE) >= _MAX_CACHE_ENTRIES:
        _POST_CACHE.pop(next(iter(_POST_CACHE)))
    _POST_CACHE[cache_key] = (time.monotonic(), post)
    return post


def build_animeflv_series_catalog(post: AnimeFLVPost) -> SeriesCatalog | None:
    """Convierte un AnimeFLVPost de anime (`/anime/<slug>/`) en un SeriesCatalog interactivo."""
    if not post.episodes:
        return None
    from core.series_extractor import SeasonInfo, SeriesCatalog, SeriesEpisode

    ep_objs = [
        SeriesEpisode(
            series_title=post.title,
            season=ep.season_number or 1,
            episode=ep.episode_number,
            episode_label=f"E{ep.episode_number:02d}",
            title=f"{post.title} - E{ep.episode_number:02d}",
            url=ep.url,
        )
        for ep in post.episodes
    ]
    return SeriesCatalog(
        series_title=post.title,
        series_url=post.url,
        seasons=[
            SeasonInfo(
                season_number=1,
                label="Episodios",
                season_url=post.url,
                episodes=ep_objs,
            )
        ],
    )


def rank_animeflv_sources(
    post: AnimeFLVPost,
    max_height: int | None = None,
    audio_lang: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Ordena (embed_urls, direct_host_urls, magnets) excluyendo 1Fichier y priorizando Mega y Transfer.it."""
    preferred_lang = (audio_lang or "").strip().lower()
    if not preferred_lang and post.audio_options:
        preferred_lang = post.audio_options[0][0]

    def _lang_bucket(item_lang: str) -> int:
        low = (item_lang or "").strip().lower()
        if not preferred_lang or not low:
            return 0
        if low == preferred_lang:
            return 0
        return 1 + _AUDIO_LANG_ORDER.get(low, 10)

    def _dl_priority(src: AnimeFLVDownloadSource) -> tuple[int, int, int, int]:
        lb = _lang_bucket(src.audio_lang)
        fhost = identify_file_host(src.url) or src.provider.lower()
        h_prio = _DIRECT_HOST_PRIO.get(fhost, 20)
        h = src.height or 0
        if max_height and max_height > 0:
            fit = 0 if 0 < h <= max_height else (1 if h == 0 else 2)
            return (lb, h_prio, fit, -h if fit == 0 else h)
        return (lb, h_prio, 0, -h)

    direct_hosts: list[str] = []
    seen_dl: set[str] = set()
    for dl in sorted(post.downloads, key=_dl_priority):
        if _is_1fichier_url(dl.url, dl.provider):
            continue
        fhost = identify_file_host(dl.url)
        if not fhost or fhost == "1fichier":
            continue
        if dl.url not in seen_dl:
            seen_dl.add(dl.url)
            direct_hosts.append(dl.url)

    def _embed_priority(src: AnimeFLVPlayerSource) -> tuple[int, int, int, int]:
        lb = _lang_bucket(src.audio_lang)
        low = src.url.lower()
        lbl = (src.label or "").lower()
        if src.is_direct or _is_direct_video_url(src.url):
            host_prio = 0
        elif "mega.nz" in low or "mega" in lbl:
            host_prio = 1
        elif "transfer.it" in low or "transfer" in lbl:
            host_prio = 2
        elif "yourupload" in low or "ok.ru" in low:
            host_prio = 3
        elif "streamwish" in low or "filemoon" in low or "mp4upload" in low:
            host_prio = 4
        elif "streamtape" in low:
            host_prio = 5
        else:
            host_prio = 6
        h = src.height or 720
        if max_height and max_height > 0:
            fit = 0 if 0 < h <= max_height else 2
            return (lb, fit, host_prio, -h if fit == 0 else h)
        return (lb, 0, host_prio, -h)

    embeds: list[str] = []
    seen_emb: set[str] = set()
    for ps in sorted(post.player_sources, key=_embed_priority):
        if _is_1fichier_url(ps.url, ps.label):
            continue
        if ps.url not in seen_emb:
            seen_emb.add(ps.url)
            embeds.append(ps.url)

    return embeds, direct_hosts, []


def plan_animeflv_download_candidates(
    post: AnimeFLVPost,
    max_height: int | None = None,
    audio_lang: str | None = None,
) -> list[tuple[str, str]]:
    """Genera secuencia priorizada ('host'|'embed', url): Mega > Transfer.it > otros hosts > embeds (sin 1Fichier)."""
    embeds, direct_hosts, _ = rank_animeflv_sources(
        post,
        max_height=max_height,
        audio_lang=audio_lang,
    )

    def _is_mega_or_transfer(u: str) -> bool:
        return identify_file_host(u) in {"mega", "transfer"}

    top_hosts = [("host", u) for u in direct_hosts if _is_mega_or_transfer(u)]
    other_hosts = [("host", u) for u in direct_hosts if not _is_mega_or_transfer(u)]
    direct_players = [("embed", u) for u in embeds if is_direct_animeflv_player_url(u, post)]
    other_embeds = [("embed", u) for u in embeds if not is_direct_animeflv_player_url(u, post)]
    return top_hosts + other_hosts + direct_players + other_embeds
