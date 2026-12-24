"""Handler de sitio para BlizzBoyGames (juegos PC)."""

from __future__ import annotations

import logging
from pathlib import Path

from core.blizzboygames import fetch_blizzboygames_post, is_blizzboygames_url
from sites.base import SiteHandler, SiteOption

logger = logging.getLogger("hydrocompress.blizzboygames_site")


class BlizzBoyGamesHandler(SiteHandler):
    """Handler para reconocer enlaces de juegos PC desde blizzboygames.net."""

    name = "blizzboygames"
    supports_search = False
    handles_download = False

    def matches(self, url: str) -> bool:
        return is_blizzboygames_url(url)

    async def get_options(self, url: str, bin_dir: Path | None = None) -> list[SiteOption]:
        post = await fetch_blizzboygames_post(url)
        if not post or not post.downloads:
            return []

        options: list[SiteOption] = []
        for opt in post.downloads:
            target_url = opt.urls[0] if opt.urls else url
            options.append(
                SiteOption(
                    url=target_url,
                    height=1080,
                    headers={},
                    estimated_bytes=0,
                    label=f"🔵 {opt.label} ({opt.size_text or post.size_text or 'PC'})",
                    format_id=opt.option_id,
                    is_direct_file=not opt.needs_browser_resolve,
                    title=f"{post.title} [{opt.release_tag or post.release_tag}]".strip(),
                    duration=0.0,
                    filename="",
                )
            )
        return options
