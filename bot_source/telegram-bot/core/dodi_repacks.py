"""Buscador, ficha técnica y extractor de enlaces de juegos PC desde DODI Repacks (dodi-repacks.pro)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import html as _html
import logging
import re
import time
from urllib.parse import quote_plus, unquote, urljoin, urlparse

from core.compucalitv import extract_archive_passwords_from_text
from core.gamezfull import (
    _clean_text,
    _extract_meta_field,
    _extract_release_tag,
    _extract_size_text,
    _fetch_html_resilient,
    _normalize_provider_name,
    _provider_display_label,
)
from core.host_extractors import identify_file_host

logger = logging.getLogger("hydrocompress.dodi")

DODI_BASE = "https://dodi-repacks.pro"
DODI_DEFAULT_PASSWORDS: tuple[str, ...] = ()

_SEARCH_CACHE: dict[str, tuple[float, list[DodiSearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, DodiPost]] = {}
_SEARCH_TTL_SEC = 180.0
_POST_TTL_SEC = 600.0
_MAX_CACHE_ENTRIES = 64


@dataclass(slots=True)
class DodiSearchResult:
    """Resultado de búsqueda en DODI Repacks."""

    title: str
    url: str
    poster_url: str = ""
    size_text: str = ""
    release_tag: str = "DODI Repack"
    summary: str = ""
    source_site: str = "dodi"


@dataclass(slots=True)
class DodiDownloadOption:
    """Opción de descarga (host directo, multiparte o torrent/magnet) en DODI Repacks."""

    option_id: str
    provider: str
    label: str
    kind: str  # torrent | single | multipart
    urls: list[str] = field(default_factory=list)
    part_count: int = 1
    size_text: str = ""
    release_tag: str = "DODI Repack"


@dataclass(slots=True)
class DodiPost:
    """Ficha completa de un juego de PC en DODI Repacks."""

    title: str
    url: str
    poster_url: str = ""
    overview: str = ""
    genres: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    size_text: str = ""
    release_tag: str = "DODI Repack"
    platform: str = "PC"
    requirements: str = ""
    passwords: list[str] = field(default_factory=list)
    downloads: list[DodiDownloadOption] = field(default_factory=list)
    source_site: str = "dodi"


def clear_dodi_cache() -> None:
    _SEARCH_CACHE.clear()
    _POST_CACHE.clear()


def is_dodi_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    host = (urlparse(clean).hostname or "").lower()
    if host not in {"dodi-repacks.pro", "www.dodi-repacks.pro"}:
        return False
    path = (urlparse(clean).path or "").lower().rstrip("/")
    if path in {"", "/"} and "?s=" not in clean.lower():
        return False
    return True


def _is_non_game_dodi_url(url: str) -> bool:
    if not is_dodi_url(url):
        return True
    path = urlparse(url.lower()).path.strip("/")
    if not path:
        return True
    bad_prefixes = (
        "category/",
        "tag/",
        "page/",
        "author/",
        "wp-",
        "feed",
        "comments",
        "contact",
        "dmca",
        "privacy",
        "disclaimer",
    )
    return any(path.startswith(p) or f"/{p}" in f"/{path}" for p in bad_prefixes)


def _clean_dodi_title(raw: str) -> str:
    t = _clean_text(raw)
    t = re.sub(r"\s*[-–|]\s*DODI\s*Repacks?.*$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s+(?:PC\s+Game\s+Free\s+Download|Free\s+Download|PC\s+Free\s+Download)\b", "", t, flags=re.IGNORECASE)
    return " ".join(t.split()).strip()


def build_dodi_filename(title: str, *, release_tag: str = "DODI Repack", ext: str = ".rar") -> str:
    """Construye un nombre limpio y seguro para guardar un juego de DODI Repacks."""
    clean_t = re.sub(r"[®™©]+", "", str(title or "Juego_PC"))
    clean_t = re.sub(r"[:/\\|]+", " ", clean_t)
    clean_t = " ".join(clean_t.split())
    rel = re.sub(r"[®™©:/\\|]+", " ", str(release_tag or "")).strip()
    rel = " ".join(rel.split())
    if rel and rel.lower() not in clean_t.lower():
        base = f"{clean_t} [{rel}]"
    else:
        base = clean_t
    safe_base = "".join(c if c.isalnum() or c in " -_.()[]" else " " for c in base)
    safe_base = re.sub(r"_+", "_", safe_base)
    safe_base = " ".join(safe_base.split()).strip(" ._")[:96] or "Juego_PC"
    clean_ext = ext if str(ext or "").startswith(".") else f".{ext or 'rar'}"
    return f"{safe_base}{clean_ext.lower()}"


async def _fetch_dodi_html(url: str) -> str:
    return await _fetch_html_resilient(
        url,
        referer=DODI_BASE,
        timeout_sec=18.0,
        site_label="DODI Repacks",
    )


def parse_dodi_search_html(html_text: str) -> list[DodiSearchResult]:
    """Extrae lista limpia de resultados desde una búsqueda WordPress de dodi-repacks.pro."""
    raw = html_text or ""
    results: list[DodiSearchResult] = []
    seen_urls: set[str] = set()

    for m_art in re.finditer(r"<article\b[^>]*>(.*?)</article>", raw, re.IGNORECASE | re.DOTALL):
        block = m_art.group(1)
        m_link = re.search(
            r'<h[1-4][^>]*class=["\'][^"\']*entry-title[^"\']*["\'][^>]*>\s*<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
            block,
            re.IGNORECASE | re.DOTALL,
        )
        if not m_link:
            m_link = re.search(
                r'<a[^>]+href=["\'](https?://(?:www\.)?dodi-repacks\.pro/[^"\'#?]+/?)["\'][^>]+rel=["\']bookmark["\'][^>]*>(.*?)</a>',
                block,
                re.IGNORECASE | re.DOTALL,
            )
        if not m_link:
            continue

        href = urljoin(DODI_BASE, _html.unescape(m_link.group(1).strip()))
        if _is_non_game_dodi_url(href):
            continue
        norm_u = href.rstrip("/").lower()
        if norm_u in seen_urls:
            continue

        title = _clean_dodi_title(m_link.group(2))
        if not title:
            continue

        seen_urls.add(norm_u)
        poster_url = ""
        m_img = re.search(
            r'<img[^>]+(?:data-lazy-src|data-src|src)=["\']([^"\']+)["\']',
            block,
            re.IGNORECASE,
        )
        if m_img:
            cand_img = urljoin(DODI_BASE, _html.unescape(m_img.group(1).strip()))
            if cand_img.startswith(("http://", "https://")) and not cand_img.startswith("data:"):
                poster_url = cand_img

        m_sum = re.search(r'<div[^>]+class=["\'][^"\']*entry-summary[^"\']*["\'][^>]*>(.*?)</div>', block, re.IGNORECASE | re.DOTALL)
        summary = _clean_text(m_sum.group(1)) if m_sum else _clean_text(block)
        size_text = _extract_size_text(summary)
        raw_rel = _extract_release_tag(f"{title} {summary}")
        rel_tag = "DODI Repack" if (not raw_rel or raw_rel.lower() in {"dodi", "repack"}) else raw_rel

        results.append(
            DodiSearchResult(
                title=title,
                url=href,
                poster_url=poster_url,
                size_text=size_text,
                release_tag=rel_tag,
                summary=summary[:180],
                source_site="dodi",
            )
        )

    return results


async def search_dodi_repacks(query: str, *, limit: int = 0) -> list[DodiSearchResult]:
    """Busca juegos de PC en dodi-repacks.pro recorriendo todas las páginas disponibles."""
    clean_q = " ".join((query or "").split()).strip()
    if not clean_q:
        return []
    max_results = int(limit or 0)
    key = clean_q.lower()
    now = time.monotonic()
    cached = _SEARCH_CACHE.get(key)
    if cached and (now - cached[0]) < _SEARCH_TTL_SEC:
        return cached[1][:max_results] if max_results > 0 else list(cached[1])

    q_enc = quote_plus(clean_q)
    search_url = f"{DODI_BASE}/?s={q_enc}"
    html_text = await _fetch_dodi_html(search_url)
    all_items = list(parse_dodi_search_html(html_text))

    pg_nums = [int(m) for m in re.findall(r"/page/(\d+)/?", html_text or "", re.IGNORECASE)]
    max_pg = min(max(pg_nums), 25) if pg_nums else 1
    if max_pg > 1 and (max_results <= 0 or len(all_items) < max_results):
        sem = asyncio.Semaphore(5)

        async def _fetch_pg(pg: int) -> str:
            async with sem:
                return await _fetch_dodi_html(f"{DODI_BASE}/page/{pg}/?s={q_enc}")

        more_htmls = await asyncio.gather(*[_fetch_pg(pg) for pg in range(2, max_pg + 1)], return_exceptions=True)
        for doc in more_htmls:
            if isinstance(doc, str) and doc:
                all_items.extend(parse_dodi_search_html(doc))

    dedup: list[DodiSearchResult] = []
    seen_urls: set[str] = set()
    for it in all_items:
        nu = it.url.rstrip("/").lower()
        if nu not in seen_urls:
            seen_urls.add(nu)
            dedup.append(it)

    if len(_SEARCH_CACHE) >= _MAX_CACHE_ENTRIES:
        _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)))
    _SEARCH_CACHE[key] = (now, dedup)
    return dedup[:max_results] if max_results > 0 else dedup


def _is_valid_dodi_download_url(url: str) -> bool:
    u = (url or "").strip()
    if not u:
        return False
    low = u.lower()
    if low.startswith("javascript:") or low.startswith("#"):
        return False
    if low.startswith("magnet:?xt=urn:btih:"):
        return True
    if not u.startswith(("http://", "https://")):
        return False
    if is_dodi_url(u):
        return False

    parsed = urlparse(u)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]

    ad_or_info_hosts = (
        "edgeload.cyou",
        "facebook.com",
        "twitter.com",
        "x.com",
        "instagram.com",
        "youtube.com",
        "youtu.be",
        "t.me",
        "telegram.me",
        "discord.gg",
        "discord.com",
        "steampowered.com",
        "store.steampowered.com",
        "epicgames.com",
        "gog.com",
        "fonts.googleapis.com",
        "gravatar.com",
        "wp.com",
        "w.org",
    )
    if any(host == ah or host.endswith(f".{ah}") for ah in ad_or_info_hosts):
        return False
    if low.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".css", ".js", ".svg", ".ico")):
        return False
    if low.endswith(".torrent"):
        return True

    fhost = identify_file_host(u)
    if fhost:
        segs = [s for s in (parsed.path or "").split("/") if s]
        # Evitar enlaces genéricos sin ID como https://datanodes.to/download
        if fhost == "datanodes" and (not segs or (len(segs) == 1 and segs[0].lower() in {"download", "login", "register"})):
            return False
        if not segs and not parsed.query:
            return False
        return True
    return False


def _group_dodi_links(
    raw_links: list[tuple[str, str]],
    default_size: str = "",
    default_release: str = "DODI Repack",
) -> list[DodiDownloadOption]:
    torrents: list[str] = []
    by_bucket: dict[tuple[str, str], list[str]] = {}
    seen_urls: set[str] = set()

    for raw_u, ctx in raw_links:
        u = _html.unescape((raw_u or "").strip())
        if not _is_valid_dodi_download_url(u) or u in seen_urls:
            continue
        seen_urls.add(u)
        low_u = u.lower()
        low_ctx = (ctx or "").lower()

        if low_u.startswith("magnet:?") or low_u.endswith(".torrent"):
            torrents.append(u)
            continue

        fhost = identify_file_host(u) or ""
        prov = _normalize_provider_name(fhost, low_ctx, u)
        decoded_u = unquote(low_u)
        is_part = bool(
            re.search(
                r"(?:part|parte)[._\s-]*0*\d+|(?:\.part0*\d+|\.r\d{2}|\.z\d{2}|\.\d{3})(?:$|/file|\?)",
                f"{low_ctx} {decoded_u}",
                re.IGNORECASE,
            )
        )
        mode = "multipart" if is_part else "single"
        by_bucket.setdefault((prov, mode), []).append(u)

    options: list[DodiDownloadOption] = []
    if torrents:
        options.append(
            DodiDownloadOption(
                option_id=hashlib.sha1(torrents[0].encode("utf-8", "ignore")).hexdigest()[:8],
                provider="torrent",
                label="🧲 Torrent / Magnet",
                kind="torrent",
                urls=torrents[:3],
                part_count=1,
                size_text=default_size,
                release_tag=default_release,
            )
        )

    prio_order = {
        "gofile": 1,
        "pixeldrain": 2,
        "mediafire": 3,
        "mega": 4,
        "gdrive": 5,
        "buzzheavier": 6,
        "1fichier": 7,
        "megaup": 8,
        "transferit": 9,
        "vikingfile": 10,
        "krakenfiles": 11,
        "datanodes": 12,
    }
    sorted_keys = sorted(
        by_bucket.keys(),
        key=lambda k: (prio_order.get(k[0], 99), 0 if k[1] == "single" else 1, len(by_bucket[k])),
    )
    for prov, mode in sorted_keys:
        urls = by_bucket[(prov, mode)]
        if mode == "multipart" and len(urls) > 1:
            def _part_key(item: tuple[int, str]) -> tuple[int, int]:
                idx, us = item
                m_pn = re.search(r"(?:part|parte)[._\s-]*0*(\d+)|\.0*(\d{2,3})(?:$|/file|\?)", unquote(us), re.IGNORECASE)
                if m_pn:
                    for g in m_pn.groups():
                        if g and g.isdigit():
                            return (0, int(g))
                return (1, idx)

            urls = [u for _, u in sorted(enumerate(urls), key=_part_key)]
            oid = hashlib.sha1("|".join(urls[:3]).encode("utf-8", "ignore")).hexdigest()[:8]
            options.append(
                DodiDownloadOption(
                    option_id=oid,
                    provider=prov,
                    label=f"{_provider_display_label(prov)} · {len(urls)} partes",
                    kind="multipart",
                    urls=urls,
                    part_count=len(urls),
                    size_text=default_size,
                    release_tag=default_release,
                )
            )
        else:
            for idx_s, single_u in enumerate(urls[:3], 1):
                suffix = f" #{idx_s}" if len(urls) > 1 else ""
                oid = hashlib.sha1(single_u.encode("utf-8", "ignore")).hexdigest()[:8]
                options.append(
                    DodiDownloadOption(
                        option_id=oid,
                        provider=prov,
                        label=f"{_provider_display_label(prov)} · 1 Link{suffix}",
                        kind="single",
                        urls=[single_u],
                        part_count=1,
                        size_text=default_size,
                        release_tag=default_release,
                    )
                )

    return options


def parse_dodi_post_html(html_text: str, url: str) -> DodiPost:
    """Extrae ficha detallada y espejos de descarga reales desde un post de dodi-repacks.pro."""
    raw = html_text or ""

    title = ""
    for pat in (
        r'<h1[^>]+class=["\'][^"\']*entry-title[^"\']*["\'][^>]*>(.*?)</h1>',
        r"<h1[^>]*>(.*?)</h1>",
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        r"<title[^>]*>(.*?)</title>",
    ):
        m_t = re.search(pat, raw, re.IGNORECASE | re.DOTALL)
        if m_t:
            cand = _clean_dodi_title(m_t.group(1))
            if cand:
                title = cand
                break
    if not title:
        title = "Juego PC"

    m_ec = re.search(r'<div[^>]+class=["\'][^"\']*entry-content[^"\']*["\'][^>]*>(.*)', raw, re.IGNORECASE | re.DOTALL)
    body_html = m_ec.group(1) if m_ec else raw
    body_html = re.split(
        r'<(?:footer|section)\b|<div[^>]+id=["\']comments["\']|<!--\s*CONTENT END',
        body_html,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    # Eliminar bloques publicitarios insertados (p.ej. botones falsos DOWNLOAD NOW de edgeload.cyou)
    body_html = re.sub(
        r'<div[^>]+class=["\'][^"\']*code-block[^"\']*["\'][^>]*>.*?</div>',
        "",
        body_html,
        flags=re.IGNORECASE | re.DOTALL,
    )

    # Carátula principal (priorizar imagen previa a Screenshots; fallback og:image)
    pre_screens = re.split(r"<h[234][^>]*>\s*(?:<strong>)?\s*Screenshots", body_html, maxsplit=1, flags=re.IGNORECASE)[0]
    poster_url = ""
    for scope_img in (pre_screens, raw):
        for pat_img in (
            r'<img[^>]+(?:data-lazy-src|data-src|src)=["\']([^"\']+)["\']',
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        ):
            m_p = re.search(pat_img, scope_img, re.IGNORECASE)
            if m_p:
                cand_p = urljoin(url, _html.unescape(m_p.group(1).strip()))
                if cand_p.startswith(("http://", "https://")) and not cand_p.startswith("data:") and "gravatar.com" not in cand_p.lower():
                    poster_url = cand_p
                    break
        if poster_url:
            break

    plain = re.sub(r"<(?:br|/?p|/?div|/?li|/?tr|/?h[1-6])[^>]*>", "\n", body_html, flags=re.IGNORECASE)
    plain = _html.unescape(re.sub(r"<[^>]+>", " ", plain))
    plain = "\n".join(" ".join(ln.split()) for ln in plain.splitlines() if ln.strip())

    files_sz = _extract_meta_field(plain, ("Files Size", "File Size", "Size"))
    repack_sz = _extract_meta_field(plain, ("Repack Size",))
    size_text = _extract_size_text(files_sz) or _extract_size_text(repack_sz) or _extract_size_text(plain)

    box_title = _extract_meta_field(plain, ("Title",))
    raw_rel = _extract_release_tag(f"{box_title}\n{title}") or _extract_release_tag(plain[:1500])
    if not raw_rel or raw_rel.lower() in {"dodi", "repack"}:
        release_tag = "DODI Repack"
    else:
        release_tag = raw_rel

    genre_raw = _extract_meta_field(plain, ("Genre", "Genres"))
    genres = [x.strip() for x in re.split(r"[,/|]+", genre_raw) if x.strip()][:5] if genre_raw else []

    lang_raw = _extract_meta_field(plain, ("Languages", "Language"))
    languages = [
        x.strip()
        for x in re.split(r"[,/|]+", lang_raw)
        if x.strip() and x.strip().lower() not in {"etc", "etc…", "etc..."}
    ][:5] if lang_raw else []

    overview = ""
    for para in plain.splitlines():
        if len(para) >= 65 and not re.match(
            r"^(?:Title|Genre|Developer|Publisher|Release Date|Languages|Files Size|Repack Size|OS|Processor|Memory|Graphics|Storage|Games Information|About |Screenshots|System Requirements|How To Install|Download Links)\b",
            para,
            re.IGNORECASE,
        ):
            if "free download with single direct download link" in para.lower():
                continue
            overview = para[:280]
            break

    req_parts: list[str] = []
    for lbl in ("OS", "Processor", "CPU", "Memory", "RAM", "Graphics", "Storage", "Hard Drive"):
        val = _extract_meta_field(plain, (lbl,))
        if val:
            req_parts.append(f"{lbl}: {val[:52]}")
        if len(req_parts) >= 4:
            break
    requirements = " · ".join(req_parts)

    passwords = [
        pw
        for pw in extract_archive_passwords_from_text(body_html)
        if pw.lower() not in {d.lower() for d in DODI_DEFAULT_PASSWORDS}
    ]

    # Acotar enlaces prioritariamente a la sección de descargas ("Download Links" / "Download Mirrors")
    m_dl_sec = re.search(
        r"<h[234][^>]*>.*?(?:Download\s+Links?|Download\s+Mirrors?|Mirrors?|Torrent).*?</h[234]>(.*)",
        body_html,
        re.IGNORECASE | re.DOTALL,
    )
    dl_html = m_dl_sec.group(1) if m_dl_sec else body_html

    raw_links: list[tuple[str, str]] = []
    cur_hint = ""
    for m_tok in re.finditer(r'<(h[1-6]|strong|b|mark|a)\b([^>]*)>(.*?)</\1>', dl_html, re.IGNORECASE | re.DOTALL):
        tname = m_tok.group(1).lower()
        attrs_s = m_tok.group(2)
        inner_t = _clean_text(m_tok.group(3))
        if tname in {"h1", "h2", "h3", "h4", "h5", "h6", "strong", "b", "mark"}:
            if any(
                k in inner_t.lower()
                for k in (
                    "datanodes", "1fichier", "gofile", "mega", "mediafire", "pixeldrain",
                    "buzzheavier", "vikingfile", "krakenfiles", "torrent", "magnet", "drive", "part",
                )
            ):
                cur_hint = inner_t[:60]
            continue
        m_href = re.search(r'href=["\']([^"\']+)["\']', attrs_s, re.IGNORECASE)
        if m_href:
            href_val = _html.unescape(m_href.group(1).strip())
            raw_links.append((href_val, f"{cur_hint} {inner_t}".strip()))

    for m_a in re.finditer(r'href=["\']((?:https?://|magnet:\?xt=)[^"\']+)["\']', dl_html, re.IGNORECASE):
        raw_links.append((_html.unescape(m_a.group(1).strip()), ""))

    options = _group_dodi_links(raw_links, default_size=size_text, default_release=release_tag)
    return DodiPost(
        title=title,
        url=url,
        poster_url=poster_url,
        overview=overview,
        genres=genres,
        languages=languages,
        size_text=size_text,
        release_tag=release_tag,
        platform="PC",
        requirements=requirements,
        passwords=passwords,
        downloads=options,
        source_site="dodi",
    )


async def fetch_dodi_post(url: str) -> DodiPost | None:
    """Descarga y parsea la ficha de un juego en dodi-repacks.pro."""
    clean_u = (url or "").strip()
    if not is_dodi_url(clean_u):
        return None
    key = clean_u.rstrip("/").lower()
    now = time.monotonic()
    cached = _POST_CACHE.get(key)
    if cached and (now - cached[0]) < _POST_TTL_SEC:
        return cached[1]

    html_text = await _fetch_dodi_html(clean_u)
    post = parse_dodi_post_html(html_text, clean_u)

    if len(_POST_CACHE) >= _MAX_CACHE_ENTRIES:
        _POST_CACHE.pop(next(iter(_POST_CACHE)))
    _POST_CACHE[key] = (now, post)
    return post
