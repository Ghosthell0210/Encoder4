"""Cliente ligero para obtener ficha completa (portada, título, año, rating y sinopsis) desde IMDb sin API key."""

from __future__ import annotations

from dataclasses import dataclass, field
import html as html_lib
import json
import logging
import re
import time
import unicodedata
from typing import Any
from urllib.parse import quote

import aiohttp

from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.imdb_meta")

IMDB_SUGGEST_BASE = "https://sg.media-imdb.com/suggests"
IMDB_TITLE_ES_BASE = "https://www.imdb.com/es-es/title"
IMDB_TITLE_BASE = "https://www.imdb.com/title"

_IMDB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CACHE_TTL_SEC = 3600.0
_CACHE_NEG_TTL_SEC = 600.0
_MAX_CACHE_ENTRIES = 128
_IMDB_CACHE: dict[str, tuple[float, float, ImdbMetadata | None]] = {}

_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*descargar\s+", re.IGNORECASE),
    re.compile(r"\s+por\s+mega\s+y\s+mediafire.*$", re.IGNORECASE),
    re.compile(r"\b(?:2160p|1080p|720p|480p|360p|4k|uhd|fhd|hd|hdr|web-?dl|webrip|bdrip|brrip|dvdrip|hdtv|cam|hdcam|ts)\b", re.IGNORECASE),
    re.compile(r"\b(?:mkv|mp4|avi|x264|x265|hevc|h\.?264|h\.?265|aac|ac3|eac3|dts|10bit|8bit)\b", re.IGNORECASE),
    re.compile(r"\b(?:espanol|español|latino|castellano|dual|triall|trial|subtitulad[oa]|vose|v\.o\.s\.e|ingles|inglés|japones|japonés|audio|sub)\b", re.IGNORECASE),
    re.compile(r"\b(?:temporada|season)\s*\d+\b", re.IGNORECASE),
    re.compile(r"\b(?:s\d{1,2}\s*e\d{1,3}|t\d{1,2}\s*e\d{1,3}|\d{1,2}x\d{1,3}|cap(?:itulo|ítulo)?\s*\d+|ep(?:isodio)?\s*\d+)\b", re.IGNORECASE),
)

_ALLOWED_IMDB_TYPES: frozenset[str] = frozenset(
    {"movie", "tvseries", "tvminiseries", "tvmovie", "tvspecial", "video", "tvepisode"}
)

_SEARCH_STOPWORDS: frozenset[str] = frozenset(
    {
        "de", "la", "el", "en", "un", "una", "unos", "unas", "los", "las", "del", "al", "por", "con", "sin",
        "para", "sobre", "entre", "mi", "tu", "su", "es", "no", "si", "se", "le", "lo", "ya", "mas",
        "the", "of", "in", "on", "at", "to", "for", "and", "or", "is", "an", "as", "by", "my", "no", "it",
    }
)


@dataclass(slots=True)
class ImdbMetadata:
    """Metadatos públicos de una película, serie o anime obtenidos desde IMDb."""

    imdb_id: str
    title: str
    year: str = ""
    poster_url: str = ""
    overview: str = ""
    rating: str = ""
    genres: list[str] = field(default_factory=list)
    media_type: str = ""


def clear_imdb_cache() -> None:
    _IMDB_CACHE.clear()


def _prune_cache() -> None:
    now = time.monotonic()
    expired = [k for k, (ts, ttl, _) in _IMDB_CACHE.items() if (now - ts) >= ttl]
    for k in expired:
        _IMDB_CACHE.pop(k, None)
    if len(_IMDB_CACHE) > _MAX_CACHE_ENTRIES:
        overflow = len(_IMDB_CACHE) - _MAX_CACHE_ENTRIES
        for k in list(_IMDB_CACHE.keys())[:overflow]:
            _IMDB_CACHE.pop(k, None)


def _norm_text(raw: str) -> str:
    norm = unicodedata.normalize("NFD", raw or "")
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    cleaned = re.sub(r"[^a-z0-9\s]", " ", stripped.lower())
    return " ".join(cleaned.split())


def significant_query_tokens(raw_text: str) -> list[str]:
    """Extrae palabras significativas ignorando stopwords cortas en español e inglés."""
    norm = _norm_text(raw_text)
    toks = [t for t in norm.split() if len(t) >= 2 and t not in _SEARCH_STOPWORDS]
    if not toks:
        toks = [t for t in norm.split() if len(t) >= 2]
    return toks


def clean_lookup_title(raw_title: str, explicit_year: str = "") -> tuple[str, str]:
    """Limpia etiquetas técnicas (calidad, idioma, formato, episodio) para consultar IMDb."""
    txt = html_lib.unescape(str(raw_title or "")).strip()
    if not txt:
        return "", str(explicit_year or "").strip()

    txt = re.sub(r"\.(?:mkv|mp4|avi|webm|mov|m4v)$", "", txt, flags=re.IGNORECASE)
    txt = txt.replace("_", " ").replace(".", " ")

    year = ""
    if explicit_year:
        m_ey = re.search(r"\b((?:19|20)\d{2})\b", str(explicit_year))
        if m_ey:
            year = m_ey.group(1)
    if not year:
        m_yr = re.search(r"[\(\[\s]((?:19|20)\d{2})[\)\]\s]?", txt)
        if m_yr:
            year = m_yr.group(1)

    txt = re.sub(r"\s*[\(\[](?:19|20)\d{2}[\)\]]\s*", " ", txt)
    txt = re.sub(r"\[[^\]]*\]", " ", txt)
    txt = re.sub(r"\([^\)]*(?:latino|castellano|dual|1080|720|4k|mkv|mp4|sub|completa)[^\)]*\)", " ", txt, flags=re.IGNORECASE)
    for pat in _NOISE_PATTERNS:
        txt = pat.sub(" ", txt)
    txt = re.sub(r"\s*[-–|·:]+\s*$", "", txt)
    txt = re.sub(r"^\s*[-–|·:]+\s*", "", txt)
    txt = re.sub(r"\s*[-–|]\s*(?:19|20)\d{2}\s*$", "", txt)
    txt = " ".join(txt.split()).strip(" -–|·:,.")
    if year and re.search(rf"\b{re.escape(year)}\s*$", txt) and len(txt.split()) > 1:
        txt = re.sub(rf"\s+\b{re.escape(year)}\s*$", "", txt).strip()
    return txt, year


def normalize_imdb_poster_url(url: str, max_width: int = 800) -> str:
    """Ajusta URLs de m.media-amazon.com para obtener una carátula nítida y ligera."""
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return ""
    if "media-amazon.com" in clean.lower():
        width = max(300, min(int(max_width or 800), 1200))
        if re.search(r"\._V1_[^/]*\.jpg$", clean, re.IGNORECASE):
            return re.sub(r"\._V1_[^/]*\.jpg$", f"._V1_QL80_UX{width}_.jpg", clean, flags=re.IGNORECASE)
    return clean


def parse_imdb_jsonp(raw_text: str) -> dict[str, Any]:
    """Decodifica la respuesta JSONP de sg.media-imdb.com/suggests/..."""
    txt = (raw_text or "").strip()
    if not txt:
        return {}
    if txt.startswith("{"):
        try:
            obj = json.loads(txt)
            return obj if isinstance(obj, dict) else {}
        except json.JSONDecodeError:
            return {}
    m = re.match(r"^[a-zA-Z0-9_$-]+\((.*)\)\s*;?\s*$", txt, re.S)
    if not m:
        return {}
    try:
        obj = json.loads(m.group(1))
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError as exc:
        logger.warning("Respuesta JSONP de IMDb inválida: %s", exc)
        return {}


def parse_imdb_jsonld_html(html_text: str) -> dict[str, Any]:
    """Extrae metadatos estructurados application/ld+json de una página de título IMDb."""
    raw = html_text or ""
    if not raw:
        return {}
    for m in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        raw,
        re.IGNORECASE | re.DOTALL,
    ):
        blob = (m.group(1) or "").strip()
        if not blob:
            continue
        try:
            data = json.loads(blob)
        except json.JSONDecodeError:
            continue
        candidates = data if isinstance(data, list) else [data]
        for node in candidates:
            if not isinstance(node, dict):
                continue
            raw_type = str(node.get("@type") or "").strip().lower()
            if raw_type not in _ALLOWED_IMDB_TYPES:
                continue
            title = html_lib.unescape(str(node.get("name") or "")).strip()
            alt_title = html_lib.unescape(str(node.get("alternateName") or "")).strip()
            desc = html_lib.unescape(str(node.get("description") or "")).strip()
            img_raw = node.get("image")
            poster = ""
            if isinstance(img_raw, str):
                poster = img_raw.strip()
            elif isinstance(img_raw, dict):
                poster = str(img_raw.get("url") or "").strip()
            elif isinstance(img_raw, list) and img_raw:
                first_img = img_raw[0]
                poster = first_img.strip() if isinstance(first_img, str) else str((first_img or {}).get("url") or "").strip()

            rating = ""
            agg = node.get("aggregateRating")
            if isinstance(agg, dict) and agg.get("ratingValue") not in (None, ""):
                try:
                    rv = float(agg["ratingValue"])
                    if rv > 0:
                        rating = f"{rv:.1f}"
                except (TypeError, ValueError):
                    rating = str(agg.get("ratingValue") or "").strip()

            genres_raw = node.get("genre")
            genres: list[str] = []
            if isinstance(genres_raw, str) and genres_raw.strip():
                genres = [genres_raw.strip()]
            elif isinstance(genres_raw, list):
                genres = [str(g).strip() for g in genres_raw if str(g).strip()][:5]

            year = ""
            pub = str(node.get("datePublished") or "").strip()
            m_yr = re.match(r"^((?:19|20)\d{2})", pub)
            if m_yr:
                year = m_yr.group(1)

            return {
                "title": alt_title or title,
                "original_title": title,
                "overview": desc,
                "poster_url": normalize_imdb_poster_url(poster),
                "rating": rating,
                "genres": genres,
                "year": year,
                "media_type": str(node.get("@type") or "").strip(),
            }
    return {}


def score_imdb_suggestion(
    entry: dict[str, Any],
    target_title: str,
    target_year: str = "",
    *,
    prefer_series: bool = False,
) -> int:
    """Puntúa una sugerencia de IMDb descartando personas (solo IDs tt...)."""
    if not isinstance(entry, dict):
        return -1
    imdb_id = str(entry.get("id") or "").strip().lower()
    if not re.match(r"^tt\d{5,}$", imdb_id):
        return -1
    cand_title = str(entry.get("l") or "").strip()
    if not cand_title:
        return -1

    q_norm = _norm_text(target_title)
    c_norm = _norm_text(cand_title)
    q_toks = significant_query_tokens(target_title)
    if not q_norm or not c_norm:
        return -1

    score = 0
    if c_norm == q_norm:
        score += 100
    elif q_norm in c_norm or c_norm in q_norm:
        score += 55

    if q_toks:
        hits = sum(1 for tok in q_toks if tok in c_norm)
        if hits == 0 and c_norm != q_norm:
            return -1
        score += hits * 18
        if hits == len(q_toks):
            score += 35

    cand_year = str(entry.get("y") or "").strip()
    if target_year and cand_year.isdigit():
        diff = abs(int(cand_year) - int(target_year))
        if diff == 0:
            score += 40
        elif diff == 1:
            score += 20
        elif diff >= 5:
            score -= 20

    qid = str(entry.get("qid") or entry.get("q") or "").strip().lower()
    is_tv = "tv" in qid or "series" in qid
    if prefer_series and is_tv:
        score += 15
    elif not prefer_series and ("movie" in qid or "feature" in qid):
        score += 12

    img_arr = entry.get("i")
    if isinstance(img_arr, list) and img_arr and str(img_arr[0]).startswith(("http://", "https://")):
        score += 8
    return score


async def _http_get_text(
    url: str,
    *,
    headers: dict[str, str],
    session: aiohttp.ClientSession | None = None,
    timeout_sec: float = 10.0,
) -> str:
    safe_u = _validate_external_url(url)
    timeout = aiohttp.ClientTimeout(total=timeout_sec, sock_read=min(timeout_sec, 7.0))
    if session is not None and not getattr(session, "closed", False):
        async with session.get(safe_u, headers=headers, allow_redirects=True, timeout=timeout) as resp:
            if resp.status >= 400:
                logger.warning("IMDb devolvió HTTP %s para %s", resp.status, safe_u[:90])
                return ""
            return await resp.text(encoding="utf-8", errors="replace")

    async with aiohttp.ClientSession(timeout=timeout) as tmp_sess:
        async with tmp_sess.get(safe_u, headers=headers, allow_redirects=True) as resp:
            if resp.status >= 400:
                logger.warning("IMDb devolvió HTTP %s para %s", resp.status, safe_u[:90])
                return ""
            return await resp.text(encoding="utf-8", errors="replace")


async def fetch_imdb_metadata(
    title: str,
    *,
    year: str = "",
    is_series: bool = False,
    session: aiohttp.ClientSession | None = None,
) -> ImdbMetadata | None:
    """Obtiene ficha completa (portada, título, año, rating y sinopsis) desde IMDb sin API key."""
    clean_title, eff_year = clean_lookup_title(title, explicit_year=year)
    if len(clean_title) < 2:
        return None

    _prune_cache()
    cache_key = f"{_norm_text(clean_title)}|{eff_year}|{'tv' if is_series else 'mv'}"
    cached = _IMDB_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) < cached[1]:
        return cached[2]

    slug_q = re.sub(r"[^a-z0-9]+", "_", _norm_text(clean_title)).strip("_")
    if not slug_q:
        return None
    first_ch = slug_q[0] if slug_q[0].isalnum() else "_"
    suggest_url = f"{IMDB_SUGGEST_BASE}/{first_ch}/{quote(slug_q[:60], safe='_')}.json"
    base_headers = {"User-Agent": _IMDB_UA, "Accept": "application/json,text/html;q=0.9,*/*;q=0.8"}

    try:
        jsonp_txt = await _http_get_text(suggest_url, headers=base_headers, session=session, timeout_sec=8.0)
    except Exception as exc:
        logger.warning("Error consultando sugerencias IMDb (%s): %s", clean_title[:50], exc)
        return None

    payload = parse_imdb_jsonp(jsonp_txt)
    entries = payload.get("d") if isinstance(payload, dict) else None
    if not isinstance(entries, list) or not entries:
        _IMDB_CACHE[cache_key] = (time.monotonic(), _CACHE_NEG_TTL_SEC, None)
        return None

    best_entry: dict[str, Any] | None = None
    best_score = -1
    for raw_item in entries:
        sc = score_imdb_suggestion(raw_item, clean_title, eff_year, prefer_series=is_series)
        if sc > best_score:
            best_score = sc
            best_entry = raw_item

    if best_entry is None or best_score < 28:
        _IMDB_CACHE[cache_key] = (time.monotonic(), _CACHE_NEG_TTL_SEC, None)
        return None

    imdb_id = str(best_entry.get("id") or "").strip()
    img_arr = best_entry.get("i")
    suggest_poster = (
        normalize_imdb_poster_url(str(img_arr[0]))
        if isinstance(img_arr, list) and img_arr and str(img_arr[0]).startswith(("http://", "https://"))
        else ""
    )
    meta = ImdbMetadata(
        imdb_id=imdb_id,
        title=str(best_entry.get("l") or clean_title).strip(),
        year=str(best_entry.get("y") or eff_year or "").strip(),
        poster_url=suggest_poster,
        media_type=str(best_entry.get("qid") or best_entry.get("q") or "").strip(),
    )

    # Paso 2: obtener sinopsis, calificación y portada oficial desde JSON-LD (priorizando español)
    page_headers = {
        "User-Agent": _IMDB_UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.7",
    }
    for detail_url in (f"{IMDB_TITLE_ES_BASE}/{imdb_id}/", f"{IMDB_TITLE_BASE}/{imdb_id}/"):
        try:
            html_txt = await _http_get_text(detail_url, headers=page_headers, session=session, timeout_sec=10.0)
        except Exception as exc:
            logger.warning("Error obteniendo ficha IMDb (%s): %s", detail_url, exc)
            continue
        parsed = parse_imdb_jsonld_html(html_txt)
        if not parsed:
            continue
        if parsed.get("overview"):
            meta.overview = parsed["overview"]
        if parsed.get("poster_url"):
            meta.poster_url = parsed["poster_url"]
        if parsed.get("rating"):
            meta.rating = parsed["rating"]
        if parsed.get("genres"):
            meta.genres = list(parsed["genres"])
        if parsed.get("year") and not meta.year:
            meta.year = parsed["year"]
        if parsed.get("title"):
            meta.title = parsed["title"]
        if parsed.get("media_type"):
            meta.media_type = parsed["media_type"]
        if meta.overview:
            break

    _IMDB_CACHE[cache_key] = (time.monotonic(), _CACHE_TTL_SEC, meta)
    return meta
