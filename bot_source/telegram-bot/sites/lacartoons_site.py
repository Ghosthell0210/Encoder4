"""Handler de sitio para LACartoons (series y capítulos animados en español latino)."""

from __future__ import annotations

import logging
from pathlib import Path

from core.lacartoons import (
    LaCartoonsSearchResult,
    fetch_lacartoons_episode,
    is_lacartoons_episode_url,
    search_lacartoons,
)
from sites.base import SiteHandler, SiteOption

logger = logging.getLogger("hydrocompress.sites.lacartoons")


class LaCartoonsHandler(SiteHandler):
    """Expone búsqueda y descarga de episodios de lacartoons.com dentro de `sites/`."""

    name = "lacartoons"
    supports_search = True
    handles_download = True

    def matches(self, url: str) -> bool:
        # Solo maneja URLs de capítulo (/serie/capitulo/...); la ficha /serie/<id> usa el selector de temporadas.
        return is_lacartoons_episode_url(url)

    async def search(self, query: str, limit: int = 12) -> list[LaCartoonsSearchResult]:
        return await search_lacartoons(query, limit=limit)

    async def get_options(self, url: str, bin_dir: Path | None = None) -> list[SiteOption]:
        del bin_dir
        ep_data = await fetch_lacartoons_episode(url)
        if ep_data is None or not ep_data.embeds:
            return []

        title_parts = [ep_data.series_title]
        if ep_data.episode_title and ep_data.episode_title.lower() not in ep_data.series_title.lower():
            title_parts.append(ep_data.episode_title)
        full_title = " - ".join(p for p in title_parts if p).strip() or "LACartoons"

        options: list[SiteOption] = []
        for emb in ep_data.embeds:
            options.append(
                SiteOption(
                    url=emb.url,
                    height=720,
                    headers={"Referer": url},
                    label=f"📺 {emb.provider}",
                    format_id=emb.url,
                    is_direct_file=False,
                    title=full_title,
                    filename="",
                )
            )
        return options
