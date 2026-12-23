"""Handler de sitio experimental para AnkerGames (juegos PC)."""

from __future__ import annotations

import logging
from pathlib import Path

from core.ankergames import fetch_ankergames_post, is_ankergames_url
from sites.base import SiteHandler, SiteOption

logger = logging.getLogger("hydrocompress.ankergames_site")


class AnkerGamesHandler(SiteHandler):
    """Handler experimental para reconocer enlaces de juegos PC desde ankergames.net."""

    name = "ankergames"
    supports_search = False
    handles_download = False

    def matches(self, url: str) -> bool:
        return is_ankergames_url(url)

    async def get_options(self, url: str, bin_dir: Path | None = None) -> list[SiteOption]:
        post = await fetch_ankergames_post(url, bin_dir=bin_dir)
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
                    label=f"⚓ {opt.label} ({opt.size_text or post.size_text or 'PC'})",
                    format_id=opt.option_id,
                    is_direct_file=True,
                    title=f"{post.title} [{opt.release_tag or post.release_tag}]".strip(),
                    duration=0.0,
                    filename="",
                )
            )
        return options
