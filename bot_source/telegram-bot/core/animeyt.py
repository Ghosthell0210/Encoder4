"""Cliente optimizado para AnimeYT (búsqueda, series, películas, multi-audio Mytsumi y descarga en animeyt.cc)."""

from __future__ import annotations

import asyncio
import base64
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
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import aiohttp

from core.ffmpeg_bootstrap import has_curl_cffi
from core.host_extractors import identify_file_host
from core.web_sniffer import _validate_external_url

if TYPE_CHECKING:
    from core.series_extractor import SeriesCatalog

logger = logging.getLogger("hydrocompress.animeyt")

ANIMEYT_BASE = "https://animeyt.cc"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SEARCH_STOPWORDS = frozenset({
    "el", "la", "los", "las", "un", "una", "unos", "unas",
    "de", "del", "al", "en", "y", "o", "con", "por", "para", "sin",
    "the", "of", "and", "or", "in", "on", "to", "a", "an", "for",
    "anime", "capitulo", "cap", "episodio", "temporada",
})

_SEARCH_CACHE: dict[str, tuple[float, list[AnimeYTSearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, AnimeYTPost]] = {}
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

_DIRECT_HOST_PRIO: dict[str, int] = {
    "pixeldrain": 0,
    "gofile": 1,
    "mega": 2,
    "mediafire": 3,
    "buzzheavier": 4,
    "gdrive": 5,
    "dropbox": 6,
    "krakenfiles": 7,
}

_IGNORED_EXTERNAL_HOSTS = (
    "animeyt.cc",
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
class AnimeYTSearchResult:
    post_id: str
    title: str
    slug: str
    url: str
    year: str = ""
    rating: str = ""
    overview: str = ""
    poster_url: str = ""
    post_type: str = ""


@dataclass(slots=True)
class AnimeYTPlayerSource:
    url: str
    quality: str = ""
    height: int = 0
    label: str = ""
    audio_lang: str = ""
    audio_label: str = ""
    is_direct: bool = False


@dataclass(slots=True)
class AnimeYTDownloadSource:
    url: str
    quality: str = ""
    size_label: str = ""
    size_bytes: int = 0
    provider: str = ""
    height: int = 0
    audio_lang: str = ""
    audio_label: str = ""


@dataclass(slots=True)
class AnimeYTEpisodeInfo:
    title: str
    slug: str
    episode_number: int
    url: str
    season_number: int = 1


@dataclass(slots=True)
class AnimeYTPost:
    post_id: str
    title: str
    slug: str
    url: str
    overview: str = ""
    rating: str = ""
    player_sources: list[AnimeYTPlayerSource] = field(default_factory=list)
    downloads: list[AnimeYTDownloadSource] = field(default_factory=list)
    episodes: list[AnimeYTEpisodeInfo] = field(default_factory=list)
    post_type: str = ""
    audio_options: list[tuple[str, str]] = field(default_factory=list)
    resolved_from_url: str = ""
    poster_url: str = ""


def clear_animeyt_cache() -> None:
    _SEARCH_CACHE.clear()
    _POST_CACHE.clear()


def is_animeyt_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host == "animeyt.cc" or host.endswith(".animeyt.cc")


def is_mytsumi_url(url: str) -> bool:
    host = (urlparse((url or "").strip()).hostname or "").lower()
    return host == "mytsumi.com" or host.endswith(".mytsumi.com")


def parse_animeyt_url(url: str) -> tuple[str, str]:
    parsed = urlparse((url or "").strip())
    segs = [s.strip() for s in parsed.path.split("/") if s.strip()]
    if not segs:
        return "", ""
    if len(segs) >= 2 and segs[1].lower() in {"anime", "episodio", "capitulo", "series"}:
        return segs[1].lower(), segs[0]
    if len(segs) >= 2 and segs[0].lower() in {"tv", "pelicula", "anime"}:
        return segs[0].lower(), segs[1]
    return "", segs[-1]


def _strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")


def _clean_url_attr(raw: str, base_url: str = ANIMEYT_BASE) -> str:
    clean = re.sub(r"[\r\n\t]+", "", (raw or "")).strip()
    if not clean:
        return ""
    low = clean.lower()
    if low in {"about:blank", "#"} or low.startswith(("javascript:", "data:", "mailto:")):
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    return urljoin(base_url, clean)


def _clean_animeyt_title(raw: str) -> str:
    txt = " ".join((raw or "").split()).strip()
    if not txt:
        return ""
    txt = re.sub(r"\s*[-–|·]\s*AnimeYT(?:\.[a-z]+)?\s*$", "", txt, flags=re.IGNORECASE).strip()
    txt = re.sub(r"\s+Pel[ií]cula\s+Completa\s*$", "", txt, flags=re.IGNORECASE).strip()
    txt = re.sub(r"\s+Sub\s+Espa[ñn]ol\s*$", "", txt, flags=re.IGNORECASE).strip()
    return txt.strip(" -–|·")


def _stable_post_id(url: str, segs: list[str]) -> str:
    if segs and segs[0].isdigit():
        return segs[0]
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


def _parse_size_bytes(size_str: str) -> int:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(tb|gb|mb|kb)\b", (size_str or "").lower())
    if not m:
        return 0
    val = float(m.group(1).replace(",", "."))
    mult = {"kb": 1024, "mb": 1024**2, "gb": 1024**3, "tb": 1024**4}.get(m.group(2), 1)
    return int(val * mult)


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


def is_direct_animeyt_player_url(url: str, post: AnimeYTPost | None = None) -> bool:
    norm = (url or "").strip()
    if not norm:
        return False
    if post is not None:
        for ps in post.player_sources:
            if ps.url == norm and ps.is_direct:
                return True
    return _is_direct_video_url(norm)


async def _fetch_text_http(url: str, *, referer: str = f"{ANIMEYT_BASE}/", timeout_sec: float = 18.0) -> str:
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
            logger.debug("curl_cffi GET falló (%s): %s", val_url[:80], exc)

    try:
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout, headers=hdrs) as sess:
            async with sess.get(val_url, allow_redirects=True) as resp:
                if resp.status < 400:
                    return await resp.text(errors="replace")
    except Exception as exc:
        logger.debug("aiohttp GET falló (%s): %s", val_url[:80], exc)
    return ""


class _AnimeYTSearchHTMLParser(HTMLParser):
    """Parser de tarjetas de búsqueda en AnimeYT con seguimiento real de anidamiento."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[AnimeYTSearchResult] = []
        self._card_tag = ""
        self._card_depth = 0

        self._card_url = ""
        self._heading_title = ""
        self._alt_title = ""
        self._fallback_link_title = ""
        self._poster_url = ""
        self._rating = ""
        self._meta_text = ""

        self._in_heading = False
        self._heading_parts: list[str] = []
        self._in_a = False
        self._a_parts: list[str] = []
        self._in_score = False
        self._score_parts: list[str] = []
        self._in_p = False
        self._p_parts: list[str] = []
        self._skip_span_depth = 0

    def _reset_card(self) -> None:
        self._card_url = ""
        self._heading_title = ""
        self._alt_title = ""
        self._fallback_link_title = ""
        self._poster_url = ""
        self._rating = ""
        self._meta_text = ""
        self._in_heading = False
        self._heading_parts.clear()
        self._in_a = False
        self._a_parts.clear()
        self._in_score = False
        self._score_parts.clear()
        self._in_p = False
        self._p_parts.clear()
        self._skip_span_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        cls_low = attr_map.get("class", "").lower()

        if self._card_depth == 0:
            is_card = (
                (t == "article" and any(c in cls_low for c in ("aniyt-anime-card", "post", "item", "anime", "box")))
                or (t == "div" and any(c in cls_low for c in ("aniyt-anime-card", "anime-card", "post-item")))
            )
            if is_card:
                self._card_tag = t
                self._card_depth = 1
                self._reset_card()
                return
            return

        if t == self._card_tag:
            self._card_depth += 1

        if t in {"h2", "h3", "h4"}:
            self._in_heading = True
            self._heading_parts.clear()
        elif t == "a":
            href = _clean_url_attr(attr_map.get("href", ""))
            if href and is_animeyt_url(href):
                if not self._card_url or self._in_heading:
                    self._card_url = href
            self._in_a = True
            self._a_parts.clear()
        elif t == "img":
            img = _clean_url_attr(attr_map.get("data-src") or attr_map.get("src") or "")
            if img and not self._poster_url:
                self._poster_url = img
            alt = " ".join((attr_map.get("alt") or "").split()).strip()
            if alt and not self._alt_title:
                self._alt_title = alt
        elif t == "span":
            if "aniyt-card-score" in cls_low:
                self._in_score = True
                self._score_parts.clear()
            elif any(x in cls_low for x in ("aniyt-anime-type", "aniyt-card-scan")):
                self._skip_span_depth += 1
            elif self._skip_span_depth > 0:
                self._skip_span_depth += 1
        elif t == "p":
            self._in_p = True
            self._p_parts.clear()

    def handle_endtag(self, tag: str) -> None:
        if self._card_depth <= 0:
            return
        t = tag.lower()

        if t == "a" and self._in_a:
            self._in_a = False
            txt = " ".join("".join(self._a_parts).split()).strip()
            if txt and self._in_heading:
                self._heading_title = txt
            elif txt and not self._fallback_link_title:
                self._fallback_link_title = txt
        elif t in {"h2", "h3", "h4"} and self._in_heading:
            self._in_heading = False
            txt = " ".join("".join(self._heading_parts).split()).strip()
            if txt and not self._heading_title:
                self._heading_title = txt
        elif t == "span":
            if self._in_score:
                self._in_score = False
                self._rating = " ".join("".join(self._score_parts).split()).lstrip("★ ").strip()
            elif self._skip_span_depth > 0:
                self._skip_span_depth -= 1
        elif t == "p" and self._in_p:
            self._in_p = False
            txt = " ".join("".join(self._p_parts).split()).strip()
            if txt:
                self._meta_text = txt

        if t == self._card_tag:
            self._card_depth -= 1
            if self._card_depth == 0:
                title = self._heading_title or self._alt_title or self._fallback_link_title
                if self._card_url and title:
                    parsed = urlparse(self._card_url)
                    segs = [s for s in parsed.path.split("/") if s]
                    slug = segs[-1] if segs else ""
                    ptype = segs[0].lower() if segs and segs[0].lower() in {"pelicula", "tv"} else (
                        "episode" if len(segs) >= 2 and segs[1].lower() == "anime" else ""
                    )
                    m_year = re.search(r"\b((?:19|20)\d{2})\b", f"{title} {self._meta_text}")
                    year = m_year.group(1) if m_year else ""
                    self.results.append(
                        AnimeYTSearchResult(
                            post_id=_stable_post_id(self._card_url, segs),
                            title=title,
                            slug=slug,
                            url=self._card_url,
                            year=year,
                            rating=self._rating,
                            poster_url=self._poster_url,
                            post_type=ptype,
                        )
                    )
                self._card_tag = ""

    def handle_data(self, data: str) -> None:
        if self._card_depth <= 0:
            return
        if self._in_score:
            self._score_parts.append(data)
            return
        if self._skip_span_depth > 0:
            return
        if self._in_heading:
            self._heading_parts.append(data)
        if self._in_a:
            self._a_parts.append(data)
        if self._in_p:
            self._p_parts.append(data)


def _parse_animeyt_json_search(raw_json: str) -> list[AnimeYTSearchResult]:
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

    out: list[AnimeYTSearchResult] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        item_url = _clean_url_attr(str(item.get("url") or item.get("link") or ""))
        if not item_url or not is_animeyt_url(item_url):
            continue
        raw_title = str(item.get("title") or "").strip()
        title = " ".join(_html.unescape(raw_title).split()).strip()
        if not title:
            continue
        segs = [s for s in urlparse(item_url).path.split("/") if s]
        slug = segs[-1] if segs else ""
        raw_type = _strip_accents(str(item.get("type") or "")).lower()
        if "pelicula" in raw_type or "movie" in raw_type or (segs and segs[0].lower() == "pelicula"):
            ptype = "pelicula"
        elif "tv" in raw_type or "serie" in raw_type or (segs and segs[0].lower() == "tv"):
            ptype = "tv"
        elif len(segs) >= 2 and segs[1].lower() == "anime":
            ptype = "episode"
        else:
            ptype = ""
        meta_blob = f"{title} {item.get('year') or ''} {item.get('season') or ''} {item.get('status') or ''}"
        m_year = re.search(r"\b((?:19|20)\d{2})\b", meta_blob)
        year = m_year.group(1) if m_year else ""
        pid = str(item.get("id") or "").strip() or _stable_post_id(item_url, segs)
        poster = _clean_url_attr(str(item.get("image") or item.get("poster") or ""))
        rating = str(item.get("rating") or "").strip()
        out.append(
            AnimeYTSearchResult(
                post_id=pid,
                title=title,
                slug=slug,
                url=item_url,
                year=year,
                rating=rating,
                poster_url=poster,
                post_type=ptype,
            )
        )
    return out


async def search_animeyt(query: str, limit: int = 0) -> list[AnimeYTSearchResult]:
    clean_q = " ".join(query.split()).strip()
    if not clean_q:
        return []
    max_results = int(limit or 0)
    cache_key = _strip_accents(clean_q).lower()
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _SEARCH_TTL_SEC:
        return cached[1][:max_results] if max_results > 0 else list(cached[1])

    json_url = f"{ANIMEYT_BASE}/wp-json/aniyt/v1/catalog/search?{urlencode({'q': clean_q})}"
    search_url = f"{ANIMEYT_BASE}/?{urlencode({'s': clean_q})}"
    raw_json, first_html = await asyncio.gather(
        _fetch_text_http(json_url, referer=f"{ANIMEYT_BASE}/", timeout_sec=12.0),
        _fetch_text_http(search_url, referer=f"{ANIMEYT_BASE}/", timeout_sec=14.0),
        return_exceptions=True,
    )

    parsed_results: list[AnimeYTSearchResult] = []
    if isinstance(raw_json, str) and raw_json:
        parsed_results.extend(_parse_animeyt_json_search(raw_json))

    if isinstance(first_html, str) and first_html:
        parser = _AnimeYTSearchHTMLParser()
        parser.feed(first_html)
        parser.close()
        parsed_results.extend(parser.results)

        pg_nums = [int(m) for m in re.findall(r"/page/(\d+)/?", first_html, re.IGNORECASE)]
        max_pg = min(max(pg_nums), 25) if pg_nums else 1
        if max_pg > 1 and (max_results <= 0 or len(parsed_results) < max_results):
            sem = asyncio.Semaphore(5)

            async def _fetch_pg(pg: int) -> str:
                async with sem:
                    u = f"{ANIMEYT_BASE}/page/{pg}/?{urlencode({'s': clean_q})}"
                    return await _fetch_text_http(u, referer=search_url, timeout_sec=14.0)

            more_htmls = await asyncio.gather(*[_fetch_pg(pg) for pg in range(2, max_pg + 1)], return_exceptions=True)
            for doc in more_htmls:
                if isinstance(doc, str) and doc:
                    p2 = _AnimeYTSearchHTMLParser()
                    p2.feed(doc)
                    p2.close()
                    parsed_results.extend(p2.results)

    seen: set[str] = set()
    unique: list[AnimeYTSearchResult] = []
    for r in parsed_results:
        norm_u = r.url.rstrip("/").lower()
        if norm_u not in seen:
            seen.add(norm_u)
            unique.append(r)

    if unique:
        from core.imdb_meta import _norm_text as _imdb_norm, significant_query_tokens

        q_norm = _imdb_norm(clean_q)
        q_toks = significant_query_tokens(clean_q)
        if q_toks:
            exact_or_all: list[tuple[int, AnimeYTSearchResult]] = []
            partials: list[tuple[int, AnimeYTSearchResult]] = []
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


class _AnimeYTPostHTMLParser(HTMLParser):
    """Extrae título, iframes reales (con data-src y <template>), episodios y descargas con calidad."""

    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.h1_title = ""
        self.doc_title = ""
        self.overview = ""
        self.poster_url = ""
        self.player_sources: list[AnimeYTPlayerSource] = []
        self.downloads: list[AnimeYTDownloadSource] = []
        self.episodes: list[AnimeYTEpisodeInfo] = []
        self.block_values: list[str] = []

        self._seen_iframes: set[str] = set()
        self._seen_downloads: set[str] = set()
        self._seen_episodes: set[str] = set()

        self._in_h1 = False
        self._h1_parts: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._in_main = False
        self._in_aside_or_footer = 0

        self._in_ep_card = False
        self._ep_card_url = ""
        self._ep_card_title = ""
        self._ep_card_code = ""
        self._ep_card_search = ""
        self._in_ep_code = False
        self._ep_code_parts: list[str] = []
        self._in_ep_heading = False
        self._ep_heading_parts: list[str] = []

        self._in_block_select = False
        self._in_source_btn = False
        self._btn_index = ""
        self._btn_label = ""
        self._btn_text_parts: list[str] = []
        self._source_meta_by_index: dict[str, tuple[str, str, str]] = {}
        self._active_template_meta: tuple[str, str, str] | None = None
        self._pending_iframe_meta: tuple[str, str, str] = ("", "", "")

        self._soradd_depth = 0
        self._soradd_audio: tuple[str, str] = ("", "")
        self._soraurl_depth = 0
        self._soraurl_quality = ""
        self._soraurl_height = 0
        self._in_sora_hdr = False
        self._sora_hdr_parts: list[str] = []
        self._in_a_tag = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        cls_low = attr_map.get("class", "").lower()
        if self._in_source_btn:
            self._btn_text_parts.append(" ")

        if t == "main":
            self._in_main = True
        elif t in {"aside", "footer", "nav"}:
            self._in_aside_or_footer += 1
        elif t == "h1" and not self.h1_title:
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
                    img_u = _clean_url_attr(m_content, self.page_url)
                    if img_u.startswith(("http://", "https://")):
                        self.poster_url = img_u
                elif m_prop in {"og:description", "description"} and not self.overview:
                    self.overview = " ".join(m_content.split()).strip()[:320]
        elif t == "button":
            lbl = (attr_map.get("data-source-label") or "").strip()
            s_idx = (attr_map.get("data-source-index") or "").strip()
            if lbl or s_idx:
                self._in_source_btn = True
                self._btn_index = s_idx
                self._btn_label = lbl
                self._btn_text_parts.clear()
        elif t == "template":
            t_idx = (attr_map.get("data-source-template") or "").strip()
            if t_idx and t_idx in self._source_meta_by_index:
                self._active_template_meta = self._source_meta_by_index[t_idx]
        elif t == "div":
            if "soraddlx" in cls_low:
                self._soradd_depth += 1
                if self._soradd_depth == 1:
                    self._soradd_audio = ("", "")
            elif self._soradd_depth > 0:
                self._soradd_depth += 1

            if "soraurlx" in cls_low:
                self._soraurl_depth += 1
                if self._soraurl_depth == 1:
                    self._soraurl_quality = ""
                    self._soraurl_height = 0
            elif self._soraurl_depth > 0:
                self._soraurl_depth += 1
        elif (
            (self._soraurl_depth > 0 or self._soradd_depth > 0)
            and not self._in_a_tag
            and t in {"strong", "b", "h3", "h4", "span"}
        ):
            self._in_sora_hdr = True
            self._sora_hdr_parts.clear()
        elif t == "select" and attr_map.get("name", "").lower() == "ep_bloque":
            self._in_block_select = True
        elif t == "option" and self._in_block_select:
            val = (attr_map.get("value") or "").strip()
            if val and val not in self.block_values:
                self.block_values.append(val)
        elif t == "iframe":
            if "data-aniyt-trailer-frame" in attr_map:
                return
            cand_raw = ""
            for attr_name in ("data-src", "data-lazy-src", "src"):
                cleaned = _clean_url_attr(attr_map.get(attr_name, ""), self.page_url)
                if cleaned.startswith(("http://", "https://")):
                    cand_raw = cleaned
                    break
            if cand_raw:
                host = (urlparse(cand_raw).hostname or "").lower()
                if not any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_EXTERNAL_HOSTS):
                    lbl, audio_code, audio_lbl = self._active_template_meta or self._pending_iframe_meta
                    self._pending_iframe_meta = ("", "", "")
                    dedup_key = f"{audio_code}|{cand_raw}"
                    if dedup_key not in self._seen_iframes:
                        self._seen_iframes.add(dedup_key)
                        self.player_sources.append(
                            AnimeYTPlayerSource(
                                url=cand_raw,
                                quality="Embed",
                                label=lbl or "Embed",
                                audio_lang=audio_code,
                                audio_label=audio_lbl,
                                is_direct=_is_direct_video_url(cand_raw),
                            )
                        )
        elif t == "article" and ("aniyt-episode-card" in cls_low or "data-aniyt-episode-card" in attr_map):
            self._in_ep_card = True
            self._ep_card_url = ""
            self._ep_card_title = ""
            self._ep_card_code = ""
            self._ep_card_search = " ".join((attr_map.get("data-episode-search") or "").split()).strip()
        elif self._in_ep_card:
            if t == "a":
                href = _clean_url_attr(attr_map.get("href", ""), self.page_url)
                if href and is_animeyt_url(href) and not self._ep_card_url:
                    self._ep_card_url = href
            elif t == "span" and "aniyt-card-code" in cls_low:
                self._in_ep_code = True
                self._ep_code_parts.clear()
            elif t in {"h2", "h3", "h4"}:
                self._in_ep_heading = True
                self._ep_heading_parts.clear()
        elif t == "a" and self._in_aside_or_footer == 0:
            self._in_a_tag = True
            href = _clean_url_attr(attr_map.get("href", ""), self.page_url)
            if not href.startswith(("http://", "https://")):
                return
            if "descarga.php" in urlparse(href).path.lower():
                return
            host = (urlparse(href).hostname or "").lower()
            if any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_EXTERNAL_HOSTS):
                if is_animeyt_url(href):
                    low_p = urlparse(href).path.lower()
                    if re.search(r"/\d+/anime/", low_p) or "capitulo" in low_p or "episodio" in low_p:
                        self._maybe_add_episode_link(
                            href,
                            title_hint=attr_map.get("title") or attr_map.get("aria-label") or "",
                        )
                return

            fhost = identify_file_host(href)
            if fhost:
                audio_code, audio_lbl = self._soradd_audio
                dedup_dl = f"{audio_code}|{href}"
                if dedup_dl not in self._seen_downloads:
                    self._seen_downloads.add(dedup_dl)
                    h_val = (
                        self._soraurl_height
                        or _parse_resolution_height(attr_map.get("title", "") or href)
                    )
                    q_val = self._soraurl_quality or (f"{h_val}p" if h_val else attr_map.get("class", "HD"))
                    self.downloads.append(
                        AnimeYTDownloadSource(
                            url=href,
                            quality=q_val,
                            provider=fhost,
                            height=h_val,
                            audio_lang=audio_code,
                            audio_label=audio_lbl,
                        )
                    )

    def _maybe_add_episode_link(self, href: str, title_hint: str = "", code_hint: str = "") -> None:
        norm_u = href.rstrip("/").lower()
        if norm_u in self._seen_episodes or norm_u == self.page_url.rstrip("/").lower():
            return
        parsed = urlparse(href)
        low_p = parsed.path.lower()
        m_ep = re.search(r"(?:capitulo|episodio|ep)[-_]?0*(\d{1,4})\b", low_p)
        if not m_ep and code_hint:
            m_ep = re.search(r"\b(?:ep|cap)?\s*0*(\d{1,4})\b", code_hint, re.IGNORECASE)
        if m_ep:
            ep_num = int(m_ep.group(1))
        elif "movie" in code_hint.lower() or "/pelicula/" in self.page_url.lower():
            ep_num = len(self.episodes) + 1
        else:
            ep_num = len(self.episodes) + 1

        self._seen_episodes.add(norm_u)
        clean_title = " ".join((title_hint or f"Episodio {ep_num}").split()).strip()
        self.episodes.append(
            AnimeYTEpisodeInfo(
                title=clean_title,
                slug=parsed.path,
                episode_number=ep_num,
                url=href,
            )
        )

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_source_btn and t != "button":
            self._btn_text_parts.append(" ")
        if t == "main":
            self._in_main = False
        elif t in {"aside", "footer", "nav"} and self._in_aside_or_footer > 0:
            self._in_aside_or_footer -= 1
        elif t == "a":
            self._in_a_tag = False
        elif t == "button" and self._in_source_btn:
            self._in_source_btn = False
            btn_txt = " ".join("".join(self._btn_text_parts).split()).strip()
            a_code, a_lbl = ("", "")
            norm_btn = _strip_accents(btn_txt).lower()
            for tok_re, code_key in (
                (r"\bsub\b|\bjap\b|subtitulado", "sub"),
                (r"\blat\b|latino", "lat"),
                (r"\bcast\b|castellano", "cast"),
            ):
                if re.search(tok_re, norm_btn):
                    a_code, a_lbl = code_key, _AUDIO_LANG_LABELS[code_key]
                    break
            lbl_final = self._btn_label or btn_txt or "Embed"
            meta = (lbl_final, a_code, a_lbl)
            if self._btn_index:
                self._source_meta_by_index[self._btn_index] = meta
            self._pending_iframe_meta = meta
        elif t == "template":
            self._active_template_meta = None
        elif t == "div":
            if self._soraurl_depth > 0:
                self._soraurl_depth -= 1
                if self._soraurl_depth == 0:
                    self._soraurl_quality = ""
                    self._soraurl_height = 0
            if self._soradd_depth > 0:
                self._soradd_depth -= 1
                if self._soradd_depth == 0:
                    self._soradd_audio = ("", "")
        elif self._in_sora_hdr and t in {"strong", "b", "h3", "h4", "span"}:
            self._in_sora_hdr = False
            txt = " ".join("".join(self._sora_hdr_parts).split()).strip()
            if txt:
                h_parsed = _parse_resolution_height(txt)
                if self._soraurl_depth > 0 and h_parsed > 0:
                    self._soraurl_quality = txt
                    self._soraurl_height = h_parsed
                elif self._soradd_depth > 0 and self._soraurl_depth == 0:
                    ac, al = _normalize_audio_lang(txt)
                    if ac in {"sub", "lat", "cast"}:
                        self._soradd_audio = (ac, al)
        elif t == "h1" and self._in_h1:
            self._in_h1 = False
            txt = " ".join("".join(self._h1_parts).split()).strip()
            if txt:
                self.h1_title = txt
        elif t == "title" and self._in_title:
            self._in_title = False
            txt = " ".join("".join(self._title_parts).split()).strip()
            if txt:
                self.doc_title = txt
        elif t == "select" and self._in_block_select:
            self._in_block_select = False
        elif self._in_ep_card:
            if t == "span" and self._in_ep_code:
                self._in_ep_code = False
                self._ep_card_code = " ".join("".join(self._ep_code_parts).split()).strip()
            elif t in {"h2", "h3", "h4"} and self._in_ep_heading:
                self._in_ep_heading = False
                self._ep_card_title = " ".join("".join(self._ep_heading_parts).split()).strip()
            elif t == "article":
                self._in_ep_card = False
                if self._ep_card_url:
                    self._maybe_add_episode_link(
                        self._ep_card_url,
                        title_hint=self._ep_card_title or self._ep_card_search,
                        code_hint=self._ep_card_code,
                    )

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self._h1_parts.append(data)
        if self._in_title:
            self._title_parts.append(data)
        if self._in_ep_code:
            self._ep_code_parts.append(data)
        if self._in_ep_heading:
            self._ep_heading_parts.append(data)
        if self._in_source_btn:
            self._btn_text_parts.append(data)
        if self._in_sora_hdr:
            self._sora_hdr_parts.append(data)


def _decode_js_assignment(html_text: str, var_name: str, expected_type: type) -> Any:
    """Extrae un literal JSON asignado a una variable JS (ej. `const videoTabs = [...]`)."""
    m = re.search(rf"\b{re.escape(var_name)}\s*=\s*", html_text)
    if not m:
        return None
    start = m.end()
    while start < len(html_text) and html_text[start].isspace():
        start += 1
    if start >= len(html_text):
        return None
    try:
        parsed, _ = json.JSONDecoder().raw_decode(html_text, start)
    except ValueError:
        return None
    return parsed if isinstance(parsed, expected_type) else None


def parse_mytsumi_multi_links(html_text: str, multi_url: str) -> list[tuple[str, str, str]]:
    """Devuelve lista ordenada de (audio_lang, audio_label, container_url) desde multi.php."""
    found: dict[str, tuple[str, str, str]] = {}

    for m in re.finditer(
        r'<a[^>]+href=["\']([^"\']*(?:contenedor|container)\.php[^"\']*)["\'][^>]*>(.*?)</a>',
        html_text or "",
        re.IGNORECASE | re.DOTALL,
    ):
        c_url = _clean_url_attr(m.group(1), multi_url)
        inner_txt = re.sub(r"<[^>]+>", " ", m.group(2))
        lang_code, lang_lbl = _normalize_audio_lang(inner_txt)
        if not lang_code and c_url:
            lang_code, lang_lbl = _infer_audio_from_mytsumi_url(c_url)
        if c_url and lang_code and lang_code not in found:
            found[lang_code] = (lang_code, lang_lbl, c_url)

    qs = parse_qs(urlparse(multi_url).query)
    for key in ("sub", "lat", "cast"):
        cid = (qs.get(key) or [""])[0].strip()
        if cid and key not in found and re.fullmatch(r"[A-Za-z0-9_-]{4,40}", cid):
            c_url = urljoin(multi_url, f"contenedor.php?id={cid}")
            found[key] = (key, _AUDIO_LANG_LABELS[key], c_url)

    return sorted(found.values(), key=lambda item: _AUDIO_LANG_ORDER.get(item[0], 99))


def _infer_audio_from_mytsumi_url(url: str) -> tuple[str, str]:
    qs = parse_qs(urlparse(url).query)
    for key in ("lang", "only", "audio"):
        raw = (qs.get(key) or [""])[0].strip()
        if raw:
            code, lbl = _normalize_audio_lang(raw)
            if code in {"sub", "lat", "cast"}:
                return code, lbl
    return "", ""


def _ensure_container_open_param(url: str) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    if "open" not in qs:
        qs["open"] = ["1"]
    return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))


def _decode_b64_url(raw_b64: str, base_url: str) -> str:
    cleaned = re.sub(r"\s+", "", raw_b64 or "")
    if not cleaned:
        return ""
    padded = cleaned + "=" * ((4 - len(cleaned) % 4) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            decoded = decoder(padded.encode("ascii")).decode("utf-8", errors="ignore").strip()
        except Exception:
            continue
        candidate = _clean_url_attr(decoded, base_url)
        if candidate.startswith(("http://", "https://")):
            return candidate
    return ""


def _extract_options_target_url(html_text: str, page_url: str) -> str:
    """Decodifica azakuEncodedURL (Base64), atob(), location o iframe en mytsumi options.php."""
    txt = html_text or ""
    m_azaku = re.search(
        r"\b(?:azakuEncodedURL|encodedURL|targetURL)\s*=\s*[\"']([A-Za-z0-9+/=_-]{8,})[\"']",
        txt,
        re.IGNORECASE,
    )
    if m_azaku:
        cand = _decode_b64_url(m_azaku.group(1), page_url)
        if cand:
            return cand

    for m_atob in re.finditer(r"atob\(\s*[\"']([A-Za-z0-9+/=_-]{12,})[\"']\s*\)", txt):
        cand = _decode_b64_url(m_atob.group(1), page_url)
        if cand:
            return cand

    m_loc = re.search(
        r"(?:window\.)?location(?:\.href|\.replace)?\s*(?:=|\()\s*[\"']([^\"']+)[\"']",
        txt,
        re.IGNORECASE,
    )
    if m_loc:
        cand = _clean_url_attr(m_loc.group(1), page_url)
        if cand.startswith(("http://", "https://")) and cand.rstrip("/") != page_url.rstrip("/"):
            return cand

    m_meta = re.search(
        r'<meta[^>]+http-equiv=["\']refresh["\'][^>]+content=["\'][^"\']*url=([^"\'>;\s]+)',
        txt,
        re.IGNORECASE,
    )
    if m_meta:
        cand = _clean_url_attr(m_meta.group(1), page_url)
        if cand.startswith(("http://", "https://")):
            return cand

    for m_ifr in re.finditer(
        r'<iframe[^>]+(?:data-src|src)=["\']([^"\']+)["\']',
        txt,
        re.IGNORECASE,
    ):
        cand = _clean_url_attr(m_ifr.group(1), page_url)
        if not cand.startswith(("http://", "https://")):
            continue
        host = (urlparse(cand).hostname or "").lower()
        if not any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_EXTERNAL_HOSTS):
            return cand
    return ""


class _MytsumiContainerDOMParser(HTMLParser):
    """Parser DOM para mytsumi container.php?open=1 (botones de reproductores y paneles de descarga)."""

    def __init__(self, page_url: str, audio_lang: str = "", audio_label: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.audio_lang = audio_lang
        self.audio_label = audio_label
        self.is_intro = False
        self.intro_play_url = ""
        self.players: list[AnimeYTPlayerSource] = []
        self.downloads: list[AnimeYTDownloadSource] = []

        self._dl_panel_depth = 0
        self._dl_panel_quality = ""
        self._in_player_btn = False
        self._pending_player: dict[str, str] | None = None
        self._btn_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        cls_low = attr_map.get("class", "").lower()

        if attr_map.get("data-mode", "").lower() == "intro":
            self.is_intro = True

        if t == "a" and attr_map.get("id", "").lower() == "mytsumi-intro-play":
            intro_u = _clean_url_attr(attr_map.get("href", ""), self.page_url)
            if intro_u:
                self.intro_play_url = intro_u
            self.is_intro = True
            return

        if t == "button" and attr_map.get("data-player-url"):
            self._in_player_btn = True
            self._btn_parts.clear()
            self._pending_player = attr_map
            return

        if t == "div":
            if "mytsumi-download-panel" in cls_low or attr_map.get("data-quality-panel"):
                self._dl_panel_depth += 1
                if self._dl_panel_depth == 1:
                    self._dl_panel_quality = (attr_map.get("data-quality-panel") or "").strip()
            elif self._dl_panel_depth > 0:
                self._dl_panel_depth += 1
            return

        if t == "a" and ("mytsumi-download-button" in cls_low or self._dl_panel_depth > 0):
            dl_u = _clean_url_attr(attr_map.get("href", ""), self.page_url)
            if not dl_u.startswith(("http://", "https://")):
                return
            fhost = identify_file_host(dl_u)
            if not fhost:
                return
            q_txt = (
                self._dl_panel_quality
                or attr_map.get("data-quality")
                or attr_map.get("title")
                or ""
            ).strip()
            h = _parse_resolution_height(q_txt or dl_u) or 720
            q_lbl = q_txt or f"{h}p"
            self.downloads.append(
                AnimeYTDownloadSource(
                    url=dl_u,
                    quality=q_lbl,
                    provider=fhost,
                    height=h,
                    audio_lang=self.audio_lang,
                    audio_label=self.audio_label,
                )
            )

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "button" and self._in_player_btn:
            self._in_player_btn = False
            amap = self._pending_player or {}
            self._pending_player = None
            raw_u = _clean_url_attr(amap.get("data-player-url", ""), self.page_url)
            if raw_u.startswith(("http://", "https://")):
                btn_txt = " ".join("".join(self._btn_parts).split()).strip()
                kind = (amap.get("data-player-kind") or "").lower()
                lbl = (amap.get("data-player-label") or btn_txt or "Embed").strip()
                title_attr = (amap.get("title") or "").strip()
                h = (
                    _parse_resolution_height(title_attr)
                    or _parse_resolution_height(lbl)
                    or _parse_resolution_height(btn_txt)
                    or 720
                )
                lang_raw = (amap.get("data-only") or amap.get("data-lang") or "").strip()
                a_code, a_lbl = _normalize_audio_lang(lang_raw) if lang_raw else (self.audio_lang, self.audio_label)
                if lang_raw and a_code not in {"sub", "lat", "cast"}:
                    a_code, a_lbl = self.audio_lang, self.audio_label
                is_dir = (kind == "video") or _is_direct_video_url(raw_u)
                self.players.append(
                    AnimeYTPlayerSource(
                        url=raw_u,
                        quality=f"{h}p" if h else "HD",
                        height=h,
                        label=lbl,
                        audio_lang=a_code,
                        audio_label=a_lbl,
                        is_direct=is_dir,
                    )
                )
        elif t == "div" and self._dl_panel_depth > 0:
            self._dl_panel_depth -= 1
            if self._dl_panel_depth == 0:
                self._dl_panel_quality = ""

    def handle_data(self, data: str) -> None:
        if self._in_player_btn:
            self._btn_parts.append(data)


def parse_mytsumi_container_html(
    html_text: str,
    *,
    audio_lang: str = "",
    audio_label: str = "",
    base_url: str = "https://mytsumi.com/",
) -> tuple[list[AnimeYTPlayerSource], list[AnimeYTDownloadSource]]:
    """Extrae `videoTabs`/`downloadsByQuality` JS y DOM moderno (`container.php?open=1`) en Mytsumi."""
    players: list[AnimeYTPlayerSource] = []
    downloads: list[AnimeYTDownloadSource] = []
    seen_p: set[tuple[str, str]] = set()
    seen_d: set[tuple[str, str]] = set()

    tabs = _decode_js_assignment(html_text or "", "videoTabs", list) or []
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        if str(tab.get("status") or "active").lower() not in {"active", "1", "true", ""}:
            continue
        if bool(tab.get("is_fake_player")):
            continue
        raw_u = _clean_url_attr(str(tab.get("url") or ""), base_url)
        if not raw_u.startswith(("http://", "https://")):
            continue
        tab_name = str(tab.get("tab_name") or tab.get("server") or "Embed").strip()
        q_raw = str(tab.get("quality") or tab.get("resolution") or tab_name or "").strip()
        h = _parse_resolution_height(q_raw) or 720
        is_dir = (
            bool(tab.get("is_mp4"))
            or str(tab.get("type") or tab.get("kind") or "").lower() in {"video", "mp4", "direct"}
            or _is_direct_video_url(raw_u)
        )
        key_p = (audio_lang, raw_u)
        if key_p not in seen_p:
            seen_p.add(key_p)
            players.append(
                AnimeYTPlayerSource(
                    url=raw_u,
                    quality=f"{h}p" if h else "HD",
                    height=h,
                    label=tab_name,
                    audio_lang=audio_lang,
                    audio_label=audio_label,
                    is_direct=is_dir,
                )
            )

    dl_map = _decode_js_assignment(html_text or "", "downloadsByQuality", dict) or {}
    for q_lbl, items in dl_map.items():
        if not isinstance(items, list):
            continue
        h = _parse_resolution_height(str(q_lbl)) or 720
        for item in items:
            if not isinstance(item, dict):
                continue
            dl_u = _clean_url_attr(str(item.get("download_url") or item.get("url") or ""), base_url)
            if not dl_u.startswith(("http://", "https://")):
                continue
            fhost = identify_file_host(dl_u)
            if not fhost:
                continue
            key_d = (audio_lang, dl_u)
            if key_d not in seen_d:
                seen_d.add(key_d)
                downloads.append(
                    AnimeYTDownloadSource(
                        url=dl_u,
                        quality=str(q_lbl).strip(),
                        provider=fhost,
                        height=h,
                        audio_lang=audio_lang,
                        audio_label=audio_label,
                    )
                )

    dom_parser = _MytsumiContainerDOMParser(base_url, audio_lang=audio_lang, audio_label=audio_label)
    dom_parser.feed(html_text or "")
    dom_parser.close()

    for dp in dom_parser.players:
        key_p = (dp.audio_lang, dp.url)
        if key_p not in seen_p:
            seen_p.add(key_p)
            players.append(dp)
    for dd in dom_parser.downloads:
        key_d = (dd.audio_lang, dd.url)
        if key_d not in seen_d:
            seen_d.add(key_d)
            downloads.append(dd)

    return players, downloads


async def _resolve_mytsumi_embed(
    embed_url: str,
    referer_url: str,
    *,
    _hop: int = 0,
    forced_audio: tuple[str, str] = ("", ""),
) -> tuple[
    list[AnimeYTPlayerSource],
    list[AnimeYTDownloadSource],
    list[tuple[str, str]],
]:
    """Desempaqueta `multi.php`, `contenedor.php`, `container.php` (open=1) y `options.php`."""
    if _hop >= 4 or not embed_url:
        return [], [], []

    parsed = urlparse(embed_url)
    path_low = parsed.path.lower()
    inferred_code, inferred_lbl = _infer_audio_from_mytsumi_url(embed_url)
    eff_code = forced_audio[0] or inferred_code
    eff_lbl = forced_audio[1] or inferred_lbl

    if "options.php" in path_low:
        opt_html = await _fetch_text_http(embed_url, referer=referer_url, timeout_sec=16.0)
        if not opt_html:
            return [], [], []
        target = _extract_options_target_url(opt_html, embed_url)
        if not target:
            return [], [], []
        if is_mytsumi_url(target):
            return await _resolve_mytsumi_embed(
                target,
                embed_url,
                _hop=_hop + 1,
                forced_audio=(eff_code, eff_lbl),
            )
        qs_opt = parse_qs(parsed.query)
        lbl = ((qs_opt.get("server") or [""])[0] or "Embed").strip().title()
        ps = [
            AnimeYTPlayerSource(
                url=target,
                quality="HD",
                height=720,
                label=lbl,
                audio_lang=eff_code,
                audio_label=eff_lbl,
                is_direct=_is_direct_video_url(target),
            )
        ]
        audios = [(eff_code, eff_lbl)] if eff_code else []
        return ps, [], audios

    if "container.php" in path_low:
        open_url = _ensure_container_open_param(embed_url)
        c_html = await _fetch_text_http(open_url, referer=referer_url, timeout_sec=16.0)
        if not c_html:
            return [], [], []
        p_list, d_list = parse_mytsumi_container_html(
            c_html,
            audio_lang=eff_code,
            audio_label=eff_lbl,
            base_url=open_url,
        )
        if not p_list and not d_list:
            dom_chk = _MytsumiContainerDOMParser(open_url)
            dom_chk.feed(c_html)
            dom_chk.close()
            if dom_chk.intro_play_url and dom_chk.intro_play_url.rstrip("/") != open_url.rstrip("/"):
                c_html2 = await _fetch_text_http(dom_chk.intro_play_url, referer=open_url, timeout_sec=16.0)
                if c_html2:
                    p_list, d_list = parse_mytsumi_container_html(
                        c_html2,
                        audio_lang=eff_code,
                        audio_label=eff_lbl,
                        base_url=dom_chk.intro_play_url,
                    )
        final_players: list[AnimeYTPlayerSource] = []
        final_downloads: list[AnimeYTDownloadSource] = list(d_list)
        audio_opts: list[tuple[str, str]] = []
        seen_a: set[str] = set()
        for p in p_list:
            if is_mytsumi_url(p.url):
                np, nd, na = await _resolve_mytsumi_embed(
                    p.url,
                    open_url,
                    _hop=_hop + 1,
                    forced_audio=(p.audio_lang or eff_code, p.audio_label or eff_lbl),
                )
                final_players.extend(np)
                final_downloads.extend(nd)
                for ac, al in na:
                    if ac and ac not in seen_a:
                        seen_a.add(ac)
                        audio_opts.append((ac, al))
            else:
                final_players.append(p)
                if p.audio_lang and p.audio_lang not in seen_a:
                    seen_a.add(p.audio_lang)
                    audio_opts.append((p.audio_lang, p.audio_label or _AUDIO_LANG_LABELS.get(p.audio_lang, p.audio_lang)))
        for d in final_downloads:
            if d.audio_lang and d.audio_lang not in seen_a:
                seen_a.add(d.audio_lang)
                audio_opts.append((d.audio_lang, d.audio_label or _AUDIO_LANG_LABELS.get(d.audio_lang, d.audio_lang)))
        return final_players, final_downloads, audio_opts

    if "contenedor.php" in path_low:
        c_html = await _fetch_text_http(embed_url, referer=referer_url, timeout_sec=16.0)
        if not c_html:
            return [], [], []
        p_list, d_list = parse_mytsumi_container_html(
            c_html,
            audio_lang=eff_code,
            audio_label=eff_lbl,
            base_url=embed_url,
        )
        audios = [(eff_code, eff_lbl)] if eff_code and (p_list or d_list) else []
        return p_list, d_list, audios

    multi_html = await _fetch_text_http(embed_url, referer=referer_url, timeout_sec=16.0)
    lang_entries = parse_mytsumi_multi_links(multi_html, embed_url)
    if not lang_entries:
        # Si la URL de mytsumi ya contiene DOM/JS directo (p.ej. container servido con otra ruta)
        p_list, d_list = parse_mytsumi_container_html(
            multi_html,
            audio_lang=eff_code,
            audio_label=eff_lbl,
            base_url=embed_url,
        )
        if p_list or d_list:
            audios = [(eff_code, eff_lbl)] if eff_code else []
            return p_list, d_list, audios
        return [], [], []

    async def _fetch_lang(
        code: str, lbl: str, c_url: str
    ) -> tuple[str, str, list[AnimeYTPlayerSource], list[AnimeYTDownloadSource]]:
        c_low = urlparse(c_url).path.lower()
        if "container.php" in c_low or "options.php" in c_low:
            np, nd, _ = await _resolve_mytsumi_embed(
                c_url,
                embed_url,
                _hop=_hop + 1,
                forced_audio=(code, lbl),
            )
            return code, lbl, np, nd
        c_html = await _fetch_text_http(c_url, referer=embed_url, timeout_sec=16.0)
        if not c_html:
            return code, lbl, [], []
        ps, ds = parse_mytsumi_container_html(c_html, audio_lang=code, audio_label=lbl, base_url=c_url)
        return code, lbl, ps, ds

    resolved_langs = await asyncio.gather(
        *(_fetch_lang(code, lbl, c_url) for code, lbl, c_url in lang_entries[:4]),
        return_exceptions=True,
    )

    all_players: list[AnimeYTPlayerSource] = []
    all_downloads: list[AnimeYTDownloadSource] = []
    audio_options: list[tuple[str, str]] = []
    for res in resolved_langs:
        if not isinstance(res, tuple):
            continue
        code, lbl, ps, ds = res
        if ps or ds:
            audio_options.append((code, lbl))
            all_players.extend(ps)
            all_downloads.extend(ds)

    return all_players, all_downloads, audio_options


async def fetch_animeyt_post(
    url: str,
    *,
    follow_single_movie: bool = True,
    _hop: int = 0,
) -> AnimeYTPost | None:
    if not is_animeyt_url(url):
        return None

    cache_key = f"{url.strip().lower()}|m={int(follow_single_movie)}"
    cached = _POST_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) <= _POST_TTL_SEC:
        return cached[1]

    val_url = _validate_external_url(url)
    html = await _fetch_text_http(val_url, referer=f"{ANIMEYT_BASE}/")
    if not html:
        return None

    parser = _AnimeYTPostHTMLParser(val_url)
    parser.feed(html)
    parser.close()

    parsed = urlparse(val_url)
    segs = [s for s in parsed.path.split("/") if s]
    post_id = _stable_post_id(val_url, segs)
    slug = segs[-1] if segs else "anime"
    url_kind, _ = parse_animeyt_url(val_url)
    raw_title = parser.h1_title or parser.doc_title or slug.replace("-", " ").title()
    title = _clean_animeyt_title(raw_title) or slug.replace("-", " ").title()

    is_watch_page = url_kind in {"anime", "episodio", "capitulo"}
    episodes = [] if is_watch_page else list(parser.episodes)

    # Series largas (>50 capítulos): cargar bloques adicionales `ep_bloque` si existen
    if url_kind in {"tv", "pelicula"} and len(parser.block_values) > 1:
        extra_blocks = [b for b in parser.block_values if b != "0"][:15]
        if extra_blocks:
            base_clean = val_url.split("#", 1)[0].split("?", 1)[0]

            async def _fetch_block(blk: str) -> list[AnimeYTEpisodeInfo]:
                blk_url = f"{base_clean}?{urlencode({'ep_bloque': blk, 'ep_orden': 'ASC'})}"
                blk_html = await _fetch_text_http(blk_url, referer=val_url)
                if not blk_html:
                    return []
                bp = _AnimeYTPostHTMLParser(blk_url)
                bp.feed(blk_html)
                bp.close()
                return bp.episodes

            blk_results = await asyncio.gather(
                *(_fetch_block(b) for b in extra_blocks),
                return_exceptions=True,
            )
            seen_ep_urls = {ep.url.rstrip("/").lower() for ep in episodes}
            for res in blk_results:
                if not isinstance(res, list):
                    continue
                for ep in res:
                    nu = ep.url.rstrip("/").lower()
                    if nu not in seen_ep_urls:
                        seen_ep_urls.add(nu)
                        episodes.append(ep)

    episodes.sort(key=lambda e: (e.episode_number, e.url))

    # Película de entrega única (/pelicula/... -> 1 capítulo /<id>/anime/...)
    if (
        follow_single_movie
        and _hop == 0
        and url_kind == "pelicula"
        and not parser.player_sources
        and not parser.downloads
        and len(episodes) == 1
    ):
        watch_post = await fetch_animeyt_post(
            episodes[0].url,
            follow_single_movie=False,
            _hop=1,
        )
        if watch_post is not None:
            if title and (not watch_post.title or len(title) >= len(watch_post.title) * 0.7):
                watch_post.title = title
            watch_post.resolved_from_url = val_url
            if parser.poster_url and not watch_post.poster_url:
                watch_post.poster_url = parser.poster_url
            if parser.overview and not watch_post.overview:
                watch_post.overview = parser.overview
            if len(_POST_CACHE) >= _MAX_CACHE_ENTRIES:
                _POST_CACHE.pop(next(iter(_POST_CACHE)))
            _POST_CACHE[cache_key] = (time.monotonic(), watch_post)
            return watch_post

    # Desempaquetar contenedores Mytsumi (Sub / Latino / Castellano + descargas directas)
    final_players: list[AnimeYTPlayerSource] = []
    final_downloads: list[AnimeYTDownloadSource] = list(parser.downloads)
    audio_options: list[tuple[str, str]] = []
    seen_audio: set[str] = set()
    seen_player_urls: set[str] = set()
    seen_dl_urls: set[str] = {f"{d.audio_lang}|{d.url}" for d in final_downloads}

    def _add_audio(code: str, lbl: str) -> None:
        if code and code not in seen_audio:
            seen_audio.add(code)
            audio_options.append((code, lbl or _AUDIO_LANG_LABELS.get(code, code)))

    for fd in final_downloads:
        if fd.audio_lang:
            _add_audio(fd.audio_lang, fd.audio_label)

    for src in parser.player_sources:
        if is_mytsumi_url(src.url):
            forced = (src.audio_lang, src.audio_label) if src.audio_lang else ("", "")
            m_players, m_dls, m_audios = await _resolve_mytsumi_embed(
                src.url,
                val_url,
                forced_audio=forced,
            )
            for code, lbl in m_audios:
                _add_audio(code, lbl)
            for mp in m_players:
                if not mp.audio_lang and src.audio_lang:
                    mp.audio_lang = src.audio_lang
                    mp.audio_label = src.audio_label
                if mp.audio_lang:
                    _add_audio(mp.audio_lang, mp.audio_label)
                key_p = f"{mp.audio_lang}|{mp.url}"
                if key_p not in seen_player_urls:
                    seen_player_urls.add(key_p)
                    final_players.append(mp)
            for md in m_dls:
                if not md.audio_lang and src.audio_lang:
                    md.audio_lang = src.audio_lang
                    md.audio_label = src.audio_label
                if md.audio_lang:
                    _add_audio(md.audio_lang, md.audio_label)
                key_d = f"{md.audio_lang}|{md.url}"
                if key_d not in seen_dl_urls:
                    seen_dl_urls.add(key_d)
                    final_downloads.append(md)
            if not m_players and not m_dls:
                key_p = f"{src.audio_lang}|{src.url}"
                if key_p not in seen_player_urls:
                    seen_player_urls.add(key_p)
                    final_players.append(src)
        else:
            if src.audio_lang:
                _add_audio(src.audio_lang, src.audio_label)
            key_p = f"{src.audio_lang}|{src.url}"
            if key_p not in seen_player_urls:
                seen_player_urls.add(key_p)
                final_players.append(src)

    audio_options.sort(key=lambda item: _AUDIO_LANG_ORDER.get(item[0], 99))

    post = AnimeYTPost(
        post_id=post_id,
        title=title,
        slug=slug,
        url=val_url,
        overview=parser.overview,
        player_sources=final_players,
        downloads=final_downloads,
        episodes=episodes,
        post_type=url_kind or ("episode" if final_players or final_downloads else ""),
        audio_options=audio_options,
        poster_url=parser.poster_url,
    )

    if len(_POST_CACHE) >= _MAX_CACHE_ENTRIES:
        _POST_CACHE.pop(next(iter(_POST_CACHE)))
    _POST_CACHE[cache_key] = (time.monotonic(), post)
    return post


def build_animeyt_series_catalog(post: AnimeYTPost) -> SeriesCatalog | None:
    """Convierte un AnimeYTPost de serie (/tv/... o multi-episodio) en un SeriesCatalog interactivo."""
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


def rank_animeyt_sources(
    post: AnimeYTPost,
    max_height: int | None = None,
    audio_lang: str | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Ordena (embed_urls, direct_host_urls, magnets) priorizando idioma pedido, calidad y fiabilidad."""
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

    def _dl_priority(src: AnimeYTDownloadSource) -> tuple[int, int, int, int]:
        lb = _lang_bucket(src.audio_lang)
        h = src.height or 0
        fhost = identify_file_host(src.url) or src.provider.lower()
        h_prio = _DIRECT_HOST_PRIO.get(fhost, 20)
        if max_height and max_height > 0:
            fit = 0 if 0 < h <= max_height else (1 if h == 0 else 2)
            return (lb, fit, -h if fit == 0 else h, h_prio)
        return (lb, 0, -h, h_prio)

    direct_hosts: list[str] = []
    seen_dl: set[str] = set()
    for dl in sorted(post.downloads, key=_dl_priority):
        fhost = identify_file_host(dl.url)
        if not fhost or fhost == "1fichier" or "1fichier." in dl.url.lower():
            continue
        if dl.url not in seen_dl:
            seen_dl.add(dl.url)
            direct_hosts.append(dl.url)

    def _embed_priority(src: AnimeYTPlayerSource) -> tuple[int, int, int, int]:
        lb = _lang_bucket(src.audio_lang)
        low = src.url.lower()
        lbl = (src.label or "").lower()
        if src.is_direct or _is_direct_video_url(src.url):
            host_prio = 0
        elif "ok.ru" in low:
            host_prio = 1
        elif "filemoon" in low or "bysesukior" in low or "byse" in low or "moon" in lbl:
            host_prio = 2
        elif "my.mail.ru" in low or "streamtape" in low:
            host_prio = 3
        elif "mega.nz/embed" in low:
            host_prio = 4
        elif "rpmvid" in low or "abyss" in low:
            host_prio = 6
        else:
            host_prio = 5
        h = src.height or 720
        if max_height and max_height > 0:
            fit = 0 if 0 < h <= max_height else 2
            return (lb, fit, host_prio, -h if fit == 0 else h)
        return (lb, 0, host_prio, -h)

    embeds: list[str] = []
    seen_emb: set[str] = set()
    for ps in sorted(post.player_sources, key=_embed_priority):
        if ps.url not in seen_emb:
            seen_emb.add(ps.url)
            embeds.append(ps.url)

    return embeds, direct_hosts, []


def plan_animeyt_download_candidates(
    post: AnimeYTPost,
    max_height: int | None = None,
    audio_lang: str | None = None,
) -> list[tuple[str, str]]:
    """Genera secuencia priorizada ('host'|'embed', url) respetando presupuesto de calidad."""
    embeds, direct_hosts, _ = rank_animeyt_sources(
        post,
        max_height=max_height,
        audio_lang=audio_lang,
    )
    if not max_height or max_height <= 0:
        # Sin tope de calidad: hosts saludables y streams MP4 directos primero, luego embeds
        host_set: list[tuple[str, str]] = [("host", u) for u in direct_hosts]
        direct_players = [("embed", u) for u in embeds if is_direct_animeyt_player_url(u, post)]
        other_embeds = [("embed", u) for u in embeds if not is_direct_animeyt_player_url(u, post)]
        return direct_players + host_set + other_embeds

    dl_height_map = {d.url: (d.height or 0) for d in post.downloads}
    ps_height_map = {p.url: (p.height or 720) for p in post.player_sources}

    fit_hosts: list[tuple[str, str]] = []
    oversized_hosts: list[tuple[str, str]] = []
    for u in direct_hosts:
        h = dl_height_map.get(u, 0)
        if h == 0 or h <= max_height:
            fit_hosts.append(("host", u))
        else:
            oversized_hosts.append(("host", u))

    fit_direct_players: list[tuple[str, str]] = []
    fit_embeds: list[tuple[str, str]] = []
    oversized_embeds: list[tuple[str, str]] = []
    for u in embeds:
        h = ps_height_map.get(u, 720)
        is_dir = is_direct_animeyt_player_url(u, post)
        if h <= max_height:
            if is_dir:
                fit_direct_players.append(("embed", u))
            else:
                fit_embeds.append(("embed", u))
        else:
            oversized_embeds.append(("embed", u))

    return fit_hosts + fit_direct_players + fit_embeds + oversized_hosts + oversized_embeds
