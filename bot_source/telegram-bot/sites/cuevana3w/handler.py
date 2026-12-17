"""SiteHandler modular para Cuevana3w (búsqueda y consulta de opciones)."""

from __future__ import annotations

from pathlib import Path

from core.cuevana3w import (
    CuevanaSearchResult,
    fetch_cuevana3w_post,
    is_cuevana3w_url,
    rank_cuevana3w_sources,
    search_cuevana3w,
)
from sites.base import SiteHandler, SiteOption


class Cuevana3wHandler(SiteHandler):
    """Expone Cuevana3w dentro del registro unificado `sites/`."""

    name = "cuevana3w"
    supports_search = True
    handles_download = False

    def matches(self, url: str) -> bool:
        return is_cuevana3w_url(url)

    async def search(self, query: str, limit: int = 12) -> list[CuevanaSearchResult]:
        return await search_cuevana3w(query, limit=limit)

    async def get_options(
        self,
        url: str,
        bin_dir: Path | None = None,
    ) -> list[SiteOption]:
        post = await fetch_cuevana3w_post(url)
        if post is None:
            return []
        embeds, host_urls, _ = rank_cuevana3w_sources(post)
        ps_by_url = {ps.url: ps for ps in post.player_sources}
        options: list[SiteOption] = []
        for hu in host_urls:
            ps = ps_by_url.get(hu)
            h = ps.height if ps and ps.height > 0 else 1080
            lbl = ps.server if ps and ps.server else "Host directo"
            a_tag = f" · {ps.audio_label}" if ps and ps.audio_label else ""
            options.append(
                SiteOption(
                    url=hu,
                    height=h,
                    label=f"{lbl}{a_tag}",
                    is_direct_file=True,
                    title=post.title,
                    duration=float(post.runtime_min * 60) if post.runtime_min > 0 else 0.0,
                )
            )
        for eu in embeds:
            ps = ps_by_url.get(eu)
            h = ps.height if ps and ps.height > 0 else 1080
            lbl = ps.server if ps and ps.server else "Embed"
            a_tag = f" ({ps.audio_label})" if ps and ps.audio_label else ""
            options.append(
                SiteOption(
                    url=eu,
                    height=h,
                    label=f"{lbl}{a_tag}",
                    is_direct_file=bool(ps and ps.is_direct),
                    title=post.title,
                    duration=float(post.runtime_min * 60) if post.runtime_min > 0 else 0.0,
                )
            )
        return options
