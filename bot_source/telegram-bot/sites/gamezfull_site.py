"""Handler de sitio para Gamezfull (juegos PC)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from core.gamezfull import fetch_gamezfull_post, is_gamezfull_url
from sites.base import SiteHandler, SiteOption

logger = logging.getLogger("hydrocompress.gamezfull_site")


class GamezfullHandler(SiteHandler):
    """Handler para extraer juegos de PC desde Gamezfull."""

    name = "gamezfull"
    supports_search = False
    handles_download = False

    def matches(self, url: str) -> bool:
        return is_gamezfull_url(url)

    async def get_options(self, url: str, bin_dir: Path | None = None) -> list[SiteOption]:
        post = await fetch_gamezfull_post(url)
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
                    label=f"🎮 {opt.label} ({opt.size_text or post.size_text or 'PC'})",
                    format_id=opt.option_id,
                    is_direct_file=True,
                    title=f"{post.title} [{opt.release_tag or post.release_tag}]".strip(),
                    duration=0.0,
                    filename="",
                )
            )
        return options
