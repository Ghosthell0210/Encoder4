"""Respaldo anónimo (sin cookies) para enlaces de YouTube cuando yt-dlp es bloqueado por IP."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger("hydrocompress.youtube_fallback")

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)\?[^\s#<>\]\"']+")
_INVIDIOUS_DIRECTORY_URL = "https://api.invidious.io/instances.json?sort_by=api,users"
_INVIDIOUS_CACHE_TTL_SEC = 1800.0
_invidious_cache: tuple[float, list[str]] = (0.0, [])


def _redact_url_for_log(text: str) -> str:
    return _URL_QUERY_RE.sub(r"\1?[REDACTED_QUERY]", str(text or ""))[:240]


def extract_youtube_video_id(url: str) -> str | None:
    """Extrae el ID de 11 caracteres de una URL de YouTube estándar, shorts, live o youtu.be."""
    raw = (url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        path_parts = [p for p in parsed.path.split("/") if p]
        if host == "youtu.be" and path_parts:
            cand = path_parts[0]
            return cand if _YT_ID_RE.match(cand) else None
        if host in {"youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com"}:
            qs = parse_qs(parsed.query)
            v_vals = qs.get("v") or []
            if v_vals and _YT_ID_RE.match(v_vals[0]):
                return v_vals[0]
            if len(path_parts) >= 2 and path_parts[0] in {"shorts", "embed", "live", "v"}:
                cand = path_parts[1]
                return cand if _YT_ID_RE.match(cand) else None
    except ValueError as exc:
        logger.warning("URL de YouTube inválida al extraer ID: %s", exc)
    return None


def classify_youtube_error(err_text: str) -> str:
    """Clasifica el tipo de fallo de YouTube para mensajes claros y dossier diario."""
    low = (err_text or "").lower()
    if any(tok in low for tok in ("po token", "botguard", "gvs po token", "missing a po token")):
        return "po_token_required"
    if "cookies are no longer valid" in low:
        return "cookies_expired"
    if any(
        tok in low
        for tok in (
            "nsig extraction failed",
            "unable to extract",
            "signature extraction failed",
            "please report this issue on",
            "ejs",
        )
    ):
        return "outdated_ytdlp"
    if any(tok in low for tok in ("sign in to confirm you", "not a bot", "bot detection", "429", "too many requests")):
        return "ip_blocked"
    if any(tok in low for tok in ("confirm your age", "login required", "accounts.google.com")):
        return "age_or_login"
    return "unknown"


def format_youtube_blocked_message(err_text: str, *, used_fallback: bool = True) -> str:
    """Genera un aviso breve y accionable en español sin exigir cookies manuales."""
    kind = classify_youtube_error(err_text)
    raw_tail = _redact_url_for_log((err_text or "").splitlines()[-1] if err_text else "bloqueo antibot")
    raw_tail = raw_tail[:160]
    if kind == "po_token_required":
        extra = "YouTube pidió un reto PO Token."
    elif kind == "cookies_expired":
        extra = "Las cookies opcionales guardadas expiraron."
    elif kind == "outdated_ytdlp":
        extra = "YouTube cambió su reproductor y requiere una versión más nueva de yt-dlp."
    elif kind == "age_or_login":
        extra = "El vídeo exige verificación de edad o cuenta en YouTube."
    else:
        extra = "YouTube bloqueó temporalmente la IP del servidor."
    tried = (
        "Se probaron clientes alternativos, actualización de yt-dlp y respaldo sin cookies; prueba más tarde o usa un proxy."
        if used_fallback
        else "Prueba más tarde o configura un proxy."
    )
    return f"YouTube bloqueó la descarga desde esta IP ({raw_tail}). {extra} {tried}"


def _parse_api_url_list(env_val: str) -> list[str]:
    out: list[str] = []
    for item in (env_val or "").split(","):
        u = item.strip().rstrip("/")
        if not u:
            continue
        parsed = urlparse(u)
        if parsed.scheme == "https" or (
            parsed.scheme == "http" and (parsed.hostname or "") in {"127.0.0.1", "localhost"}
        ):
            if u not in out:
                out.append(u)
        else:
            logger.warning("Instancia externa ignorada por esquema no permitido: %s", _redact_url_for_log(u))
    return out


def get_cobalt_api_urls() -> list[str]:
    """Devuelve instancias Cobalt configuradas por COBALT_API_URLS (no fuerza api.cobalt.tools)."""
    return _parse_api_url_list(os.getenv("COBALT_API_URLS", ""))


def _fetch_invidious_directory_sync(timeout_sec: float = 6.0) -> list[str]:
    global _invidious_cache
    now = time.monotonic()
    cached_ts, cached_list = _invidious_cache
    if cached_list and (now - cached_ts) < _INVIDIOUS_CACHE_TTL_SEC:
        return list(cached_list)

    req = urllib.request.Request(
        _INVIDIOUS_DIRECTORY_URL,
        headers={"User-Agent": "Mozilla/5.0 (compatible; HydroCompress/1.0)"},
    )
    found: list[str] = []
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(data, list):
            for entry in data:
                if not isinstance(entry, list) or len(entry) < 2 or not isinstance(entry[1], dict):
                    continue
                meta = entry[1]
                if meta.get("type") != "https" or not meta.get("api"):
                    continue
                uri = str(meta.get("uri") or "").strip().rstrip("/")
                if uri.startswith("https://") and uri not in found:
                    found.append(uri)
                if len(found) >= 6:
                    break
        if found:
            _invidious_cache = (now, list(found))
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("No se pudo consultar directorio de Invidious: %s", _redact_url_for_log(str(exc)))
    return found


def get_invidious_api_urls(timeout_sec: float = 6.0) -> list[str]:
    """Devuelve instancias Invidious desde INVIDIOUS_API_URLS o el directorio oficial api.invidious.io."""
    env_urls = _parse_api_url_list(os.getenv("INVIDIOUS_API_URLS", ""))
    if env_urls:
        return env_urls
    return _fetch_invidious_directory_sync(timeout_sec=timeout_sec)


def _select_best_invidious_stream(
    data: dict[str, Any],
    *,
    max_height: int | None = None,
    audio_only: bool = False,
) -> tuple[str, str] | None:
    """Selecciona el mejor stream de Invidious preservando webm/VP9 solo como desempate."""
    def _parse_height(item: dict[str, Any]) -> int:
        size_s = str(item.get("size") or "")
        if "x" in size_s:
            try:
                return int(size_s.split("x", 1)[1])
            except ValueError:
                pass
        ql = str(item.get("qualityLabel") or item.get("resolution") or "")
        m = re.search(r"(\d{3,4})p", ql)
        return int(m.group(1)) if m else 0

    def _is_vp9_webm(item: dict[str, Any]) -> int:
        mime = str(item.get("type") or item.get("container") or "").lower()
        return 1 if ("webm" in mime or "vp9" in mime or "vp09" in mime) else 0

    def _parse_fps(item: dict[str, Any]) -> int:
        try:
            return int(item.get("fps") or 0)
        except (TypeError, ValueError):
            return 0

    if audio_only:
        cands = [
            f for f in (data.get("adaptiveFormats") or [])
            if isinstance(f, dict) and f.get("url") and str(f.get("type") or "").lower().startswith("audio/")
        ]
        if not cands:
            return None
        def _audio_score(item: dict[str, Any]) -> tuple[int, int]:
            try:
                br = int(item.get("bitrate") or 0)
            except (TypeError, ValueError):
                br = 0
            return (br, 1 if "webm" in str(item.get("type") or "").lower() else 0)
        best = max(cands, key=_audio_score)
        return str(best["url"]), "audio"

    # Priorizar streams combinados (video + audio) para evitar mezclar pistas externas si no hace falta
    muxed = [
        f for f in (data.get("formatStreams") or [])
        if isinstance(f, dict) and f.get("url")
    ]
    if max_height:
        capped = [f for f in muxed if 0 < _parse_height(f) <= max_height]
        if capped:
            muxed = capped
    if muxed:
        best = max(muxed, key=lambda f: (_parse_height(f), _parse_fps(f), _is_vp9_webm(f)))
        return str(best["url"]), "muxed"
    return None


def _request_cobalt_sync(
    base_url: str,
    target_url: str,
    *,
    max_height: int | None,
    audio_only: bool,
    timeout_sec: float,
) -> str | None:
    payload: dict[str, Any] = {"url": target_url}
    if audio_only:
        payload["downloadMode"] = "audio"
    elif max_height:
        payload["videoQuality"] = str(max_height)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; HydroCompress/1.0)",
    }
    api_key = os.getenv("COBALT_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Api-Key {api_key}"
    req = urllib.request.Request(
        base_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        status = str(data.get("status") or "").lower()
        stream_u = str(data.get("url") or "").strip()
        if status in {"tunnel", "redirect", "stream"} and stream_u:
            return stream_u
        err_code = ((data.get("error") or {}).get("code") if isinstance(data.get("error"), dict) else "") or status
        logger.warning("Cobalt (%s) no entregó stream usable: %s", urlparse(base_url).hostname, err_code)
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("Fallo consultando instancia Cobalt (%s): %s", urlparse(base_url).hostname, _redact_url_for_log(str(exc)))
    return None


def _request_invidious_video_sync(
    base_url: str,
    video_id: str,
    *,
    timeout_sec: float,
) -> dict[str, Any] | None:
    api_url = f"{base_url}/api/v1/videos/{video_id}"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; HydroCompress/1.0)",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(data, dict) and (data.get("formatStreams") or data.get("adaptiveFormats") or data.get("title")):
            return data
        logger.warning("Invidious (%s) devolvió JSON sin streams para %s", urlparse(base_url).hostname, video_id)
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("Fallo consultando instancia Invidious (%s): %s", urlparse(base_url).hostname, _redact_url_for_log(str(exc)))
    return None


def _validate_candidate_url(raw_url: str, validate_url_fn: Callable[[str], str] | None) -> str | None:
    cand = (raw_url or "").strip()
    if not cand:
        return None
    parsed = urlparse(cand)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        logger.warning("URL de respaldo YouTube rechazada por esquema inválido.")
        return None
    if validate_url_fn is not None:
        try:
            return validate_url_fn(cand)
        except ValueError as exc:
            logger.warning("URL de respaldo YouTube rechazada por validación de seguridad: %s", exc)
            return None
    return cand


async def resolve_youtube_fallback_stream(
    url: str,
    *,
    max_height: int | None = None,
    audio_only: bool = False,
    validate_url_fn: Callable[[str], str] | None = None,
    timeout_sec: float = 10.0,
) -> tuple[str, str, dict[str, str]] | None:
    """Resuelve un stream de descarga de YouTube sin cookies vía Cobalt o Invidious."""
    video_id = extract_youtube_video_id(url)
    cobalt_urls = get_cobalt_api_urls()
    for base in cobalt_urls:
        raw_stream = await asyncio.to_thread(
            _request_cobalt_sync,
            base,
            url,
            max_height=max_height,
            audio_only=audio_only,
            timeout_sec=timeout_sec,
        )
        safe_stream = _validate_candidate_url(raw_stream or "", validate_url_fn)
        if safe_stream:
            host = urlparse(base).hostname or "cobalt"
            return safe_stream, f"cobalt:{host}", {}

    if not video_id:
        return None

    inv_urls = await asyncio.to_thread(get_invidious_api_urls, min(6.0, timeout_sec))
    for base in inv_urls:
        data = await asyncio.to_thread(
            _request_invidious_video_sync,
            base,
            video_id,
            timeout_sec=timeout_sec,
        )
        if not data:
            continue
        selected = _select_best_invidious_stream(data, max_height=max_height, audio_only=audio_only)
        if not selected:
            continue
        safe_stream = _validate_candidate_url(selected[0], validate_url_fn)
        if safe_stream:
            host = urlparse(base).hostname or "invidious"
            return safe_stream, f"invidious:{host}", {}
    return None


async def probe_youtube_fallback_info(
    url: str,
    *,
    validate_url_fn: Callable[[str], str] | None = None,
    timeout_sec: float = 10.0,
) -> dict[str, Any] | None:
    """Obtiene metadatos básicos de YouTube vía Invidious cuando yt-dlp queda bloqueado."""
    video_id = extract_youtube_video_id(url)
    if not video_id:
        return None
    inv_urls = await asyncio.to_thread(get_invidious_api_urls, min(6.0, timeout_sec))
    for base in inv_urls:
        data = await asyncio.to_thread(
            _request_invidious_video_sync,
            base,
            video_id,
            timeout_sec=timeout_sec,
        )
        if not data or not data.get("title"):
            continue
        formats: list[dict[str, Any]] = []
        for f in (data.get("formatStreams") or []):
            if not isinstance(f, dict) or not f.get("url"):
                continue
            safe_u = _validate_candidate_url(str(f["url"]), validate_url_fn)
            if not safe_u:
                continue
            h = 0
            size_s = str(f.get("size") or "")
            if "x" in size_s:
                try:
                    h = int(size_s.split("x", 1)[1])
                except ValueError:
                    h = 0
            if not h:
                m = re.search(r"(\d{3,4})p", str(f.get("qualityLabel") or ""))
                h = int(m.group(1)) if m else 0
            formats.append(
                {
                    "format_id": str(f.get("itag") or f"inv_{h}"),
                    "ext": str(f.get("container") or "mp4"),
                    "height": h,
                    "vcodec": "vp9" if "vp9" in str(f.get("type") or "").lower() else "avc1",
                    "acodec": "opus" if "webm" in str(f.get("type") or "").lower() else "mp4a",
                }
            )
        thumbs = data.get("videoThumbnails") or []
        thumb_url = ""
        if isinstance(thumbs, list) and thumbs and isinstance(thumbs[0], dict):
            thumb_url = str(thumbs[0].get("url") or "")
        return {
            "id": video_id,
            "title": str(data.get("title") or "Video YouTube"),
            "duration": data.get("lengthSeconds") or 0,
            "thumbnail": thumb_url,
            "extractor_key": "YoutubeInvidiousFallback",
            "formats": formats,
            "webpage_url": url,
        }
    return None
