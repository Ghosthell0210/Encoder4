"""Handler de sitio para JuegosDePCFull (juegos PC)."""

from __future__ import annotations

import logging
from pathlib import Path

from core.juegosdepcfull import fetch_juegosdepcfull_post, is_juegosdepcfull_url
from sites.base import SiteHandler, SiteOption

logger = logging.getLogger("hydrocompress.juegosdepcfull_site")


class JuegosDePCFullHandler(SiteHandler):
    """Handler para reconocer y extraer enlaces de juegos PC desde juegosdepcfull.com."""

    name = "juegosdepcfull"
    supports_search = False
    handles_download = False

    def matches(self, url: str) -> bool:
        return is_juegosdepcfull_url(url)

    async def get_options(self, url: str, bin_dir: Path | None = None) -> list[SiteOption]:
        post = await fetch_juegosdepcfull_post(url)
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
                    label=f"🟢 {opt.label} ({opt.size_text or post.size_text or 'PC'})",
                    format_id=opt.option_id,
                    is_direct_file=True,
                    title=f"{post.title} [{opt.release_tag or post.release_tag}]".strip(),
                    duration=0.0,
                    filename="",
                )
            )
        return options
