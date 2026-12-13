"""SiteHandler modular para AnimeFLV (búsqueda y consulta de opciones)."""

from __future__ import annotations

from pathlib import Path

from core.animeflv import (
    AnimeFLVSearchResult,
    fetch_animeflv_post,
    is_animeflv_url,
    rank_animeflv_sources,
    search_animeflv,
)
from sites.base import SiteHandler, SiteOption


class AnimeFLVHandler(SiteHandler):
    """Expone AnimeFLV dentro del registro unificado `sites/`."""

    name = "animeflv"
    supports_search = True
    handles_download = False

    def matches(self, url: str) -> bool:
        return is_animeflv_url(url)

    async def search(self, query: str, limit: int = 12) -> list[AnimeFLVSearchResult]:
        return await search_animeflv(query, limit=limit)

    async def get_options(
        self,
        url: str,
        bin_dir: Path | None = None,
    ) -> list[SiteOption]:
        post = await fetch_animeflv_post(url)
        if post is None:
            return []
        embeds, host_urls, _ = rank_animeflv_sources(post)
        dl_by_url = {dl.url: dl for dl in post.downloads}
        ps_by_url = {ps.url: ps for ps in post.player_sources}
        options: list[SiteOption] = []
        for hu in host_urls:
            dl = dl_by_url.get(hu)
            h = dl.height if dl and dl.height > 0 else 720
            q_lbl = dl.quality if dl and dl.quality else f"{h}p"
            a_tag = f" · {dl.audio_lang.upper()}" if dl and dl.audio_lang else ""
            options.append(
                SiteOption(
                    url=hu,
                    height=h,
                    label=f"{(dl.provider if dl and dl.provider else 'Host').title()} ({q_lbl}{a_tag})",
                    is_direct_file=True,
                    title=post.title,
                )
            )
        for eu in embeds:
            ps = ps_by_url.get(eu)
            h = ps.height if ps and ps.height > 0 else 720
            lbl = ps.label if ps and ps.label else "Embed"
            a_tag = f" ({ps.audio_lang.upper()})" if ps and ps.audio_lang else ""
            is_dir = bool(ps and getattr(ps, "is_direct", False))
            options.append(
                SiteOption(
                    url=eu,
                    height=h,
                    label=f"{lbl}{a_tag}",
                    is_direct_file=is_dir,
                    title=post.title,
                )
            )
        return options
