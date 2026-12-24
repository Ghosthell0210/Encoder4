"""Buscador, ficha técnica y resolvedor blizzpaste.com/Pastebin para juegos PC desde BlizzBoyGames."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import html as _html
import ipaddress
import json
import logging
from pathlib import Path
import re
import socket
import time
from typing import Any
from urllib.parse import quote, quote_plus, unquote, urlparse
import urllib.request

from core.gamezfull import (
    _clean_text,
    _extract_size_text,
    _normalize_provider_name,
    _provider_display_label,
)
from core.pivigames import _is_supported_game_host

logger = logging.getLogger("hydrocompress.blizzboygames")

BLIZZBOY_BASE = "https://www.blizzboygames.net"
BLIZZBOY_WP_API = f"{BLIZZBOY_BASE}/wp-json/wp/v2/posts"
BLIZZBOY_MEDIA_API = f"{BLIZZBOY_BASE}/wp-json/wp/v2/media"
BLIZZBOY_DEFAULT_PASSWORDS: tuple[str, ...] = ("www.blizzboygames.net", "blizzboygames.net")

_SEARCH_CACHE: dict[str, tuple[float, list[BlizzBoySearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, BlizzBoyPost]] = {}
_BLIZZPASTE_CACHE: dict[str, tuple[float, list[str]]] = {}
_SEARCH_TTL_SEC = 180.0
_POST_TTL_SEC = 600.0
_BLIZZPASTE_TTL_SEC = 900.0
_MAX_CACHE_ENTRIES = 64
_MAX_PASTEBIN_BYTES = 512 * 1024

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

_ANCHOR_RE = re.compile(r'<a[^>]+href=["\'](https?://[^"\'<>\s]+)["\'][^>]*>(.*?)</a>', re.I | re.S)
_URL_IN_HTML_RE = re.compile(r'href=["\'](https?://[^"\'<>\s]+)["\']', re.I)
_URL_IN_TEXT_RE = re.compile(r'https?://[^\s"\'<>\]\)]+', re.I)
_MAGNET_RE = re.compile(r'magnet:\?[^\s"\'<>\]\)]+', re.I)
_IMG_SRC_RE = re.compile(r'<img[^>]+(?:data-src|src)=["\'](https?://[^"\']+)["\']', re.I)
_PASTEBIN_ID_RE = re.compile(r"^/(?:raw/)?([A-Za-z0-9]{4,16})/?$")
_PW_RE = re.compile(
    r'(?:contrase[ñn]a|password|clave)\s*(?:es)?\s*[:\-]\s*(?:<[^>]+>|\s|[«"\'])*([A-Za-z0-9._\-]{4,64})',
    re.I,
)
_PROMO_RE = re.compile(
    r"(?:oferta\s*-?\d*|rebajas\s+de|juegos\s+gratis\s+de\s+la\s+semana|clave\s+global\s+ps\d|"
    r"descargar\s+(?:hbo|netflix|disney|prime\s*video|spotify|crunchyroll|max)|"
    r"pack\s+de\s+streaming|suscripci[oó]n|como-descargar|¿como\s+descargar|"
    r"preguntas\s+frecuentes)",
    re.I,
)
_SKIP_IMG_TOKENS = ("separador", "logo", "ultraiso", "jdown", "winrar", "daemon", "descargar-", "banner")
_UTILITY_IMG_TOKENS = ("ultraiso", "jdown", "winrar", "daemon", "utorrent", "bittorrent")
_IGNORED_LINK_DOMAINS = (
    "blizzboygames.net",
    "blizzpaste.com",
    "youtube.com",
    "youtu.be",
    "steampowered.com",
    "instant-gaming.com",
    "ggpick.com",
    "push-sdk.com",
    "cloudflare.com",
    "googletagmanager.com",
    "google-analytics.com",
    "facebook.com",
    "twitter.com",
    "instagram.com",
    "discord.gg",
    "discord.com",
    "t.me",
)


@dataclass(slots=True)
class BlizzBoySearchResult:
    """Resultado de búsqueda en BlizzBoyGames."""

    title: str
    url: str
    poster_url: str = ""
    size_text: str = ""
    release_tag: str = "BlizzBoyGames"
    summary: str = ""
    source_site: str = "blizzboygames"


@dataclass(slots=True)
class BlizzBoyDownloadOption:
    """Opción de descarga o enlace blizzpaste.com en BlizzBoyGames."""

    option_id: str
    provider: str
    label: str
    kind: str  # paste | single | multipart | torrent
    urls: list[str] = field(default_factory=list)
    part_count: int = 1
    size_text: str = ""
    release_tag: str = "BlizzBoyGames"
    needs_browser_resolve: bool = False


@dataclass(slots=True)
class BlizzBoyPost:
    """Ficha completa de un juego de PC en BlizzBoyGames."""

    title: str
    url: str
    poster_url: str = ""
    overview: str = ""
    genres: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    size_text: str = ""
    release_tag: str = "BlizzBoyGames"
    platform: str = "PC"
    requirements: str = ""
    passwords: list[str] = field(default_factory=list)
    downloads: list[BlizzBoyDownloadOption] = field(default_factory=list)
    source_site: str = "blizzboygames"


def clear_blizzboygames_cache() -> None:
    _SEARCH_CACHE.clear()
    _POST_CACHE.clear()
    _BLIZZPASTE_CACHE.clear()


def _prune_cache(cache: dict[str, tuple[float, Any]], ttl: float) -> None:
    now = time.time()
    for k, (ts, _val) in list(cache.items()):
        if now - ts > ttl:
            cache.pop(k, None)
    while len(cache) > _MAX_CACHE_ENTRIES:
        cache.pop(next(iter(cache)), None)


def _mask_url_for_log(url: str) -> str:
    parsed = urlparse((url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return (url or "")[:80]
    path = parsed.path or "/"
    return f"{parsed.scheme}://{parsed.netloc}{path}" + ("?[REDACTED]" if parsed.query else "")


def is_blizzboygames_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in {"blizzboygames.net", "www.blizzboygames.net"}


def is_blizzpaste_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in {"blizzpaste.com", "www.blizzpaste.com"}


def is_pastebin_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in {"pastebin.com", "www.pastebin.com"} and bool(_PASTEBIN_ID_RE.match(parsed.path or ""))


def to_pastebin_raw_url(url: str) -> str | None:
    """Convierte una URL pastebin.com/<id> válida a https://pastebin.com/raw/<id>."""
    if not is_pastebin_url(url):
        return None
    m = _PASTEBIN_ID_RE.match(urlparse(url.strip()).path or "")
    if not m:
        return None
    pid = m.group(1)
    if pid.lower() in {"login", "signup", "archive", "trends", "tools", "faq", "api", "settings", "messages", "pro", "doc"}:
        return None
    return f"https://pastebin.com/raw/{pid}"


def _is_safe_public_http_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.lower().strip(".")
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or host.endswith(".local"):
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
        return not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
        )
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        for info in infos:
            addr = info[4][0]
            ip_obj = ipaddress.ip_address(addr)
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_reserved
                or ip_obj.is_multicast
            ):
                return False
    except OSError as exc:
        logger.debug("No se pudo resolver DNS para validar URL %s: %s", _mask_url_for_log(clean), exc)
        return True
    return True


def _is_promo_post(title: str, slug: str, link: str) -> bool:
    blob = f"{title} {slug} {link}"
    return bool(_PROMO_RE.search(blob))


def _option_id(seed: str) -> str:
    return "bbg_" + hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:10]


def _extract_poster_from_html(content_html: str) -> str:
    for m_img in _IMG_SRC_RE.finditer(content_html or ""):
        src = _html.unescape(m_img.group(1)).strip()
        low = src.lower()
        if any(tok in low for tok in _SKIP_IMG_TOKENS):
            continue
        if src.startswith(("http://", "https://")):
            return src
    return ""


def _extract_meta_field(plain_text: str, labels: tuple[str, ...], max_len: int = 120) -> str:
    for lbl in labels:
        m = re.search(rf"{lbl}\s*:\s*([^\n|]+)", plain_text, re.I)
        if m:
            val = " ".join(m.group(1).split()).strip(" ·-:,;")
            if val:
                return val[:max_len]
    return ""


def _extract_passwords_from_text(plain_text: str) -> list[str]:
    out: list[str] = []
    for m in _PW_RE.finditer(plain_text or ""):
        cand = m.group(1).strip(" .,:;\"'«»")
        if cand and len(cand) >= 4 and cand.lower() not in {p.lower() for p in out}:
            out.append(cand)
    for default_pw in BLIZZBOY_DEFAULT_PASSWORDS:
        if default_pw.lower() not in {p.lower() for p in out}:
            out.append(default_pw)
    return out[:3]


def _label_from_blizzpaste_anchor(inner_html: str, idx: int) -> tuple[str, str]:
    imgs = [s.split("/")[-1].lower() for s in _IMG_SRC_RE.findall(inner_html or "")]
    blob = f"{' '.join(imgs)} {_clean_text(inner_html).lower()}"
    if "mediafire" in blob:
        return "mediafire", "MediaFire (resolver)"
    if "gdrive" in blob or "drive" in blob or "google" in blob:
        return "gdrive", "Google Drive (resolver)"
    if "mega" in blob:
        return "mega", "Mega (resolver)"
    if "1fichier" in blob:
        return "1fichier", "1Fichier (resolver)"
    if "gofile" in blob:
        return "gofile", "Gofile (resolver)"
    if "mas" in blob or "varios" in blob or "servidor" in blob:
        return "multi", "Más servidores (resolver)"
    return "blizzpaste", f"BlizzPaste #{idx} (resolver)"


def _is_ignored_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith(f".{d}") for d in _IGNORED_LINK_DOMAINS)


def parse_blizzboygames_wp_posts(posts: list[dict[str, Any]], *, limit: int = 15) -> list[BlizzBoySearchResult]:
    """Convierte la respuesta JSON de /wp-json/wp/v2/posts en resultados de búsqueda."""
    results: list[BlizzBoySearchResult] = []
    seen: set[str] = set()
    for post in posts or []:
        if not isinstance(post, dict):
            continue
        title = _clean_text(((post.get("title") or {}).get("rendered")) or "")
        link = str(post.get("link") or "").strip()
        slug = str(post.get("slug") or "").strip()
        if not title or not link or not is_blizzboygames_url(link):
            continue
        if _is_promo_post(title, slug, link):
            continue
        norm = link.rstrip("/").lower()
        if norm in seen:
            continue
        seen.add(norm)
        content_html = str(((post.get("content") or {}).get("rendered")) or "")
        excerpt_html = str(((post.get("excerpt") or {}).get("rendered")) or "")
        plain = _html.unescape(re.sub(r"<[^>]+>", "\n", content_html))
        size_txt = _extract_size_text(plain)
        ver_txt = _extract_meta_field(plain, ("Versi[oó]n",), max_len=48)
        results.append(
            BlizzBoySearchResult(
                title=title,
                url=link,
                poster_url=_extract_poster_from_html(content_html),
                size_text=size_txt,
                release_tag=ver_txt or "BlizzBoyGames",
                summary=_clean_text(excerpt_html)[:180],
                source_site="blizzboygames",
            )
        )
        if limit > 0 and len(results) >= limit:
            break
    return results


def parse_blizzboygames_wp_post(post: dict[str, Any], *, poster_override: str = "") -> BlizzBoyPost | None:
    """Extrae metadatos y botones blizzpaste/hosts desde una entrada de BlizzBoyGames."""
    if not isinstance(post, dict):
        return None
    title = _clean_text(((post.get("title") or {}).get("rendered")) or "")
    link = str(post.get("link") or "").strip()
    if not title or not link or not is_blizzboygames_url(link):
        return None

    content_html = str(((post.get("content") or {}).get("rendered")) or "")
    plain_lines = _html.unescape(re.sub(r"</?(?:p|div|br|li|h[1-6]|tr)[^>]*>", "\n", content_html, flags=re.I))
    plain_lines = re.sub(r"<[^>]+>", " ", plain_lines)
    plain_lines = re.sub(r"[ \t]+", " ", plain_lines)

    poster_url = (poster_override or "").strip() or _extract_poster_from_html(content_html)
    size_text = _extract_meta_field(plain_lines, ("Tama[ñn]o", "Peso"), max_len=36) or _extract_size_text(plain_lines)
    version_text = _extract_meta_field(plain_lines, ("Versi[oó]n",), max_len=52) or "BlizzBoyGames"
    platform_text = _extract_meta_field(plain_lines, ("Plataforma",), max_len=24) or "PC"
    genres_raw = _extract_meta_field(plain_lines, ("G[eé]nero",), max_len=90)
    genres = [g.strip() for g in re.split(r"[,/]", genres_raw) if g.strip()][:4]
    langs_raw = _extract_meta_field(plain_lines, (r"Idioma(?:\s*\([^)]*\))?",), max_len=90)
    languages = [lg.strip() for lg in re.split(r"[,/]", langs_raw) if lg.strip()][:5]
    req_text = _extract_meta_field(plain_lines, (r"Requisitos(?:\s+M[ií]nimos)?", "Almacenamiento", "Sistema Operativo"), max_len=140)
    overview = _clean_text(((post.get("excerpt") or {}).get("rendered")) or "")[:220]
    passwords = _extract_passwords_from_text(plain_lines)

    downloads: list[BlizzBoyDownloadOption] = []
    seen_urls: set[str] = set()
    paste_idx = 1

    for m_a in _ANCHOR_RE.finditer(content_html):
        href = _html.unescape(m_a.group(1)).strip()
        inner = m_a.group(2)
        if not href:
            continue
        if is_blizzpaste_url(href):
            imgs_low = " ".join(s.split("/")[-1].lower() for s in _IMG_SRC_RE.findall(inner))
            if any(tok in imgs_low for tok in _UTILITY_IMG_TOKENS):
                continue
            if href in seen_urls:
                continue
            if not _is_safe_public_http_url(href):
                continue
            seen_urls.add(href)
            prov, lbl = _label_from_blizzpaste_anchor(inner, paste_idx)
            paste_idx += 1
            downloads.append(
                BlizzBoyDownloadOption(
                    option_id=_option_id(href),
                    provider=prov,
                    label=lbl,
                    kind="paste",
                    urls=[href],
                    part_count=1,
                    size_text=size_text,
                    release_tag=version_text,
                    needs_browser_resolve=True,
                )
            )
            continue

        if _is_ignored_host(href) or href in seen_urls:
            continue
        if _is_supported_game_host(href) and _is_safe_public_http_url(href):
            seen_urls.add(href)
            prov = _normalize_provider_name("", _clean_text(inner), href)
            lbl = _provider_display_label(prov)
            downloads.append(
                BlizzBoyDownloadOption(
                    option_id=_option_id(href),
                    provider=prov,
                    label=lbl,
                    kind="single",
                    urls=[href],
                    part_count=1,
                    size_text=size_text,
                    release_tag=version_text,
                    needs_browser_resolve=False,
                )
            )

    for m_mag in _MAGNET_RE.finditer(content_html):
        mag = _html.unescape(m_mag.group(0)).strip()
        if mag and mag not in seen_urls:
            seen_urls.add(mag)
            downloads.append(
                BlizzBoyDownloadOption(
                    option_id=_option_id(mag),
                    provider="torrent",
                    label="Magnet / Torrent",
                    kind="torrent",
                    urls=[mag],
                    part_count=1,
                    size_text=size_text,
                    release_tag=version_text,
                    needs_browser_resolve=False,
                )
            )

    return BlizzBoyPost(
        title=title,
        url=link,
        poster_url=poster_url,
        overview=overview,
        genres=genres,
        languages=languages,
        size_text=size_text,
        release_tag=version_text,
        platform=platform_text,
        requirements=req_text,
        passwords=passwords,
        downloads=downloads,
        source_site="blizzboygames",
    )


def _fetch_json_sync(url: str, timeout_sec: float = 12.0) -> Any:
    if not _is_safe_public_http_url(url):
        raise ValueError("URL bloqueada por validación de seguridad.")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = resp.read(3 * 1024 * 1024)
    return json.loads(raw.decode("utf-8", errors="replace"))


async def _fetch_wp_json(url: str, timeout_sec: float = 12.0) -> Any:
    try:
        return await asyncio.to_thread(_fetch_json_sync, url, timeout_sec)
    except Exception as exc:
        logger.warning("Fallo consultando API WP BlizzBoyGames (%s): %s", _mask_url_for_log(url), exc)
        return None


def _fetch_text_sync(url: str, timeout_sec: float = 12.0, max_bytes: int = _MAX_PASTEBIN_BYTES) -> str:
    if not _is_safe_public_http_url(url):
        raise ValueError("URL bloqueada por validación de seguridad.")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "text/plain,text/html;q=0.9,*/*;q=0.5",
            "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        final_u = resp.geturl()
        if final_u and not _is_safe_public_http_url(final_u):
            raise ValueError("Redirección bloqueada por validación de seguridad.")
        raw = resp.read(max_bytes)
    return raw.decode("utf-8", errors="replace")


async def search_blizzboygames(query: str, *, limit: int = 12) -> list[BlizzBoySearchResult]:
    """Busca juegos PC en BlizzBoyGames mediante su API REST abierta de WordPress."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []
    _prune_cache(_SEARCH_CACHE, _SEARCH_TTL_SEC)
    cache_key = f"{clean_q.lower()}::{limit}"
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.time() - cached[0]) < _SEARCH_TTL_SEC:
        return list(cached[1])

    per_page = max(6, min(25, (limit * 2) if limit > 0 else 20))
    fields = "id,date,title,link,slug,content,excerpt,featured_media"
    api_url = f"{BLIZZBOY_WP_API}?search={quote_plus(clean_q)}&per_page={per_page}&_fields={fields}"
    data = await _fetch_wp_json(api_url, timeout_sec=12.0)
    if not isinstance(data, list):
        return []
    results = parse_blizzboygames_wp_posts(data, limit=limit)
    _SEARCH_CACHE[cache_key] = (time.time(), results)
    return list(results)


async def fetch_blizzboygames_post(url: str) -> BlizzBoyPost | None:
    """Obtiene la ficha de un juego de BlizzBoyGames por slug usando su API REST de WordPress."""
    clean_u = (url or "").strip()
    if not is_blizzboygames_url(clean_u):
        return None
    _prune_cache(_POST_CACHE, _POST_TTL_SEC)
    norm_key = clean_u.rstrip("/").lower()
    cached = _POST_CACHE.get(norm_key)
    if cached and (time.time() - cached[0]) < _POST_TTL_SEC:
        return cached[1]

    path_parts = [p for p in (urlparse(clean_u).path or "").split("/") if p]
    slug = unquote(path_parts[0]) if path_parts else ""
    if not slug:
        return None
    fields = "id,date,title,link,slug,content,excerpt,featured_media"
    slug_url = f"{BLIZZBOY_WP_API}?slug={quote(slug)}&_fields={fields}"
    data = await _fetch_wp_json(slug_url, timeout_sec=12.0)
    if not (isinstance(data, list) and data and isinstance(data[0], dict)):
        return None
    post_obj = data[0]
    poster_override = ""
    feat_id = post_obj.get("featured_media")
    if isinstance(feat_id, int) and feat_id > 0:
        media_data = await _fetch_wp_json(f"{BLIZZBOY_MEDIA_API}/{feat_id}?_fields=source_url", timeout_sec=8.0)
        if isinstance(media_data, dict):
            cand = str(media_data.get("source_url") or "").strip()
            if cand.startswith(("http://", "https://")):
                poster_override = cand
    parsed_post = parse_blizzboygames_wp_post(post_obj, poster_override=poster_override)
    if parsed_post is not None:
        _POST_CACHE[norm_key] = (time.time(), parsed_post)
    return parsed_post


def extract_links_from_blizzpaste_html(html_text: str) -> tuple[list[str], list[str]]:
    """Extrae `(enlaces_directos_o_magnets, enlaces_pastebin)` desde el HTML renderizado."""
    candidates: list[str] = []
    for m in _URL_IN_HTML_RE.finditer(html_text or ""):
        u = _html.unescape(m.group(1)).strip()
        if u and u not in candidates:
            candidates.append(u)
    for m in _URL_IN_TEXT_RE.finditer(html_text or ""):
        u = _html.unescape(m.group(0)).strip(".,;)")
        if u and u not in candidates:
            candidates.append(u)
    for m in _MAGNET_RE.finditer(html_text or ""):
        mag = _html.unescape(m.group(0)).strip()
        if mag and mag not in candidates:
            candidates.append(mag)

    direct_links: list[str] = []
    pastebin_links: list[str] = []
    for u in candidates:
        if u.lower().startswith("magnet:?"):
            if u not in direct_links:
                direct_links.append(u)
            continue
        if is_pastebin_url(u):
            raw_pb = to_pastebin_raw_url(u)
            if raw_pb and raw_pb not in pastebin_links:
                pastebin_links.append(raw_pb)
            continue
        if _is_ignored_host(u):
            continue
        if _is_supported_game_host(u) and _is_safe_public_http_url(u):
            if u not in direct_links:
                direct_links.append(u)
    return direct_links, pastebin_links


async def expand_pastebin_links(pastebin_urls: list[str], *, max_pastes: int = 3) -> list[str]:
    """Lee enlaces Pastebin /raw/<id> con validación SSRF y devuelve hosts de descarga válidos."""
    out: list[str] = []
    seen_pb: set[str] = set()
    for pb_u in (pastebin_urls or []):
        if len(seen_pb) >= max_pastes:
            break
        raw_url = to_pastebin_raw_url(pb_u)
        if not raw_url or raw_url in seen_pb:
            continue
        seen_pb.add(raw_url)
        try:
            body = await asyncio.to_thread(_fetch_text_sync, raw_url, 12.0, _MAX_PASTEBIN_BYTES)
        except Exception as exc:
            logger.warning("No se pudo leer Pastebin %s: %s", _mask_url_for_log(raw_url), exc)
            continue
        direct, _nested_pb = extract_links_from_blizzpaste_html(body)
        for u in direct:
            if u not in out:
                out.append(u)
    return out


async def _collect_and_expand_links(html_text: str) -> list[str]:
    direct, pastebins = extract_links_from_blizzpaste_html(html_text)
    if pastebins:
        expanded = await expand_pastebin_links(pastebins)
        for u in expanded:
            if u not in direct:
                direct.append(u)
    return direct


async def resolve_blizzpaste_links(
    paste_url: str,
    *,
    bin_dir: Path | None = None,
    timeout_sec: float = 42.0,
) -> tuple[list[str], str]:
    """Resuelve una página blizzpaste.com (Turnstile + popup retorno + Pastebin) vía Patchright.

    Devuelve ``(enlaces_encontrados, motivo_error)``. Registra warnings sin exponer ?v= ni tokens.
    """
    clean_u = (paste_url or "").strip()
    if not is_blizzpaste_url(clean_u):
        return [], "URL de blizzpaste inválida."
    if not _is_safe_public_http_url(clean_u):
        return [], "URL bloqueada por validación de seguridad."

    _prune_cache(_BLIZZPASTE_CACHE, _BLIZZPASTE_TTL_SEC)
    cached = _BLIZZPASTE_CACHE.get(clean_u)
    if cached and (time.time() - cached[0]) < _BLIZZPASTE_TTL_SEC:
        return list(cached[1]), ""

    try:
        from core.ffmpeg_bootstrap import build_disk_safe_env
        from core.submanhwa import (
            _ensure_patchright_ready_once,
            _select_browser_engine,
            _start_ephemeral_xvfb,
            _try_click_cf_turnstile,
        )
    except Exception as exc:
        logger.warning("No se pudo importar runtime Patchright para blizzpaste: %s", exc)
        return [], "El navegador automático (Patchright) no está disponible en el servidor."

    base = Path(bin_dir or ".")
    safe_env = build_disk_safe_env(base)
    await _ensure_patchright_ready_once(base)
    engine, exe_path, is_full_chrome = _select_browser_engine(base, safe_env, prefer_patchright=True)
    if not engine:
        return [], "El navegador automático (Patchright/Chromium) no está instalado en el servidor."

    try:
        if engine == "patchright":
            from patchright.async_api import async_playwright  # type: ignore
        else:
            from playwright.async_api import async_playwright  # type: ignore
    except ImportError as exc:
        logger.warning("Motor %s no importable al resolver blizzpaste: %s", engine, exc)
        return [], "No se pudo iniciar Patchright/Playwright en el servidor."

    xvfb_proc = None
    launch_env = dict(safe_env)
    use_headless = True
    display_mode = "headless"
    if is_full_chrome:
        try:
            xvfb_proc, active_disp = _start_ephemeral_xvfb(launch_env)
        except Exception as xvfb_exc:
            logger.warning("No se pudo iniciar Xvfb para blizzpaste; usando headless: %s", xvfb_exc)
            xvfb_proc, active_disp = None, ""
        if active_disp:
            launch_env["DISPLAY"] = active_disp
            use_headless = False
            display_mode = "xvfb" if xvfb_proc is not None else "display"

    launch_args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-software-rasterizer",
        "--disable-crash-reporter",
        "--disable-breakpad",
        "--window-size=1280,720",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if use_headless and is_full_chrome:
        launch_args.insert(0, "--headless=new")
    if engine != "patchright":
        launch_args.append("--disable-blink-features=AutomationControlled")

    masked = _mask_url_for_log(clean_u)
    popup_tasks: list[asyncio.Task[None]] = []
    turnstile_clicks = 0
    ad_clicked = False
    submitted = False
    has_turnstile = False
    btn_state: dict[str, Any] = {"hasBtn": False, "disabled": True, "btnType": "", "btnText": "", "hasToken": False}
    try:
        async with async_playwright() as p:
            launch_kwargs: dict[str, Any] = {
                "headless": use_headless,
                "args": launch_args,
                "env": launch_env,
            }
            if exe_path is not None:
                launch_kwargs["executable_path"] = str(exe_path)
            browser = await p.chromium.launch(**launch_kwargs)
            try:
                # Sin user_agent fijo para evitar desajustes con la versión real de Chromium instalada
                context = await browser.new_context(locale="es-ES")

                async def _close_popup(pop_page: Any) -> None:
                    try:
                        await asyncio.sleep(0.35)
                        if not pop_page.is_closed():
                            await pop_page.close()
                    except Exception as pop_exc:
                        logger.debug("Cierre de popup publicitario blizzpaste falló: %s", pop_exc)

                page = await context.new_page()

                def _on_new_page(new_pg: Any) -> None:
                    if new_pg is page:
                        return
                    popup_tasks.append(asyncio.create_task(_close_popup(new_pg)))

                context.on("page", _on_new_page)
                page.set_default_timeout(int(timeout_sec * 1000))
                await page.goto(clean_u, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))

                deadline = time.monotonic() + timeout_sec

                while time.monotonic() < deadline:
                    html_now = await page.content()
                    resolved = await _collect_and_expand_links(html_now)
                    if resolved:
                        _BLIZZPASTE_CACHE[clean_u] = (time.time(), resolved)
                        return resolved, ""

                    low = html_now.lower()
                    has_turnstile = "blizzpasteturnstile" in low or "cf-turnstile" in low or "challenges.cloudflare.com" in low

                    try:
                        btn_state = await page.evaluate(
                            """() => {
                                const btn = document.getElementById('popupCaptchaButton')
                                    || document.querySelector('button[type="submit"], button.popup-captcha-button');
                                const tok = document.querySelector('input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]');
                                return {
                                    hasBtn: !!btn,
                                    disabled: btn ? !!btn.disabled : true,
                                    btnType: btn ? String(btn.type || '').toLowerCase() : '',
                                    btnText: btn ? String(btn.textContent || '').trim().toLowerCase() : '',
                                    hasToken: !!(tok && tok.value && tok.value.length > 5)
                                };
                            }"""
                        )
                    except Exception as eval_exc:
                        logger.debug("Lectura estado blizzpaste falló: %s", eval_exc)
                        btn_state = {"hasBtn": False, "disabled": True, "btnType": "", "btnText": "", "hasToken": False}

                    if has_turnstile and not btn_state.get("hasToken") and btn_state.get("disabled") and turnstile_clicks < 4:
                        clicked = await _try_click_cf_turnstile(page)
                        if clicked:
                            turnstile_clicks += 1

                    # Paso 1: una vez habilitado 'Ver enlace', pulsar y simular retorno del popup publicitario
                    if btn_state.get("hasBtn") and not btn_state.get("disabled") and not ad_clicked:
                        if btn_state.get("btnType") == "button" and "ver enlace" in str(btn_state.get("btnText") or "").lower():
                            try:
                                await page.locator("#popupCaptchaButton").first.click(timeout=5000)
                                ad_clicked = True
                                await asyncio.sleep(0.9)
                                await page.evaluate(
                                    """() => {
                                        window.dispatchEvent(new Event('blur'));
                                        setTimeout(() => window.dispatchEvent(new Event('focus')), 300);
                                    }"""
                                )
                                await asyncio.sleep(0.9)
                                continue
                            except Exception as ad_exc:
                                logger.warning("No se pudo ejecutar paso 'Ver enlace' en blizzpaste (%s): %s", masked, ad_exc)

                    # Paso 2: enviar formulario 'Continuar' cuando ya está en modo submit con token
                    if btn_state.get("hasBtn") and not btn_state.get("disabled") and not submitted:
                        is_submit_ready = btn_state.get("btnType") == "submit" or "continuar" in str(btn_state.get("btnText") or "").lower()
                        if is_submit_ready and (btn_state.get("hasToken") or not has_turnstile):
                            try:
                                await page.locator("#popupCaptchaButton, button[type='submit']").first.click(timeout=5000)
                                submitted = True
                                await asyncio.sleep(2.5)
                                continue
                            except Exception as sub_exc:
                                logger.warning("No se pudo enviar 'Continuar' en blizzpaste (%s): %s", masked, sub_exc)

                    await asyncio.sleep(1.5)

                final_html = await page.content()
                resolved = await _collect_and_expand_links(final_html)
                if resolved:
                    _BLIZZPASTE_CACHE[clean_u] = (time.time(), resolved)
                    return resolved, ""
                logger.warning(
                    "blizzpaste Turnstile no se resolvió a tiempo (%s) | engine=%s mode=%s turnstile=%s clicks=%d has_token=%s ad_clicked=%s submitted=%s btn_disabled=%s btn_text=%r",
                    masked,
                    engine,
                    display_mode,
                    has_turnstile,
                    turnstile_clicks,
                    btn_state.get("hasToken"),
                    ad_clicked,
                    submitted,
                    btn_state.get("disabled"),
                    btn_state.get("btnText"),
                )
                if has_turnstile and not btn_state.get("hasToken"):
                    return [], f"Cloudflare Turnstile no completó la verificación a tiempo ({int(timeout_sec)} s, {turnstile_clicks} intento(s))."
                if submitted:
                    return [], "Se envió el formulario de blizzpaste pero no aparecieron enlaces compatibles."
                return [], "No se pudo completar el paso automático de blizzpaste a tiempo."
            finally:
                for t in popup_tasks:
                    if not t.done():
                        t.cancel()
                await browser.close()
    except Exception as exc:
        logger.warning(
            "Error resolviendo blizzpaste (%s) | engine=%s mode=%s: %s",
            masked,
            engine,
            display_mode,
            exc,
        )
        return [], f"Error del navegador al abrir blizzpaste ({type(exc).__name__})."
    finally:
        if xvfb_proc is not None and xvfb_proc.poll() is None:
            try:
                xvfb_proc.terminate()
                xvfb_proc.wait(timeout=3)
            except Exception as x_exc:
                logger.warning("Error cerrando Xvfb en blizzpaste: %s", x_exc)


def build_blizzboygames_filename(title: str, *, release_tag: str = "", ext: str = ".rar") -> str:
    """Construye un nombre de archivo limpio para juegos descargados desde BlizzBoyGames."""
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", title or "Juego_PC")
    base = " ".join(base.split()).strip(" .")[:110] or "Juego_PC"
    tag = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", release_tag or "").strip(" .")
    if tag and tag.lower() not in base.lower() and tag.lower() != "blizzboygames":
        base = f"{base} [{tag[:36]}]"
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    return f"{base}{clean_ext}"
