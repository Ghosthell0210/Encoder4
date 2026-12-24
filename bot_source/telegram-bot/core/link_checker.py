"""Verificador compartido de disponibilidad real de enlaces para cualquier extractor."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import ipaddress
import logging
import re
import socket
import time
from typing import Any, Literal, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, urlunparse
from urllib.request import Request, urlopen

from core.error_dossier import is_non_actionable_missing_error
from core.host_extractors import (
    BrowserDownloadRequiredError,
    HostLinkError,
    identify_file_host,
    resolve_host_link,
)

logger = logging.getLogger("hydrocompress.link_checker")

LinkStatus = Literal["available", "dead", "unknown"]
T = TypeVar("T")

_ALIVE_TTL_SEC = 180.0
_DEAD_TTL_SEC = 300.0
_MAX_CACHE_ENTRIES = 512
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

_HOST_SKIP_PROBE = {
    "videoapp",
    "megaup",
    "bunkr",
    "terabox",
    "yandex",
    "streamtape",
    "mixdrop",
    "voe",
    "filemoon",
    "doodstream",
    "streamwish",
    "vidhide",
    "vidoza",
    "lulustream",
    "onedrive",
    "swisstransfer",
    "wetransfer",
    "filemail",
    "uploadhaven",
    "fastupload",
    "filetransfer",
    "ufile",
    "fireload",
    "sendspace",
    "filesfm",
    "gigafile",
    "rootz",
    "akirabox",
    "ranoz",
    "1cloudfile",
}

_DEAD_REASON_PHRASES = (
    "file not found",
    "does not exist",
    "no longer available",
    "has been removed",
    "has been deleted",
    "was deleted",
    "was removed",
    "link expired",
    "file expired",
    "no existe",
    "fue eliminado",
    "ha sido eliminado",
    "archivo eliminado",
    "enlace eliminado",
    "enlace expirado",
    "expirado",
    "caducado",
    "no está disponible",
    "no esta disponible",
    "bloqueó este archivo",
    "bloqueo este archivo",
    "eliminó este archivo",
    "elimino este archivo",
    "(-9)",
    "(-16)",
    "error -9",
    "error -16",
    "código -9",
    "codigo -9",
    "código -16",
    "codigo -16",
    "http 404",
    "http 410",
    "status 404",
    "status 410",
    "404 not found",
)

_TEMP_REASON_PHRASES = (
    "timeout",
    "timed out",
    "429",
    "rate limit",
    "too many requests",
    "temporarily",
    "temporalmente",
    "connection reset",
    "502",
    "503",
    "504",
    "(-3)",
    "(-17)",
    "cuota",
    "quota",
)

_HTTP_404_410_RE = re.compile(r"\b(?:404|410)\b")


@dataclass(slots=True)
class LinkCheckResult:
    """Resultado de comprobar la disponibilidad de una URL."""

    url: str
    status: LinkStatus
    reason: str = ""
    checked_at: float = 0.0


_CHECK_CACHE: dict[str, LinkCheckResult] = {}


def clear_link_check_cache() -> None:
    """Limpia la caché en memoria de disponibilidad de enlaces."""
    _CHECK_CACHE.clear()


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
        logger.debug("No se pudo enmascarar URL en link_checker: %s", exc)
        return raw.split("?", 1)[0][:100]


def _is_safe_public_http_url(url: str) -> bool:
    clean = str(url or "").strip()
    if not clean:
        return False
    try:
        parsed = urlparse(clean)
    except Exception as exc:
        logger.debug("URL inválida en validación anti-SSRF: %s", exc)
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
        logger.debug("DNS no resolvió para %s durante validación SSRF: %s", _mask_url_for_log(clean), exc)
        return True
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


def _prune_cache() -> None:
    now = time.monotonic()
    for key, entry in list(_CHECK_CACHE.items()):
        ttl = _ALIVE_TTL_SEC if entry.status == "available" else _DEAD_TTL_SEC
        if (now - entry.checked_at) >= ttl:
            _CHECK_CACHE.pop(key, None)
    if len(_CHECK_CACHE) > _MAX_CACHE_ENTRIES:
        oldest = sorted(_CHECK_CACHE.items(), key=lambda kv: kv[1].checked_at)
        for key, _ in oldest[: len(_CHECK_CACHE) - _MAX_CACHE_ENTRIES]:
            _CHECK_CACHE.pop(key, None)


def _classify_error_text(error_text: str, *, exc_type: str = "") -> LinkStatus:
    """Clasifica un error de probe como 'dead' solo ante evidencia definitiva de baja."""
    low = f"{exc_type} {error_text or ''}".lower()
    if any(tok in low for tok in _TEMP_REASON_PHRASES):
        return "unknown"
    if is_non_actionable_missing_error(error_text, exc_type=exc_type):
        return "dead"
    if any(phrase in low for phrase in _DEAD_REASON_PHRASES):
        return "dead"
    if "404" in low or "410" in low:
        if _HTTP_404_410_RE.search(low):
            return "dead"
    return "unknown"


def _probe_generic_http_sync(url: str, timeout_sec: float) -> tuple[LinkStatus, str]:
    headers = {"User-Agent": _USER_AGENT, "Accept-Language": "es-ES,es;q=0.9,en;q=0.8"}
    for method in ("HEAD", "GET"):
        req_headers = dict(headers)
        if method == "GET":
            req_headers["Range"] = "bytes=0-0"
        req = Request(url, headers=req_headers, method=method)
        try:
            with urlopen(req, timeout=timeout_sec) as resp:
                status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
                final_url = str(resp.geturl() or url)
                if not _is_safe_public_http_url(final_url):
                    return "dead", "Redirección insegura bloqueada."
                if status in {404, 410}:
                    return "dead", f"HTTP {status}"
                if 200 <= status < 400:
                    return "available", f"HTTP {status}"
                return "unknown", f"HTTP {status}"
        except HTTPError as exc:
            code = int(exc.code or 0)
            if code in {404, 410}:
                return "dead", f"HTTP {code}"
            if code in {403, 405} and method == "HEAD":
                continue
            if 300 <= code < 400:
                return "available", f"HTTP {code}"
            return "unknown", f"HTTP {code}"
        except (URLError, TimeoutError, OSError) as exc:
            return "unknown", f"{type(exc).__name__}"
    return "unknown", "sin respuesta"


async def _probe_mega_link(url: str, *, bin_dir: Any = None, timeout_sec: float = 6.0) -> LinkCheckResult:
    try:
        from core.mega_dl import probe_mega
    except Exception as exc:
        logger.warning("No se pudo importar probe_mega en link_checker: %s", exc)
        return LinkCheckResult(url=url, status="unknown", reason=type(exc).__name__, checked_at=time.monotonic())
    try:
        listing = await asyncio.wait_for(probe_mega(url, bin_dir=bin_dir), timeout=timeout_sec)
        nodes = getattr(listing, "nodes", None) or []
        if nodes:
            return LinkCheckResult(url=url, status="available", reason=f"{len(nodes)} archivo(s)", checked_at=time.monotonic())
        return LinkCheckResult(url=url, status="dead", reason="Carpeta de Mega vacía.", checked_at=time.monotonic())
    except TimeoutError:
        return LinkCheckResult(url=url, status="unknown", reason="timeout", checked_at=time.monotonic())
    except Exception as exc:
        msg = str(exc or "").strip() or type(exc).__name__
        status = _classify_error_text(msg, exc_type=type(exc).__name__)
        return LinkCheckResult(url=url, status=status, reason=msg[:120], checked_at=time.monotonic())


async def check_link_availability(
    url: str,
    *,
    bin_dir: Any = None,
    timeout_sec: float = 6.0,
) -> LinkCheckResult:
    """Comprueba si una URL está disponible ('available'), caída ('dead') o inconclusa ('unknown')."""
    clean = str(url or "").strip()
    now = time.monotonic()
    if not clean:
        return LinkCheckResult(url=clean, status="dead", reason="URL vacía", checked_at=now)
    if clean.lower().startswith("magnet:"):
        return LinkCheckResult(url=clean, status="available", reason="magnet", checked_at=now)
    if not _is_safe_public_http_url(clean):
        return LinkCheckResult(url=clean, status="dead", reason="URL inválida o bloqueada", checked_at=now)

    _prune_cache()
    cached = _CHECK_CACHE.get(clean)
    if cached is not None:
        return cached

    host = (identify_file_host(clean) or "").lower()
    if host == "mega":
        res = await _probe_mega_link(clean, bin_dir=bin_dir, timeout_sec=timeout_sec)
    elif host and host not in _HOST_SKIP_PROBE:
        try:
            extracted = await asyncio.wait_for(resolve_host_link(clean), timeout=timeout_sec)
            if extracted is not None:
                res = LinkCheckResult(url=clean, status="available", reason=host, checked_at=time.monotonic())
            else:
                st, rsn = await asyncio.to_thread(_probe_generic_http_sync, clean, timeout_sec)
                res = LinkCheckResult(url=clean, status=st, reason=rsn, checked_at=time.monotonic())
        except TimeoutError:
            res = LinkCheckResult(url=clean, status="unknown", reason="timeout", checked_at=time.monotonic())
        except BrowserDownloadRequiredError:
            res = LinkCheckResult(url=clean, status="unknown", reason="requiere navegador", checked_at=time.monotonic())
        except (HostLinkError, Exception) as exc:
            msg = str(exc or "").strip() or type(exc).__name__
            st = _classify_error_text(msg, exc_type=type(exc).__name__)
            res = LinkCheckResult(url=clean, status=st, reason=msg[:120], checked_at=time.monotonic())
    else:
        try:
            st, rsn = await asyncio.to_thread(_probe_generic_http_sync, clean, timeout_sec)
            res = LinkCheckResult(url=clean, status=st, reason=rsn, checked_at=time.monotonic())
        except Exception as exc:
            logger.warning("Error comprobando enlace %s: %s", _mask_url_for_log(clean), exc)
            res = LinkCheckResult(url=clean, status="unknown", reason=type(exc).__name__, checked_at=time.monotonic())

    if res.status in {"available", "dead"}:
        _CHECK_CACHE[clean] = res
    elif res.status == "unknown":
        logger.debug("Disponibilidad inconclusa para %s (%s)", _mask_url_for_log(clean), res.reason)
    return res


async def filter_available_urls(
    urls: Sequence[str],
    *,
    concurrency: int = 5,
    timeout_sec: float = 6.0,
    bin_dir: Any = None,
    keep_unknown: bool = True,
) -> tuple[list[str], list[LinkCheckResult]]:
    """Filtra una lista de URLs en paralelo devolviendo solo las disponibles (y opcionalmente inconclusas)."""
    unique: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        u = str(raw or "").strip()
        if u and u not in seen:
            seen.add(u)
            unique.append(u)
    if not unique:
        return [], []

    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def _one(target: str) -> LinkCheckResult:
        async with sem:
            return await check_link_availability(target, bin_dir=bin_dir, timeout_sec=timeout_sec)

    results = await asyncio.gather(*(_one(u) for u in unique))
    allowed = {"available", "unknown"} if keep_unknown else {"available"}
    kept = [r.url for r in results if r.status in allowed]
    return kept, list(results)


async def filter_available_download_options(
    options: Sequence[T],
    *,
    url_getter: Callable[[T], Sequence[str]],
    is_multipart: Callable[[T], bool] | None = None,
    concurrency: int = 5,
    timeout_sec: float = 6.0,
    bin_dir: Any = None,
    keep_unknown: bool = True,
) -> tuple[list[T], int, int]:
    """Filtra opciones de descarga comprobando sus URLs reales.

    En opciones multiparte, si cualquier parte está definitivamente caída se descarta la opción
    completa para evitar descargas incompletas.

    Devuelve ``(opciones_disponibles, opciones_descartadas, urls_caidas)``.
    """
    if not options:
        return [], 0, 0

    all_urls: list[str] = []
    for opt in options:
        for u in url_getter(opt) or ():
            clean = str(u or "").strip()
            if clean:
                all_urls.append(clean)

    _, check_results = await filter_available_urls(
        all_urls,
        concurrency=concurrency,
        timeout_sec=timeout_sec,
        bin_dir=bin_dir,
        keep_unknown=keep_unknown,
    )
    by_url: dict[str, LinkCheckResult] = {r.url: r for r in check_results}
    dead_url_count = sum(1 for r in check_results if r.status == "dead")

    allowed = {"available", "unknown"} if keep_unknown else {"available"}
    kept: list[T] = []
    removed_count = 0
    for opt in options:
        raw_list = [str(u or "").strip() for u in (url_getter(opt) or ()) if str(u or "").strip()]
        if not raw_list:
            removed_count += 1
            continue
        multi = bool(is_multipart(opt)) if is_multipart is not None else len(raw_list) > 1
        statuses = [by_url[u].status for u in raw_list if u in by_url]
        if multi:
            if any(st == "dead" for st in statuses):
                removed_count += 1
                continue
            if not all(st in allowed for st in statuses):
                removed_count += 1
                continue
            kept.append(opt)
        else:
            alive_here = [u for u in raw_list if u in by_url and by_url[u].status in allowed]
            if not alive_here:
                removed_count += 1
                continue
            kept.append(opt)
    return kept, removed_count, dead_url_count
