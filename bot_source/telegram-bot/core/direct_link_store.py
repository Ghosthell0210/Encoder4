"""Servidor HTTP directo para streaming/descarga de /ls, enlaces >2 GB y API de agente."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import mimetypes
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp
from aiohttp import web

from config import BotConfig, normalize_public_base_url
from core.archive_tools import (
    DEFAULT_WORKSPACE_TTL_HOURS,
    is_workspace_pinned,
    load_workspace_ttl,
    resolve_workspace_path,
)
from core.incident_reporter import (
    read_recent_incidents_from_file,
    read_redacted_log_tail,
    redact_secrets,
    redact_structure,
)

logger = logging.getLogger("hydrocompress.direct_link_store")

_BG_TASKS: set[asyncio.Task[Any]] = set()


def _track_bg_task(task: asyncio.Task[Any], label: str) -> None:
    _BG_TASKS.add(task)

    def _done(t: asyncio.Task[Any]) -> None:
        _BG_TASKS.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                logger.warning("Tarea en segundo plano (%s) falló: %s", label, exc)

    task.add_done_callback(_done)


_STREAM_MIME_OVERRIDES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".ts": "video/mp2t",
    ".flv": "video/x-flv",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".opus": "audio/opus",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".zip": "application/zip",
    ".rar": "application/vnd.rar",
    ".7z": "application/x-7z-compressed",
    ".pdf": "application/pdf",
}


class DirectLinkStore:
    """Servidor HTTP directo para streaming/descarga instantánea de /ls y archivos >2 GB."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.enabled = bool(getattr(config, "direct_link_enabled", True))
        self._items: dict[str, tuple[Path, float]] = {}
        self._ws_tokens: dict[str, dict[str, Any]] = {}
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._bind_error: str = ""
        self._resolved_port: int = int(getattr(config, "direct_link_port", 8080) or 8080)
        self._public_base_url: str = str(getattr(config, "public_download_base_url", "") or "").rstrip("/")
        self.detected_public_ip: str = ""
        data_dir = Path(getattr(config, "data_dir", Path(".")))
        self._ws_links_file: Path = data_dir / "workspace_links.json"
        self._agent_db: Any | None = None
        self._agent_status_provider: Callable[[], dict[str, Any]] | None = None
        self._agent_diagnostic_handler: Callable[[Any], Awaitable[tuple[bool, dict[str, Any], str]]] | None = None
        self._webapp_api: Any | None = None
        self._load_workspace_tokens()

    def set_agent_callbacks(
        self,
        *,
        db: Any | None = None,
        status_provider: Callable[[], dict[str, Any]] | None = None,
        diagnostic_handler: Callable[[Any], Awaitable[tuple[bool, dict[str, Any], str]]] | None = None,
    ) -> None:
        self._agent_db = db
        self._agent_status_provider = status_provider
        self._agent_diagnostic_handler = diagnostic_handler

    def set_webapp_api(self, webapp_api: Any | None) -> None:
        """Registra el router opcional de la Telegram Mini App sobre el mismo servidor aiohttp."""
        self._webapp_api = webapp_api

    def _load_workspace_tokens(self) -> None:
        if not self._ws_links_file.is_file():
            self._ws_tokens = {}
            return
        try:
            raw = json.loads(self._ws_links_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("No se pudo cargar %s: %s", self._ws_links_file, exc)
            self._ws_tokens = {}
            return
        if not isinstance(raw, dict):
            self._ws_tokens = {}
            return
        now = time.time()
        loaded: dict[str, dict[str, Any]] = {}
        for tok, meta in raw.items():
            if not isinstance(tok, str) or not isinstance(meta, dict):
                continue
            rel = str(meta.get("rel_path") or "").strip().lstrip("/\\")
            is_pinned = bool(meta.get("pinned"))
            try:
                exp = float(meta.get("expires_at") or 0)
            except (TypeError, ValueError):
                exp = 0.0
            if not rel or (not is_pinned and exp <= now):
                continue
            loaded[tok] = {
                "rel_path": rel,
                "expires_at": exp,
                "owner_id": int(meta.get("owner_id") or 0),
                "pinned": is_pinned,
            }
        self._ws_tokens = loaded

    def _save_workspace_tokens(self) -> None:
        try:
            self._ws_links_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._ws_links_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._ws_tokens, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self._ws_links_file)
        except OSError as exc:
            logger.warning("No se pudo guardar %s: %s", self._ws_links_file, exc)

    def is_healthy(self) -> bool:
        if not self.enabled:
            return True
        if self._bind_error:
            return False
        return self._runner is not None and self._site is not None

    def status_summary(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "listening": self._runner is not None and self._site is not None,
            "host": str(getattr(self.config, "direct_link_host", "0.0.0.0")),
            "port": self._resolved_port,
            "port_source": str(getattr(self.config, "direct_link_port_source", "default")),
            "bind_error": self._bind_error,
            "public_base_url": self.get_effective_base_url(),
            "configured_base_url": self._public_base_url,
            "detected_ip": self.detected_public_ip,
            "workspace_links": len(self._ws_tokens),
            "temp_links": len(self._items),
        }

    def set_public_base_url(self, raw_url: str) -> str:
        norm = normalize_public_base_url(raw_url)
        self._public_base_url = norm
        try:
            self.config.public_download_base_url = norm
        except Exception as exc:
            logger.warning("No se pudo reflejar public_download_base_url en config: %s", exc)
        return norm

    def get_effective_base_url(self) -> str:
        if self._public_base_url:
            return self._public_base_url
        if self.detected_public_ip:
            return f"http://{self.detected_public_ip}:{self._resolved_port}"
        return ""

    async def auto_detect_public_url(self) -> str:
        """Detecta la IP pública de salida y construye la URL HTTP con el puerto activo."""
        endpoints = (
            "https://api.ipify.org",
            "https://ipv4.icanhazip.com",
            "https://ifconfig.me/ip",
        )
        timeout = aiohttp.ClientTimeout(total=5)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                for ep in endpoints:
                    try:
                        async with sess.get(ep, headers={"User-Agent": "curl/8.5"}) as resp:
                            if resp.status >= 400:
                                continue
                            candidate = (await resp.text()).strip()
                            ip_obj = ipaddress.ip_address(candidate)
                            self.detected_public_ip = (
                                f"[{ip_obj}]" if ip_obj.version == 6 else str(ip_obj)
                            )
                            return self.get_effective_base_url()
                    except Exception as ep_exc:
                        logger.warning("Fallo consultando IP pública en %s: %s", ep, ep_exc)
                        continue
        except Exception as ip_exc:
            logger.warning("Detección automática de IP pública falló: %s", ip_exc)
        return self.get_effective_base_url()

    async def test_public_reachability(self, base_url: str = "") -> tuple[bool, int, str]:
        """Comprueba si la URL pública del servidor responde en /health."""
        target_base = (base_url or self.get_effective_base_url()).strip().rstrip("/")
        if not target_base:
            return False, 0, "Sin URL pública configurada ni IP detectada."
        try:
            norm = normalize_public_base_url(target_base)
        except ValueError as exc:
            return False, 0, str(exc)
        probe_url = f"{norm}/health"
        timeout = aiohttp.ClientTimeout(total=6)
        t0 = time.monotonic()
        try:
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(probe_url) as resp:
                    ms = int((time.monotonic() - t0) * 1000)
                    body = (await resp.text())[:160]
                    if resp.status == 200 and "ok" in body.lower():
                        return True, ms, f"HTTP 200 en {probe_url}"
                    return False, ms, f"HTTP {resp.status} en {probe_url}"
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            return False, ms, f"Puerto inaccesible desde fuera ({type(exc).__name__}: {str(exc)[:100]})"

    async def start(self) -> None:
        if not self.enabled:
            return
        self._bind_error = ""
        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/dl/{token}/{filename}", self._handle_download)
        if bool(getattr(self.config, "agent_api_enabled", False)) and bool(
            str(getattr(self.config, "agent_auth_secret", "") or "").strip()
        ):
            app.router.add_get("/agent/status", self._handle_agent_status)
            app.router.add_get("/agent/incidents", self._handle_agent_incidents)
            app.router.add_get("/agent/logs", self._handle_agent_logs)
            app.router.add_post("/agent/diagnostics", self._handle_agent_diagnostics)
        if self._webapp_api is not None and hasattr(self._webapp_api, "register_routes"):
            self._webapp_api.register_routes(app)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        host = str(getattr(self.config, "direct_link_host", "0.0.0.0") or "0.0.0.0")
        port = int(getattr(self.config, "direct_link_port", 8080) or 8080)
        self._resolved_port = port
        self._site = web.TCPSite(self._runner, host=host, port=port)
        try:
            await self._site.start()
        except OSError as exc:
            self._bind_error = f"Puerto {port} ocupado o bloqueado: {exc}"
            logger.warning("DirectLinkStore no pudo escuchar en %s:%s (%s)", host, port, exc)
            try:
                await self._runner.cleanup()
            except Exception as cleanup_exc:
                logger.warning("Error limpiando AppRunner tras fallo de bind: %s", cleanup_exc)
            self._runner = None
            self._site = None
            return
        logger.info(
            "Servidor DirectLinkStore activo en %s:%s (origen=%s)",
            host,
            port,
            getattr(self.config, "direct_link_port_source", "default"),
        )
        if not self._public_base_url and not self.detected_public_ip:
            _track_bg_task(asyncio.create_task(self.auto_detect_public_url()), "auto_detect_public_url")

    async def stop(self) -> None:
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception as cleanup_exc:
                logger.warning("Error deteniendo AppRunner de DirectLinkStore: %s", cleanup_exc)
            self._runner = None
            self._site = None

    async def heal(self) -> str | None:
        if not self.enabled:
            return None
        await self.stop()
        await self.start()
        if self._bind_error:
            return f"DirectLinkStore sin puerto disponible ({self._bind_error})"
        return "Servidor HTTP DirectLinkStore reiniciado"

    def register_file(self, src_path: Path) -> str:
        token = secrets.token_urlsafe(12)
        dest = self.config.links_dir / f"{token}_{src_path.name}"
        src_path.replace(dest)
        exp = time.time() + self.config.direct_link_ttl_hours * 3600
        self._items[token] = (dest, exp)
        base = self.get_effective_base_url().rstrip("/")
        safe_name = quote(src_path.name)
        return f"{base}/dl/{token}/{safe_name}" if base else f"/dl/{token}/{safe_name}"

    def register_workspace_file(
        self,
        rel_path: str,
        *,
        owner_id: int = 0,
        expires_at: float | None = None,
        pinned: bool = False,
    ) -> tuple[str, str, str, float]:
        """Genera o reutiliza un enlace HTTP directo persistente para un archivo en /ls."""
        target = resolve_workspace_path(self.config.workspace_dir, rel_path)
        if not target.is_file():
            raise FileNotFoundError("El archivo solicitado no existe en /ls.")
        ws_root = self.config.workspace_dir.resolve()
        norm_rel = target.resolve().relative_to(ws_root).as_posix()
        eff_pinned = bool(pinned or is_workspace_pinned(self.config.data_dir, norm_rel))

        ttl_map = load_workspace_ttl(self.config.data_dir)
        now = time.time()
        exp = float(expires_at or ttl_map.get(norm_rel) or (now + DEFAULT_WORKSPACE_TTL_HOURS * 3600.0))

        token = ""
        for existing_tok, meta in list(self._ws_tokens.items()):
            if meta.get("rel_path") == norm_rel:
                was_pinned = bool(meta.get("pinned")) or eff_pinned
                if was_pinned or float(meta.get("expires_at") or 0) > now:
                    token = existing_tok
                    meta["expires_at"] = max(float(meta.get("expires_at") or 0), exp)
                    meta["pinned"] = was_pinned
                    if owner_id and not meta.get("owner_id"):
                        meta["owner_id"] = int(owner_id)
                    exp = float(meta["expires_at"])
                else:
                    self._ws_tokens.pop(existing_tok, None)
                break

        if not token:
            token = secrets.token_urlsafe(18)
            self._ws_tokens[token] = {
                "rel_path": norm_rel,
                "expires_at": exp,
                "owner_id": int(owner_id or 0),
                "pinned": eff_pinned,
            }

        self._save_workspace_tokens()
        base = self.get_effective_base_url().rstrip("/")
        safe_name = quote(target.name)
        stream_url = f"{base}/dl/{token}/{safe_name}" if base else ""
        download_url = f"{stream_url}?dl=1" if stream_url else ""
        return token, stream_url, download_url, exp

    def get_workspace_entry_by_token(self, token: str) -> dict[str, Any] | None:
        meta = self._ws_tokens.get(token)
        if not meta:
            return None
        rel = str(meta.get("rel_path") or "")
        is_pinned = bool(meta.get("pinned")) or is_workspace_pinned(self.config.data_dir, rel)
        if not is_pinned and float(meta.get("expires_at") or 0) <= time.time():
            self._ws_tokens.pop(token, None)
            self._save_workspace_tokens()
            return None
        out = dict(meta)
        out["pinned"] = is_pinned
        return out

    def set_workspace_pin(self, rel_path: str, pinned: bool) -> int:
        norm = (rel_path or "").strip().replace("\\", "/").strip("/")
        if not norm:
            return 0
        prefix = f"{norm}/"
        updated = 0
        for meta in self._ws_tokens.values():
            r = str(meta.get("rel_path") or "")
            if r == norm or r.startswith(prefix):
                meta["pinned"] = bool(pinned)
                updated += 1
        if updated:
            self._save_workspace_tokens()
        return updated

    def rename_workspace_path(self, old_rel_path: str, new_rel_path: str) -> int:
        old_norm = (old_rel_path or "").strip().replace("\\", "/").strip("/")
        new_norm = (new_rel_path or "").strip().replace("\\", "/").strip("/")
        if not old_norm or not new_norm:
            return 0
        old_prefix = f"{old_norm}/"
        updated = 0
        for meta in self._ws_tokens.values():
            r = str(meta.get("rel_path") or "")
            if r == old_norm:
                meta["rel_path"] = new_norm
                updated += 1
            elif r.startswith(old_prefix):
                meta["rel_path"] = f"{new_norm}/{r[len(old_prefix):]}"
                updated += 1
        if updated:
            self._save_workspace_tokens()
        return updated

    def revoke_token(self, token: str) -> bool:
        removed = self._ws_tokens.pop(token, None) is not None
        if removed:
            self._save_workspace_tokens()
        return removed

    def revoke_workspace_path(self, rel_path: str) -> int:
        norm = (rel_path or "").strip().replace("\\", "/").strip("/")
        if not norm:
            return 0
        prefix = f"{norm}/"
        removed = 0
        for tok, meta in list(self._ws_tokens.items()):
            r = str(meta.get("rel_path") or "")
            if r == norm or r.startswith(prefix):
                self._ws_tokens.pop(tok, None)
                removed += 1
        if removed:
            self._save_workspace_tokens()
        return removed

    def cleanup_expired(self) -> int:
        now = time.time()
        removed = 0
        for tok, (path, exp) in list(self._items.items()):
            if now >= exp or not path.exists():
                self._items.pop(tok, None)
                path.unlink(missing_ok=True)
                removed += 1
        ws_changed = False
        for tok, meta in list(self._ws_tokens.items()):
            exp = float(meta.get("expires_at") or 0)
            rel = str(meta.get("rel_path") or "")
            is_pinned = bool(meta.get("pinned")) or is_workspace_pinned(self.config.data_dir, rel)
            valid_file = False
            try:
                target = resolve_workspace_path(self.config.workspace_dir, rel)
                valid_file = target.is_file()
            except (PermissionError, OSError) as exc:
                logger.warning("Ruta inválida al limpiar enlaces de workspace (%s): %s", rel, exc)
            if not valid_file or (not is_pinned and now >= exp):
                self._ws_tokens.pop(tok, None)
                ws_changed = True
                removed += 1
        if ws_changed:
            self._save_workspace_tokens()
        return removed

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "port": self._resolved_port})

    def _authorize_agent_request(self, request: web.Request) -> web.Response | None:
        if not bool(getattr(self.config, "agent_api_enabled", False)):
            return web.json_response({"error": "agent_api_disabled"}, status=403)
        expected = str(getattr(self.config, "agent_auth_secret", "") or "").strip()
        if not expected:
            return web.json_response({"error": "agent_secret_unconfigured"}, status=403)

        auth_hdr = (request.headers.get("Authorization") or "").strip()
        token = ""
        if auth_hdr.lower().startswith("bearer "):
            token = auth_hdr[7:].strip()
        elif request.headers.get("X-HydroCompress-Secret"):
            token = request.headers.get("X-HydroCompress-Secret", "").strip()

        if not token or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
            return web.json_response({"error": "unauthorized"}, status=401)
        return None

    async def _handle_agent_status(self, request: web.Request) -> web.Response:
        denied = self._authorize_agent_request(request)
        if denied is not None:
            return denied
        payload: dict[str, Any] = {
            "status": "ok",
            "timestamp": int(time.time()),
            "direct_link": self.status_summary(),
        }
        if self._agent_status_provider is not None:
            try:
                extra = self._agent_status_provider()
                if isinstance(extra, dict):
                    payload.update(extra)
            except Exception as exc:
                logger.warning("Error obteniendo estado extra para agente: %s", exc)
        return web.json_response(redact_structure(payload))

    async def _handle_agent_incidents(self, request: web.Request) -> web.Response:
        denied = self._authorize_agent_request(request)
        if denied is not None:
            return denied
        try:
            limit = max(1, min(100, int(request.query.get("limit", "20"))))
        except ValueError:
            limit = 20

        incidents: list[dict[str, Any]] = []
        diagnostics: list[dict[str, Any]] = []
        if self._agent_db is not None and hasattr(self._agent_db, "list_agent_incidents"):
            try:
                recs = await self._agent_db.list_agent_incidents(limit=limit)
                incidents = [
                    {
                        "incident_id": r.incident_id,
                        "fingerprint": r.fingerprint,
                        "severity": r.severity,
                        "source": r.source,
                        "module": r.module,
                        "exception_type": r.exception_type,
                        "exit_code": r.exit_code,
                        "summary": r.summary,
                        "traceback": r.traceback_text,
                        "sent_status": r.sent_status,
                        "repeat_count": r.repeat_count,
                        "created_at": r.created_at,
                    }
                    for r in recs
                ]
            except Exception as exc:
                logger.warning("Error listando incidentes de agente desde DB: %s", exc)
        if self._agent_db is not None and hasattr(self._agent_db, "list_agent_diagnostics"):
            try:
                d_recs = await self._agent_db.list_agent_diagnostics(limit=min(limit, 30))
                diagnostics = [
                    {
                        "diagnostic_id": d.diagnostic_id,
                        "incident_id": d.incident_id,
                        "agent_name": d.agent_name,
                        "severity": d.severity,
                        "affected_module": d.affected_module,
                        "summary": d.summary,
                        "root_cause": d.root_cause,
                        "recommended_fix": d.recommended_fix,
                        "confidence": d.confidence,
                        "created_at": d.created_at,
                    }
                    for d in d_recs
                ]
            except Exception as exc:
                logger.warning("Error listando diagnósticos de agente desde DB: %s", exc)
        if not incidents:
            data_dir = Path(getattr(self.config, "data_dir", Path(".")))
            incidents = read_recent_incidents_from_file(data_dir / "incidents.log", limit=limit)
        return web.json_response(
            redact_structure({"incidents": incidents, "diagnostics": diagnostics})
        )

    async def _handle_agent_logs(self, request: web.Request) -> web.Response:
        denied = self._authorize_agent_request(request)
        if denied is not None:
            return denied
        try:
            lines = max(5, min(200, int(request.query.get("lines", "60"))))
        except ValueError:
            lines = 60
        errors_only = request.query.get("errors_only", "").strip().lower() in {"1", "true", "yes"}
        data_dir = Path(getattr(self.config, "data_dir", Path(".")))
        source_name = request.query.get("file", "bot").strip().lower()
        target_log = data_dir / ("incidents.log" if source_name == "incidents" else "bot.log")
        tail_text = read_redacted_log_tail(target_log, lines=lines, errors_only=errors_only)
        return web.json_response(
            {
                "file": target_log.name,
                "errors_only": errors_only,
                "lines_requested": lines,
                "content": redact_secrets(tail_text),
            }
        )

    async def _handle_agent_diagnostics(self, request: web.Request) -> web.Response:
        denied = self._authorize_agent_request(request)
        if denied is not None:
            return denied
        try:
            raw_bytes = await request.content.read(32 * 1024 + 1)
        except Exception as exc:
            logger.warning("Cuerpo inválido en /agent/diagnostics: %s", exc)
            return web.json_response({"error": "invalid_body"}, status=400)
        if len(raw_bytes) > 32 * 1024:
            return web.json_response({"error": "payload_too_large"}, status=413)
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            logger.warning("JSON inválido en /agent/diagnostics: %s", exc)
            return web.json_response({"error": "invalid_json"}, status=400)
        if self._agent_diagnostic_handler is None:
            return web.json_response({"error": "diagnostic_handler_unavailable"}, status=503)
        ok, diag, err_msg = await self._agent_diagnostic_handler(payload)
        if not ok:
            return web.json_response({"error": "invalid_diagnostic", "detail": err_msg}, status=400)
        return web.json_response(
            {
                "status": "accepted",
                "diagnostic_id": diag.get("diagnostic_id", ""),
                "incident_id": diag.get("incident_id", ""),
            }
        )

    async def _handle_download(self, request: web.Request) -> web.StreamResponse:
        token = (request.match_info.get("token") or "").strip()
        path: Path | None = None
        exp = 0.0

        ws_meta = self._ws_tokens.get(token)
        if ws_meta is not None:
            exp = float(ws_meta.get("expires_at") or 0)
            ws_rel = str(ws_meta.get("rel_path") or "")
            ws_pinned = bool(ws_meta.get("pinned")) or is_workspace_pinned(self.config.data_dir, ws_rel)
            if not ws_pinned and time.time() >= exp:
                self._ws_tokens.pop(token, None)
                self._save_workspace_tokens()
                return web.Response(status=410, text="Enlace expirado.")
            try:
                candidate = resolve_workspace_path(self.config.workspace_dir, str(ws_meta.get("rel_path") or ""))
            except PermissionError:
                return web.Response(status=403, text="Acceso denegado.")
            if not candidate.is_file():
                self._ws_tokens.pop(token, None)
                self._save_workspace_tokens()
                return web.Response(status=404, text="Archivo eliminado o no disponible.")
            path = candidate
        else:
            entry = self._items.get(token)
            if not entry:
                return web.Response(status=404, text="Enlace expirado o inexistente.")
            path, exp = entry
            if time.time() >= exp or not path.is_file():
                self._items.pop(token, None)
                path.unlink(missing_ok=True)
                return web.Response(status=410, text="Enlace expirado.")

        force_dl = request.query.get("dl", "").strip().lower() in {"1", "true", "yes"}
        suffix = path.suffix.lower()
        ctype = _STREAM_MIME_OVERRIDES.get(suffix) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        is_playable = ctype.startswith(("video/", "audio/", "image/"))
        disp_kind = "attachment" if (force_dl or not is_playable) else "inline"
        clean_ascii = re.sub(r'[\r\n"\\]+', "_", path.name)
        utf8_name = quote(path.name)
        headers = {
            "Content-Type": ctype,
            "Accept-Ranges": "bytes",
            "Content-Disposition": f'{disp_kind}; filename="{clean_ascii}"; filename*=UTF-8\'\'{utf8_name}',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
        }
        return web.FileResponse(path, headers=headers)
