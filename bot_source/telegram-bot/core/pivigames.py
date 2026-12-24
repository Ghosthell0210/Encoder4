"""Buscador, ficha técnica y resolvedor pastevi.com para juegos PC desde PiviGames."""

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
    _extract_release_tag,
    _extract_size_text,
    _normalize_provider_name,
    _provider_display_label,
)
from core.host_extractors import identify_file_host

logger = logging.getLogger("hydrocompress.pivigames")

PIVIGAMES_BASE = "https://pivigames.blog"
PIVIGAMES_WP_API = f"{PIVIGAMES_BASE}/wp-json/wp/v2/posts"
PIVIGAMES_DEFAULT_PASSWORDS: tuple[str, ...] = ("pivigames.blog", "www.pivigames.blog")

_SEARCH_CACHE: dict[str, tuple[float, list[PiviSearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, PiviPost]] = {}
_PASTEVI_CACHE: dict[str, tuple[float, list[str]]] = {}
_SEARCH_TTL_SEC = 180.0
_POST_TTL_SEC = 600.0
_PASTEVI_TTL_SEC = 900.0
_MAX_CACHE_ENTRIES = 64

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

_PASSWORD_STOPWORDS = {
    "después",
    "despues",
    "antes",
    "aqui",
    "aquí",
    "ninguna",
    "ninguno",
    "none",
    "no",
    "si",
    "sí",
    "ver",
    "clic",
    "click",
    "abajo",
    "arriba",
    "archivo",
    "carpeta",
    "juego",
    "extraer",
    "descomprimir",
    "winrar",
    "para",
    "con",
    "sin",
    "nota",
    "ejemplo",
    "esta",
    "este",
    "tiene",
    "necesita",
}

_KNOWN_HOST_DOMAINS = (
    "mediafire.com",
    "mega.nz",
    "mega.co.nz",
    "gofile.io",
    "buzzheavier.com",
    "1fichier.com",
    "vikingfile.com",
    "pixeldrain.com",
    "qiwi.gg",
    "datanodes.to",
    "uploadhaven.com",
    "fileditchfiles.me",
    "fuckingfast.co",
    "ranoz.gg",
    "send.cm",
    "workupload.com",
)

_URL_IN_HTML_RE = re.compile(r'href=["\'](https?://[^"\'<>\s]+)["\']', re.I)
_URL_IN_TEXT_RE = re.compile(r'https?://[^\s"\'<>\]\)]+', re.I)
_MAGNET_RE = re.compile(r'magnet:\?[^\s"\'<>\]\)]+', re.I)
_IMG_SRC_RE = re.compile(r'<img[^>]+(?:data-src|src)=["\'](https?://[^"\']+)["\']', re.I)
_PW_RE = re.compile(
    r'(?:contrase[ñn]a|password|clave)\s*(?:del?\s*(?:rar|archivo|zip))?\s*[:\-]\s*([^\s<,;"\']{3,48})',
    re.I,
)
_PROMO_SLUG_RE = re.compile(r'(?:-oferta-\d+|pack-de-streaming|suscripcion)', re.I)


@dataclass(slots=True)
class PiviSearchResult:
    """Resultado de búsqueda en PiviGames."""

    title: str
    url: str
    poster_url: str = ""
    size_text: str = ""
    release_tag: str = "PiviGames"
    summary: str = ""
    source_site: str = "pivigames"


@dataclass(slots=True)
class PiviDownloadOption:
    """Opción de descarga o enlace pastevi.com en PiviGames."""

    option_id: str
    provider: str
    label: str
    kind: str  # paste | single | multipart | torrent
    urls: list[str] = field(default_factory=list)
    part_count: int = 1
    size_text: str = ""
    release_tag: str = "PiviGames"
    needs_browser_resolve: bool = False


@dataclass(slots=True)
class PiviPost:
    """Ficha completa de un juego de PC en PiviGames."""

    title: str
    url: str
    poster_url: str = ""
    overview: str = ""
    genres: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    size_text: str = ""
    release_tag: str = "PiviGames"
    platform: str = "PC"
    requirements: str = ""
    passwords: list[str] = field(default_factory=list)
    downloads: list[PiviDownloadOption] = field(default_factory=list)
    source_site: str = "pivigames"


def clear_pivigames_cache() -> None:
    _SEARCH_CACHE.clear()
    _POST_CACHE.clear()
    _PASTEVI_CACHE.clear()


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


def is_pivigames_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in {"pivigames.blog", "www.pivigames.blog"}


def is_pastevi_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in {"pastevi.com", "www.pastevi.com"}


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
        return not (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        for info in infos:
            addr = info[4][0]
            ip_obj = ipaddress.ip_address(addr)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
                return False
    except OSError as exc:
        logger.debug("No se pudo resolver DNS para validar URL %s: %s", _mask_url_for_log(clean), exc)
        # Permitir host externo si DNS falla localmente en pruebas unitarias sin red
        return True
    return True


def _is_supported_game_host(url: str) -> bool:
    if url.lower().startswith("magnet:?"):
        return True
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if any(host == d or host.endswith(f".{d}") for d in _KNOWN_HOST_DOMAINS):
        return True
    try:
        return bool(identify_file_host(url))
    except Exception as exc:
        logger.debug("identify_file_host falló para %s: %s", _mask_url_for_log(url), exc)
        return False


def _option_id(seed: str) -> str:
    return "pivi_" + hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:10]


def _extract_wp_poster(post: dict[str, Any], content_html: str) -> str:
    embedded = post.get("_embedded")
    if isinstance(embedded, dict):
        media = embedded.get("wp:featuredmedia")
        if isinstance(media, list) and media:
            first = media[0]
            if isinstance(first, dict):
                src = str(first.get("source_url") or "").strip()
                if src.startswith(("http://", "https://")):
                    return src
    m_img = _IMG_SRC_RE.search(content_html or "")
    if m_img:
        return _html.unescape(m_img.group(1)).strip()
    return ""


def _extract_wp_genres(post: dict[str, Any]) -> list[str]:
    out: list[str] = []
    embedded = post.get("_embedded")
    if not isinstance(embedded, dict):
        return out
    terms_groups = embedded.get("wp:term")
    if not isinstance(terms_groups, list):
        return out
    skip = {"sin categoría", "uncategorized", "juegos pc", "pc"}
    for grp in terms_groups:
        if not isinstance(grp, list):
            continue
        for term in grp:
            if not isinstance(term, dict):
                continue
            name = _clean_text(str(term.get("name") or ""))
            if name and name.lower() not in skip and name not in out:
                out.append(name)
    return out[:5]


def _extract_passwords(plain_text: str) -> list[str]:
    found: list[str] = []
    for m in _PW_RE.finditer(plain_text or ""):
        cand = m.group(1).strip(" .,:;\"'()[]")
        if not cand or len(cand) < 3:
            continue
        if cand.lower() in _PASSWORD_STOPWORDS:
            continue
        if cand not in found:
            found.append(cand)
    return found[:3]


def _extract_languages(plain_text: str, title: str) -> list[str]:
    combined = f"{title} {plain_text}".lower()
    langs: list[str] = []
    for label, marker in (
        ("Español", "español"),
        ("Español", "espanol"),
        ("Inglés", "inglés"),
        ("Inglés", "ingles"),
        ("Inglés", "english"),
        ("Multi", "multi"),
    ):
        if marker in combined and label not in langs:
            langs.append(label)
    return langs[:4]


def _extract_downloads_from_html(content_html: str, *, release_tag: str, size_text: str) -> list[PiviDownloadOption]:
    raw_links: list[str] = []
    for m in _URL_IN_HTML_RE.finditer(content_html or ""):
        u = _html.unescape(m.group(1)).strip()
        if u and u not in raw_links:
            raw_links.append(u)
    for m in _MAGNET_RE.finditer(content_html or ""):
        mag = _html.unescape(m.group(0)).strip()
        if mag and mag not in raw_links:
            raw_links.append(mag)

    paste_urls: list[str] = []
    host_buckets: dict[str, list[str]] = {}
    magnets: list[str] = []

    for u in raw_links:
        if u.lower().startswith("magnet:?"):
            magnets.append(u)
            continue
        if is_pastevi_url(u):
            if u not in paste_urls:
                paste_urls.append(u)
            continue
        if _is_supported_game_host(u):
            prov = _normalize_provider_name("", url=u) or (urlparse(u).hostname or "directo").replace("www.", "")
            bucket = host_buckets.setdefault(prov, [])
            if u not in bucket:
                bucket.append(u)

    options: list[PiviDownloadOption] = []
    for idx, p_url in enumerate(paste_urls[:8], start=1):
        lbl = f"Pastevi #{idx} (resolver)" if len(paste_urls) > 1 else "Pastevi (resolver)"
        options.append(
            PiviDownloadOption(
                option_id=_option_id(p_url),
                provider="pastevi",
                label=lbl,
                kind="paste",
                urls=[p_url],
                part_count=1,
                size_text=size_text,
                release_tag=release_tag,
                needs_browser_resolve=True,
            )
        )

    for prov, urls in host_buckets.items():
        disp = _provider_display_label(prov) if _provider_display_label else prov.title()
        options.append(
            PiviDownloadOption(
                option_id=_option_id(f"{prov}:{urls[0]}"),
                provider=prov,
                label=disp,
                kind="multipart" if len(urls) > 1 else "single",
                urls=urls,
                part_count=len(urls),
                size_text=size_text,
                release_tag=release_tag,
                needs_browser_resolve=False,
            )
        )

    for idx, mag in enumerate(magnets[:2], start=1):
        options.append(
            PiviDownloadOption(
                option_id=_option_id(mag),
                provider="torrent",
                label=f"Torrent/Magnet #{idx}" if len(magnets) > 1 else "Torrent/Magnet",
                kind="torrent",
                urls=[mag],
                part_count=1,
                size_text=size_text,
                release_tag=release_tag,
                needs_browser_resolve=False,
            )
        )
    return options


def parse_pivigames_wp_posts(posts_json: list[dict[str, Any]], *, limit: int = 0) -> list[PiviSearchResult]:
    """Convierte resultados del endpoint WordPress REST de PiviGames en PiviSearchResult."""
    out: list[PiviSearchResult] = []
    seen: set[str] = set()
    for post in posts_json or []:
        if not isinstance(post, dict):
            continue
        link = str(post.get("link") or "").strip()
        if not link or not is_pivigames_url(link):
            continue
        slug = str(post.get("slug") or "")
        if _PROMO_SLUG_RE.search(slug):
            continue
        norm_link = link.rstrip("/").lower()
        if norm_link in seen:
            continue
        title_obj = post.get("title") or {}
        title_raw = str(title_obj.get("rendered") if isinstance(title_obj, dict) else title_obj or "")
        title = _clean_text(_html.unescape(title_raw))
        if not title:
            continue
        content_obj = post.get("content") or {}
        content_html = str(content_obj.get("rendered") if isinstance(content_obj, dict) else content_obj or "")
        excerpt_obj = post.get("excerpt") or {}
        excerpt_html = str(excerpt_obj.get("rendered") if isinstance(excerpt_obj, dict) else excerpt_obj or "")
        plain_excerpt = _clean_text(re.sub(r"<[^>]+>", " ", _html.unescape(excerpt_html)))
        plain_content = _clean_text(re.sub(r"<[^>]+>", " ", _html.unescape(content_html)))

        seen.add(norm_link)
        size_text = _extract_size_text(plain_content) or _extract_size_text(plain_excerpt) or ""
        release_tag = _extract_release_tag(title) or "PiviGames"
        poster = _extract_wp_poster(post, content_html)
        out.append(
            PiviSearchResult(
                title=title,
                url=link,
                poster_url=poster,
                size_text=size_text,
                release_tag=release_tag,
                summary=plain_excerpt[:180],
                source_site="pivigames",
            )
        )
        if limit > 0 and len(out) >= limit:
            break
    return out


def parse_pivigames_wp_post(post_json: dict[str, Any]) -> PiviPost | None:
    """Convierte un objeto post de WordPress REST de PiviGames en PiviPost."""
    if not isinstance(post_json, dict):
        return None
    link = str(post_json.get("link") or "").strip()
    if not link or not is_pivigames_url(link):
        return None
    title_obj = post_json.get("title") or {}
    title_raw = str(title_obj.get("rendered") if isinstance(title_obj, dict) else title_obj or "")
    title = _clean_text(_html.unescape(title_raw))
    if not title:
        return None
    content_obj = post_json.get("content") or {}
    content_html = str(content_obj.get("rendered") if isinstance(content_obj, dict) else content_obj or "")
    excerpt_obj = post_json.get("excerpt") or {}
    excerpt_html = str(excerpt_obj.get("rendered") if isinstance(excerpt_obj, dict) else excerpt_obj or "")
    plain_content = _clean_text(re.sub(r"<[^>]+>", " ", _html.unescape(content_html)))
    plain_excerpt = _clean_text(re.sub(r"<[^>]+>", " ", _html.unescape(excerpt_html)))

    size_text = _extract_size_text(plain_content) or ""
    release_tag = _extract_release_tag(title) or "PiviGames"
    poster = _extract_wp_poster(post_json, content_html)
    genres = _extract_wp_genres(post_json)
    languages = _extract_languages(plain_content, title)
    passwords = _extract_passwords(plain_content)
    downloads = _extract_downloads_from_html(content_html, release_tag=release_tag, size_text=size_text)

    return PiviPost(
        title=title,
        url=link,
        poster_url=poster,
        overview=(plain_excerpt or plain_content)[:280],
        genres=genres,
        languages=languages,
        size_text=size_text,
        release_tag=release_tag,
        platform="PC",
        requirements="",
        passwords=passwords,
        downloads=downloads,
        source_site="pivigames",
    )


def _fetch_json_sync(url: str, timeout_sec: float = 12.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "es-ES,es;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


async def _fetch_wp_json(url: str, timeout_sec: float = 12.0) -> Any:
    try:
        import aiohttp  # type: ignore

        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "es-ES,es;q=0.9",
        }
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"PiviGames devolvió HTTP {resp.status}")
                return await resp.json(content_type=None)
    except ImportError:
        return await asyncio.to_thread(_fetch_json_sync, url, timeout_sec)
    except Exception as exc:
        logger.warning("aiohttp falló en PiviGames (%s), intentando urllib: %s", _mask_url_for_log(url), exc)
        return await asyncio.to_thread(_fetch_json_sync, url, timeout_sec)


async def search_pivigames(query: str, *, limit: int = 0) -> list[PiviSearchResult]:
    """Busca juegos PC en PiviGames usando su API REST pública de WordPress."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []
    _prune_cache(_SEARCH_CACHE, _SEARCH_TTL_SEC)
    cache_key = f"{clean_q.lower()}:{limit}"
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.time() - cached[0]) < _SEARCH_TTL_SEC:
        return list(cached[1])

    per_page = max(5, min(20, int(limit) if limit > 0 else 15))
    api_url = f"{PIVIGAMES_WP_API}?search={quote_plus(clean_q)}&per_page={per_page}&_embed=1"
    data = await _fetch_wp_json(api_url, timeout_sec=12.0)
    if not isinstance(data, list):
        return []
    results = parse_pivigames_wp_posts(data, limit=limit)
    _SEARCH_CACHE[cache_key] = (time.time(), results)
    return list(results)


async def fetch_pivigames_post(url: str) -> PiviPost | None:
    """Obtiene la ficha de un juego de PiviGames por slug usando su API REST de WordPress."""
    clean_u = (url or "").strip()
    if not is_pivigames_url(clean_u):
        return None
    _prune_cache(_POST_CACHE, _POST_TTL_SEC)
    norm_key = clean_u.rstrip("/").lower()
    cached = _POST_CACHE.get(norm_key)
    if cached and (time.time() - cached[0]) < _POST_TTL_SEC:
        return cached[1]

    parsed = urlparse(clean_u)
    path_parts = [p for p in (parsed.path or "").split("/") if p]
    slug = unquote(path_parts[0]) if path_parts else ""
    post_obj: dict[str, Any] | None = None
    if slug:
        slug_url = f"{PIVIGAMES_WP_API}?slug={quote(slug)}&_embed=1"
        data = await _fetch_wp_json(slug_url, timeout_sec=12.0)
        if isinstance(data, list) and data and isinstance(data[0], dict):
            post_obj = data[0]
    if post_obj is None:
        return None
    parsed_post = parse_pivigames_wp_post(post_obj)
    if parsed_post is not None:
        _POST_CACHE[norm_key] = (time.time(), parsed_post)
    return parsed_post


def extract_download_links_from_rendered_html(html_text: str) -> list[str]:
    """Extrae enlaces de descarga reconocidos y seguros desde el HTML renderizado de pastevi."""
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

    out: list[str] = []
    for u in candidates:
        if is_pastevi_url(u):
            continue
        if u.lower().startswith("magnet:?"):
            if u not in out:
                out.append(u)
            continue
        if _is_supported_game_host(u) and _is_safe_public_http_url(u):
            if u not in out:
                out.append(u)
    return out


def is_local_browser_resolve_error(error_text: str) -> bool:
    """Devuelve True si el fallo vino del entorno/navegador local y no de un bloqueo remoto."""
    low = (error_text or "").strip().lower()
    if not low:
        return False
    return any(
        tok in low
        for tok in (
            "patchright",
            "playwright",
            "chromium",
            "no está instalado",
            "no esta instalado",
            "no está disponible",
            "no esta disponible",
            "no se pudo iniciar",
        )
    )


async def resolve_pastevi_links(
    paste_url: str,
    *,
    bin_dir: Path | None = None,
    timeout_sec: float = 45.0,
) -> tuple[list[str], str]:
    """Resuelve una página pastevi.com protegida por Cloudflare Turnstile vía Patchright.

    Devuelve ``(enlaces_encontrados, motivo_error)``. No inventa ni silencia errores.
    """
    clean_u = (paste_url or "").strip()
    if not is_pastevi_url(clean_u):
        return [], "URL de pastevi inválida."
    if not _is_safe_public_http_url(clean_u):
        return [], "URL bloqueada por validación de seguridad."

    _prune_cache(_PASTEVI_CACHE, _PASTEVI_TTL_SEC)
    cached = _PASTEVI_CACHE.get(clean_u)
    if cached and (time.time() - cached[0]) < _PASTEVI_TTL_SEC:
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
        logger.warning("No se pudo importar runtime Patchright para pastevi: %s", exc)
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
        logger.warning("Motor %s no importable al resolver pastevi: %s", engine, exc)
        return [], "No se pudo iniciar Patchright/Playwright en el servidor."

    xvfb_proc = None
    launch_env = dict(safe_env)
    use_headless = True
    display_mode = "headless"
    if is_full_chrome:
        try:
            xvfb_proc, active_disp = _start_ephemeral_xvfb(launch_env)
        except Exception as xvfb_exc:
            logger.warning("No se pudo iniciar Xvfb para pastevi; usando headless: %s", xvfb_exc)
            xvfb_proc, active_disp = None, ""
        if active_disp:
            launch_env["DISPLAY"] = active_disp
            use_headless = False
            display_mode = "xvfb" if xvfb_proc is not None else "display"

    launch_args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--disable-crash-reporter",
        "--disable-breakpad",
        "--window-size=1280,720",
        "--dns-result-order=ipv4first",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if use_headless and is_full_chrome:
        launch_args.insert(0, "--headless=new")
    if engine != "patchright":
        launch_args.append("--disable-blink-features=AutomationControlled")

    masked = _mask_url_for_log(clean_u)
    last_state: dict[str, Any] = {
        "httpStatus": 0,
        "finalUrl": masked,
        "title": "",
        "htmlLen": 0,
        "bodySnippet": "",
        "evalErr": "",
        "hasTurnstile": False,
        "iframeCount": 0,
        "hasToken": False,
        "tokenLen": 0,
        "hasPopupGate": False,
        "hasBtn": False,
        "disabled": True,
        "btnText": "",
    }
    turnstile_clicks = 0
    popup_clicked = False
    submitted = False
    popup_tasks: list[asyncio.Task[None]] = []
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
                context_kwargs: dict[str, Any] = {"locale": "es-ES"}
                ua_mode = "native"
                if use_headless:
                    b_ver = str(getattr(browser, "version", "") or "").strip()
                    if re.match(r"^\d+(?:\.\d+){1,3}$", b_ver):
                        major = b_ver.split(".", 1)[0]
                        ua_ver = f"{major}.0.0.0"
                        context_kwargs["user_agent"] = (
                            f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                            f"(KHTML, like Gecko) Chrome/{ua_ver} Safari/537.36"
                        )
                        ua_mode = ua_ver
                    else:
                        # Fallback si el binario no reporta versión; evita enviar HeadlessChrome a LiteSpeed
                        context_kwargs["user_agent"] = _USER_AGENT
                        ua_mode = "fallback"
                context = await browser.new_context(**context_kwargs)

                async def _close_popup(pop_page: Any) -> None:
                    try:
                        await asyncio.sleep(0.35)
                        if not pop_page.is_closed():
                            await pop_page.close()
                    except Exception as pop_exc:
                        logger.debug("Cierre de popup publicitario pastevi falló: %s", pop_exc)

                page = await context.new_page()

                def _on_new_page(new_pg: Any) -> None:
                    if new_pg is page:
                        return
                    popup_tasks.append(asyncio.create_task(_close_popup(new_pg)))

                context.on("page", _on_new_page)
                page.set_default_timeout(int(timeout_sec * 1000))
                goto_resp = await page.goto(clean_u, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
                if goto_resp is not None:
                    last_state["httpStatus"] = int(getattr(goto_resp, "status", 0) or 0)
                cur_url = str(getattr(page, "url", "") or "")
                if cur_url:
                    last_state["finalUrl"] = _mask_url_for_log(cur_url)

                start_ts = time.monotonic()
                deadline = start_ts + timeout_sec
                last_click_ts = 0.0
                await asyncio.sleep(1.0)
                while time.monotonic() < deadline:
                    html_now = await page.content()
                    last_state["htmlLen"] = len(html_now or "")
                    cur_url = str(getattr(page, "url", "") or "")
                    if cur_url:
                        last_state["finalUrl"] = _mask_url_for_log(cur_url)
                    direct = extract_download_links_from_rendered_html(html_now)
                    if direct:
                        _PASTEVI_CACHE[clean_u] = (time.time(), direct)
                        return direct, ""

                    low = html_now.lower()
                    try:
                        dom_state = await page.evaluate(
                            """() => {
                                const form = document.querySelector('form[data-continue-popup-url], form');
                                const popupUrl = form ? String(form.dataset ? (form.dataset.continuePopupUrl || '') : '').trim() : '';
                                const btn = form ? form.querySelector('button[type="submit"], button') : document.querySelector('button[type="submit"]');
                                const tok = document.querySelector('input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]');
                                const tokVal = tok && tok.value ? String(tok.value).trim() : '';
                                const frames = document.querySelectorAll('iframe[src*="challenges.cloudflare.com"], iframe[src*="turnstile"]').length;
                                const rawBody = document.body ? String(document.body.innerText || '') : '';
                                return {
                                    title: String(document.title || '').trim().slice(0, 64),
                                    bodySnippet: rawBody.replace(/\\s+/g, ' ').trim().slice(0, 100),
                                    hasPopupGate: popupUrl.length > 0,
                                    hasBtn: !!btn,
                                    disabled: btn ? !!btn.disabled : true,
                                    btnText: btn ? String(btn.textContent || '').trim().slice(0, 32) : '',
                                    hasToken: tokVal.length > 5,
                                    tokenLen: tokVal.length,
                                    iframeCount: frames,
                                };
                            }"""
                        )
                        if isinstance(dom_state, dict):
                            last_state.update(dom_state)
                            last_state["evalErr"] = ""
                    except Exception as eval_exc:
                        last_state["evalErr"] = f"{type(eval_exc).__name__}: {str(eval_exc)[:80]}"
                        logger.debug("Lectura estado DOM en pastevi falló: %s", eval_exc)

                    http_st = int(last_state.get("httpStatus") or 0)
                    has_turnstile = (
                        "cf-turnstile" in low
                        or "challenges.cloudflare.com" in low
                        or int(last_state.get("iframeCount") or 0) > 0
                    )
                    last_state["hasTurnstile"] = has_turnstile
                    has_token = bool(last_state.get("hasToken"))

                    # Salida rápida si la página respondió error claro o quedó vacía sin formulario ni Turnstile
                    if (
                        http_st in {403, 404, 410, 503}
                        and not has_turnstile
                        and not last_state.get("hasBtn")
                        and (time.monotonic() - start_ts) >= 4.0
                    ):
                        safe_title = _URL_IN_TEXT_RE.sub(
                            lambda m: _mask_url_for_log(m.group(0)),
                            str(last_state.get("title") or ""),
                        )
                        safe_snippet = _URL_IN_TEXT_RE.sub(
                            lambda m: _mask_url_for_log(m.group(0)),
                            str(last_state.get("bodySnippet") or ""),
                        )
                        logger.warning(
                            "pastevi devolvió página sin formulario (%s) | status=%d final=%s title=%r html_len=%d engine=%s mode=%s ua=%s body=%r",
                            masked,
                            http_st,
                            last_state.get("finalUrl"),
                            safe_title,
                            int(last_state.get("htmlLen") or 0),
                            engine,
                            display_mode,
                            ua_mode,
                            safe_snippet,
                        )
                        if http_st in {404, 410}:
                            return [], f"Este enlace de pastevi no existe o fue eliminado (HTTP {http_st})."
                        return [], f"pastevi rechazó el acceso al navegador automático (HTTP {http_st})."

                    now_ts = time.monotonic()
                    if has_turnstile and not has_token and turnstile_clicks < 5 and (now_ts - last_click_ts) >= 3.0:
                        clicked = await _try_click_cf_turnstile(page)
                        last_click_ts = now_ts
                        if clicked:
                            turnstile_clicks += 1

                    # Paso opcional si esta página de pastevi exige popup patrocinado antes de continuar
                    if (
                        last_state.get("hasPopupGate")
                        and not popup_clicked
                        and last_state.get("hasBtn")
                        and not last_state.get("disabled")
                        and (has_token or not has_turnstile)
                    ):
                        try:
                            btn = page.locator('button[type="submit"], button:has-text("Continuar")').first
                            if await btn.count() > 0:
                                await btn.click(timeout=5000)
                                popup_clicked = True
                                await asyncio.sleep(0.9)
                                await page.evaluate(
                                    """() => {
                                        window.dispatchEvent(new Event('blur'));
                                        setTimeout(() => window.dispatchEvent(new Event('focus')), 300);
                                    }"""
                                )
                                await asyncio.sleep(0.9)
                                continue
                        except Exception as pop_step_exc:
                            logger.warning("No se pudo ejecutar paso popup en pastevi (%s): %s", masked, pop_step_exc)

                    # Enviar el formulario "Continuar" cuando exista token de Turnstile o no haya widget
                    if not submitted and last_state.get("hasBtn") and not last_state.get("disabled"):
                        if has_token or not has_turnstile:
                            try:
                                btn = page.locator('button[type="submit"], button:has-text("Continuar")').first
                                if await btn.count() > 0:
                                    await btn.click(timeout=5000)
                                    submitted = True
                                    await asyncio.sleep(2.2)
                                    continue
                            except Exception as sub_exc:
                                logger.warning("No se pudo enviar 'Continuar' en pastevi (%s): %s", masked, sub_exc)

                    await asyncio.sleep(1.5)

                final_html = await page.content()
                direct = extract_download_links_from_rendered_html(final_html)
                if direct:
                    _PASTEVI_CACHE[clean_u] = (time.time(), direct)
                    return direct, ""
                safe_title = _URL_IN_TEXT_RE.sub(
                    lambda m: _mask_url_for_log(m.group(0)),
                    str(last_state.get("title") or ""),
                )
                safe_eval_err = _URL_IN_TEXT_RE.sub(
                    lambda m: _mask_url_for_log(m.group(0)),
                    str(last_state.get("evalErr") or ""),
                )
                safe_snippet = _URL_IN_TEXT_RE.sub(
                    lambda m: _mask_url_for_log(m.group(0)),
                    str(last_state.get("bodySnippet") or ""),
                )
                logger.warning(
                    "pastevi Turnstile no se resolvió a tiempo (%s) | status=%d final=%s title=%r html_len=%d engine=%s mode=%s ua=%s turnstile=%s iframes=%d clicks=%d token_len=%d popup_gate=%s popup_clicked=%s submitted=%s btn_disabled=%s btn_text=%r eval_err=%r body=%r",
                    masked,
                    int(last_state.get("httpStatus") or 0),
                    last_state.get("finalUrl"),
                    safe_title,
                    int(last_state.get("htmlLen") or 0),
                    engine,
                    display_mode,
                    ua_mode,
                    last_state.get("hasTurnstile"),
                    int(last_state.get("iframeCount") or 0),
                    turnstile_clicks,
                    int(last_state.get("tokenLen") or 0),
                    last_state.get("hasPopupGate"),
                    popup_clicked,
                    submitted,
                    last_state.get("disabled"),
                    last_state.get("btnText"),
                    safe_eval_err,
                    safe_snippet,
                )
                if last_state.get("hasTurnstile") and not last_state.get("hasToken"):
                    return [], f"Cloudflare Turnstile no completó la verificación a tiempo ({int(timeout_sec)} s, {turnstile_clicks} intento(s))."
                if submitted:
                    return [], "Se envió el formulario de pastevi pero no aparecieron enlaces compatibles."
                return [], "No se pudo completar el paso automático de pastevi a tiempo."
            finally:
                for t in popup_tasks:
                    if not t.done():
                        t.cancel()
                await browser.close()
    except Exception as exc:
        logger.warning(
            "Error resolviendo pastevi (%s) | engine=%s mode=%s: %s",
            masked,
            engine,
            display_mode,
            exc,
        )
        return [], f"Error del navegador al abrir pastevi ({type(exc).__name__})."
    finally:
        if xvfb_proc is not None and xvfb_proc.poll() is None:
            try:
                xvfb_proc.terminate()
                xvfb_proc.wait(timeout=3)
            except Exception as x_exc:
                logger.warning("Error cerrando Xvfb en pastevi: %s", x_exc)


def build_pivigames_filename(title: str, *, release_tag: str = "", ext: str = ".rar") -> str:
    """Construye un nombre de archivo limpio para juegos descargados desde PiviGames."""
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", title or "Juego_PC")
    base = " ".join(base.split()).strip(" .")[:110] or "Juego_PC"
    tag = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", release_tag or "").strip(" .")
    if tag and tag.lower() not in base.lower() and tag.lower() != "pivigames":
        base = f"{base} [{tag[:36]}]"
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    return f"{base}{clean_ext}"
