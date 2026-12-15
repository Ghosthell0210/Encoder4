"""SiteHandler modular para Mega-MKV (búsqueda y consulta de opciones)."""

from __future__ import annotations

from pathlib import Path

from core.mega_mkv import (
    MegaMkvSearchResult,
    fetch_mega_mkv_post,
    is_mega_mkv_url,
    rank_mega_mkv_sources,
    search_mega_mkv,
)
from sites.base import SiteHandler, SiteOption


class MegaMkvHandler(SiteHandler):
    """Expone Mega-MKV dentro del registro unificado `sites/`."""

    name = "mega_mkv"
    supports_search = True
    handles_download = False

    def matches(self, url: str) -> bool:
        return is_mega_mkv_url(url)

    async def search(self, query: str, limit: int = 12) -> list[MegaMkvSearchResult]:
        return await search_mega_mkv(query, limit=limit)

    async def get_options(
        self,
        url: str,
        bin_dir: Path | None = None,
    ) -> list[SiteOption]:
        post = await fetch_mega_mkv_post(url)
        if post is None:
            return []
        embeds, host_urls, _ = rank_mega_mkv_sources(post)
        dl_by_url = {dl.url.strip(): dl for dl in post.downloads if dl.url.strip()}
        options: list[SiteOption] = []
        for hu in host_urls:
            dl = dl_by_url.get(hu.strip())
            h = int(dl.height if dl and dl.height > 0 else 1080)
            options.append(
                SiteOption(
                    url=hu,
                    height=h,
                    label=(dl.provider or "Host directo").title() if dl else "Host directo",
                    is_direct_file=True,
                    title=post.title,
                    duration=float(post.runtime_min * 60) if post.runtime_min > 0 else 0.0,
                )
            )
        for eu in embeds:
            options.append(
                SiteOption(
                    url=eu,
                    height=1080,
                    label="Embed",
                    is_direct_file=False,
                    title=post.title,
                    duration=float(post.runtime_min * 60) if post.runtime_min > 0 else 0.0,
                )
            )
        return options
