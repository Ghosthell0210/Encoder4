"""SiteHandler modular para Gatonplayseries (búsqueda y consulta de opciones)."""

from __future__ import annotations

from pathlib import Path

from core.compucalitv import format_compucali_provider_label
from core.gatonplayseries import (
    GatonplaySearchResult,
    fetch_gatonplay_post,
    is_gatonplay_paste_url,
    is_gatonplay_url,
    rank_gatonplay_sources,
    search_gatonplay,
)
from sites.base import SiteHandler, SiteOption


class GatonplayseriesHandler(SiteHandler):
    """Expone Gatonplayseries dentro del registro unificado `sites/`."""

    name = "gatonplay"
    supports_search = True
    handles_download = False

    def matches(self, url: str) -> bool:
        return is_gatonplay_url(url) or is_gatonplay_paste_url(url)

    async def search(self, query: str, limit: int = 12) -> list[GatonplaySearchResult]:
        return await search_gatonplay(query, limit=limit)

    async def get_options(
        self,
        url: str,
        bin_dir: Path | None = None,
    ) -> list[SiteOption]:
        _ = bin_dir
        post = await fetch_gatonplay_post(url)
        if post is None:
            return []
        shorteners, direct_urls, _ = rank_gatonplay_sources(post)
        options: list[SiteOption] = []
        for du in direct_urls:
            lbl = format_compucali_provider_label("", du)
            options.append(
                SiteOption(
                    url=du,
                    height=1080,
                    label=lbl,
                    is_direct_file=True,
                    title=post.title,
                    duration=float(post.runtime_min * 60) if post.runtime_min > 0 else 0.0,
                )
            )
        for su in shorteners:
            lbl = format_compucali_provider_label("", su)
            options.append(
                SiteOption(
                    url=su,
                    height=1080,
                    label=f"Enlaces públicos ({lbl})",
                    is_direct_file=False,
                    title=post.title,
                    duration=float(post.runtime_min * 60) if post.runtime_min > 0 else 0.0,
                )
            )
        return options
