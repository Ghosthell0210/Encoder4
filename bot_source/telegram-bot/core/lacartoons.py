"""Buscador, extractor de catálogo y reproductor de episodios para lacartoons.com."""

from __future__ import annotations

from dataclasses import dataclass, field
import html as _html
from html.parser import HTMLParser
import json
import logging
import re
import time
import uuid
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlencode, urljoin, urlparse

import aiohttp

from core import net_guard
from core.ffmpeg_bootstrap import has_curl_cffi
from core.host_extractors import get_shared_aiohttp_session
from core.series_extractor import SeasonInfo, SeriesCatalog, SeriesEpisode

logger = logging.getLogger("hydrocompress.lacartoons")

LACARTOONS_BASE = "https://www.lacartoons.com"
_LACARTOONS_HOSTS = frozenset({"lacartoons.com", "www.lacartoons.com"})
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SERIE_PATH_RE = re.compile(r"^/serie/(\d+)/?$", re.IGNORECASE)
_EP_PATH_RE = re.compile(r"^/serie/capitulo/(\d+)/?$", re.IGNORECASE)
_EP_NUM_PREFIX_RE = re.compile(r"^\s*(?:cap[ií]tulo|episodio|cap|ep)\.?\s*0*(\d{1,4})\s*[-–—:]?\s*(.*)$", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")

_AD_HOST_BLACKLIST = (
    "profitablecpmratenetwork.com",
    "googletagmanager.com",
    "google-analytics.com",
    "googlesyndication.com",
    "doubleclick.net",
    "paypal.com",
    "paypalobjects.com",
    "facebook.com",
    "twitter.com",
    "bit.ly",
)

_CACHE_TTL_SEC = 180.0
_MAX_CACHE_ENTRIES = 80
_SEARCH_CACHE: dict[str, tuple[float, list[LaCartoonsSearchResult]]] = {}
_CATALOG_CACHE: dict[str, tuple[float, SeriesCatalog]] = {}
_EPISODE_CACHE: dict[str, tuple[float, LaCartoonsEpisodeData]] = {}


@dataclass(slots=True)
class LaCartoonsSearchResult:
    series_id: str
    title: str
    url: str
    network: str = ""
    poster_url: str = ""


@dataclass(slots=True)
class LaCartoonsEmbedSource:
    url: str
    provider: str
    priority: int = 10


@dataclass(slots=True)
class LaCartoonsEpisodeData:
    episode_id: str
    url: str
    series_title: str
    episode_title: str
    embeds: list[LaCartoonsEmbedSource] = field(default_factory=list)


def clear_lacartoons_cache() -> None:
    _SEARCH_CACHE.clear()
    _CATALOG_CACHE.clear()
    _EPISODE_CACHE.clear()


def _trim_cache(cache: dict[str, Any]) -> None:
    if len(cache) > _MAX_CACHE_ENTRIES:
        for old_k in list(cache.keys())[:20]:
            cache.pop(old_k, None)


def is_lacartoons_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    return parsed.scheme.lower() in {"http", "https"} and host in _LACARTOONS_HOSTS


def parse_lacartoons_url(url: str) -> tuple[str, str]:
    """Devuelve ('serie', id), ('capitulo', id) o ('home', '')."""
    if not is_lacartoons_url(url):
        return ("", "")
    parsed = urlparse(url.strip())
    path = parsed.path or "/"
    m_ep = _EP_PATH_RE.match(path)
    if m_ep:
        return ("capitulo", m_ep.group(1))
    m_ser = _SERIE_PATH_RE.match(path)
    if m_ser:
        return ("serie", m_ser.group(1))
    return ("home", "")


def is_lacartoons_series_url(url: str) -> bool:
    kind, _ = parse_lacartoons_url(url)
    return kind == "serie"


def is_lacartoons_episode_url(url: str) -> bool:
    kind, _ = parse_lacartoons_url(url)
    return kind == "capitulo"


def _sanitize_embed_url(raw_src: str, base_url: str = LACARTOONS_BASE) -> str:
    txt = _html.unescape((raw_src or "").strip())
    if not txt:
        return ""
    # Algunas páginas de lacartoons incluyen atributos mal escapados dentro de src (p.ej. `" XSSMARK="1`).
    txt = re.split(r'[\s"\'<>]', txt, maxsplit=1)[0].strip()
    if not txt:
        return ""
    if txt.startswith("//"):
        txt = f"https:{txt}"
    elif txt.startswith("/"):
        txt = urljoin(base_url, txt)
    parsed = urlparse(txt)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname.lower()
    if any(bad in host for bad in _AD_HOST_BLACKLIST):
        return ""
    return txt


def _classify_embed_provider(embed_url: str) -> tuple[str, int]:
    host = (urlparse(embed_url).hostname or "").lower().removeprefix("www.")
    if host == "ok.ru" or host.endswith(".ok.ru") or "odnoklassniki" in host:
        return ("OK.ru", 0)
    if "embedorigin" in host:
        return ("EmbedOrigin", 1)
    if "rpmvid" in host or "cubeembed" in host:
        return ("RPMVid", 2)
    if "dailymotion" in host or host == "dai.ly":
        return ("Dailymotion", 3)
    if "rumble" in host:
        return ("Rumble", 3)
    if "voe" in host:
        return ("VOE", 4)
    return (host or "Reproductor", 5)


async def _fetch_text_http(url: str, *, referer: str = LACARTOONS_BASE, timeout_sec: float = 15.0) -> str:
    headers = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
    }
    if referer:
        headers["Referer"] = referer

    proxies_total = max(1, len(net_guard.get_net_guard().list_proxies()))
    for attempt in range(min(2, proxies_total)):
        cookies = net_guard.get_cookies_for_url(url)
        proxy = net_guard.get_active_proxy(url)
        await net_guard.acquire_domain_slot(url, min_delay_override=0.35)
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
                        net_guard.report_domain_block(url, status_code=resp.status_code, reason="lacartoons block")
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
                logger.warning("curl_cffi falló en lacartoons (%s): %s", url[:80], exc)
                if proxy and attempt == 0:
                    net_guard.rotate_proxy(proxy, reason=str(exc))
                    continue

        aio_proxy = proxy if proxy and urlparse(proxy).scheme.lower() in {"http", "https"} else None
        try:
            shared_sess = await get_shared_aiohttp_session() if not cookies else None
            kw_aio: dict[str, Any] = {"headers": headers, "allow_redirects": True}
            if aio_proxy:
                kw_aio["proxy"] = aio_proxy
            if shared_sess is not None:
                async with shared_sess.get(url, **kw_aio) as resp:
                    if resp.status in {403, 429, 503}:
                        net_guard.report_domain_block(url, status_code=resp.status, reason="lacartoons block")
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
            else:
                timeout = aiohttp.ClientTimeout(total=timeout_sec)
                async with aiohttp.ClientSession(timeout=timeout, cookies=cookies or None) as sess:
                    async with sess.get(url, **kw_aio) as resp:
                        if resp.status in {403, 429, 503}:
                            net_guard.report_domain_block(url, status_code=resp.status, reason="lacartoons block")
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
            logger.warning("aiohttp falló en lacartoons (%s): %s", url[:80], exc)
            if proxy and attempt == 0:
                net_guard.rotate_proxy(proxy, reason=str(exc))
                continue
            return ""

        if not should_retry:
            break
    return ""


class _LaCartoonsSearchParser(HTMLParser):
    """Extrae tarjetas de series (<a href="/serie/<id>">) en resultados de búsqueda."""

    def __init__(self, base_url: str = LACARTOONS_BASE) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.results: list[LaCartoonsSearchResult] = []
        self._in_card_link = False
        self._cur_href = ""
        self._cur_id = ""
        self._cur_img = ""
        self._in_title = False
        self._title_parts: list[str] = []
        self._in_net = False
        self._net_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls_tokens = set(amap.get("class", "").lower().split())

        if t == "a":
            href = amap.get("href", "").strip()
            abs_u = urljoin(self.base_url, href)
            m_ser = _SERIE_PATH_RE.match(urlparse(abs_u).path or "")
            if m_ser and is_lacartoons_url(abs_u):
                self._in_card_link = True
                self._cur_href = abs_u
                self._cur_id = m_ser.group(1)
                self._cur_img = ""
                self._title_parts.clear()
                self._net_parts.clear()
        elif self._in_card_link:
            if t == "img" and not self._cur_img:
                raw_src = amap.get("src", "").strip() or amap.get("data-src", "").strip()
                if raw_src and not raw_src.startswith("data:"):
                    self._cur_img = urljoin(self.base_url, raw_src)
            elif t == "p" and "nombre-serie" in cls_tokens:
                self._in_title = True
                self._title_parts.clear()
            elif t == "span" and ("marcadorseries" in cls_tokens or "marcador" in cls_tokens):
                self._in_net = True
                self._net_parts.clear()

    def handle_data(self, data: str) -> None:
        if not self._in_card_link:
            return
        if self._in_title:
            self._title_parts.append(data)
        elif self._in_net:
            self._net_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "p" and self._in_title:
            self._in_title = False
        elif t == "span" and self._in_net:
            self._in_net = False
        elif t == "a" and self._in_card_link:
            self._in_card_link = False
            title = " ".join("".join(self._title_parts).split()).strip()
            network = " ".join("".join(self._net_parts).split()).strip()
            if self._cur_id and title:
                self.results.append(
                    LaCartoonsSearchResult(
                        series_id=self._cur_id,
                        title=title,
                        url=self._cur_href,
                        network=network,
                        poster_url=self._cur_img,
                    )
                )


def parse_lacartoons_search_html(html_text: str, base_url: str = LACARTOONS_BASE) -> list[LaCartoonsSearchResult]:
    parser = _LaCartoonsSearchParser(base_url=base_url)
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception as exc:
        logger.warning("Error parseando resultados de búsqueda en LACartoons: %s", exc)
    out: list[LaCartoonsSearchResult] = []
    seen_ids: set[str] = set()
    for item in parser.results:
        if item.series_id in seen_ids:
            continue
        seen_ids.add(item.series_id)
        out.append(item)
    return out


class _LaCartoonsSeriesParser(HTMLParser):
    """Extrae ficha, temporadas y capítulos desde /serie/<id>."""

    def __init__(self, base_url: str = LACARTOONS_BASE) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self.network = ""
        self.poster_url = ""
        self.language = ""
        self.year = ""
        self.rating = ""
        self.overview = ""
        self.raw_episodes: list[tuple[int, str, str]] = []

        self._in_h2 = False
        self._h2_span_depth = 0
        self._h2_title_parts: list[str] = []
        self._h2_net_parts: list[str] = []

        self._in_img_wrap = False
        self._in_info_sec = False
        self._in_p = False
        self._p_parts: list[str] = []

        self._current_season = 1
        self._in_ep_a = False
        self._cur_ep_href = ""
        self._cur_ep_season = 1
        self._ep_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls_tokens = set(amap.get("class", "").lower().split())

        if t == "h2" and "subtitulo-linea" in cls_tokens and not self.title:
            self._in_h2 = True
            self._h2_span_depth = 0
            self._h2_title_parts.clear()
            self._h2_net_parts.clear()
        elif self._in_h2 and t == "span":
            self._h2_span_depth += 1

        if t == "div" and "imagen-serie" in cls_tokens:
            self._in_img_wrap = True
        elif self._in_img_wrap and t == "img" and not self.poster_url:
            src = amap.get("src", "").strip() or amap.get("data-src", "").strip()
            if src and not src.startswith("data:"):
                self.poster_url = urljoin(self.base_url, src)

        if t == "div" and "informacion-serie-seccion" in cls_tokens:
            self._in_info_sec = True
        elif self._in_info_sec and t == "p":
            self._in_p = True
            self._p_parts.clear()

        if t == "h4":
            tid = amap.get("data-temporada-id", "").strip()
            if tid.isdigit():
                self._current_season = max(1, int(tid))

        if t == "a":
            href = amap.get("href", "").strip()
            abs_u = urljoin(self.base_url, href)
            parsed = urlparse(abs_u)
            if _EP_PATH_RE.match(parsed.path or ""):
                qs = parse_qs(parsed.query)
                t_val = (qs.get("t") or [""])[0].strip()
                s_num = int(t_val) if t_val.isdigit() and int(t_val) > 0 else self._current_season
                self._in_ep_a = True
                self._cur_ep_href = abs_u
                self._cur_ep_season = s_num
                self._ep_parts.clear()

    def handle_data(self, data: str) -> None:
        if self._in_h2:
            if self._h2_span_depth > 0:
                self._h2_net_parts.append(data)
            else:
                self._h2_title_parts.append(data)
        if self._in_p:
            self._p_parts.append(data)
        if self._in_ep_a:
            self._ep_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_h2:
            if t == "span" and self._h2_span_depth > 0:
                self._h2_span_depth -= 1
            elif t == "h2":
                self._in_h2 = False
                title_txt = " ".join("".join(self._h2_title_parts).split()).strip()
                net_txt = " ".join("".join(self._h2_net_parts).split()).strip()
                if title_txt and not self.title:
                    self.title = title_txt
                if net_txt and not self.network:
                    self.network = net_txt

        if t == "div":
            if self._in_img_wrap:
                self._in_img_wrap = False
            if self._in_info_sec:
                self._in_info_sec = False

        if self._in_p and t == "p":
            self._in_p = False
            txt = " ".join("".join(self._p_parts).split()).strip()
            low = txt.lower()
            if low.startswith("idioma:"):
                self.language = txt.split(":", 1)[1].strip()
            elif low.startswith("año:") or low.startswith("ano:"):
                m_y = _YEAR_RE.search(txt)
                self.year = m_y.group(1) if m_y else txt.split(":", 1)[1].strip()
            elif low.startswith("valoración:") or low.startswith("valoracion:"):
                self.rating = txt.split(":", 1)[1].strip()
            elif low.startswith("reseña:") or low.startswith("resena:"):
                val = txt.split(":", 1)[1].strip()
                if val.lower() not in {"", "x", "-", "n/a"}:
                    self.overview = val

        if self._in_ep_a and t == "a":
            self._in_ep_a = False
            ep_text = " ".join("".join(self._ep_parts).split()).strip()
            if self._cur_ep_href:
                self.raw_episodes.append((self._cur_ep_season, self._cur_ep_href, ep_text))


def parse_lacartoons_series_html(
    html_text: str,
    url: str,
    *,
    base_url: str = LACARTOONS_BASE,
) -> SeriesCatalog | None:
    parser = _LaCartoonsSeriesParser(base_url=base_url)
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception as exc:
        logger.warning("Error parseando ficha de serie LACartoons (%s): %s", url[:80], exc)
        return None

    if not parser.raw_episodes:
        return None

    series_title = parser.title or "LACartoons"
    by_season: dict[int, list[SeriesEpisode]] = {}
    seen_ep_urls: set[str] = set()
    seq_by_season: dict[int, int] = {}

    for s_num, ep_url, raw_label in parser.raw_episodes:
        norm_u = ep_url.strip()
        if norm_u in seen_ep_urls:
            continue
        seen_ep_urls.add(norm_u)

        seq_by_season[s_num] = seq_by_season.get(s_num, 0) + 1
        ep_num = seq_by_season[s_num]
        ep_desc = raw_label
        m_pre = _EP_NUM_PREFIX_RE.match(raw_label)
        if m_pre:
            ep_num = max(1, int(m_pre.group(1)))
            ep_desc = (m_pre.group(2) or "").strip(" -–—:")
        full_ep_title = (
            f"{series_title} - T{s_num:02d}E{ep_num:02d} {ep_desc}".strip()
            if ep_desc
            else f"{series_title} - T{s_num:02d}E{ep_num:02d}"
        )
        by_season.setdefault(s_num, []).append(
            SeriesEpisode(
                series_title=series_title,
                season=s_num,
                episode=ep_num,
                episode_label=f"E{ep_num:02d}",
                title=full_ep_title,
                url=norm_u,
            )
        )

    seasons: list[SeasonInfo] = []
    for s_num in sorted(by_season.keys()):
        eps = sorted(by_season[s_num], key=lambda e: (e.episode, e.url))
        seasons.append(
            SeasonInfo(
                season_number=s_num,
                label=f"Temporada {s_num}",
                season_url=url,
                episodes=eps,
            )
        )

    if not seasons:
        return None

    notes: list[str] = []
    if parser.network:
        notes.append(f"Canal: {parser.network}")
    if parser.language:
        notes.append(f"Idioma: {parser.language}")
    return SeriesCatalog(
        series_title=series_title,
        series_url=url,
        seasons=seasons,
        quality_notes=notes,
        poster_url=parser.poster_url,
        overview=parser.overview,
        year=parser.year,
        rating=parser.rating,
    )


class _LaCartoonsEpisodeParser(HTMLParser):
    """Extrae título del episodio y enlaces <iframe>/<video> desde /serie/capitulo/<id>."""

    def __init__(self, base_url: str = LACARTOONS_BASE) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.series_title = ""
        self.episode_title = ""
        self.raw_embeds: list[str] = []

        self._in_video_info = False
        self._in_h2 = False
        self._h2_span_depth = 0
        self._h2_parts: list[str] = []
        self._in_h3 = False
        self._h3_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls_tokens = set(amap.get("class", "").lower().split())

        if t == "div" and "serie-video-informacion" in cls_tokens:
            self._in_video_info = True
        elif self._in_video_info and t == "h2" and not self.series_title:
            self._in_h2 = True
            self._h2_span_depth = 0
            self._h2_parts.clear()
        elif self._in_h2 and t == "span":
            self._h2_span_depth += 1
        elif self._in_video_info and t == "h3" and not self.episode_title:
            self._in_h3 = True
            self._h3_parts.clear()

        if t in {"iframe", "source", "video"}:
            for attr_name in ("src", "data-src"):
                val = amap.get(attr_name, "").strip()
                if val:
                    clean = _sanitize_embed_url(val, base_url=self.base_url)
                    if clean:
                        self.raw_embeds.append(clean)

    def handle_data(self, data: str) -> None:
        if self._in_h2 and self._h2_span_depth == 0:
            self._h2_parts.append(data)
        elif self._in_h3:
            self._h3_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_h2:
            if t == "span" and self._h2_span_depth > 0:
                self._h2_span_depth -= 1
            elif t == "h2":
                self._in_h2 = False
                txt = " ".join("".join(self._h2_parts).split()).strip()
                if txt and not self.series_title:
                    self.series_title = txt
        elif self._in_h3 and t == "h3":
            self._in_h3 = False
            txt = " ".join("".join(self._h3_parts).split()).strip()
            if txt and not self.episode_title:
                self.episode_title = txt


def parse_lacartoons_episode_html(
    html_text: str,
    url: str,
    *,
    base_url: str = LACARTOONS_BASE,
) -> LaCartoonsEpisodeData:
    parser = _LaCartoonsEpisodeParser(base_url=base_url)
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception as exc:
        logger.warning("Error parseando episodio LACartoons (%s): %s", url[:80], exc)

    _, ep_id = parse_lacartoons_url(url)
    embeds: list[LaCartoonsEmbedSource] = []
    seen_u: set[str] = set()
    for emb_u in parser.raw_embeds:
        if emb_u in seen_u:
            continue
        seen_u.add(emb_u)
        prov, prio = _classify_embed_provider(emb_u)
        embeds.append(LaCartoonsEmbedSource(url=emb_u, provider=prov, priority=prio))

    embeds.sort(key=lambda e: (e.priority, e.url))
    return LaCartoonsEpisodeData(
        episode_id=ep_id,
        url=url,
        series_title=parser.series_title or "LACartoons",
        episode_title=parser.episode_title or "",
        embeds=embeds,
    )


async def search_lacartoons(query: str, limit: int = 0) -> list[LaCartoonsSearchResult]:
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []
    key = clean_q.lower()
    now = time.monotonic()
    cached = _SEARCH_CACHE.get(key)
    if cached and (now - cached[0]) <= _CACHE_TTL_SEC:
        items = list(cached[1])
        return items[:limit] if limit > 0 else items

    search_url = f"{LACARTOONS_BASE}/?utf8=%E2%9C%93&Titulo={quote_plus(clean_q)}"
    html_text = await _fetch_text_http(search_url)
    if not html_text:
        return []
    parsed = parse_lacartoons_search_html(html_text, base_url=LACARTOONS_BASE)
    _SEARCH_CACHE[key] = (now, parsed)
    _trim_cache(_SEARCH_CACHE)
    return parsed[:limit] if limit > 0 else list(parsed)


async def fetch_lacartoons_series_catalog(url: str) -> SeriesCatalog | None:
    clean_u = (url or "").strip()
    if not is_lacartoons_series_url(clean_u):
        return None
    norm_k = clean_u.rstrip("/").lower()
    now = time.monotonic()
    cached = _CATALOG_CACHE.get(norm_k)
    if cached and (now - cached[0]) <= _CACHE_TTL_SEC:
        return cached[1]

    html_text = await _fetch_text_http(clean_u)
    if not html_text:
        return None
    catalog = parse_lacartoons_series_html(html_text, clean_u, base_url=LACARTOONS_BASE)
    if catalog is not None:
        _CATALOG_CACHE[norm_k] = (now, catalog)
        _trim_cache(_CATALOG_CACHE)
    return catalog


async def fetch_lacartoons_episode(url: str) -> LaCartoonsEpisodeData | None:
    clean_u = (url or "").strip()
    if not is_lacartoons_episode_url(clean_u):
        return None
    norm_k = clean_u.lower()
    now = time.monotonic()
    cached = _EPISODE_CACHE.get(norm_k)
    if cached and (now - cached[0]) <= _CACHE_TTL_SEC:
        return cached[1]

    html_text = await _fetch_text_http(clean_u)
    if not html_text:
        return None
    ep_data = parse_lacartoons_episode_html(html_text, clean_u, base_url=LACARTOONS_BASE)
    if ep_data.embeds:
        _EPISODE_CACHE[norm_k] = (now, ep_data)
        _trim_cache(_EPISODE_CACHE)
    return ep_data


_EMBEDORIGIN_HOSTS = frozenset({"embedorigin.cc", "www.embedorigin.cc", "streamorigin.cc", "www.streamorigin.cc"})
_EMBEDORIGIN_CODE_RE = re.compile(r"^/(?:e|v|embed)/([A-Za-z0-9_-]{4,64})/?$", re.IGNORECASE)
_SO_PLAY_SCRIPT_RE = re.compile(
    r"""<script[^>]+id=["']so-play["'][^>]*>(.*?)</script>""",
    re.IGNORECASE | re.DOTALL,
)


def is_embedorigin_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    return parsed.scheme.lower() in {"http", "https"} and host in _EMBEDORIGIN_HOSTS


def _extract_embedorigin_code(url: str) -> str:
    if not is_embedorigin_url(url):
        return ""
    m = _EMBEDORIGIN_CODE_RE.match(urlparse(url.strip()).path or "")
    return m.group(1) if m else ""


def parse_so_play_json(html_text: str) -> dict[str, Any] | None:
    """Extrae el payload JSON embebido en <script id="so-play"> de embedorigin.cc."""
    if not html_text:
        return None
    m = _SO_PLAY_SCRIPT_RE.search(html_text)
    if not m:
        return None
    raw = _html.unescape(m.group(1)).strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError as exc:
        logger.warning("JSON inválido en script so-play de embedorigin: %s", exc)
        return None


async def _post_json_http(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str],
    timeout_sec: float = 15.0,
) -> int:
    proxy = net_guard.get_active_proxy(url)
    await net_guard.acquire_domain_slot(url, min_delay_override=0.25)

    if has_curl_cffi():
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(impersonate="chrome", timeout=timeout_sec) as sess:
                kw: dict[str, Any] = {"headers": headers, "json": payload, "allow_redirects": True}
                if proxy:
                    kw["proxy"] = proxy
                resp = await sess.post(url, **kw)
                return int(resp.status_code)
        except Exception as exc:
            logger.warning("curl_cffi POST falló en embedorigin (%s): %s", url.split("?", 1)[0][:80], exc)

    aio_proxy = proxy if proxy and urlparse(proxy).scheme.lower() in {"http", "https"} else None
    try:
        kw_aio: dict[str, Any] = {"headers": headers, "json": payload, "allow_redirects": True}
        if aio_proxy:
            kw_aio["proxy"] = aio_proxy
        shared_sess = await get_shared_aiohttp_session()
        if shared_sess is not None:
            async with shared_sess.post(url, **kw_aio) as resp:
                return int(resp.status)
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout) as sess:
            async with sess.post(url, **kw_aio) as resp:
                return int(resp.status)
    except Exception as exc:
        logger.warning("aiohttp POST falló en embedorigin (%s): %s", url.split("?", 1)[0][:80], exc)
        return 0


def _validate_resolved_stream_url(raw_url: str) -> str:
    clean = (raw_url or "").strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname.lower()
    if any(bad in host for bad in _AD_HOST_BLACKLIST):
        return ""
    return clean


async def resolve_embedorigin_stream(
    embed_url: str,
    *,
    referer: str = LACARTOONS_BASE,
    timeout_sec: float = 15.0,
) -> tuple[str, dict[str, str]] | None:
    """Resuelve el enlace HLS/MP4 real de embedorigin.cc sin navegador ni cookies."""
    clean_embed = (embed_url or "").strip()
    code = _extract_embedorigin_code(clean_embed)
    if not code:
        return None
    parsed = urlparse(clean_embed)
    origin = f"{parsed.scheme.lower()}://{parsed.netloc}"
    base_embed = f"{origin}/e/{code}"
    clean_ref = (referer or LACARTOONS_BASE).strip()
    out_headers = {"Referer": f"{origin}/", "Origin": origin, "User-Agent": _UA}

    html_step1 = await _fetch_text_http(base_embed, referer=clean_ref, timeout_sec=timeout_sec)
    if not html_step1:
        logger.warning("embedorigin (%s) no devolvió HTML inicial.", code)
        return None
    payload1 = parse_so_play_json(html_step1)
    if not isinstance(payload1, dict):
        logger.warning("embedorigin (%s) no incluyó script so-play inicial.", code)
        return None

    data1 = payload1.get("data") if isinstance(payload1.get("data"), dict) else {}
    direct_stream = _validate_resolved_stream_url(str(data1.get("hls") or data1.get("mp4") or ""))
    if direct_stream:
        return direct_stream, out_headers

    ad_tok = str(data1.get("ad") or "").strip()
    view_tok = str(data1.get("view") or "").strip()
    duration = int(data1.get("duration") or 0) if str(data1.get("duration") or "").isdigit() else 0
    if not ad_tok:
        err1 = str(payload1.get("error") or "sin token de desbloqueo")
        logger.warning("embedorigin (%s) no entregó stream ni token ad: %s", code, err1[:160])
        return None

    if view_tok:
        beat_url = f"{origin}/app/v1/play/{code}/beat"
        beat_payload = {
            "session": uuid.uuid4().hex,
            "watched_sec": 0,
            "adblock": False,
            "ref": clean_ref,
            "pos": 0,
            "len": duration,
            "view": view_tok,
        }
        beat_headers = {
            "User-Agent": _UA,
            "Content-Type": "application/json",
            "Origin": origin,
            "Referer": base_embed,
        }
        beat_status = await _post_json_http(beat_url, beat_payload, headers=beat_headers, timeout_sec=timeout_sec)
        if beat_status not in {200, 204}:
            logger.warning("embedorigin (%s) check-in beat devolvió HTTP %s.", code, beat_status)

    query_variants: list[dict[str, str]] = [{"ref": clean_ref, "ad": ad_tok}]
    if view_tok:
        query_variants.append({"ref": clean_ref, "ad": ad_tok, "view": view_tok})

    for idx, q_params in enumerate(query_variants):
        step2_url = f"{base_embed}?{urlencode(q_params)}"
        html_step2 = await _fetch_text_http(step2_url, referer=base_embed, timeout_sec=timeout_sec)
        if not html_step2:
            continue
        payload2 = parse_so_play_json(html_step2)
        if not isinstance(payload2, dict):
            continue
        data2 = payload2.get("data") if isinstance(payload2.get("data"), dict) else {}
        resolved = _validate_resolved_stream_url(str(data2.get("hls") or data2.get("mp4") or ""))
        if resolved:
            return resolved, out_headers
        err2 = str(payload2.get("error") or "")
        if idx == 0 and view_tok and "has not checked in" in err2.lower():
            continue
        if err2:
            logger.warning("embedorigin (%s) rechazó desbloqueo: %s", code, err2[:160])
            break
    return None

