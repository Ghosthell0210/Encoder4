"""Búsqueda rápida de videos en YouTube para /youtube y modo inline (@bot)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import shlex
import time
from typing import Any
from urllib.parse import quote_plus, urlparse

from core import net_guard
from core.ffmpeg_bootstrap import ensure_ytdlp

logger = logging.getLogger("hydrocompress.youtube_search")

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_SHORTS_PATH_RE = re.compile(r"/shorts/([A-Za-z0-9_-]{6,20})", re.IGNORECASE)
_SHORT_HASHTAG_RE = re.compile(r"(?:^|\s)#shorts?\b", re.IGNORECASE)
_INITIAL_DATA_MARKERS = (
    "var ytInitialData =",
    'window["ytInitialData"] =',
    "ytInitialData =",
)
_CACHE_TTL_SEC = 180.0
_CACHE_MAX_ITEMS = 64
_DEFAULT_SEARCH_LIMIT = 100
# cache_key -> (timestamp, expanded_bool, items)
_SEARCH_CACHE: dict[tuple[str, bool], tuple[float, bool, list["YouTubeSearchResult"]]] = {}
_BG_EXPAND_TASKS: dict[tuple[str, bool], asyncio.Task[Any]] = {}


@dataclass(slots=True)
class YouTubeSearchResult:
    video_id: str
    title: str
    url: str
    channel: str = ""
    duration_sec: int = 0
    duration_text: str = ""
    views_text: str = ""
    published_text: str = ""
    thumbnail_url: str = ""
    is_short: bool = False
    is_live: bool = False


def clear_youtube_search_cache() -> None:
    """Limpia la caché temporal de búsquedas de YouTube."""
    _SEARCH_CACHE.clear()
    for task in list(_BG_EXPAND_TASKS.values()):
        if not task.done():
            task.cancel()
    _BG_EXPAND_TASKS.clear()


def validate_youtube_video_id(video_id: str) -> str:
    """Valida y normaliza un ID de video de YouTube."""
    clean = str(video_id or "").strip()
    if _YT_ID_RE.fullmatch(clean):
        return clean
    return ""


def build_youtube_watch_url(video_id: str) -> str:
    """Construye la URL canónica de reproducción de YouTube a partir del ID."""
    vid = validate_youtube_video_id(video_id)
    if not vid:
        raise ValueError("ID de video de YouTube inválido.")
    return f"https://www.youtube.com/watch?v={vid}"


def parse_duration_text_to_sec(text: str) -> int:
    """Convierte cadenas tipo '4:12' o '1:05:30' a segundos enteros."""
    raw = str(text or "").strip()
    if not raw or ":" not in raw:
        return 0
    parts = [p.strip() for p in raw.split(":")]
    if not (2 <= len(parts) <= 4) or not all(p.isdigit() for p in parts):
        return 0
    total = 0
    for p in parts:
        total = total * 60 + int(p)
    return max(0, total)


def format_youtube_duration(seconds: int, raw_text: str = "", *, is_live: bool = False) -> str:
    """Formatea la duración de un video de YouTube para tarjetas y listas."""
    if is_live:
        return "EN VIVO"
    clean_raw = str(raw_text or "").strip()
    if clean_raw and ":" in clean_raw:
        return clean_raw
    sec = max(0, int(seconds or 0))
    if sec <= 0:
        return "N/D"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:d}:{s:02d}"


def _extract_runs_text(obj: Any) -> str:
    if isinstance(obj, str):
        return obj.strip()
    if not isinstance(obj, dict):
        return ""
    simple = obj.get("simpleText")
    if isinstance(simple, str) and simple.strip():
        return simple.strip()
    runs = obj.get("runs")
    if isinstance(runs, list):
        txt = "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict))
        return " ".join(txt.split()).strip()
    content = obj.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    return ""


def _pick_best_thumbnail(thumb_obj: Any, video_id: str) -> str:
    if isinstance(thumb_obj, dict):
        thumbs = thumb_obj.get("thumbnails")
        if isinstance(thumbs, list):
            for cand in reversed(thumbs):
                if isinstance(cand, dict):
                    u = str(cand.get("url") or "").strip()
                    if u.startswith("//"):
                        u = f"https:{u}"
                    if u.startswith(("http://", "https://")):
                        parsed = urlparse(u)
                        if parsed.hostname:
                            return u
    vid = validate_youtube_video_id(video_id)
    if vid:
        return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
    return ""


def _renderer_is_short(renderer: dict[str, Any], title: str) -> bool:
    nav = renderer.get("navigationEndpoint")
    if isinstance(nav, dict):
        if "reelWatchEndpoint" in nav:
            return True
        web_meta = ((nav.get("commandMetadata") or {}).get("webCommandMetadata") or {})
        nav_url = str(web_meta.get("url") or "")
        if _SHORTS_PATH_RE.search(nav_url):
            return True

    for ov in renderer.get("thumbnailOverlays") or []:
        if not isinstance(ov, dict):
            continue
        ts = ov.get("thumbnailOverlayTimeStatusRenderer")
        if isinstance(ts, dict):
            style = str(ts.get("style") or "").upper()
            label = _extract_runs_text(ts.get("text")).upper()
            if style == "SHORTS" or "SHORTS" in label:
                return True

    for badge in renderer.get("badges") or []:
        if not isinstance(badge, dict):
            continue
        meta_b = badge.get("metadataBadgeRenderer")
        if isinstance(meta_b, dict):
            style = str(meta_b.get("style") or "").upper()
            label = str(meta_b.get("label") or "").upper()
            if "SHORTS" in style or "SHORTS" in label:
                return True

    if _SHORT_HASHTAG_RE.search(title or ""):
        return True
    return False


def _renderer_is_live(renderer: dict[str, Any], duration_text: str) -> bool:
    for ov in renderer.get("thumbnailOverlays") or []:
        if not isinstance(ov, dict):
            continue
        ts = ov.get("thumbnailOverlayTimeStatusRenderer")
        if isinstance(ts, dict) and str(ts.get("style") or "").upper() == "LIVE":
            return True
    for badge in renderer.get("badges") or []:
        if not isinstance(badge, dict):
            continue
        meta_b = badge.get("metadataBadgeRenderer")
        if isinstance(meta_b, dict):
            style = str(meta_b.get("style") or "").upper()
            label = str(meta_b.get("label") or "").upper()
            if "LIVE" in style or label in {"LIVE", "EN DIRECTO", "EN VIVO"}:
                return True
    low_d = (duration_text or "").strip().lower()
    return low_d in {"live", "en vivo", "en directo"}


def extract_yt_initial_data(html_text: str) -> dict[str, Any] | None:
    """Extrae el objeto JSON ytInitialData desde el HTML de búsqueda de YouTube."""
    if not html_text:
        return None
    decoder = json.JSONDecoder()
    for marker in _INITIAL_DATA_MARKERS:
        pos = 0
        while True:
            idx = html_text.find(marker, pos)
            if idx < 0:
                break
            brace_idx = html_text.find("{", idx + len(marker))
            if brace_idx < 0:
                break
            try:
                parsed, _end = decoder.raw_decode(html_text, brace_idx)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError as exc:
                logger.warning("Fallo parcial decodificando ytInitialData en offset %d: %s", brace_idx, exc)
            pos = idx + len(marker)
    return None


def _iter_yt_renderers(node: Any):
    if isinstance(node, dict):
        for v_key in ("videoRenderer", "gridVideoRenderer", "compactVideoRenderer"):
            if v_key in node and isinstance(node[v_key], dict):
                yield ("video", node[v_key])
        if "lockupViewModel" in node and isinstance(node["lockupViewModel"], dict):
            yield ("lockup_vm", node["lockupViewModel"])
        if "reelItemRenderer" in node and isinstance(node["reelItemRenderer"], dict):
            yield ("short", node["reelItemRenderer"])
        if "shortsLockupViewModel" in node and isinstance(node["shortsLockupViewModel"], dict):
            yield ("short_vm", node["shortsLockupViewModel"])
        for val in node.values():
            if isinstance(val, (dict, list)):
                yield from _iter_yt_renderers(val)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                yield from _iter_yt_renderers(item)


def parse_youtube_search_html(
    html_text: str,
    *,
    exclude_shorts: bool = True,
    limit: int = _DEFAULT_SEARCH_LIMIT,
) -> list[YouTubeSearchResult]:
    """Parsea resultados de YouTube desde ytInitialData excluyendo Shorts por defecto."""
    data = extract_yt_initial_data(html_text)
    if not data:
        return []

    results: list[YouTubeSearchResult] = []
    seen_ids: set[str] = set()

    for kind, renderer in _iter_yt_renderers(data):
        if kind == "lockup_vm":
            ctype = str(renderer.get("contentType") or "").upper()
            if ctype and ctype != "LOCKUP_CONTENT_TYPE_VIDEO":
                continue
            vid = validate_youtube_video_id(str(renderer.get("contentId") or ""))
            if not vid or vid in seen_ids:
                continue
            meta_vm = ((renderer.get("metadata") or {}).get("lockupMetadataViewModel") or {})
            title = _extract_runs_text(meta_vm.get("title"))
            if not title:
                continue
            is_short = bool(_SHORT_HASHTAG_RE.search(title))
            if exclude_shorts and is_short:
                continue
            dur_raw = ""
            thumb_vm = ((renderer.get("contentImage") or {}).get("thumbnailViewModel") or {})
            for ov in thumb_vm.get("overlays") or []:
                if not isinstance(ov, dict):
                    continue
                badge_ov = ov.get("thumbnailOverlayBadgeViewModel") or {}
                for b_item in badge_ov.get("thumbnailBadges") or []:
                    tb = (b_item or {}).get("thumbnailBadgeViewModel") or {}
                    t_txt = str(tb.get("text") or "").strip()
                    if t_txt:
                        dur_raw = t_txt
                        break
                if dur_raw:
                    break
            is_live = dur_raw.strip().lower() in {"live", "en vivo", "en directo"}
            dur_sec = 0 if is_live else parse_duration_text_to_sec(dur_raw)
            dur_lbl = format_youtube_duration(dur_sec, dur_raw, is_live=is_live)
            thumb = ""
            sources = ((thumb_vm.get("image") or {}).get("sources") or [])
            if isinstance(sources, list) and sources:
                last_src = sources[-1]
                if isinstance(last_src, dict):
                    thumb = str(last_src.get("url") or "").strip()
            if not thumb:
                thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            seen_ids.add(vid)
            results.append(
                YouTubeSearchResult(
                    video_id=vid,
                    title=title,
                    url=f"https://www.youtube.com/watch?v={vid}",
                    channel="",
                    duration_sec=dur_sec,
                    duration_text=dur_lbl,
                    views_text="",
                    thumbnail_url=thumb,
                    is_short=is_short,
                    is_live=is_live,
                )
            )
            if len(results) >= limit:
                break
            continue

        if kind in {"short", "short_vm"}:
            if exclude_shorts:
                continue
            if kind == "short_vm":
                on_tap = (((renderer.get("onTap") or {}).get("innertubeCommand") or {}).get("reelWatchEndpoint") or {})
                vid = validate_youtube_video_id(str(on_tap.get("videoId") or ""))
                title = _extract_runs_text((renderer.get("overlayMetadata") or {}).get("primaryText")) or "YouTube Short"
                views_txt = _extract_runs_text((renderer.get("overlayMetadata") or {}).get("secondaryText"))
                thumb = _pick_best_thumbnail(renderer.get("thumbnail"), vid)
                watch_url = f"https://www.youtube.com/shorts/{vid}" if vid else ""
            else:
                vid = validate_youtube_video_id(str(renderer.get("videoId") or ""))
                title = _extract_runs_text(renderer.get("headline")) or "YouTube Short"
                views_txt = _extract_runs_text(renderer.get("viewCountText"))
                thumb = _pick_best_thumbnail(renderer.get("thumbnail"), vid)
                watch_url = f"https://www.youtube.com/shorts/{vid}" if vid else ""
            if not vid or vid in seen_ids:
                continue
            seen_ids.add(vid)
            results.append(
                YouTubeSearchResult(
                    video_id=vid,
                    title=title,
                    url=watch_url,
                    channel="",
                    duration_sec=0,
                    duration_text="Short",
                    views_text=views_txt,
                    thumbnail_url=thumb,
                    is_short=True,
                    is_live=False,
                )
            )
            if len(results) >= limit:
                break
            continue

        vid = validate_youtube_video_id(str(renderer.get("videoId") or ""))
        if not vid or vid in seen_ids:
            continue

        title = _extract_runs_text(renderer.get("title"))
        if not title:
            continue

        is_short = _renderer_is_short(renderer, title)
        if exclude_shorts and is_short:
            continue

        raw_dur = _extract_runs_text(renderer.get("lengthText"))
        if not raw_dur:
            for ov in renderer.get("thumbnailOverlays") or []:
                if isinstance(ov, dict) and "thumbnailOverlayTimeStatusRenderer" in ov:
                    raw_dur = _extract_runs_text(ov["thumbnailOverlayTimeStatusRenderer"].get("text"))
                    if raw_dur:
                        break
        is_live = _renderer_is_live(renderer, raw_dur)
        dur_sec = 0 if is_live else parse_duration_text_to_sec(raw_dur)
        dur_lbl = format_youtube_duration(dur_sec, raw_dur, is_live=is_live)

        channel = (
            _extract_runs_text(renderer.get("ownerText"))
            or _extract_runs_text(renderer.get("longBylineText"))
            or _extract_runs_text(renderer.get("shortBylineText"))
        )
        views_txt = (
            _extract_runs_text(renderer.get("shortViewCountText"))
            or _extract_runs_text(renderer.get("viewCountText"))
        )
        pub_txt = _extract_runs_text(renderer.get("publishedTimeText"))
        thumb = _pick_best_thumbnail(renderer.get("thumbnail"), vid)
        watch_url = (
            f"https://www.youtube.com/shorts/{vid}"
            if is_short
            else f"https://www.youtube.com/watch?v={vid}"
        )

        seen_ids.add(vid)
        results.append(
            YouTubeSearchResult(
                video_id=vid,
                title=title,
                url=watch_url,
                channel=channel,
                duration_sec=dur_sec,
                duration_text=dur_lbl,
                views_text=views_txt,
                published_text=pub_txt,
                thumbnail_url=thumb,
                is_short=is_short,
                is_live=is_live,
            )
        )
        if len(results) >= limit:
            break

    return results


async def _fetch_youtube_search_html(query: str, *, exclude_shorts: bool = True) -> str:
    from core.uploader import _fetch_text_resilient

    encoded = quote_plus(query)
    search_url = f"https://www.youtube.com/results?search_query={encoded}"
    if exclude_shorts:
        search_url += "&sp=EgIQAQ%3D%3D"
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Cookie": "CONSENT=YES+cb.20210328-17-p0.en+FX+999",
    }
    return await _fetch_text_resilient(search_url, headers=headers)


async def _ytdlp_search_fallback(
    query: str,
    *,
    limit: int = _DEFAULT_SEARCH_LIMIT,
    exclude_shorts: bool = True,
    bin_dir: Path | None = None,
) -> list[YouTubeSearchResult]:
    base_dir = Path(__file__).resolve().parent.parent
    ytdlp = await asyncio.to_thread(ensure_ytdlp, bin_dir or (base_dir / "bin"))
    if not ytdlp:
        return []

    fetch_count = min(100, max(limit + (25 if exclude_shorts else 0), 20))
    target = f"ytsearch{fetch_count}:{query}"
    cmd = [
        *shlex.split(ytdlp),
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--socket-timeout",
        "12",
    ]
    active_proxy = net_guard.get_active_proxy("https://www.youtube.com/")
    if active_proxy:
        cmd.extend(["--proxy", active_proxy])
    cmd.append(target)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=25)
    except Exception as exc:
        logger.warning("Respaldo yt-dlp search falló: %s", exc)
        return []

    if proc.returncode != 0:
        err_s = err.decode("utf-8", errors="replace").strip()
        logger.warning("Respaldo yt-dlp search devolvió %s: %s", proc.returncode, err_s[:160])
        return []

    try:
        payload = json.loads(out.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        logger.warning("JSON inválido en respaldo yt-dlp search: %s", exc)
        return []

    entries = payload.get("entries") if isinstance(payload, dict) else []
    if not isinstance(entries, list):
        return []

    results: list[YouTubeSearchResult] = []
    seen_ids: set[str] = set()
    for ent in entries:
        if not isinstance(ent, dict):
            continue
        vid = validate_youtube_video_id(str(ent.get("id") or ""))
        if not vid or vid in seen_ids:
            continue
        title = str(ent.get("title") or "").strip()
        if not title:
            continue
        raw_url = str(ent.get("url") or ent.get("webpage_url") or "").strip()
        is_short = bool(_SHORTS_PATH_RE.search(raw_url)) or bool(_SHORT_HASHTAG_RE.search(title))
        if exclude_shorts and is_short:
            continue

        is_live = str(ent.get("live_status") or "").lower() == "is_live" or bool(ent.get("is_live"))
        dur_sec = int(float(ent.get("duration") or 0))
        dur_lbl = format_youtube_duration(dur_sec, is_live=is_live)
        channel = str(ent.get("channel") or ent.get("uploader") or "").strip()
        view_cnt = int(ent.get("view_count") or 0)
        views_txt = f"{view_cnt:,} vistas".replace(",", ".") if view_cnt > 0 else ""
        thumb = ""
        thumbs = ent.get("thumbnails")
        if isinstance(thumbs, list) and thumbs:
            last_t = thumbs[-1]
            if isinstance(last_t, dict):
                thumb = str(last_t.get("url") or "").strip()
        if not thumb:
            thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        seen_ids.add(vid)
        results.append(
            YouTubeSearchResult(
                video_id=vid,
                title=title,
                url=f"https://www.youtube.com/shorts/{vid}" if is_short else f"https://www.youtube.com/watch?v={vid}",
                channel=channel,
                duration_sec=dur_sec,
                duration_text=dur_lbl,
                views_text=views_txt,
                thumbnail_url=thumb,
                is_short=is_short,
                is_live=is_live,
            )
        )
        if len(results) >= limit:
            break

    return results


def _merge_youtube_results(
    primary: list[YouTubeSearchResult],
    extra: list[YouTubeSearchResult],
    *,
    limit: int,
) -> list[YouTubeSearchResult]:
    merged: list[YouTubeSearchResult] = []
    seen_ids: set[str] = set()
    for item in (*primary, *extra):
        if item.video_id in seen_ids:
            continue
        seen_ids.add(item.video_id)
        merged.append(item)
        if len(merged) >= limit:
            break
    return merged


def _store_cache(cache_key: tuple[str, bool], expanded: bool, items: list[YouTubeSearchResult]) -> None:
    if not items:
        return
    if len(_SEARCH_CACHE) >= _CACHE_MAX_ITEMS:
        oldest_keys = sorted(_SEARCH_CACHE.items(), key=lambda kv: kv[1][0])[:16]
        for old_k, _ in oldest_keys:
            _SEARCH_CACHE.pop(old_k, None)
    _SEARCH_CACHE[cache_key] = (time.monotonic(), expanded, items)


async def _bg_expand_youtube_cache(
    clean_q: str,
    *,
    exclude_shorts: bool,
    limit: int,
    bin_dir: Path | None,
    seed_results: list[YouTubeSearchResult],
) -> None:
    cache_key = (clean_q.lower(), bool(exclude_shorts))
    try:
        extra = await _ytdlp_search_fallback(
            clean_q,
            limit=limit,
            exclude_shorts=exclude_shorts,
            bin_dir=bin_dir,
        )
        merged = _merge_youtube_results(seed_results, extra, limit=limit)
        if merged:
            _store_cache(cache_key, True, merged)
    except Exception as exc:
        logger.warning("Expansión en segundo plano de YouTube falló (%s): %s", clean_q, exc)
    finally:
        _BG_EXPAND_TASKS.pop(cache_key, None)


async def search_youtube(
    query: str,
    *,
    exclude_shorts: bool = True,
    limit: int = _DEFAULT_SEARCH_LIMIT,
    bin_dir: Path | None = None,
    prefer_fast: bool = False,
) -> list[YouTubeSearchResult]:
    """Busca videos en YouTube combinando HTML rápido y expansión yt-dlp hasta limit."""
    clean_q = " ".join(str(query or "").split()).strip()
    if len(clean_q) < 2:
        return []

    target_limit = max(1, int(limit or _DEFAULT_SEARCH_LIMIT))
    now = time.monotonic()
    cache_key = (clean_q.lower(), bool(exclude_shorts))
    cached = _SEARCH_CACHE.get(cache_key)
    cached_seed: list[YouTubeSearchResult] = []
    if cached is not None:
        ts, was_expanded, cached_items = cached
        if (now - ts) <= _CACHE_TTL_SEC:
            if was_expanded or prefer_fast or len(cached_items) >= target_limit:
                return cached_items[:target_limit]
            cached_seed = list(cached_items)
        else:
            _SEARCH_CACHE.pop(cache_key, None)

    results: list[YouTubeSearchResult] = cached_seed
    if not results:
        try:
            html_text = await asyncio.wait_for(
                _fetch_youtube_search_html(clean_q, exclude_shorts=exclude_shorts),
                timeout=10.0,
            )
            if html_text:
                results = parse_youtube_search_html(
                    html_text,
                    exclude_shorts=exclude_shorts,
                    limit=target_limit,
                )
        except Exception as exc:
            logger.warning("Búsqueda HTML en YouTube falló (%s); usando respaldo yt-dlp.", exc)

    if not results:
        results = await _ytdlp_search_fallback(
            clean_q,
            limit=target_limit,
            exclude_shorts=exclude_shorts,
            bin_dir=bin_dir,
        )
        _store_cache(cache_key, True, results)
        return results[:target_limit]

    if len(results) < target_limit:
        if prefer_fast:
            _store_cache(cache_key, False, results)
            if cache_key not in _BG_EXPAND_TASKS:
                _BG_EXPAND_TASKS[cache_key] = asyncio.create_task(
                    _bg_expand_youtube_cache(
                        clean_q,
                        exclude_shorts=exclude_shorts,
                        limit=target_limit,
                        bin_dir=bin_dir,
                        seed_results=list(results),
                    )
                )
            return results[:target_limit]

        extra = await _ytdlp_search_fallback(
            clean_q,
            limit=target_limit,
            exclude_shorts=exclude_shorts,
            bin_dir=bin_dir,
        )
        results = _merge_youtube_results(results, extra, limit=target_limit)
        _store_cache(cache_key, True, results)
        return results[:target_limit]

    _store_cache(cache_key, True, results)
    return results[:target_limit]

