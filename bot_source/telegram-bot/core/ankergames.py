"""Adaptador experimental vía Patchright para juegos PC desde AnkerGames (ankergames.net).

Nota: ankergames.net bloquea peticiones HTTP simples con HTTP 403 / Cloudflare Managed Challenge.
Este módulo no inventa selectores ni endpoints privados: intenta cargar la página renderizada
mediante Patchright y extrae enlaces de juego/descarga de forma genérica, degradando con aviso
claro si Cloudflare rechaza el acceso.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import html as _html
import logging
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

from core.gamezfull import (
    _clean_text,
    _extract_size_text,
    _normalize_provider_name,
    _provider_display_label,
)
from core.pivigames import (
    _USER_AGENT,
    _is_safe_public_http_url,
    _is_supported_game_host,
    _mask_url_for_log,
)

logger = logging.getLogger("hydrocompress.ankergames")

ANKERGAMES_BASE = "https://ankergames.net"

_SEARCH_CACHE: dict[str, tuple[float, list[AnkerSearchResult]]] = {}
_POST_CACHE: dict[str, tuple[float, AnkerPost]] = {}
_SEARCH_TTL_SEC = 180.0
_POST_TTL_SEC = 600.0
_MAX_CACHE_ENTRIES = 32

_CF_MARKERS = (
    "just a moment",
    "cf-browser-verification",
    "challenge-platform",
    "verify you are human",
    "_cf_chl_opt",
)
_ANCHOR_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.S | re.I)
_META_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']([^"\']+)["\'][^>]+content=["\']([^"\']*)["\']',
    re.I,
)
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S | re.I)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_ARCHIVE_EXT_RE = re.compile(r"\.(?:zip|rar|7z)(?:$|\?)", re.I)


@dataclass(slots=True)
class AnkerSearchResult:
    """Resultado de búsqueda experimental en AnkerGames."""

    title: str
    url: str
    poster_url: str = ""
    size_text: str = ""
    release_tag: str = "AnkerGames (exp.)"
    summary: str = ""
    source_site: str = "ankergames"


@dataclass(slots=True)
class AnkerDownloadOption:
    """Opción de descarga extraída de forma genérica desde AnkerGames."""

    option_id: str
    provider: str
    label: str
    kind: str  # single | multipart
    urls: list[str] = field(default_factory=list)
    part_count: int = 1
    size_text: str = ""
    release_tag: str = "AnkerGames (exp.)"
    needs_browser_resolve: bool = False


@dataclass(slots=True)
class AnkerPost:
    """Ficha de un juego extraída de forma genérica desde AnkerGames."""

    title: str
    url: str
    poster_url: str = ""
    overview: str = ""
    genres: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    size_text: str = ""
    release_tag: str = "AnkerGames (exp.)"
    platform: str = "PC"
    requirements: str = ""
    passwords: list[str] = field(default_factory=list)
    downloads: list[AnkerDownloadOption] = field(default_factory=list)
    source_site: str = "ankergames"


def clear_ankergames_cache() -> None:
    _SEARCH_CACHE.clear()
    _POST_CACHE.clear()


def _prune_cache(cache: dict[str, tuple[float, Any]], ttl: float) -> None:
    now = time.time()
    for k, (ts, _val) in list(cache.items()):
        if now - ts > ttl:
            cache.pop(k, None)
    while len(cache) > _MAX_CACHE_ENTRIES:
        cache.pop(next(iter(cache)), None)


def is_ankergames_url(url: str) -> bool:
    clean = (url or "").strip()
    if not clean:
        return False
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in {"ankergames.net", "www.ankergames.net"}


def is_cloudflare_challenge_html(html_text: str) -> bool:
    low = (html_text or "").lower()
    return any(m in low for m in _CF_MARKERS)


def _strip_tags(raw: str) -> str:
    return _clean_text(re.sub(r"<[^>]+>", " ", _html.unescape(raw or "")))


def extract_ankergames_search_results_from_html(
    html_text: str,
    *,
    query: str = "",
    limit: int = 10,
) -> list[AnkerSearchResult]:
    """Extrae enlaces de ficha (/game/...) de forma genérica desde HTML renderizado."""
    if not html_text or is_cloudflare_challenge_html(html_text):
        return []
    q_tokens = [t for t in re.split(r"\s+", (query or "").lower().strip()) if len(t) >= 2]
    results: list[AnkerSearchResult] = []
    seen: set[str] = set()
    for m in _ANCHOR_RE.finditer(html_text):
        href = _html.unescape(m.group(1)).strip()
        abs_url = urljoin(ANKERGAMES_BASE, href)
        if not is_ankergames_url(abs_url):
            continue
        path = (urlparse(abs_url).path or "").lower()
        if "/game/" not in path:
            continue
        norm = abs_url.rstrip("/").lower()
        if norm in seen:
            continue
        label = _strip_tags(m.group(2))
        if not label or len(label) < 2:
            continue
        if q_tokens and not any(tok in label.lower() or tok in path for tok in q_tokens):
            continue
        seen.add(norm)
        results.append(
            AnkerSearchResult(
                title=label[:120],
                url=abs_url,
                source_site="ankergames",
            )
        )
        if limit > 0 and len(results) >= limit:
            break
    return results


def extract_ankergames_post_from_html(html_text: str, url: str) -> AnkerPost | None:
    """Extrae metadatos y enlaces de descarga reconocidos de forma genérica desde HTML renderizado."""
    if not html_text or is_cloudflare_challenge_html(html_text):
        return None
    metas: dict[str, str] = {}
    for m in _META_RE.finditer(html_text):
        k = (m.group(1) or "").strip().lower()
        if k and k not in metas:
            metas[k] = _html.unescape(m.group(2) or "").strip()

    title = metas.get("og:title") or ""
    if not title:
        m_h1 = _H1_RE.search(html_text)
        title = _strip_tags(m_h1.group(1)) if m_h1 else ""
    if not title:
        m_t = _TITLE_RE.search(html_text)
        title = _strip_tags(m_t.group(1)) if m_t else ""
    if not title:
        return None

    overview = _clean_text(metas.get("og:description") or metas.get("description") or "")[:280]
    poster = metas.get("og:image") or ""
    if poster and not poster.startswith(("http://", "https://")):
        poster = urljoin(ANKERGAMES_BASE, poster)
    size_text = _extract_size_text(_strip_tags(html_text[:25000])) or ""

    host_buckets: dict[str, list[str]] = {}
    for m in _ANCHOR_RE.finditer(html_text):
        href = _html.unescape(m.group(1)).strip()
        abs_url = urljoin(url, href)
        if not abs_url.startswith(("http://", "https://")):
            continue
        if is_ankergames_url(abs_url):
            if not _ARCHIVE_EXT_RE.search(abs_url):
                continue
        elif not (_is_supported_game_host(abs_url) or _ARCHIVE_EXT_RE.search(abs_url)):
            continue
        if not _is_safe_public_http_url(abs_url):
            continue
        prov = _normalize_provider_name("", url=abs_url) or (urlparse(abs_url).hostname or "directo").replace("www.", "")
        bucket = host_buckets.setdefault(prov, [])
        if abs_url not in bucket:
            bucket.append(abs_url)

    downloads: list[AnkerDownloadOption] = []
    for prov, urls in host_buckets.items():
        disp = _provider_display_label(prov) if _provider_display_label else prov.title()
        opt_id = "anker_" + hashlib.sha1(f"{prov}:{urls[0]}".encode("utf-8", errors="ignore")).hexdigest()[:10]
        downloads.append(
            AnkerDownloadOption(
                option_id=opt_id,
                provider=prov,
                label=disp,
                kind="multipart" if len(urls) > 1 else "single",
                urls=urls,
                part_count=len(urls),
                size_text=size_text,
            )
        )

    return AnkerPost(
        title=title[:140],
        url=url,
        poster_url=poster,
        overview=overview,
        size_text=size_text,
        downloads=downloads,
        source_site="ankergames",
    )


async def _fetch_rendered_html_patchright(
    url: str,
    *,
    bin_dir: Path | None = None,
    timeout_sec: float = 28.0,
) -> tuple[str, str]:
    """Intenta renderizar una URL de AnkerGames vía Patchright superando Cloudflare."""
    if not _is_safe_public_http_url(url):
        return "", "URL bloqueada por validación de seguridad."
    try:
        from core.ffmpeg_bootstrap import build_disk_safe_env
        from core.submanhwa import (
            _ensure_patchright_ready_once,
            _select_browser_engine,
            _try_click_cf_turnstile,
        )
    except Exception as exc:
        logger.warning("Runtime Patchright no disponible para AnkerGames: %s", exc)
        return "", "Patchright no está disponible en el servidor."

    base = Path(bin_dir or ".")
    safe_env = build_disk_safe_env(base)
    await _ensure_patchright_ready_once(base)
    engine, exe_path, is_full_chrome = _select_browser_engine(base, safe_env, prefer_patchright=True)
    if not engine:
        return "", "Patchright/Chromium no está instalado para acceder a AnkerGames."

    try:
        if engine == "patchright":
            from patchright.async_api import async_playwright  # type: ignore
        else:
            from playwright.async_api import async_playwright  # type: ignore
    except ImportError as exc:
        logger.warning("Motor %s no importable para AnkerGames: %s", engine, exc)
        return "", "No se pudo iniciar el navegador para AnkerGames."

    launch_args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-software-rasterizer",
        "--disable-crash-reporter",
        "--disable-breakpad",
        "--disable-blink-features=AutomationControlled",
    ]
    if is_full_chrome:
        launch_args.insert(0, "--headless=new")

    masked = _mask_url_for_log(url)
    try:
        async with async_playwright() as p:
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": launch_args,
                "env": safe_env,
            }
            if exe_path is not None:
                launch_kwargs["executable_path"] = str(exe_path)
            browser = await p.chromium.launch(**launch_kwargs)
            try:
                context = await browser.new_context(user_agent=_USER_AGENT, locale="en-US")
                page = await context.new_page()
                page.set_default_timeout(int(timeout_sec * 1000))
                await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))

                deadline = time.monotonic() + timeout_sec
                clicks = 0
                while time.monotonic() < deadline:
                    content = await page.content()
                    if not is_cloudflare_challenge_html(content) and len(content) > 500:
                        return content, ""
                    if clicks < 3:
                        clicked = await _try_click_cf_turnstile(page)
                        if clicked:
                            clicks += 1
                    await asyncio.sleep(1.5)
                logger.warning("AnkerGames bloqueado por Cloudflare challenge (%s)", masked)
                return "", "Cloudflare bloqueó el acceso a AnkerGames (HTTP 403 / Turnstile)."
            finally:
                await browser.close()
    except Exception as exc:
        logger.warning("Error accediendo a AnkerGames (%s): %s", masked, exc)
        return "", f"No se pudo abrir AnkerGames ({type(exc).__name__})."


async def search_ankergames(
    query: str,
    *,
    limit: int = 8,
    bin_dir: Path | None = None,
    timeout_sec: float = 25.0,
) -> list[AnkerSearchResult]:
    """Búsqueda experimental en AnkerGames vía Patchright; degrada a [] si Cloudflare bloquea."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []
    _prune_cache(_SEARCH_CACHE, _SEARCH_TTL_SEC)
    cache_key = f"{clean_q.lower()}:{limit}"
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and (time.time() - cached[0]) < _SEARCH_TTL_SEC:
        return list(cached[1])

    search_url = f"{ANKERGAMES_BASE}/search?q={quote_plus(clean_q)}"
    html_text, err = await _fetch_rendered_html_patchright(
        search_url,
        bin_dir=bin_dir,
        timeout_sec=timeout_sec,
    )
    if err or not html_text:
        logger.warning("Búsqueda AnkerGames omitida (%s): %s", clean_q[:40], err or "HTML vacío")
        return []

    results = extract_ankergames_search_results_from_html(html_text, query=clean_q, limit=limit)
    _SEARCH_CACHE[cache_key] = (time.time(), results)
    return list(results)


async def fetch_ankergames_post(
    url: str,
    *,
    bin_dir: Path | None = None,
    timeout_sec: float = 28.0,
) -> AnkerPost | None:
    """Obtiene una ficha de AnkerGames vía Patchright (experimental)."""
    clean_u = (url or "").strip()
    if not is_ankergames_url(clean_u):
        return None
    _prune_cache(_POST_CACHE, _POST_TTL_SEC)
    norm_key = clean_u.rstrip("/").lower()
    cached = _POST_CACHE.get(norm_key)
    if cached and (time.time() - cached[0]) < _POST_TTL_SEC:
        return cached[1]

    html_text, err = await _fetch_rendered_html_patchright(
        clean_u,
        bin_dir=bin_dir,
        timeout_sec=timeout_sec,
    )
    if err or not html_text:
        raise RuntimeError(err or "Cloudflare bloqueó el acceso a AnkerGames (HTTP 403).")

    post = extract_ankergames_post_from_html(html_text, clean_u)
    if post is not None:
        _POST_CACHE[norm_key] = (time.time(), post)
    return post


def build_ankergames_filename(title: str, *, release_tag: str = "", ext: str = ".rar") -> str:
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", title or "Juego_PC")
    base = " ".join(base.split()).strip(" .")[:110] or "Juego_PC"
    tag = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", release_tag or "").strip(" .")
    if tag and tag.lower() not in base.lower() and "ankergames" not in tag.lower():
        base = f"{base} [{tag[:36]}]"
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    return f"{base}{clean_ext}"
