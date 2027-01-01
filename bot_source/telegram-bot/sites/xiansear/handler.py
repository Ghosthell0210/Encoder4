"""Handler de sitio para extraer opciones de reproducción de episodios en xiansear.net."""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from core import series_extractor
from core.http_utils import is_safe_public_http_url, mask_url_for_log
from core.web_sniffer import _validate_external_url
from sites.base import SiteHandler, SiteOption

logger = logging.getLogger("hydrocompress.sites.xiansear")

_ALLOWED_HOSTS = series_extractor.XIANSEAR_EXACT_HOSTS
_ALLOWED_QUETZAL_EMBED_HOSTS = frozenset({
    "bysejikuar.com",
    "www.bysejikuar.com",
    "voe.sx",
    "www.voe.sx",
})
_MAX_QUETZAL_DURATION_SEC = 86400.0 * 7
_MAX_QUETZAL_HEIGHT_PX = 16384
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_EPISODE_ID_RE = re.compile(
    r'"episodeId"\s*:\s*"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"',
    re.IGNORECASE,
)
_QUETZAL_HLS_PATH = "/api/quetzal/master"
_QUETZAL_MAX_QUERIES = 6
_QUETZAL_TIMEOUT_SEC = 8.0
_QUETZAL_MAX_BYTES = 256 * 1024
_QUETZAL_MAX_REDIRECTS = 3
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_QUALITY_RE = re.compile(r"(\d{3,4})\s*p\b", re.IGNORECASE)
_ISO_DURATION_RE = re.compile(
    r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$",
    re.IGNORECASE,
)
_RUMBLE_EMBED_ID_RE = re.compile(r"/embed/([a-z0-9]+)", re.IGNORECASE)
_IGNORED_IFRAME_HOSTS = ("disqus.com", "google.com", "gstatic.com", "doubleclick.net", "googletagmanager.com")


@dataclass(slots=True)
class _RawPlayerSource:
    label: str
    url: str
    kind: str = ""
    height: int = 0
    stream_type: str = ""
    title: str = ""
    duration: float = 0.0


class _XiansearHTMLParser(HTMLParser):
    """Extrae título, bloques JSON-LD e iframes de una página de episodio de xiansear.net."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.h1_title: str = ""
        self.doc_title: str = ""
        self.has_html_tag: bool = False
        self.has_body_tag: bool = False
        self.closed_html: bool = False
        self.closed_body: bool = False
        self.ld_json_blocks: list[str] = []
        self.iframe_srcs: list[str] = []

        self._in_h1: bool = False
        self._h1_parts: list[str] = []
        self._in_title: bool = False
        self._title_parts: list[str] = []
        self._in_ld_json: bool = False
        self._ld_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "html":
            self.has_html_tag = True
        elif t == "body":
            self.has_body_tag = True
        elif t == "h1":
            self._in_h1 = True
            self._h1_parts.clear()
        elif t == "title":
            self._in_title = True
            self._title_parts.clear()
        elif t == "script" and "ld+json" in attr_map.get("type", "").lower():
            self._in_ld_json = True
            self._ld_parts.clear()
        elif t == "iframe":
            src = (attr_map.get("src") or attr_map.get("data-src") or "").strip()
            if src:
                self.iframe_srcs.append(src)

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self._h1_parts.append(data)
        if self._in_title:
            self._title_parts.append(data)
        if self._in_ld_json:
            self._ld_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "html":
            self.closed_html = True
        elif t == "body":
            self.closed_body = True
        elif t == "h1" and self._in_h1:
            self._in_h1 = False
            txt = " ".join("".join(self._h1_parts).split())
            if txt and not self.h1_title:
                self.h1_title = txt
        elif t == "title" and self._in_title:
            self._in_title = False
            txt = " ".join("".join(self._title_parts).split())
            if txt and not self.doc_title:
                self.doc_title = txt
        elif t == "script" and self._in_ld_json:
            self._in_ld_json = False
            raw = "".join(self._ld_parts).strip()
            if raw:
                self.ld_json_blocks.append(raw)


def _is_broken_html(raw_html: str, parsed: _XiansearHTMLParser) -> bool:
    """Detecta respuestas vacías, truncadas o sin estructura HTML válida."""
    if not raw_html or not raw_html.strip():
        return True
    if not (parsed.has_html_tag and parsed.has_body_tag):
        return True
    if not (parsed.closed_html and parsed.closed_body):
        return True
    return False


def _parse_iso_duration(raw: str) -> float:
    m = _ISO_DURATION_RE.match((raw or "").strip())
    if not m:
        return 0.0
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = float(m.group(3) or 0.0)
    return float(hours * 3600 + minutes * 60) + seconds


def _normalize_embed_url(raw_url: str, page_url: str) -> str:
    clean = (raw_url or "").strip()
    if not clean:
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    abs_url = urljoin(page_url, clean)
    p = urlparse(abs_url)
    if p.scheme.lower() not in {"http", "https"} or not p.hostname:
        return ""
    host = p.hostname.lower()
    if any(host == ig or host.endswith(f".{ig}") for ig in _IGNORED_IFRAME_HOSTS):
        return ""
    # Normaliza reproductor geo.dailymotion.com/player/...?video=<id> para yt-dlp
    if host.endswith("dailymotion.com"):
        qs = parse_qs(p.query)
        vid = (qs.get("video") or [""])[0].strip()
        if vid and re.fullmatch(r"[A-Za-z0-9]+", vid):
            return f"https://www.dailymotion.com/video/{vid}"
    return abs_url


def _extract_rsc_sources(html_text: str) -> list[_RawPlayerSource]:
    """Extrae el arreglo JSON `"sources": [...]` incrustado en el payload Next.js RSC."""
    out: list[_RawPlayerSource] = []
    decoder = json.JSONDecoder()
    # Next.js RSC suele escapar las comillas dentro de self.__next_f.push([...,"...\"sources\":[...]..."])
    candidates = [html_text]
    if '\\"' in html_text:
        candidates.append(html_text.replace('\\"', '"'))

    for blob in candidates:
        pos = 0
        while True:
            idx = blob.find('"sources":', pos)
            if idx < 0:
                break
            arr_start = blob.find("[", idx + len('"sources":'))
            pos = idx + len('"sources":')
            if arr_start < 0 or (arr_start - pos) > 8:
                continue
            try:
                parsed_arr, _ = decoder.raw_decode(blob, arr_start)
            except ValueError:
                continue
            if not isinstance(parsed_arr, list):
                continue
            for entry in parsed_arr:
                if not isinstance(entry, dict):
                    continue
                raw_url = str(entry.get("url") or "").strip()
                label = str(entry.get("label") or entry.get("teamName") or entry.get("kind") or "").strip()
                kind = str(entry.get("kind") or "").strip().lower()
                if raw_url:
                    out.append(_RawPlayerSource(label=label, url=raw_url, kind=kind))
        if out:
            break
    return out


def is_quetzal_hls_url(url: str) -> bool:
    """True solo para endpoint HLS /api/quetzal/master en un host exacto oficial de Xiansear."""
    if not series_extractor.is_xiansear_url(url):
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError as exc:
        logger.debug("URL inválida en is_quetzal_hls_url: %s", exc)
        return False
    return (parsed.path or "").rstrip("/").lower() == _QUETZAL_HLS_PATH


def _extract_quetzal_info(html_text: str) -> tuple[str, int]:
    """Devuelve (episode_id_uuid, quetzal_count) si el payload RSC declara una fuente Quetzal."""
    candidates = [html_text]
    if '\\"' in html_text:
        candidates.append(html_text.replace('\\"', '"'))

    decoder = json.JSONDecoder()
    saw_quetzal = False
    quetzal_count = 0
    episode_id = ""

    for blob in candidates:
        if not episode_id:
            m_ep = _EPISODE_ID_RE.search(blob)
            if m_ep:
                cand_id = m_ep.group(1)
                if _UUID_RE.match(cand_id):
                    episode_id = cand_id.lower()

        pos = 0
        while True:
            idx = blob.find('"sources":', pos)
            if idx < 0:
                break
            arr_start = blob.find("[", idx + len('"sources":'))
            pos = idx + len('"sources":')
            if arr_start < 0 or (arr_start - pos) > 8:
                continue
            try:
                parsed_arr, _ = decoder.raw_decode(blob, arr_start)
            except ValueError:
                continue
            if not isinstance(parsed_arr, list):
                continue
            for entry in parsed_arr:
                if not isinstance(entry, dict):
                    continue
                kind = str(entry.get("kind") or "").strip().lower()
                ent_id = str(entry.get("id") or "").strip().lower()
                if kind == "quetzal" or ent_id == "pl_quetzal":
                    saw_quetzal = True
                    raw_cnt = entry.get("quetzalCount")
                    if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) and raw_cnt > 0:
                        quetzal_count = max(quetzal_count, raw_cnt)

    if not saw_quetzal or not episode_id:
        return "", 0
    eff_count = quetzal_count if quetzal_count > 0 else 3
    return episode_id, min(eff_count, _QUETZAL_MAX_QUERIES)


def _validate_xiansear_hop(url: str) -> str:
    if not series_extractor.is_xiansear_url(url):
        raise ValueError(f"Host o esquema no permitido para Quetzal ({mask_url_for_log(url)})")
    if not is_safe_public_http_url(url, fail_open_on_dns_error=False):
        raise ValueError(f"Validación DNS/IP fail-closed rechazó URL Quetzal ({mask_url_for_log(url)})")
    return _validate_external_url(url)


def _is_allowed_quetzal_embed_url(url: str) -> bool:
    try:
        parsed = urlparse((url or "").strip())
    except ValueError as exc:
        logger.debug("URL de embed Quetzal malformada: %s", exc)
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return False
    return (parsed.hostname or "").lower() in _ALLOWED_QUETZAL_EMBED_HOSTS


def _safe_parse_duration(raw_dur: Any) -> float:
    if not isinstance(raw_dur, (int, float)) or isinstance(raw_dur, bool):
        return 0.0
    try:
        val = float(raw_dur)
    except (OverflowError, TypeError, ValueError):
        return 0.0
    if not math.isfinite(val) or val <= 0.0 or val > _MAX_QUETZAL_DURATION_SEC:
        return 0.0
    return val


def _safe_parse_max_height(raw_heights: Any) -> int:
    if not isinstance(raw_heights, list):
        return 0
    pos_h: list[int] = []
    for h in raw_heights:
        if not isinstance(h, (int, float)) or isinstance(h, bool):
            continue
        try:
            fh = float(h)
        except (OverflowError, TypeError, ValueError):
            continue
        if not math.isfinite(fh) or fh <= 0 or fh > _MAX_QUETZAL_HEIGHT_PX:
            continue
        pos_h.append(int(fh))
    return max(pos_h) if pos_h else 0


async def _fetch_json_with_validated_redirects(
    url: str,
    headers: dict[str, str],
    *,
    request_once_fn: Callable[[str, dict[str, str]], Awaitable[tuple[int, dict[str, str], bytes]]],
    max_redirects: int = _QUETZAL_MAX_REDIRECTS,
    max_bytes: int = _QUETZAL_MAX_BYTES,
) -> tuple[int, dict[str, Any] | None]:
    current = _validate_xiansear_hop(url)
    for hop in range(max_redirects + 1):
        status, resp_headers, body = await request_once_fn(current, headers)
        if status in _REDIRECT_STATUSES:
            loc = ""
            for hk, hv in (resp_headers or {}).items():
                if hk.lower() == "location":
                    loc = str(hv or "").strip()
                    break
            if not loc:
                logger.warning("Redirección Quetzal sin Location (%s).", mask_url_for_log(current))
                return status, None
            if hop >= max_redirects:
                logger.warning("Demasiadas redirecciones Quetzal (%s).", mask_url_for_log(current))
                return status, None
            current = _validate_xiansear_hop(urljoin(current, loc))
            continue

        if len(body) > max_bytes:
            logger.warning(
                "Respuesta Quetzal excede límite de %d bytes (%s).",
                max_bytes,
                mask_url_for_log(current),
            )
            return status, None

        if status == 404:
            try:
                err_data = json.loads(body.decode("utf-8", errors="replace")) if body else None
            except ValueError:
                err_data = None
            return status, err_data if isinstance(err_data, dict) else None

        if status < 200 or status >= 300:
            logger.warning(
                "Respuesta HTTP %s inesperada de Quetzal (%s).",
                status,
                mask_url_for_log(current),
            )
            return status, None

        try:
            payload = json.loads(body.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, ValueError) as exc:
            logger.warning("JSON inválido en Quetzal (%s): %s", mask_url_for_log(current), exc)
            return status, None

        if not isinstance(payload, dict):
            logger.warning("Esquema JSON no-objeto en Quetzal (%s).", mask_url_for_log(current))
            return status, None
        return status, payload
    return 0, None


async def _fetch_quetzal_meta_json(
    url: str,
    headers: dict[str, str],
) -> tuple[int, dict[str, Any] | None]:
    try:
        import aiohttp
    except ImportError as exc:
        logger.warning("aiohttp no disponible para consultar Quetzal (%s): %s", mask_url_for_log(url), exc)
        return 0, None

    timeout = aiohttp.ClientTimeout(total=_QUETZAL_TIMEOUT_SEC)
    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async def _request_once(target_url: str, req_hdrs: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
            async with sess.get(target_url, headers=req_hdrs, allow_redirects=False) as resp:
                raw = await resp.content.read(_QUETZAL_MAX_BYTES + 1)
                return int(resp.status), dict(resp.headers), raw

        return await _fetch_json_with_validated_redirects(
            url,
            headers,
            request_once_fn=_request_once,
        )


def _friendly_embed_host_label(host_hint: str) -> str:
    clean = " ".join((host_hint or "").split()).strip()
    if not clean:
        return "Servidor"
    low = clean.lower()
    if "byse" in low:
        return "Byse"
    if "voe" in low:
        return "Voe"
    return clean.capitalize()


async def _resolve_quetzal_sources(
    page_url: str,
    ep_origin: str,
    episode_id: str,
    quetzal_count: int,
    user_agent: str,
) -> list[_RawPlayerSource]:
    out: list[_RawPlayerSource] = []
    req_headers = {
        "User-Agent": user_agent,
        "Referer": page_url,
        "Origin": ep_origin,
        "Accept": "application/json",
    }
    max_queries = min(max(int(quetzal_count), 1), _QUETZAL_MAX_QUERIES)
    for idx in range(max_queries):
        meta_url = f"{ep_origin}/api/quetzal/meta?episodeId={episode_id}&i={idx}"
        try:
            status, payload = await _fetch_quetzal_meta_json(meta_url, req_headers)
        except Exception as exc:
            logger.warning(
                "Error consultando Quetzal i=%d (%s): %s",
                idx,
                mask_url_for_log(meta_url),
                exc,
            )
            continue

        if status == 404:
            if isinstance(payload, dict) and str(payload.get("error") or "").lower() == "no-source":
                raw_total = payload.get("count")
                logger.info("Quetzal sin fuente en i=%d (%s).", idx, mask_url_for_log(meta_url))
                if isinstance(raw_total, int) and not isinstance(raw_total, bool) and idx >= raw_total:
                    break
            continue

        if not isinstance(payload, dict):
            continue

        meta_title = str(payload.get("title") or "").strip()
        meta_dur = _safe_parse_duration(payload.get("duration"))

        hls_raw = str(payload.get("hls") or "").strip()
        if hls_raw:
            abs_hls = urljoin(ep_origin, hls_raw)
            if not is_quetzal_hls_url(abs_hls):
                logger.warning("URL HLS Quetzal rechazada por host/ruta (%s).", mask_url_for_log(abs_hls))
            else:
                try:
                    safe_hls = _validate_xiansear_hop(abs_hls)
                except ValueError as exc:
                    logger.warning("URL HLS Quetzal bloqueada por validación SSRF/DNS (%s): %s", mask_url_for_log(abs_hls), exc)
                else:
                    hls_height = _safe_parse_max_height(payload.get("heights"))
                    out.append(
                        _RawPlayerSource(
                            label="Quetzal HLS",
                            url=safe_hls,
                            kind="quetzal_hls",
                            height=hls_height,
                            stream_type="hls",
                            title=meta_title,
                            duration=meta_dur,
                        )
                    )

        embed_obj = payload.get("embed")
        if isinstance(embed_obj, dict):
            emb_url = str(embed_obj.get("url") or "").strip()
            emb_host = str(embed_obj.get("host") or "").strip()
            if emb_url:
                norm_emb = _normalize_embed_url(emb_url, page_url)
                if norm_emb:
                    if not _is_allowed_quetzal_embed_url(norm_emb):
                        logger.warning(
                            "Embed Quetzal rechazado por host no permitido (%s).",
                            mask_url_for_log(norm_emb),
                        )
                    elif not is_safe_public_http_url(norm_emb, fail_open_on_dns_error=False):
                        logger.warning(
                            "Embed Quetzal bloqueado por validación DNS/IP fail-closed (%s).",
                            mask_url_for_log(norm_emb),
                        )
                    else:
                        try:
                            safe_emb = _validate_external_url(norm_emb)
                        except ValueError as exc:
                            logger.warning(
                                "Embed Quetzal bloqueado por validación SSRF (%s): %s",
                                mask_url_for_log(norm_emb),
                                exc,
                            )
                        else:
                            out.append(
                                _RawPlayerSource(
                                    label=_friendly_embed_host_label(emb_host),
                                    url=safe_emb,
                                    kind="quetzal_embed",
                                    height=0,
                                    stream_type="",
                                    title=meta_title,
                                    duration=meta_dur,
                                )
                            )
    return out


def _extract_ld_json_info(blocks: list[str]) -> tuple[list[_RawPlayerSource], float, str]:
    sources: list[_RawPlayerSource] = []
    duration_sec = 0.0
    title = ""

    def _walk(node: Any) -> None:
        nonlocal duration_sec, title
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        node_type = str(node.get("@type") or "").lower()
        if node_type == "videoobject":
            if not title and node.get("name"):
                title = str(node["name"]).strip()
            if duration_sec <= 0 and node.get("duration"):
                duration_sec = _parse_iso_duration(str(node["duration"]))
            embed = str(node.get("embedUrl") or node.get("contentUrl") or "").strip()
            if embed:
                sources.append(_RawPlayerSource(label="Video", url=embed, kind="ldjson"))
        elif node_type == "tvepisode" and not title and node.get("name"):
            title = str(node["name"]).strip()
        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk(v)

    for raw in blocks:
        try:
            _walk(json.loads(raw))
        except ValueError:
            continue
    return sources, duration_sec, title


def _server_rank(url: str, label: str, kind: str, seen_rumble_ids: set[str]) -> int:
    """Prioridad aprobada: Rumble (0) -> Dailymotion (1) -> otros (2) -> espejos Rumble duplicados (3)."""
    host = (urlparse(url).hostname or "").lower()
    low_lbl = (label or "").lower()
    low_kind = (kind or "").lower()
    if "rumble.com" in host or "rumble" in low_lbl or low_kind == "pegasus":
        m_id = _RUMBLE_EMBED_ID_RE.search(urlparse(url).path or "")
        rumble_id = m_id.group(1).lower() if m_id else ""
        if rumble_id and rumble_id in seen_rumble_ids:
            return 3
        if rumble_id:
            seen_rumble_ids.add(rumble_id)
        return 0
    if "dailymotion.com" in host or "dmcdn" in host or "dailymotion" in low_lbl:
        return 1
    return 2


def _friendly_server_label(label: str, embed_url: str, height: int) -> str:
    host = (urlparse(embed_url).hostname or "").lower().removeprefix("www.")
    base = " ".join((label or "").split()).strip()
    if not base or base.lower() in {"video", "iframe"}:
        if "rumble" in host:
            base = "Rumble"
        elif "dailymotion" in host:
            base = "Dailymotion"
        else:
            base = host or "Servidor"
    elif "rumble" in host and "rumble" not in base.lower():
        base = f"{base} (Rumble)"
    elif "dailymotion" in host and "dailymotion" not in base.lower():
        base = f"{base} (Dailymotion)"
    if height > 0 and not _QUALITY_RE.search(base):
        return f"{base} {height}p"
    return base


class XiansearHandler(SiteHandler):
    """Handler de xiansear.net basado en fuentes Next.js RSC y JSON-LD VideoObject."""

    name = "xiansear"
    allowed_hls_hosts = _ALLOWED_HOSTS

    def matches(self, url: str) -> bool:
        return series_extractor.is_xiansear_url(url)

    async def get_options(
        self,
        url: str,
        bin_dir: Path | None = None,
    ) -> list[SiteOption]:
        clean_url = (url or "").strip()
        if not self.matches(clean_url):
            logger.warning("URL no corresponde a xiansear: %s", mask_url_for_log(clean_url))
            return []

        try:
            html_text, page_headers, _raw_cookies = await series_extractor._fetch_page_html(
                clean_url,
                bin_dir=bin_dir,
            )
        except Exception as exc:
            logger.warning("Error descargando HTML de xiansear (%s): %s", mask_url_for_log(clean_url), exc)
            return []

        if not html_text:
            logger.warning("No se obtuvo HTML válido de xiansear para %s", mask_url_for_log(clean_url))
            return []

        parser = _XiansearHTMLParser()
        try:
            parser.feed(html_text)
            parser.close()
        except Exception as exc:
            logger.warning("HTML malformado en xiansear (%s): %s", mask_url_for_log(clean_url), exc)
            return []

        if _is_broken_html(html_text, parser):
            logger.warning("HTML roto o truncado en xiansear (%s).", mask_url_for_log(clean_url))
            return []

        page_url = str((page_headers or {}).get("Referer") or clean_url).strip() or clean_url
        if not self.matches(page_url):
            page_url = clean_url
        user_agent = str((page_headers or {}).get("User-Agent") or _DEFAULT_UA).strip() or _DEFAULT_UA
        parsed_page = urlparse(page_url)
        ep_origin = f"{parsed_page.scheme.lower()}://{parsed_page.netloc}"

        episode_id, quetzal_count = _extract_quetzal_info(html_text)
        quetzal_sources: list[_RawPlayerSource] = []
        if episode_id and quetzal_count > 0:
            quetzal_sources = await _resolve_quetzal_sources(
                page_url=page_url,
                ep_origin=ep_origin,
                episode_id=episode_id,
                quetzal_count=quetzal_count,
                user_agent=user_agent,
            )

        rsc_sources = _extract_rsc_sources(html_text)
        ld_sources, duration_sec, ld_title = _extract_ld_json_info(parser.ld_json_blocks)
        iframe_sources = [_RawPlayerSource(label="Iframe", url=s, kind="iframe") for s in parser.iframe_srcs]

        combined_raw = [*quetzal_sources, *rsc_sources, *ld_sources, *iframe_sources]
        seen_urls: set[str] = set()
        seen_rumble_ids: set[str] = set()
        ranked_entries: list[tuple[int, int, str, _RawPlayerSource, int]] = []

        for idx, raw_src in enumerate(combined_raw):
            norm_url = raw_src.url if raw_src.stream_type == "hls" else _normalize_embed_url(raw_src.url, page_url)
            if not norm_url or norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)
            m_q = _QUALITY_RE.search(raw_src.label)
            height = raw_src.height if raw_src.height > 0 else (int(m_q.group(1)) if m_q else 0)
            if raw_src.kind == "quetzal_hls":
                rank = -2
            elif raw_src.kind == "quetzal_embed":
                rank = -1
            else:
                rank = _server_rank(norm_url, raw_src.label, raw_src.kind, seen_rumble_ids)
            ranked_entries.append((rank, idx, norm_url, raw_src, height))

        if not ranked_entries:
            logger.warning("Página de xiansear sin reproductor/episodio (%s).", mask_url_for_log(clean_url))
            return []

        ranked_entries.sort(key=lambda item: (item[0], item[1]))
        raw_ep_title = parser.h1_title or ld_title or parser.doc_title or ""
        episode_title = re.sub(r"\s*·\s*Xiansear\s*$", "", raw_ep_title, flags=re.IGNORECASE).strip()

        options: list[SiteOption] = []
        for _rank, _idx, embed_url, raw_src, parsed_height in ranked_entries:
            is_quetzal_src = raw_src.kind in {"quetzal_hls", "quetzal_embed"}
            eff_height = parsed_height if (parsed_height > 0 or is_quetzal_src) else 1080
            eff_title = episode_title or raw_src.title or "Xiansear"
            eff_duration = duration_sec if duration_sec > 0 else raw_src.duration
            hdrs = {
                "Referer": page_url,
                "User-Agent": user_agent,
            }
            if raw_src.stream_type == "hls":
                hdrs["Origin"] = ep_origin
            options.append(
                SiteOption(
                    url=embed_url,
                    height=eff_height,
                    headers=hdrs,
                    label=_friendly_server_label(raw_src.label, embed_url, parsed_height),
                    format_id=embed_url,
                    is_direct_file=False,
                    title=eff_title,
                    duration=eff_duration,
                    filename="",
                    stream_type=raw_src.stream_type,
                )
            )
        return options
