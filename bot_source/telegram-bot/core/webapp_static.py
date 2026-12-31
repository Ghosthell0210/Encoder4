"""Servidor estático seguro para la Telegram Mini App compilada (dist/) sobre aiohttp."""

from __future__ import annotations

import logging
import mimetypes
from pathlib import Path
from typing import Any

from aiohttp import web

logger = logging.getLogger(__name__)

# Solo extensiones web públicas permitidas; nunca se sirven .env, .db, .session, .log, .py, .map ni .bak.
_ALLOWED_ASSET_EXTS = frozenset({
    ".js",
    ".mjs",
    ".css",
    ".svg",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".webmanifest",
    ".txt",
})

_STATIC_MIME_MAP: dict[str, str] = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}

_ROOT_PUBLIC_FILES = frozenset({"favicon.ico", "manifest.webmanifest", "robots.txt"})

_HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://telegram.org 'unsafe-inline'; "
    "style-src 'self' https://fonts.googleapis.com 'unsafe-inline'; "
    "font-src 'self' https://fonts.gstatic.com data:; "
    "img-src 'self' data: blob: https:; "
    "connect-src 'self' https:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org;"
)


def _html_headers() -> dict[str, str]:
    return {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": _HTML_CSP,
    }


def _asset_headers(path: Path, *, immutable: bool) -> dict[str, str]:
    ext = path.suffix.lower()
    ctype = _STATIC_MIME_MAP.get(ext) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    cache = "public, max-age=31536000, immutable" if immutable else "public, max-age=3600"
    return {
        "Content-Type": ctype,
        "Cache-Control": cache,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }


def resolve_webapp_dist_dir(config: Any) -> Path | None:
    """Localiza el directorio dist/ compilado evitando apuntar a carpetas de datos privados."""
    candidates: list[Path] = []
    explicit = str(getattr(config, "webapp_dist_dir", "") or "").strip()
    base_dir = Path(getattr(config, "base_dir", Path(__file__).resolve().parents[1]))
    data_dir_raw = getattr(config, "data_dir", None)
    data_dir = Path(data_dir_raw).resolve() if data_dir_raw else None

    if explicit:
        candidates.append(Path(explicit).expanduser())
    else:
        candidates.append(base_dir / "webapp_dist")
        candidates.append(base_dir / "dist")
        if len(base_dir.parents) >= 2:
            candidates.append(base_dir.parents[1] / "webapp_dist")
            candidates.append(base_dir.parents[1] / "dist")
        candidates.append(Path.cwd() / "webapp_dist")
        candidates.append(Path.cwd() / "dist")

    for cand in candidates:
        try:
            if not cand.exists() or cand.is_symlink():
                continue
            resolved = cand.resolve()
            if not resolved.is_dir():
                continue
            if data_dir is not None and (resolved == data_dir or data_dir in resolved.parents):
                logger.warning("Se ignora directorio dist inseguro dentro de data_dir: %s", resolved)
                continue
            index_file = resolved / "index.html"
            if index_file.is_symlink() or not index_file.is_file():
                continue
            return resolved
        except OSError as exc:
            logger.warning("No se pudo inspeccionar candidato dist (%s): %s", cand, exc)
    return None


def _safe_resolve_under(base_dir: Path, raw_rel: str, *, allow_exts: frozenset[str]) -> Path | None:
    """Valida ruta relativa bajo base_dir bloqueando traversal, dotfiles, symlinks y extensiones prohibidas."""
    rel = (raw_rel or "").strip()
    if not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        return None
    parts = [p for p in rel.split("/") if p]
    if not parts:
        return None
    for part in parts:
        if part in {".", ".."} or part.startswith("."):
            return None

    base_resolved = base_dir.resolve()
    cur = base_resolved
    for part in parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return None
        except OSError:
            return None

    try:
        resolved = cur.resolve()
        resolved.relative_to(base_resolved)
    except (ValueError, OSError):
        return None

    if not resolved.is_file():
        return None
    if resolved.suffix.lower() not in allow_exts:
        return None
    return resolved


class WebAppStaticServer:
    """Registra rutas seguras para servir dist/ bajo /webapp y sus recursos /assets/* en aiohttp."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self.dist_dir: Path | None = resolve_webapp_dist_dir(config)

    def has_build(self) -> bool:
        return self.dist_dir is not None and (self.dist_dir / "index.html").is_file()

    def register_routes(self, app: web.Application) -> bool:
        """Registra únicamente rutas de la Mini App y sus assets; nunca intercepta /, /health, /dl/, /agent/ ni /webapp/api/."""
        self.dist_dir = resolve_webapp_dist_dir(self.config)
        if self.dist_dir is None:
            logger.warning(
                "WEBAPP_ENABLED=1 pero no se encontró dist/index.html compilado. "
                "Ejecuta 'npm run build' o configura WEBAPP_DIST_DIR. "
                "El bot tradicional y /webapp/api/* seguirán activos."
            )
        else:
            logger.info("Frontend compilado de Mini App detectado en: %s", self.dist_dir)

        app.router.add_get("/webapp", self.handle_spa_index)
        app.router.add_get("/webapp/", self.handle_spa_index)
        app.router.add_get("/webapp/assets/{rel:.*}", self.handle_assets)
        app.router.add_get("/assets/{rel:.*}", self.handle_assets)
        app.router.add_get("/webapp/{tail:.*}", self.handle_webapp_tail)

        if self.dist_dir is not None:
            for fname in sorted(_ROOT_PUBLIC_FILES):
                fpath = self.dist_dir / fname
                if not fpath.is_symlink() and fpath.is_file():
                    app.router.add_get(f"/{fname}", self._make_root_file_handler(fname))

        return self.dist_dir is not None

    def _make_root_file_handler(self, filename: str):
        async def _handler(_request: web.Request) -> web.StreamResponse:
            if self.dist_dir is None:
                return web.Response(status=404, text="Not found")
            target = _safe_resolve_under(self.dist_dir, filename, allow_exts=_ALLOWED_ASSET_EXTS)
            if target is None:
                return web.Response(status=404, text="Not found")
            return web.FileResponse(target, headers=_asset_headers(target, immutable=False))

        return _handler

    async def handle_spa_index(self, _request: web.Request) -> web.StreamResponse:
        if self.dist_dir is None:
            return web.json_response(
                {
                    "error": "webapp_dist_missing",
                    "message": "Frontend de la Mini App no compilado. Ejecuta 'npm run build' y reinicia o configura WEBAPP_DIST_DIR.",
                },
                status=503,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
        index_path = self.dist_dir / "index.html"
        if index_path.is_symlink() or not index_path.is_file():
            return web.Response(status=503, text="Mini App index unavailable.")
        return web.FileResponse(index_path, headers=_html_headers())

    async def handle_assets(self, request: web.Request) -> web.StreamResponse:
        if self.dist_dir is None:
            return web.Response(status=404, text="Not found")
        assets_root = self.dist_dir / "assets"
        if assets_root.is_symlink() or not assets_root.is_dir():
            return web.Response(status=404, text="Not found")
        rel = str(request.match_info.get("rel") or "")
        target = _safe_resolve_under(assets_root, rel, allow_exts=_ALLOWED_ASSET_EXTS)
        if target is None:
            return web.Response(
                status=404,
                text="Asset not found",
                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
            )
        return web.FileResponse(target, headers=_asset_headers(target, immutable=True))

    async def handle_webapp_tail(self, request: web.Request) -> web.StreamResponse:
        tail = str(request.match_info.get("tail") or "").strip()
        # Defensa en profundidad: nunca hacer fallback SPA para /webapp/api/*
        if tail == "api" or tail.startswith("api/"):
            return web.json_response(
                {"error": "not_found", "message": "Endpoint de API no encontrado."},
                status=404,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
        if self.dist_dir is None:
            return await self.handle_spa_index(request)

        # Rechazar dotfiles, backslashes o traversal explícito antes de intentar fallback
        if "\x00" in tail or "\\" in tail or any(p in {".", ".."} or p.startswith(".") for p in tail.split("/") if p):
            return web.Response(
                status=403,
                text="Forbidden",
                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
            )

        # Si el path apunta a un archivo estático existente dentro de dist/, servirlo
        candidate = _safe_resolve_under(self.dist_dir, tail, allow_exts=_ALLOWED_ASSET_EXTS)
        if candidate is not None:
            is_hashed = tail.startswith("assets/")
            return web.FileResponse(candidate, headers=_asset_headers(candidate, immutable=is_hashed))

        # Si la última parte parece un archivo con extensión (.env, .db, .json, .js, .log, etc.), devolver 404
        last_segment = tail.rsplit("/", 1)[-1]
        if "." in last_segment:
            return web.Response(
                status=404,
                text="Not found",
                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
            )

        # Fallback SPA únicamente para rutas virtuales de la Mini App (/webapp/panel, /webapp/files, etc.)
        return await self.handle_spa_index(request)
