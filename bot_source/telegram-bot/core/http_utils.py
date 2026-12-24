"""Utilidades HTTP compartidas: User-Agent estándar, enmascarado de URLs y validación anti-SSRF con caché DNS."""

from __future__ import annotations

import ipaddress
import logging
import socket
import threading
import time
from urllib.parse import urlparse, urlunparse

logger = logging.getLogger("hydrocompress.http_utils")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

_DNS_CACHE_TTL_SEC = 120.0
_MAX_DNS_CACHE_ENTRIES = 256
_DNS_CACHE_LOCK = threading.Lock()
_DNS_SAFETY_CACHE: dict[str, tuple[float, bool]] = {}


def clear_dns_safety_cache() -> None:
    """Limpia la caché en memoria de veredictos DNS anti-SSRF."""
    with _DNS_CACHE_LOCK:
        _DNS_SAFETY_CACHE.clear()


def _is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return not (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _prune_dns_cache(now: float) -> None:
    for host, (ts, _) in list(_DNS_SAFETY_CACHE.items()):
        if (now - ts) >= _DNS_CACHE_TTL_SEC:
            _DNS_SAFETY_CACHE.pop(host, None)
    if len(_DNS_SAFETY_CACHE) > _MAX_DNS_CACHE_ENTRIES:
        oldest = sorted(_DNS_SAFETY_CACHE.items(), key=lambda kv: kv[1][0])
        for host, _ in oldest[: len(_DNS_SAFETY_CACHE) - _MAX_DNS_CACHE_ENTRIES]:
            _DNS_SAFETY_CACHE.pop(host, None)


def mask_url_for_log(url: str) -> str:
    """Enmascara query strings y fragmentos de una URL antes de escribirla en logs."""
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
        logger.debug("No se pudo enmascarar URL en http_utils: %s", exc)
        return raw.split("?", 1)[0][:100]


def is_safe_public_http_url(url: str, *, fail_open_on_dns_error: bool = False) -> bool:
    """Valida que la URL use HTTP(S) y apunte únicamente a direcciones IP públicas.

    Cachea brevemente los veredictos DNS resueltos para evitar consultas repetidas en ráfagas
    de verificación; nunca cachea errores temporales de resolución DNS.
    """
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
        return _is_public_ip(ipaddress.ip_address(host))
    except ValueError:
        pass

    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        cached = _DNS_SAFETY_CACHE.get(host)
        if cached is not None and (now - cached[0]) < _DNS_CACHE_TTL_SEC:
            return cached[1]

    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        logger.debug(
            "DNS no resolvió para %s durante validación SSRF: %s",
            mask_url_for_log(clean),
            exc,
        )
        return fail_open_on_dns_error

    safe = True
    saw_valid_ip = False
    for info in infos:
        addr = str(info[4][0])
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            continue
        saw_valid_ip = True
        if not _is_public_ip(ip_obj):
            safe = False
            break

    if not saw_valid_ip:
        safe = False

    with _DNS_CACHE_LOCK:
        _prune_dns_cache(now)
        _DNS_SAFETY_CACHE[host] = (now, safe)
    return safe
