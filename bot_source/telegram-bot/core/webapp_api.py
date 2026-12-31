"""Router aiohttp de solo lectura y SSE para la Telegram Mini App de HydroCompress."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import ssl
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from aiohttp import web

from config import normalize_webapp_url

from core.archive_tools import (
    filter_workspace_entries,
    get_workspace_usage_bytes,
    list_workspace_dir,
    resolve_workspace_path,
)
from core.database import is_safe_backup_setting_key
from core.incident_reporter import (
    read_recent_incidents_from_file,
    read_redacted_log_tail,
    redact_secrets,
    redact_structure,
)
from core.module_auditor import collect_antiflood_snapshot, collect_dependency_doctor
from core.resource_monitor import quick_owner_telemetry
from core.webapp_actions import WebAppActions
from core.webapp_static import WebAppStaticServer
from core.webapp_auth import (
    WebAppAuthError,
    WebAppIdentity,
    authenticate_webapp_init_data,
    extract_init_data_from_headers,
)

logger = logging.getLogger(__name__)

_DEFAULT_POLLING_FALLBACK_SEC = 3
_DEFAULT_SSE_INTERVAL_SEC = 2.0
_DEFAULT_SSE_HEARTBEAT_SEC = 15.0
_DEFAULT_MAX_SSE_CLIENTS = 8
_AUDIT_CACHE_TTL_SEC = 15.0

_ALLOWED_FS_FILTERS = frozenset({"all", "pinned", "dir", "video", "archive", "other", "apk"})
_ALLOWED_FS_SORTS = frozenset({"name", "size", "date"})


def _sanitize_url_no_query(raw_url: str) -> str:
    """Devuelve solo esquema://host/ruta sin credenciales ni query params (evita filtrar tokens)."""
    raw = (raw_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return ""
        netloc = parsed.hostname
        if ":" in netloc:
            netloc = f"[{netloc}]"
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        return redact_secrets(urlunparse((parsed.scheme.lower(), netloc, parsed.path or "", "", "", "")))
    except Exception as exc:
        logger.warning("No se pudo sanitizar URL para Mini App: %s", exc)
        return ""


def _parse_origin(raw_url: str) -> str:
    raw = (raw_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return ""
        return f"{parsed.scheme.lower()}://{parsed.netloc}".lower()
    except Exception as exc:
        logger.warning("No se pudo parsear origen de WEBAPP_URL: %s", exc)
        return ""


def _safe_int_param(raw: Any, *, default: int, min_val: int, max_val: int) -> int:
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, val))


def _security_headers(origin: str = "") -> dict[str, str]:
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Pragma": "no-cache",
    }
    if origin:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Vary"] = "Origin"
    return headers


class WebAppAPI:
    """Expone endpoints /webapp/api/* de solo lectura reutilizando los módulos reales del bot."""

    def __init__(
        self,
        config: Any,
        *,
        db: Any | None = None,
        queue_mgr: Any | None = None,
        direct_store: Any | None = None,
        module_auditor: Any | None = None,
        self_healer: Any | None = None,
        user_session: Any | None = None,
        on_restart_requested: Callable[[], Awaitable[None]] | None = None,
        max_sse_clients: int = _DEFAULT_MAX_SSE_CLIENTS,
        sse_interval_sec: float = _DEFAULT_SSE_INTERVAL_SEC,
        sse_heartbeat_sec: float = _DEFAULT_SSE_HEARTBEAT_SEC,
    ) -> None:
        self.config = config
        self.db = db
        self.queue_mgr = queue_mgr
        self.direct_store = direct_store
        self.module_auditor = module_auditor
        self.self_healer = self_healer
        self.user_session = user_session
        self.on_restart_requested = on_restart_requested
        self.max_sse_clients = max(1, int(max_sse_clients))
        self.sse_interval_sec = max(0.2, float(sse_interval_sec))
        self.sse_heartbeat_sec = max(1.0, float(sse_heartbeat_sec))
        self._active_sse_clients = 0
        self._sse_waiters: set[asyncio.Event] = set()
        self._audit_cache: tuple[float, dict[str, Any]] | None = None
        self._allowed_origin = _parse_origin(str(getattr(config, "webapp_url", "") or ""))
        self.actions = WebAppActions(self)
        self.static_server = WebAppStaticServer(config)
        self._standalone_runner: web.AppRunner | None = None
        self._standalone_site: web.TCPSite | None = None
        self._standalone_port: int = 0
        self._standalone_error: str = ""

    def notify_sse_update(self) -> None:
        """Despierta inmediatamente a todos los streams SSE activos tras una mutación."""
        for ev in list(self._sse_waiters):
            ev.set()

    def is_enabled(self) -> bool:
        return bool(getattr(self.config, "webapp_enabled", False))

    @property
    def active_sse_clients(self) -> int:
        return self._active_sse_clients

    def set_runtime_deps(
        self,
        *,
        db: Any | None = None,
        queue_mgr: Any | None = None,
        direct_store: Any | None = None,
        module_auditor: Any | None = None,
        self_healer: Any | None = None,
        user_session: Any | None = None,
        on_restart_requested: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if db is not None:
            self.db = db
        if queue_mgr is not None:
            self.queue_mgr = queue_mgr
        if direct_store is not None:
            self.direct_store = direct_store
        if module_auditor is not None:
            self.module_auditor = module_auditor
        if self_healer is not None:
            self.self_healer = self_healer
        if user_session is not None:
            self.user_session = user_session
        if on_restart_requested is not None:
            self.on_restart_requested = on_restart_requested

    def set_allowed_origin(self, webapp_url: str) -> str:
        """Actualiza y valida en vivo WEBAPP_URL y el origen CORS permitido (ej. tras iniciar cloudflared)."""
        normalized = normalize_webapp_url(webapp_url)
        self.config.webapp_url = normalized
        self._allowed_origin = _parse_origin(normalized)
        return normalized

    @property
    def standalone_port(self) -> int:
        return self._standalone_port

    @property
    def standalone_error(self) -> str:
        return self._standalone_error

    async def start_standalone_server(
        self,
        host: str = "127.0.0.1",
        port: int = 30035,
        *,
        ssl_context: ssl.SSLContext | None = None,
    ) -> bool:
        """Inicia un servidor aiohttp aislado solo para la Mini App (sin exponer /dl/ ni /agent/)."""
        if not self.is_enabled():
            logger.info("Servidor aislado Mini App omitido (WEBAPP_ENABLED=0).")
            return False
        if not (1 <= int(port) <= 65535):
            self._standalone_error = f"Puerto inválido para Mini App: {port}"
            logger.warning("%s", self._standalone_error)
            return False

        target_port = int(port)
        protected_ports = set()
        dl_port = int(getattr(self.config, "direct_link_port", 0) or 0)
        if dl_port > 0:
            protected_ports.add(dl_port)
        env_srv_port = os.getenv("SERVER_PORT", "").strip()
        if env_srv_port.isdigit():
            protected_ports.add(int(env_srv_port))
        if target_port in protected_ports:
            self._standalone_error = (
                f"WEBAPP_PORT ({target_port}) coincide con el puerto principal de /ls; "
                "elige un puerto distinto (ej. 30035)."
            )
            logger.warning("%s", self._standalone_error)
            return False

        if self._standalone_runner is not None:
            return True

        app = web.Application()

        async def _webapp_health(_request: web.Request) -> web.Response:
            return web.json_response(
                {"status": "ok", "service": "webapp", "port": self._standalone_port or target_port},
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )

        async def _root_redirect(_request: web.Request) -> web.Response:
            return web.Response(
                status=302,
                headers={"Location": "/webapp", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )

        app.router.add_get("/health", _webapp_health)
        app.router.add_get("/", _root_redirect)
        self.register_routes(app)

        runner = web.AppRunner(app)
        await runner.setup()
        bind_host = (host or "127.0.0.1").strip() or "127.0.0.1"
        site_kwargs: dict[str, Any] = {"host": bind_host, "port": target_port}
        if ssl_context is not None:
            site_kwargs["ssl_context"] = ssl_context
        site = web.TCPSite(runner, **site_kwargs)
        try:
            await site.start()
        except OSError as exc:
            self._standalone_error = f"No se pudo enlazar Mini App en {bind_host}:{target_port}: {exc}"
            logger.warning("%s", self._standalone_error)
            try:
                await runner.cleanup()
            except Exception as cleanup_exc:
                logger.warning("Error limpiando AppRunner de Mini App: %s", cleanup_exc)
            return False

        self._standalone_runner = runner
        self._standalone_site = site
        self._standalone_port = target_port
        self._standalone_error = ""
        proto_label = "HTTPS/TLS" if ssl_context is not None else "HTTP"
        logger.info("Servidor aislado Mini App (%s) activo en %s:%s (separado de /ls).", proto_label, bind_host, target_port)
        return True

    async def reload_standalone_ssl(self, host: str, port: int, ssl_context: ssl.SSLContext) -> bool:
        """Recarga el certificado TLS del servidor aislado Mini App sin tocar /ls ni reiniciar el bot."""
        await self.stop_standalone_server()
        return await self.start_standalone_server(host, port, ssl_context=ssl_context)

    async def stop_standalone_server(self) -> None:
        runner = self._standalone_runner
        self._standalone_runner = None
        self._standalone_site = None
        self._standalone_port = 0
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception as exc:
                logger.warning("Error deteniendo servidor aislado Mini App: %s", exc)

    def register_routes(self, app: web.Application) -> None:
        """Registra las rutas /webapp/api/* (lectura, acciones controladas y SSE) en aiohttp."""
        if not self.is_enabled():
            logger.info("API Mini App deshabilitada (WEBAPP_ENABLED=0).")
            return
        if not str(getattr(self.config, "webapp_url", "") or "").strip():
            logger.warning(
                "WEBAPP_ENABLED=1 pero WEBAPP_URL está vacío o no usa https://; "
                "los endpoints /webapp/api/* seguirán exigiendo initData válido."
            )
        app.router.add_get("/webapp/api/me", self.handle_me)
        app.router.add_get("/webapp/api/overview", self.handle_overview)
        app.router.add_get("/webapp/api/operations", self.handle_operations)
        app.router.add_get("/webapp/api/history", self.handle_history)
        app.router.add_get("/webapp/api/fs/list", self.handle_fs_list)
        app.router.add_get("/webapp/api/admin/logs", self.handle_admin_logs)
        app.router.add_get("/webapp/api/admin/incidents", self.handle_admin_incidents)
        app.router.add_get("/webapp/api/admin/audit", self.handle_admin_audit)
        app.router.add_get("/webapp/api/admin/settings", self.handle_admin_settings)
        app.router.add_get("/webapp/api/admin/users", self.handle_admin_users)
        app.router.add_get("/webapp/api/events", self.handle_events)
        self.actions.register_routes(app)
        self.static_server.register_routes(app)
        logger.info("Router Mini App registrado bajo /webapp y /webapp/api/* (frontend + lectura + control operativo + SSE).")

    def _cors_origin(self, request: web.Request) -> str:
        req_origin = (request.headers.get("Origin") or "").strip().lower()
        if self._allowed_origin and req_origin and req_origin == self._allowed_origin:
            return self._allowed_origin
        return ""

    def _json(self, request: web.Request, payload: dict[str, Any], status: int = 200) -> web.Response:
        return web.json_response(
            payload,
            status=status,
            headers=_security_headers(self._cors_origin(request)),
        )

    async def _require_identity(
        self,
        request: web.Request,
        *,
        require_owner: bool = False,
    ) -> tuple[WebAppIdentity | None, web.Response | None]:
        if not self.is_enabled():
            return None, self._json(request, {"error": "webapp_disabled", "message": "La Mini App está deshabilitada."}, status=403)
        raw_init = extract_init_data_from_headers(request.headers)
        try:
            identity = await authenticate_webapp_init_data(
                raw_init,
                bot_token=str(getattr(self.config, "bot_token", "") or ""),
                owner_id=int(getattr(self.config, "owner_id", 0) or 0),
                db=self.db,
                max_age_sec=int(getattr(self.config, "webapp_initdata_max_age", 3600) or 3600),
            )
        except WebAppAuthError as exc:
            return None, self._json(request, {"error": exc.code, "message": exc.message}, status=exc.status)

        if identity.role == "denied":
            return None, self._json(
                request,
                {"error": "forbidden", "message": "No tienes permiso para acceder a la Mini App."},
                status=403,
            )
        if require_owner and identity.role != "owner":
            return None, self._json(
                request,
                {"error": "admin_only", "message": "Solo el administrador puede consultar este recurso."},
                status=403,
            )
        return identity, None

    async def _build_overview_payload(self, identity: WebAppIdentity) -> dict[str, Any]:
        active_jobs: list[Any] = []
        pending_jobs: list[Any] = []
        concurrency = 0
        threads_per_job = 0
        if self.queue_mgr is not None:
            active_jobs, pending_jobs = self.queue_mgr.get_queue_snapshot()
            concurrency = int(getattr(self.queue_mgr, "concurrency_limit", 0) or 0)
            if hasattr(self.queue_mgr, "threads_per_job"):
                try:
                    threads_per_job = int(self.queue_mgr.threads_per_job())
                except Exception as exc:
                    logger.warning("Error obteniendo threads_per_job para Mini App: %s", exc)

        ws_dir = Path(getattr(self.config, "workspace_dir", Path(".")))
        work_dir = Path(getattr(self.config, "work_dir", Path(".")))
        ws_used_bytes = 0
        ws_file_count = 0
        try:
            ws_used_bytes, ws_file_count = await asyncio.to_thread(get_workspace_usage_bytes, ws_dir)
        except Exception as exc:
            logger.warning("Error calculando uso de workspace para Mini App: %s", exc)

        stats_dict: dict[str, int] = {
            "total_jobs": 0,
            "total_link_deliveries": 0,
            "total_input_bytes": 0,
            "total_output_bytes": 0,
            "total_saved_bytes": 0,
        }
        if self.db is not None and hasattr(self.db, "get_stats"):
            try:
                st = await self.db.get_stats()
                stats_dict = {
                    "total_jobs": int(st.total_jobs),
                    "total_link_deliveries": int(st.total_link_deliveries),
                    "total_input_bytes": int(st.total_input_bytes),
                    "total_output_bytes": int(st.total_output_bytes),
                    "total_saved_bytes": int(st.total_saved_bytes),
                }
            except Exception as exc:
                logger.warning("Error leyendo estadísticas para Mini App: %s", exc)

        uptime_sec = 0.0
        if self.self_healer is not None and getattr(self.self_healer, "stats", None) is not None:
            started_at = float(getattr(self.self_healer.stats, "started_at", time.time()))
            uptime_sec = round(max(0.0, time.time() - started_at), 1)

        if identity.role == "owner":
            active_count = len(active_jobs)
            pending_count = len(pending_jobs)
        else:
            active_count = sum(1 for j in active_jobs if int(getattr(j, "user_id", 0)) == identity.user_id)
            pending_count = sum(1 for j in pending_jobs if int(getattr(j, "user_id", 0)) == identity.user_id)

        payload: dict[str, Any] = {
            "status": "ok",
            "server_time": int(time.time()),
            "uptime_sec": uptime_sec,
            "role": identity.role,
            "queue": {
                "active": active_count,
                "pending": pending_count,
                "total_active": len(active_jobs),
                "total_pending": len(pending_jobs),
                "concurrency": concurrency,
                "threads_per_job": threads_per_job,
            },
            "stats": stats_dict,
            "workspace": {
                "used_bytes": ws_used_bytes,
                "file_count": ws_file_count,
            },
            "polling_fallback_sec": _DEFAULT_POLLING_FALLBACK_SEC,
        }

        if identity.role == "owner":
            try:
                tel = await asyncio.to_thread(
                    quick_owner_telemetry,
                    work_dir,
                    threads_per_job * len(active_jobs),
                    config=self.config,
                )
                payload["resources"] = {
                    "container_ram_bytes": (
                        int(tel.container_ram_bytes) if tel.container_ram_bytes is not None else None
                    ),
                    "container_ram_limit_bytes": (
                        int(tel.container_ram_limit_bytes) if tel.container_ram_limit_bytes is not None else None
                    ),
                    "container_ram_source": str(tel.container_ram_source or "unavailable"),
                    "container_ram_limit_source": str(tel.container_ram_limit_source or "unavailable"),
                    "bot_ram_bytes": int(tel.bot_ram_bytes) if tel.bot_ram_available else None,
                    "bot_ram_available": bool(tel.bot_ram_available),
                    "bot_disk_used_bytes": (
                        int(tel.bot_disk_used_bytes) if tel.bot_disk_used_bytes is not None else None
                    ),
                    "bot_disk_limit_bytes": (
                        int(tel.bot_disk_limit_bytes) if tel.bot_disk_limit_bytes is not None else None
                    ),
                    "bot_disk_limit_source": str(tel.bot_disk_limit_source or "unavailable"),
                    "bot_disk_error": tel.bot_disk_error,
                    "bot_disk_cached": bool(tel.bot_disk_cached),
                    "bot_disk_age_sec": round(float(tel.bot_disk_age_sec), 1),
                    "active_threads": int(tel.active_threads),
                    "cpu_pct": round(float(tel.cpu_pct), 1),
                    "host_cpu_pct": round(float(tel.cpu_pct), 1),
                    "host_ram_used_bytes": int(tel.ram_used_bytes),
                    "host_ram_total_bytes": int(tel.ram_total_bytes),
                    "host_disk_free_bytes": int(tel.disk_free_bytes),
                    "host_disk_total_bytes": int(tel.disk_total_bytes),
                }
            except Exception as exc:
                logger.warning("Error leyendo telemetría del bot/contenedor para Mini App: %s", exc)
                payload["resources"] = None
            if self.user_session is not None and hasattr(self.user_session, "status_label"):
                payload["user_session"] = str(self.user_session.status_label())
            if self.direct_store is not None and hasattr(self.direct_store, "status_summary"):
                try:
                    payload["direct_link"] = redact_structure(self.direct_store.status_summary())
                except Exception as exc:
                    logger.warning("Error leyendo resumen de DirectLinkStore para Mini App: %s", exc)

        return payload

    def _serialize_job(self, job: Any, *, status: str, identity: WebAppIdentity, pids: dict[str, int]) -> dict[str, Any]:
        now = time.time()
        created_at = float(getattr(job, "created_at", now) or now)
        raw_pct = getattr(job, "progress_pct", None)
        if isinstance(raw_pct, (int, float)) and not isinstance(raw_pct, bool) and math.isfinite(raw_pct):
            progress_pct: float | None = round(max(0.0, min(100.0, float(raw_pct))), 1)
        else:
            # No inventar porcentajes si el motor no publica uno real.
            progress_pct = None
        jid = str(getattr(job, "job_id", ""))
        stage = redact_secrets(str(getattr(job, "stage", "") or ("En proceso" if status == "active" else "En cola")))
        item: dict[str, Any] = {
            "job_id": jid,
            "filename": redact_secrets(str(getattr(job, "filename", "") or "")),
            "action_kind": str(getattr(job, "action_kind", "compress") or "compress"),
            "status": status,
            "stage": stage,
            "progress_pct": progress_pct,
            "progress_note": stage if progress_pct is None else f"{progress_pct:.1f}%",
            "expected_size": int(getattr(job, "expected_size", 0) or 0),
            "created_at": int(created_at),
            "elapsed_sec": round(max(0.0, now - created_at), 1),
            "batch_id": str(getattr(job, "batch_id", "") or ""),
            "is_mine": int(getattr(job, "user_id", 0) or 0) == identity.user_id,
        }
        if identity.role == "owner":
            item["user_id"] = int(getattr(job, "user_id", 0) or 0)
            item["user_label"] = str(getattr(job, "user_label", "") or "")
            item["ffmpeg_pid"] = pids.get(jid) or getattr(job, "ffmpeg_pid", None)
        return item

    def _build_operations_payload(self, identity: WebAppIdentity) -> dict[str, Any]:
        active_jobs: list[Any] = []
        pending_jobs: list[Any] = []
        pids: dict[str, int] = {}
        concurrency = 0
        if self.queue_mgr is not None:
            active_jobs, pending_jobs = self.queue_mgr.get_queue_snapshot()
            concurrency = int(getattr(self.queue_mgr, "concurrency_limit", 0) or 0)
            if hasattr(self.queue_mgr, "active_job_pids"):
                try:
                    pids = dict(self.queue_mgr.active_job_pids() or {})
                except Exception as exc:
                    logger.warning("Error leyendo PIDs activos para Mini App: %s", exc)

        if identity.role != "owner":
            active_jobs = [j for j in active_jobs if int(getattr(j, "user_id", 0)) == identity.user_id]
            pending_jobs = [j for j in pending_jobs if int(getattr(j, "user_id", 0)) == identity.user_id]

        active_items = [self._serialize_job(j, status="active", identity=identity, pids=pids) for j in active_jobs]
        pending_items = [self._serialize_job(j, status="pending", identity=identity, pids=pids) for j in pending_jobs]
        return {
            "status": "ok",
            "server_time": int(time.time()),
            "concurrency": concurrency,
            "active": active_items,
            "pending": pending_items,
            "counts": {
                "active": len(active_items),
                "pending": len(pending_items),
            },
            "polling_fallback_sec": _DEFAULT_POLLING_FALLBACK_SEC,
        }

    async def handle_me(self, request: web.Request) -> web.Response:
        identity, denied = await self._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        return self._json(
            request,
            {
                "status": "ok",
                "user": identity.to_public_dict(),
                "features": {
                    "read_only": False,
                    "sse_url": "/webapp/api/events",
                    "polling_fallback_sec": _DEFAULT_POLLING_FALLBACK_SEC,
                },
            },
        )

    async def handle_overview(self, request: web.Request) -> web.Response:
        identity, denied = await self._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        return self._json(request, await self._build_overview_payload(identity))

    async def handle_operations(self, request: web.Request) -> web.Response:
        identity, denied = await self._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        return self._json(request, self._build_operations_payload(identity))

    async def handle_history(self, request: web.Request) -> web.Response:
        identity, denied = await self._require_identity(request, require_owner=True)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        limit = _safe_int_param(request.query.get("limit"), default=20, min_val=1, max_val=100)
        items: list[dict[str, Any]] = []
        if self.db is not None and hasattr(self.db, "get_recent_history"):
            try:
                rows = await self.db.get_recent_history(limit=limit)
                for r in rows:
                    items.append(
                        {
                            "item_key": str(getattr(r, "item_key", "")),
                            "title": redact_secrets(str(getattr(r, "title", ""))),
                            "file_size": int(getattr(r, "file_size", 0) or 0),
                            "action_kind": str(getattr(r, "action_kind", "")),
                            "category": str(getattr(r, "category", "") or ""),
                            "dest_kind": str(getattr(r, "dest_kind", "") or ""),
                            "source_site": str(getattr(r, "source_site", "") or ""),
                            "source_url": _sanitize_url_no_query(str(getattr(r, "source_url", "") or "")),
                            "delivery_url": _sanitize_url_no_query(str(getattr(r, "delivery_url", "") or "")),
                            "created_at": int(getattr(r, "created_at", 0) or 0),
                        }
                    )
            except Exception as exc:
                logger.warning("Error listando historial para Mini App: %s", exc)
                return self._json(request, {"error": "history_unavailable", "message": "No se pudo leer el historial."}, status=500)
        return self._json(request, {"status": "ok", "limit": limit, "items": items})

    async def handle_fs_list(self, request: web.Request) -> web.Response:
        identity, denied = await self._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        _ = identity  # ambos roles autorizados pueden explorar /ls en modo solo lectura

        raw_path = str(request.query.get("path") or "").strip()
        if "\x00" in raw_path or raw_path.startswith(("/", "\\")) or "\\" in raw_path:
            return self._json(request, {"error": "invalid_path", "message": "Ruta no permitida."}, status=403)
        parts = [p for p in raw_path.split("/") if p]
        if any(p == ".." for p in parts):
            return self._json(request, {"error": "path_traversal", "message": "Ruta fuera del espacio permitido."}, status=403)
        rel_path = "/".join(parts)

        flt = str(request.query.get("filter") or "all").strip().lower()
        if flt not in _ALLOWED_FS_FILTERS:
            flt = "all"
        sort_by = str(request.query.get("sort") or "name").strip().lower()
        if sort_by not in _ALLOWED_FS_SORTS:
            sort_by = "name"
        search_q = str(request.query.get("q") or "").strip()[:120]
        page = _safe_int_param(request.query.get("page"), default=1, min_val=1, max_val=1000)
        page_size = _safe_int_param(request.query.get("page_size"), default=20, min_val=1, max_val=50)

        ws_root = Path(getattr(self.config, "workspace_dir", Path(".")))
        data_dir = Path(getattr(self.config, "data_dir", Path(".")))

        try:
            target_dir = resolve_workspace_path(ws_root, rel_path)
        except (PermissionError, ValueError) as exc:
            logger.warning("Acceso denegado en /webapp/api/fs/list (%s): %s", rel_path, exc)
            return self._json(request, {"error": "path_traversal", "message": "Ruta fuera del espacio permitido."}, status=403)

        if not target_dir.exists() or not target_dir.is_dir():
            return self._json(request, {"error": "not_found", "message": "Carpeta no encontrada."}, status=404)

        try:
            entries = await asyncio.to_thread(list_workspace_dir, ws_root, rel_path, data_dir=data_dir)
            filtered = filter_workspace_entries(entries, flt, search_query=search_q, sort_by=sort_by)
            used_bytes, file_count = await asyncio.to_thread(get_workspace_usage_bytes, ws_root)
        except PermissionError as exc:
            logger.warning("Bloqueo de traversal al listar /ls (%s): %s", rel_path, exc)
            return self._json(request, {"error": "path_traversal", "message": "Ruta fuera del espacio permitido."}, status=403)
        except Exception as exc:
            logger.warning("Error listando /ls en Mini App (%s): %s", rel_path, exc)
            return self._json(request, {"error": "fs_error", "message": "No se pudo leer el directorio."}, status=500)

        total_items = len(filtered)
        total_pages = max(1, math.ceil(total_items / page_size))
        page = min(page, total_pages)
        start = (page - 1) * page_size
        page_entries = filtered[start : start + page_size]

        parent_path = "/".join(parts[:-1]) if parts else ""
        return self._json(
            request,
            {
                "status": "ok",
                "current_path": rel_path,
                "parent_path": parent_path,
                "filter": flt,
                "sort": sort_by,
                "search_query": search_q,
                "page": page,
                "page_size": page_size,
                "total_items": total_items,
                "total_pages": total_pages,
                "usage": {
                    "used_bytes": used_bytes,
                    "file_count": file_count,
                },
                "entries": [
                    {
                        "name": e.name,
                        "rel_path": e.rel_path,
                        "is_dir": bool(e.is_dir),
                        "size": int(e.size or 0),
                        "mtime": float(getattr(e, "mtime", 0.0) or 0.0),
                        "category": str(getattr(e, "category", "other") or "other"),
                        "is_video": bool(getattr(e, "is_video", False)),
                        "is_archive": bool(getattr(e, "is_archive", False)),
                        "is_pinned": bool(getattr(e, "is_pinned", False)),
                        "expires_at": float(getattr(e, "expires_at", 0.0) or 0.0),
                    }
                    for e in page_entries
                ],
            },
        )

    async def handle_admin_logs(self, request: web.Request) -> web.Response:
        _, denied = await self._require_identity(request, require_owner=True)
        if denied is not None:
            return denied
        lines = _safe_int_param(request.query.get("lines"), default=60, min_val=5, max_val=200)
        errors_only = str(request.query.get("errors_only") or "").strip().lower() in {"1", "true", "yes"}
        source_name = str(request.query.get("file") or "bot").strip().lower()
        log_filename = "incidents.log" if source_name == "incidents" else "bot.log"
        data_dir = Path(getattr(self.config, "data_dir", Path(".")))
        content = await asyncio.to_thread(read_redacted_log_tail, data_dir / log_filename, lines, errors_only)
        return self._json(
            request,
            {
                "status": "ok",
                "file": log_filename,
                "errors_only": errors_only,
                "lines_requested": lines,
                "content": redact_secrets(content),
            },
        )

    async def handle_admin_incidents(self, request: web.Request) -> web.Response:
        _, denied = await self._require_identity(request, require_owner=True)
        if denied is not None:
            return denied
        limit = _safe_int_param(request.query.get("limit"), default=20, min_val=1, max_val=50)
        incidents: list[dict[str, Any]] = []
        diagnostics: list[dict[str, Any]] = []
        if self.db is not None and hasattr(self.db, "list_agent_incidents"):
            try:
                recs = await self.db.list_agent_incidents(limit=limit)
                incidents = [
                    {
                        "incident_id": r.incident_id,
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
                logger.warning("Error listando incidentes para Mini App: %s", exc)
        if self.db is not None and hasattr(self.db, "list_agent_diagnostics"):
            try:
                d_recs = await self.db.list_agent_diagnostics(limit=min(limit, 30))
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
                logger.warning("Error listando diagnósticos para Mini App: %s", exc)
        if not incidents:
            data_dir = Path(getattr(self.config, "data_dir", Path(".")))
            incidents = await asyncio.to_thread(read_recent_incidents_from_file, data_dir / "incidents.log", limit)
        return self._json(
            request,
            redact_structure({"status": "ok", "incidents": incidents, "diagnostics": diagnostics}),
        )

    async def handle_admin_audit(self, request: web.Request) -> web.Response:
        _, denied = await self._require_identity(request, require_owner=True)
        if denied is not None:
            return denied
        now = time.monotonic()
        if self._audit_cache is not None and (now - self._audit_cache[0]) < _AUDIT_CACHE_TTL_SEC:
            return self._json(request, self._audit_cache[1])

        checks: list[dict[str, Any]] = []
        summary = "Auditoría no disponible."
        overall = "warn"
        duration_ms = 0
        if self.module_auditor is not None and hasattr(self.module_auditor, "run_full_audit"):
            try:
                report = await self.module_auditor.run_full_audit(trigger="webapp")
                summary = f"{report.ok_count} OK, {report.warn_count} avisos, {report.fail_count} fallos"
                overall = "fail" if report.fail_count > 0 else ("warn" if report.warn_count > 0 else "ok")
                duration_ms = int(getattr(report, "duration_ms", 0) or 0)
                checks = [
                    {
                        "name": str(getattr(c, "name", "")),
                        "status": str(getattr(c, "status", "")),
                        "detail": str(getattr(c, "detail", "")),
                        "duration_ms": int(getattr(c, "duration_ms", 0) or 0),
                    }
                    for c in getattr(report, "checks", [])
                ]
            except Exception as exc:
                logger.warning("Error ejecutando auditoría para Mini App: %s", exc)
                summary = f"Error ejecutando auditoría: {exc}"
                overall = "fail"

        doctor = collect_dependency_doctor(self.config)
        antiflood = collect_antiflood_snapshot(self.config, self.queue_mgr)
        payload = redact_structure(
            {
                "status": "ok",
                "overall": overall,
                "summary": summary,
                "duration_ms": duration_ms,
                "checks": checks,
                "doctor": doctor,
                "antiflood": antiflood,
                "cached_ttl_sec": int(_AUDIT_CACHE_TTL_SEC),
            }
        )
        self._audit_cache = (now, payload)
        return self._json(request, payload)

    async def handle_admin_settings(self, request: web.Request) -> web.Response:
        _, denied = await self._require_identity(request, require_owner=True)
        if denied is not None:
            return denied
        raw_settings: dict[str, Any] = {}
        if self.db is not None and hasattr(self.db, "get_all_settings"):
            try:
                raw_settings = dict(await self.db.get_all_settings() or {})
            except Exception as exc:
                logger.warning("Error leyendo ajustes para Mini App: %s", exc)
                return self._json(request, {"error": "settings_unavailable", "message": "No se pudieron leer los ajustes."}, status=500)

        safe_settings: dict[str, str] = {}
        omitted_count = 0
        for key, value in raw_settings.items():
            clean_key = str(key or "").strip()
            if is_safe_backup_setting_key(clean_key):
                safe_settings[clean_key] = redact_secrets(str(value if value is not None else ""))
            else:
                omitted_count += 1

        runtime = {
            "max_cpu_threads": int(getattr(self.config, "max_cpu_threads", 0) or 0),
            "max_ram_gb": float(getattr(self.config, "max_ram_gb", 0.0) or 0.0),
            "max_disk_gb": float(getattr(self.config, "max_disk_gb", 0.0) or 0.0),
            "max_concurrent_jobs": int(getattr(self.config, "max_concurrent_jobs", 0) or 0),
            "max_user_concurrent_jobs": int(getattr(self.config, "max_user_concurrent_jobs", 0) or 0),
            "large_file_uploader": str(getattr(self.config, "large_file_uploader", "") or ""),
            "default_access_mode": str(getattr(self.config, "default_access_mode", "private") or "private"),
            "webapp_enabled": bool(getattr(self.config, "webapp_enabled", False)),
            "webapp_url": _sanitize_url_no_query(str(getattr(self.config, "webapp_url", "") or "")),
            "webapp_initdata_max_age": int(getattr(self.config, "webapp_initdata_max_age", 3600) or 3600),
        }
        return self._json(
            request,
            {
                "status": "ok",
                "settings": safe_settings,
                "omitted_sensitive_count": omitted_count,
                "runtime": runtime,
            },
        )

    async def handle_admin_users(self, request: web.Request) -> web.Response:
        _, denied = await self._require_identity(request, require_owner=True)
        if denied is not None:
            return denied
        owner_id = int(getattr(self.config, "owner_id", 0) or 0)
        users_out: list[dict[str, Any]] = []
        if self.db is not None and hasattr(self.db, "list_users"):
            try:
                rows = await self.db.list_users()
                for u in rows:
                    uid = int(getattr(u, "user_id", 0) or 0)
                    users_out.append(
                        {
                            "user_id": uid,
                            "username": str(getattr(u, "username", "") or ""),
                            "added_by": int(getattr(u, "added_by", 0) or 0),
                            "added_at": int(getattr(u, "added_at", 0) or 0),
                            "send_as_document": bool(getattr(u, "send_as_document", False)),
                            "auto_mode": bool(getattr(u, "auto_mode", False)),
                            "watermark_pos": str(getattr(u, "watermark_pos", "br") or "br"),
                            "has_custom_thumb": bool(getattr(u, "custom_thumb_file_id", None)),
                            "has_output_channel": bool(getattr(u, "output_channel_id", None)),
                            "has_default_options": bool(getattr(u, "default_options_json", None)),
                            "is_owner": owner_id > 0 and uid == owner_id,
                        }
                    )
            except Exception as exc:
                logger.warning("Error listando usuarios para Mini App: %s", exc)
                return self._json(request, {"error": "users_unavailable", "message": "No se pudo leer la lista de usuarios."}, status=500)
        return self._json(request, {"status": "ok", "total": len(users_out), "users": users_out})

    async def handle_events(self, request: web.Request) -> web.StreamResponse:
        """Canal SSE ligero para estado general y operaciones en tiempo real."""
        identity, denied = await self._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]

        if self._active_sse_clients >= self.max_sse_clients:
            headers = _security_headers(self._cors_origin(request))
            headers["Retry-After"] = "5"
            return web.json_response(
                {"error": "too_many_sse_clients", "message": "Límite de conexiones en vivo alcanzado. Usa polling ligero."},
                status=429,
                headers=headers,
            )

        headers = {
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }
        cors = self._cors_origin(request)
        if cors:
            headers["Access-Control-Allow-Origin"] = cors
            headers["Vary"] = "Origin"

        resp = web.StreamResponse(status=200, headers=headers)
        await resp.prepare(request)
        self._active_sse_clients += 1
        waiter = asyncio.Event()
        self._sse_waiters.add(waiter)
        once_mode = str(request.query.get("once") or "").strip().lower() in {"1", "true", "yes"}
        max_events = _safe_int_param(request.query.get("max_events"), default=0, min_val=0, max_val=100)
        sent_events = 0
        last_digest = ""
        last_ping = time.monotonic()

        try:
            ready_payload = json.dumps(
                {
                    "role": identity.role,
                    "polling_fallback_sec": _DEFAULT_POLLING_FALLBACK_SEC,
                    "interval_sec": self.sse_interval_sec,
                },
                ensure_ascii=False,
            )
            await resp.write(f"retry: 3000\nevent: ready\ndata: {ready_payload}\n\n".encode("utf-8"))

            while True:
                overview = await self._build_overview_payload(identity)
                operations = self._build_operations_payload(identity)
                bundle = {"overview": overview, "operations": operations}
                # Omitir server_time/elapsed_sec/edad de caché del hash para emitir solo cuando haya cambios reales
                raw_res = overview.get("resources")
                res_digest = (
                    {k: v for k, v in raw_res.items() if k not in {"bot_disk_age_sec", "bot_disk_cached"}}
                    if isinstance(raw_res, dict)
                    else raw_res
                )
                digest_basis = {
                    "queue": overview.get("queue"),
                    "workspace": overview.get("workspace"),
                    "resources": res_digest,
                    "active": [
                        (j["job_id"], j["status"], j["stage"], j["progress_pct"])
                        for j in operations.get("active", [])
                    ],
                    "pending": [
                        (j["job_id"], j["status"], j["stage"])
                        for j in operations.get("pending", [])
                    ],
                }
                digest = hashlib.sha1(json.dumps(digest_basis, sort_keys=True).encode("utf-8")).hexdigest()
                if digest != last_digest:
                    last_digest = digest
                    data_str = json.dumps(bundle, ensure_ascii=False)
                    await resp.write(f"event: snapshot\ndata: {data_str}\n\n".encode("utf-8"))
                    sent_events += 1
                    last_ping = time.monotonic()
                elif (time.monotonic() - last_ping) >= self.sse_heartbeat_sec:
                    await resp.write(b": ping\n\n")
                    last_ping = time.monotonic()

                if once_mode or (max_events > 0 and sent_events >= max_events):
                    break
                waiter.clear()
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=self.sse_interval_sec)
                except asyncio.TimeoutError:
                    pass
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            logger.debug("Cliente SSE desconectado (uid=%s).", identity.user_id)
        except Exception as exc:
            logger.warning("Error en stream SSE de Mini App (uid=%s): %s", identity.user_id, exc)
        finally:
            self._sse_waiters.discard(waiter)
            self._active_sse_clients = max(0, self._active_sse_clients - 1)
            try:
                await resp.write_eof()
            except Exception as eof_exc:
                logger.debug("Cierre EOF SSE omitido tras desconexión: %s", eof_exc)
        return resp
