"""Buscador, ficha técnica y extractor HTTP directo para juegos PC desde JuegosDePCFull."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import html as _html
import ipaddress
import json
import logging
import re
import socket
import time
from typing import Any
from urllib.parse import quote_plus, unquote, urlparse, urlunparse
import urllib.request

from core.gamezfull import (
    _clean_text,
    _extract_release_tag,
    _extract_size_text,
    _normalize_provider_name,
    _provider_display_label,
)
from core.host_extractors import identify_file_host

logger = logging.getLogger("hydrocompress.juegosdepcfull")

JUEGOSDEPCFULL_BASE = "https://juegosdepcfull.com"
JUEGOSDEPCFULL_WP_API = f"{JUEGOSDEPCFULL_BASE}/wp-json/wp/v2/posts"
JUEGOSDEPCFULL_DEFAULT_PASSWORDS: tuple[str, ...] = ("juegosdepcfull.com", "www.juegosdepcfull.com")

_SEARCH_CACHE: dict[str, tuple[float, list[JuegosDePCFullSearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, JuegosDePCFullPost]] = {}
_SEARCH_TTL_SEC = 180.0
_POST_TTL_SEC = 600.0
_MAX_CACHE_ENTRIES = 64

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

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

_HREF_RE = re.compile(r'href\s*=\s*["\'](https?://[^"\'\s<>]+)["\']', re.I)
_PLAYPASTELINKS_RE = re.compile(r'https?://(?:www\.)?playpastelinks\.com/p/[A-Za-z0-9_\-]+', re.I)
_PASSWORD_RE = re.compile(
    r"(?:contrase(?:ñ|n)a|password|clave)\s*(?:rar|zip|del\s+archivo)?\s*[:\-]\s*([A-Za-z0-9._\-]{3,40})",
    re.I,
)
_LOGIN_FORM_RE = re.compile(
    r'type\s*=\s*["\']password["\']|name\s*=\s*["\'](?:contrasena|correo)["\']|>\s*ingresar\s*<|¿perdiste tu contraseña\?',
    re.I,
)
_CAPTCHA_RE = re.compile(
    r"cf-turnstile|challenges\.cloudflare\.com|g-recaptcha|hcaptcha",
    re.I,
)


@dataclass(slots=True)
class JuegosDePCFullSearchResult:
    """Resultado de búsqueda en JuegosDePCFull."""

    title: str
    url: str
    poster_url: str = ""
    size_text: str = ""
    release_tag: str = ""
    summary: str = ""
    source_site: str = "juegosdepcfull"


@dataclass(slots=True)
class JuegosDePCFullDownloadOption:
    """Opción de descarga agrupada por servidor en JuegosDePCFull."""

    option_id: str
    provider: str
    label: str
    kind: str  # single | multipart
    urls: list[str] = field(default_factory=list)
    part_count: int = 1
    size_text: str = ""
    release_tag: str = ""


@dataclass(slots=True)
class JuegosDePCFullPost:
    """Ficha completa de un juego de PC en JuegosDePCFull."""

    title: str
    url: str
    poster_url: str = ""
    overview: str = ""
    genres: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    size_text: str = ""
    release_tag: str = ""
    platform: str = "PC"
    requirements: str = ""
    passwords: list[str] = field(default_factory=list)
    downloads: list[JuegosDePCFullDownloadOption] = field(default_factory=list)
    paste_urls: list[str] = field(default_factory=list)
    source_site: str = "juegosdepcfull"


def clear_juegosdepcfull_cache() -> None:
    """Limpia las cachés en memoria de búsquedas y fichas de JuegosDePCFull."""
    _SEARCH_CACHE.clear()
    _POST_CACHE.clear()


def _prune_cache(cache: dict[str, tuple[float, Any]], ttl_sec: float) -> None:
    now = time.time()
    for key, (ts, _) in list(cache.items()):
        if (now - ts) >= ttl_sec:
            cache.pop(key, None)
    if len(cache) > _MAX_CACHE_ENTRIES:
        oldest = sorted(cache.items(), key=lambda kv: kv[1][0])
        for key, _ in oldest[: len(cache) - _MAX_CACHE_ENTRIES]:
            cache.pop(key, None)


def _mask_url_for_log(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if not parsed.scheme or not parsed.netloc:
            return raw.split("?", 1)[0][:100]
        if parsed.query:
            return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "[REDACTED]", ""))
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
    except Exception as exc:
        logger.debug("No se pudo enmascarar URL en juegosdepcfull: %s", exc)
        return raw.split("?", 1)[0][:100]


def is_juegosdepcfull_url(url: str) -> bool:
    """Devuelve True si la URL pertenece al dominio juegosdepcfull.com."""
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return host == "juegosdepcfull.com"


def is_playpastelinks_url(url: str) -> bool:
    """Devuelve True si la URL corresponde a un paste público playpastelinks.com/p/<id>."""
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return host == "playpastelinks.com" and bool(re.match(r"^/p/[A-Za-z0-9_\-]+/?$", parsed.path or ""))


def _is_safe_public_http_url(url: str) -> bool:
    clean = str(url or "").strip()
    if not clean:
        return False
    try:
        parsed = urlparse(clean)
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
        return not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        )
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        logger.debug("No se pudo resolver DNS para %s en juegosdepcfull: %s", _mask_url_for_log(clean), exc)
        return False
    for info in infos:
        addr = str(info[4][0])
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            return False
    return True


def is_playpastelinks_login_html(html_text: str) -> bool:
    """Devuelve True si el HTML de playpastelinks solicita login o muestra CAPTCHA/Turnstile."""
    sample = html_text or ""
    if not sample.strip():
        return True
    if _CAPTCHA_RE.search(sample):
        return True
    if _LOGIN_FORM_RE.search(sample):
        return True
    return False


def _is_supported_host_url(url: str) -> bool:
    clean = str(url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    try:
        host = (urlparse(clean).hostname or "").lower().removeprefix("www.")
    except Exception:
        return False
    if not host or host in {"juegosdepcfull.com", "playpastelinks.com"}:
        return False
    if any(host == d or host.endswith(f".{d}") for d in _KNOWN_HOST_DOMAINS):
        return True
    try:
        identified = identify_file_host(clean)
        return bool(identified and identified not in {"directbin"})
    except Exception as exc:
        logger.debug("identify_file_host falló para %s: %s", _mask_url_for_log(clean), exc)
        return False


def extract_direct_links_from_playpastelinks_html(html_text: str) -> list[str]:
    """Extrae enlaces directos públicos de descarga desde un paste de playpastelinks.com.

    Devuelve lista vacía si la página pide iniciar sesión o exige CAPTCHA/Turnstile.
    """
    if is_playpastelinks_login_html(html_text):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for match in _HREF_RE.finditer(html_text or ""):
        cand = _html.unescape(match.group(1)).strip().rstrip(".,;)")
        if not cand or cand in seen:
            continue
        if _is_supported_host_url(cand):
            seen.add(cand)
            out.append(cand)
    return out


def _extract_poster_from_wp(post: dict[str, Any]) -> str:
    embedded = post.get("_embedded")
    if isinstance(embedded, dict):
        media = embedded.get("wp:featuredmedia")
        if isinstance(media, list) and media:
            first = media[0]
            if isinstance(first, dict):
                src = str(first.get("source_url") or "").strip()
                if src.startswith(("http://", "https://")):
                    return src
    content = str((post.get("content") or {}).get("rendered") or "")
    m_img = re.search(r'<img[^>]+src=["\'](https?://[^"\']+\.(?:jpg|jpeg|png|webp)[^"\']*)["\']', content, re.I)
    return _html.unescape(m_img.group(1)) if m_img else ""


def _extract_passwords_from_text(text: str) -> list[str]:
    pws: list[str] = []
    for m in _PASSWORD_RE.finditer(text or ""):
        cand = m.group(1).strip()
        if cand and cand.lower() not in {"ninguna", "ninguno", "none", "no"} and cand not in pws:
            pws.append(cand)
    for dflt in JUEGOSDEPCFULL_DEFAULT_PASSWORDS:
        if dflt not in pws:
            pws.append(dflt)
    return pws[:3]


def _group_urls_into_options(
    urls: list[str],
    *,
    size_text: str = "",
    release_tag: str = "",
) -> list[JuegosDePCFullDownloadOption]:
    by_provider: dict[str, list[str]] = {}
    seen: set[str] = set()
    for raw in urls:
        u = str(raw or "").strip()
        if not u or u in seen:
            continue
        seen.add(u)
        raw_host = identify_file_host(u) or ""
        prov = _normalize_provider_name(raw_host, url=u) or "host"
        by_provider.setdefault(prov, []).append(u)

    options: list[JuegosDePCFullDownloadOption] = []
    for prov, plist in by_provider.items():
        disp = _provider_display_label(prov)
        kind = "multipart" if len(plist) > 1 else "single"
        label = f"{disp} ({len(plist)} partes)" if kind == "multipart" else disp
        opt_hash = hashlib.sha1(f"{prov}:{'|'.join(plist)}".encode("utf-8")).hexdigest()[:10]
        options.append(
            JuegosDePCFullDownloadOption(
                option_id=f"jdpc_{opt_hash}",
                provider=prov,
                label=label,
                kind=kind,
                urls=plist,
                part_count=len(plist),
                size_text=size_text,
                release_tag=release_tag,
            )
        )
    return options


def parse_juegosdepcfull_wp_posts(posts: Any, *, limit: int = 15) -> list[JuegosDePCFullSearchResult]:
    """Convierte una respuesta de la API REST WP de JuegosDePCFull en resultados de búsqueda."""
    if not isinstance(posts, list):
        return []
    out: list[JuegosDePCFullSearchResult] = []
    seen: set[str] = set()
    for raw in posts:
        if not isinstance(raw, dict):
            continue
        link = str(raw.get("link") or "").strip()
        title = _clean_text(str((raw.get("title") or {}).get("rendered") or ""))
        if not link or not title or not is_juegosdepcfull_url(link):
            continue
        key = link.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        content_raw = str((raw.get("content") or {}).get("rendered") or "")
        excerpt_raw = str((raw.get("excerpt") or {}).get("rendered") or "")
        plain = _clean_text(excerpt_raw or content_raw)
        out.append(
            JuegosDePCFullSearchResult(
                title=title,
                url=link,
                poster_url=_extract_poster_from_wp(raw),
                size_text=_extract_size_text(plain),
                release_tag=_extract_release_tag(f"{title} {plain}"),
                summary=plain[:180],
                source_site="juegosdepcfull",
            )
        )
        if limit > 0 and len(out) >= limit:
            break
    return out


def parse_juegosdepcfull_wp_post(
    post: dict[str, Any],
    *,
    resolved_urls: list[str] | None = None,
) -> JuegosDePCFullPost | None:
    """Construye una ficha completa de JuegosDePCFull desde un objeto WP REST."""
    if not isinstance(post, dict):
        return None
    link = str(post.get("link") or "").strip()
    title = _clean_text(str((post.get("title") or {}).get("rendered") or ""))
    if not link or not title or not is_juegosdepcfull_url(link):
        return None
    content_html = str((post.get("content") or {}).get("rendered") or "")
    plain = _clean_text(content_html)
    size_text = _extract_size_text(plain)
    release_tag = _extract_release_tag(f"{title} {plain}")

    paste_urls: list[str] = []
    seen_pastes: set[str] = set()
    for m in _PLAYPASTELINKS_RE.finditer(content_html):
        pu = _html.unescape(m.group(0)).strip()
        if pu not in seen_pastes and is_playpastelinks_url(pu):
            seen_pastes.add(pu)
            paste_urls.append(pu)

    direct_in_post: list[str] = []
    for m in _HREF_RE.finditer(content_html):
        cand = _html.unescape(m.group(1)).strip()
        if _is_supported_host_url(cand):
            direct_in_post.append(cand)

    all_urls = list(direct_in_post) + list(resolved_urls or [])
    downloads = _group_urls_into_options(all_urls, size_text=size_text, release_tag=release_tag)

    return JuegosDePCFullPost(
        title=title,
        url=link,
        poster_url=_extract_poster_from_wp(post),
        overview=plain[:320],
        size_text=size_text,
        release_tag=release_tag,
        platform="PC",
        passwords=_extract_passwords_from_text(plain),
        downloads=downloads,
        paste_urls=paste_urls,
        source_site="juegosdepcfull",
    )


def _fetch_text_sync(url: str, *, referer: str = "", timeout_sec: float = 15.0) -> str:
    if not _is_safe_public_http_url(url):
        raise ValueError("URL bloqueada por validación de seguridad.")
    headers = {"User-Agent": _USER_AGENT, "Accept-Language": "es-ES,es;q=0.9"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        final_url = str(resp.geturl() or url)
        if not _is_safe_public_http_url(final_url):
            raise ValueError("Redirección bloqueada por validación de seguridad.")
        return resp.read().decode("utf-8", errors="replace")


async def _fetch_text(url: str, *, referer: str = "", timeout_sec: float = 15.0) -> str:
    if not _is_safe_public_http_url(url):
        raise ValueError("URL bloqueada por validación de seguridad.")
    try:
        import aiohttp  # type: ignore

        headers = {"User-Agent": _USER_AGENT, "Accept-Language": "es-ES,es;q=0.9"}
        if referer:
            headers["Referer"] = referer
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as sess:
            async with sess.get(url, allow_redirects=True) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}")
                if not _is_safe_public_http_url(str(resp.url)):
                    raise ValueError("Redirección bloqueada por validación de seguridad.")
                return await resp.text(errors="replace")
    except Exception as exc:
        logger.warning(
            "aiohttp falló en JuegosDePCFull (%s), intentando urllib: %s",
            _mask_url_for_log(url),
            exc,
        )
    return await asyncio.to_thread(_fetch_text_sync, url, referer=referer, timeout_sec=timeout_sec)


async def _fetch_wp_json(url: str, *, timeout_sec: float = 15.0) -> Any:
    raw = await _fetch_text(url, referer=f"{JUEGOSDEPCFULL_BASE}/", timeout_sec=timeout_sec)
    return json.loads(raw)


async def search_juegosdepcfull(query: str, *, limit: int = 15) -> list[JuegosDePCFullSearchResult]:
    """Busca juegos de PC en JuegosDePCFull mediante su API REST abierta de WordPress."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []
    cache_key = f"{clean_q.lower()}|{limit}"
    _prune_cache(_SEARCH_CACHE, _SEARCH_TTL_SEC)
    cached = _SEARCH_CACHE.get(cache_key)
    if cached:
        return list(cached[1])

    per_page = max(1, min(int(limit or 15), 25))
    api_url = f"{JUEGOSDEPCFULL_WP_API}?search={quote_plus(clean_q)}&per_page={per_page}&_embed=1"
    data = await _fetch_wp_json(api_url, timeout_sec=15.0)
    results = parse_juegosdepcfull_wp_posts(data, limit=limit)
    _SEARCH_CACHE[cache_key] = (time.time(), results)
    return results


async def fetch_juegosdepcfull_post(url: str) -> JuegosDePCFullPost | None:
    """Obtiene la ficha de un juego de JuegosDePCFull y sus enlaces públicos de playpastelinks.com."""
    clean_u = str(url or "").strip()
    if not is_juegosdepcfull_url(clean_u):
        return None
    _prune_cache(_POST_CACHE, _POST_TTL_SEC)
    cached = _POST_CACHE.get(clean_u.rstrip("/").lower())
    if cached:
        return cached[1]

    slug = unquote((urlparse(clean_u).path or "").strip("/").split("/")[-1])
    if not slug:
        return None
    api_url = f"{JUEGOSDEPCFULL_WP_API}?slug={quote_plus(slug)}&_embed=1"
    data = await _fetch_wp_json(api_url, timeout_sec=15.0)
    if not isinstance(data, list) or not data:
        return None
    base_post = parse_juegosdepcfull_wp_post(data[0])
    if base_post is None:
        return None

    resolved_urls: list[str] = []
    for paste_u in base_post.paste_urls[:4]:
        if not is_playpastelinks_url(paste_u):
            continue
        try:
            paste_html = await _fetch_text(paste_u, referer=f"{JUEGOSDEPCFULL_BASE}/", timeout_sec=12.0)
            extracted = extract_direct_links_from_playpastelinks_html(paste_html)
            if extracted:
                resolved_urls.extend(extracted)
        except Exception as exc:
            logger.warning(
                "No se pudo leer paste público de JuegosDePCFull (%s): %s",
                _mask_url_for_log(paste_u),
                exc,
            )

    full_post = parse_juegosdepcfull_wp_post(data[0], resolved_urls=resolved_urls)
    if full_post is not None:
        _POST_CACHE[clean_u.rstrip("/").lower()] = (time.time(), full_post)
    return full_post


def build_juegosdepcfull_filename(title: str, *, release_tag: str = "", ext: str = ".rar") -> str:
    """Construye un nombre de archivo seguro para descargas de JuegosDePCFull."""
    base = re.sub(r'[\\/:*?"<>|]+', " ", str(title or "juego_pc")).strip()
    base = re.sub(r"\s+", " ", base)[:90].strip(" .-_") or "juego_pc"
    tag = re.sub(r'[\\/:*?"<>|]+', "", str(release_tag or "")).strip()
    if tag and tag.lower() not in base.lower() and tag.lower() != "juegosdepcfull":
        base = f"{base} [{tag}]"
    suffix = ext if str(ext or "").startswith(".") else f".{ext or 'rar'}"
    return f"{base}{suffix}"
