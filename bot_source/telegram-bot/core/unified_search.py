"""Buscador unificado multi-sitio (CompucaliTV + AnimeYT + 3 webs de Donghua) con ranking y deduplicación."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import unicodedata

from core.animeflv import AnimeFLVSearchResult, search_animeflv
from core.animeyt import AnimeYTSearchResult, search_animeyt
from core.compucalitv import CompucaliSearchResult, search_compucalitv
from core.gatonplayseries import GatonplaySearchResult, search_gatonplay
from core.donghua_search import DonghuaSearchResult, search_donghuas
from core.imdb_meta import significant_query_tokens
from core.lacartoons import LaCartoonsSearchResult, search_lacartoons
from core.mega_mkv import MegaMkvSearchResult, search_mega_mkv
from core.olympus_manga import search_olympus
from core.submanhwa import SubmanhwaSearchResult, search_submanhwa

logger = logging.getLogger("hydrocompress.unified_search")

DONGHUA_SITES: frozenset[str] = frozenset({"seriesdonghua", "donghualife", "xiansear"})

_SITE_BADGES: dict[str, str] = {
    "compucalitv": "🎬",
    "mega_mkv": "🎞️",
    "gatonplay": "🎬",
    "animeyt": "🌸",
    "animeflv": "🍥",
    "seriesdonghua": "🐉",
    "donghualife": "🐲",
    "xiansear": "⚔️",
    "lacartoons": "📺",
    "submanhwa": "📖",
    "olympus": "📚",
}

_SITE_LABELS: dict[str, str] = {
    "compucalitv": "CompucaliTV",
    "mega_mkv": "Mega-MKV",
    "gatonplay": "Gatonplay",
    "animeyt": "AnimeYT",
    "animeflv": "AnimeFLV",
    "seriesdonghua": "SeriesDonghua",
    "donghualife": "DonghuaLife",
    "xiansear": "Xiansear",
    "lacartoons": "LACartoons",
    "submanhwa": "SubManhwa",
    "olympus": "Olympus",
}

_SITE_ID_PREFIX: dict[str, str] = {
    "seriesdonghua": "sd",
    "donghualife": "dl",
    "xiansear": "xs",
}


@dataclass(slots=True)
class UnifiedSearchItem:
    source_site: str  # "compucalitv" | "animeyt" | "animeflv" | "seriesdonghua" | "donghualife" | "xiansear"
    item_id: str
    title: str
    url: str
    post_type: str = ""  # movies | tvshows | animes | pelicula | tv | donghua
    year: str = ""
    rating: str = ""
    runtime_min: int = 0
    overview: str = ""
    poster_url: str = ""

    @property
    def is_donghua(self) -> bool:
        return self.source_site in DONGHUA_SITES

    @property
    def site_badge(self) -> str:
        return _SITE_BADGES.get(self.source_site, "🎬")

    @property
    def site_label(self) -> str:
        return _SITE_LABELS.get(self.source_site, self.source_site or "Web")


def _norm_text(raw: str) -> str:
    norm = unicodedata.normalize("NFD", raw or "")
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return " ".join(stripped.lower().split())


def _relevance_score(query: str, title: str, source_site: str) -> int:
    q = _norm_text(query)
    t = _norm_text(title)
    if not q or not t:
        return 0
    score = 0
    if q in t:
        score += 60
    tokens = significant_query_tokens(query)
    if tokens:
        hits = sum(1 for tok in tokens if tok in t)
        score += hits * 15
        if hits == len(tokens):
            score += 40
    if source_site == "compucalitv":
        score += 1
    elif source_site == "mega_mkv" and ("latino" in t or "dual" in t):
        score += 1
    return score


async def search_unified(
    query: str,
    *,
    source: str = "all",
    limit: int = 0,
) -> list[UnifiedSearchItem]:
    """Busca en CompucaliTV, Mega-MKV, AnimeYT, AnimeFLV y las 3 webs de Donghua en paralelo."""
    clean_q = " ".join((query or "").split()).strip()
    if len(clean_q) < 2:
        return []

    max_results = int(limit or 0)
    want_ccv = source in {"all", "compucalitv"}
    want_mmkv = source in {"all", "mega_mkv"}
    want_gp = source in {"all", "gatonplay"}
    want_ayt = source in {"all", "animeyt"}
    want_afv = source in {"all", "animeflv"}
    want_dgh = source in {"all", "donghuas"} or source in DONGHUA_SITES
    want_lac = source in {"all", "lacartoons"}
    want_smh = source in {"all", "submanhwa"}
    want_oly = source in {"all", "olympus"}
    dgh_site = source if source in DONGHUA_SITES else "all"

    ccv_task = search_compucalitv(clean_q, limit=0) if want_ccv else asyncio.sleep(0, result=[])
    mmkv_task = search_mega_mkv(clean_q, limit=0) if want_mmkv else asyncio.sleep(0, result=[])
    gp_task = search_gatonplay(clean_q, limit=0) if want_gp else asyncio.sleep(0, result=[])
    ayt_task = search_animeyt(clean_q, limit=0) if want_ayt else asyncio.sleep(0, result=[])
    afv_task = search_animeflv(clean_q, limit=0) if want_afv else asyncio.sleep(0, result=[])
    dgh_task = (
        search_donghuas(clean_q, site=dgh_site, limit=0)
        if want_dgh
        else asyncio.sleep(0, result=[])
    )
    lac_task = search_lacartoons(clean_q, limit=0) if want_lac else asyncio.sleep(0, result=[])
    smh_task = search_submanhwa(clean_q, limit=0) if want_smh else asyncio.sleep(0, result=[])
    oly_task = search_olympus(clean_q, limit=0) if want_oly else asyncio.sleep(0, result=[])

    ccv_res, mmkv_res, gp_res, ayt_res, afv_res, dgh_res, lac_res, smh_res, oly_res = await asyncio.gather(
        ccv_task,
        mmkv_task,
        gp_task,
        ayt_task,
        afv_task,
        dgh_task,
        lac_task,
        smh_task,
        oly_task,
        return_exceptions=True,
    )

    ccv_items: list[UnifiedSearchItem] = []
    if isinstance(ccv_res, list):
        for r in ccv_res:
            if not isinstance(r, CompucaliSearchResult):
                continue
            ccv_items.append(
                UnifiedSearchItem(
                    source_site="compucalitv",
                    item_id=f"c_{r.post_id}",
                    title=r.title,
                    url=r.url,
                    post_type=r.post_type,
                    year=r.year,
                    rating=r.rating,
                    runtime_min=r.runtime_min,
                    overview=r.overview,
                    poster_url=r.poster_url,
                )
            )
    elif isinstance(ccv_res, Exception):
        logger.debug("Error buscando en CompucaliTV (%s): %s", clean_q, ccv_res)

    mmkv_items: list[UnifiedSearchItem] = []
    if isinstance(mmkv_res, list):
        for r in mmkv_res:
            if not isinstance(r, MegaMkvSearchResult):
                continue
            mmkv_items.append(
                UnifiedSearchItem(
                    source_site="mega_mkv",
                    item_id=f"mm_{r.post_id}",
                    title=r.title,
                    url=r.url,
                    post_type=r.post_type or "movies",
                    year=r.year,
                    rating=r.rating,
                    runtime_min=r.runtime_min,
                    overview=r.overview,
                    poster_url=r.poster_url,
                )
            )
    elif isinstance(mmkv_res, Exception):
        logger.debug("Error buscando en Mega-MKV (%s): %s", clean_q, mmkv_res)

    gp_items: list[UnifiedSearchItem] = []
    if isinstance(gp_res, list):
        for r in gp_res:
            if not isinstance(r, GatonplaySearchResult):
                continue
            gp_items.append(
                UnifiedSearchItem(
                    source_site="gatonplay",
                    item_id=f"gp_{r.post_id}",
                    title=r.title,
                    url=r.url,
                    post_type=r.post_type or "movies",
                    year=r.year,
                    rating=r.rating,
                    overview=r.overview,
                    poster_url=r.poster_url,
                )
            )
    elif isinstance(gp_res, Exception):
        logger.warning("Error buscando en Gatonplayseries (%s): %s", clean_q, gp_res)

    ayt_items: list[UnifiedSearchItem] = []
    if isinstance(ayt_res, list):
        for r in ayt_res:
            if not isinstance(r, AnimeYTSearchResult):
                continue
            ayt_items.append(
                UnifiedSearchItem(
                    source_site="animeyt",
                    item_id=f"a_{r.post_id}",
                    title=r.title,
                    url=r.url,
                    post_type=r.post_type or "animes",
                    year=r.year,
                    rating=r.rating,
                    overview=r.overview,
                    poster_url=r.poster_url,
                )
            )
    elif isinstance(ayt_res, Exception):
        logger.debug("Error buscando en AnimeYT (%s): %s", clean_q, ayt_res)

    afv_items: list[UnifiedSearchItem] = []
    if isinstance(afv_res, list):
        for r in afv_res:
            if not isinstance(r, AnimeFLVSearchResult):
                continue
            afv_items.append(
                UnifiedSearchItem(
                    source_site="animeflv",
                    item_id=f"af_{r.post_id}",
                    title=r.title,
                    url=r.url,
                    post_type=r.post_type or "animes",
                    year=r.year,
                    rating=r.rating,
                    overview=r.overview,
                    poster_url=r.poster_url,
                )
            )
    elif isinstance(afv_res, Exception):
        logger.debug("Error buscando en AnimeFLV (%s): %s", clean_q, afv_res)

    dgh_buckets: dict[str, list[UnifiedSearchItem]] = {
        "seriesdonghua": [],
        "donghualife": [],
        "xiansear": [],
    }
    if isinstance(dgh_res, list):
        for r in dgh_res:
            if not isinstance(r, DonghuaSearchResult):
                continue
            pref = _SITE_ID_PREFIX.get(r.source_site, "dg")
            item = UnifiedSearchItem(
                source_site=r.source_site,
                item_id=f"{pref}_{r.post_id}",
                title=r.title,
                url=r.url,
                post_type=r.post_type or "donghua",
                year=r.year,
                overview=r.status,
                poster_url=r.poster_url,
            )
            dgh_buckets.setdefault(r.source_site, []).append(item)
    elif isinstance(dgh_res, Exception):
        logger.debug("Error buscando en donghuas (%s): %s", clean_q, dgh_res)

    smh_items: list[UnifiedSearchItem] = []
    if isinstance(smh_res, list):
        for idx_sm, r in enumerate(smh_res, start=1):
            if not isinstance(r, SubmanhwaSearchResult):
                continue
            ov_txt = f"Último: {r.latest_chapter}" if r.latest_chapter else r.status
            smh_items.append(
                UnifiedSearchItem(
                    source_site="submanhwa",
                    item_id=f"sm_{idx_sm}",
                    title=r.title,
                    url=r.url,
                    post_type="manga",
                    rating=r.rating,
                    overview=ov_txt,
                    poster_url=r.poster_url,
                )
            )
    elif isinstance(smh_res, Exception):
        logger.debug("Error buscando en SubManhwa (%s): %s", clean_q, smh_res)

    oly_items: list[UnifiedSearchItem] = []
    if isinstance(oly_res, list):
        for idx_oly, r in enumerate(oly_res, start=1):
            if not isinstance(r, SubmanhwaSearchResult):
                continue
            ov_txt = f"Último: {r.latest_chapter}" if r.latest_chapter else r.status
            oly_items.append(
                UnifiedSearchItem(
                    source_site="olympus",
                    item_id=f"oly_{idx_oly}",
                    title=r.title,
                    url=r.url,
                    post_type="manga",
                    rating=r.rating,
                    overview=ov_txt,
                    poster_url=r.poster_url,
                )
            )
    elif isinstance(oly_res, Exception):
        logger.debug("Error buscando en Olympus (%s): %s", clean_q, oly_res)

    lac_items: list[UnifiedSearchItem] = []
    if isinstance(lac_res, list):
        for r in lac_res:
            if not isinstance(r, LaCartoonsSearchResult):
                continue
            lac_items.append(
                UnifiedSearchItem(
                    source_site="lacartoons",
                    item_id=f"lac_{r.series_id}",
                    title=r.title,
                    url=r.url,
                    post_type="tv",
                    overview=r.network,
                    poster_url=r.poster_url,
                )
            )
    elif isinstance(lac_res, Exception):
        logger.debug("Error buscando en LACartoons (%s): %s", clean_q, lac_res)

    # Intercalar por relevancia y diversidad de fuente para que todos los catálogos brillen arriba
    all_buckets: list[list[UnifiedSearchItem]] = [
        ccv_items,
        mmkv_items,
        gp_items,
        ayt_items,
        afv_items,
        lac_items,
        dgh_buckets["seriesdonghua"],
        dgh_buckets["donghualife"],
        dgh_buckets["xiansear"],
        smh_items,
        oly_items,
    ]
    for bucket in all_buckets:
        bucket.sort(key=lambda it: _relevance_score(clean_q, it.title, it.source_site), reverse=True)

    merged: list[UnifiedSearchItem] = []
    seen_urls: set[str] = set()
    max_len = max((len(b) for b in all_buckets), default=0)
    for i in range(max_len):
        for bucket in all_buckets:
            if i < len(bucket):
                cand = bucket[i]
                norm_u = cand.url.rstrip("/").lower()
                if norm_u not in seen_urls:
                    seen_urls.add(norm_u)
                    merged.append(cand)

    merged.sort(key=lambda it: _relevance_score(clean_q, it.title, it.source_site), reverse=True)
    return merged[:max_results] if max_results > 0 else merged
