"""Endpoints operativos de escritura y control (Fase 4) para la Telegram Mini App de HydroCompress."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import tempfile
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import web

from core.archive_tools import (
    create_workspace_folder,
    delete_workspace_entries,
    list_workspace_dirs_recursive,
    move_workspace_entry,
    pin_workspace_path,
    register_workspace_ttl,
    rename_workspace_entry,
    resolve_workspace_path,
    unique_workspace_path,
    unpin_workspace_path,
)
from core.database import (
    SAFE_BACKUP_SETTING_KEYS,
    is_safe_backup_setting_key,
    is_sensitive_setting_key,
)
from core.git_updater import pull_from_github_detailed
from core.health_backup import (
    MAX_RESTORE_JSON_BYTES,
    _clean_safe_setting_value,
    build_safe_backup_payload,
    format_restore_report,
    validate_and_merge_backup_payload,
)
from core.incident_reporter import redact_secrets, redact_structure
from core.media_probe import format_mediainfo_full_txt, format_mediainfo_report, probe_media
from core.media_tools import extract_audio_track, generate_screenshot_grid, remux_container
from core.module_auditor import pre_restart_validate
from core.remux_planner import (
    build_default_remux_plan,
    build_remux_ffmpeg_cmd,
    check_remux_compatibility,
)
from core.webapp_auth import WebAppIdentity

logger = logging.getLogger(__name__)

_MAX_JSON_BODY_BYTES = 128 * 1024
_MAX_BACKUP_UPLOAD_BYTES = MAX_RESTORE_JSON_BYTES
_SAFE_ARTIFACT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{2,120}\.(jpg|jpeg|png)$")
_SAFE_BACKUP_FILE_RE = re.compile(r"^hydrocompress_backup_[0-9]{8}_[0-9]{6}_[a-z0-9]{6}\.json$")
_PROTECTED_NAMES = frozenset({
    ".env",
    "bot.db",
    "bot.db-wal",
    "bot.db-shm",
    "bot.db.bak",
    "settings_mirror.json",
    ".hydrocompress_settings_backup.json",
    "workspace_links.json",
    "workspace_pins.json",
    "workspace_ttl.json",
    "webapp_audit.log",
    "webapp_artifacts_registry.json",
})
_PROTECTED_SUFFIXES = (
    ".session",
    ".session-journal",
    ".session-wal",
    ".session-shm",
    ".db",
    ".db-wal",
    ".db-shm",
    ".bak",
)

EDITABLE_SETTINGS_META: tuple[dict[str, Any], ...] = (
    {"key": "access_mode", "label": "Modo de acceso", "type": "select", "options": ["private", "public"]},
    {"key": "max_concurrent_jobs", "label": "Trabajos concurrentes globales", "type": "int", "min": 1, "max": 12},
    {"key": "max_user_concurrent_jobs", "label": "Trabajos concurrentes por usuario", "type": "int", "min": 1, "max": 12},
    {"key": "max_threads", "label": "Hilos FFmpeg máx.", "type": "int", "min": 1, "max": 32},
    {"key": "max_ram_gb", "label": "Límite RAM (GB)", "type": "float", "min": 0.5, "max": 512},
    {"key": "max_disk_gb", "label": "Límite disco (GB)", "type": "float", "min": 5, "max": 100000},
    {"key": "disk_reserve_gb", "label": "Reserva libre disco (GB)", "type": "float", "min": 0.25, "max": 500},
    {"key": "max_extract_gb", "label": "Límite extracción (GB)", "type": "float", "min": 1, "max": 1000},
    {"key": "cpu_limit_mode", "label": "Modo límite CPU", "type": "select", "options": ["auto", "manual"]},
    {"key": "ram_limit_mode", "label": "Modo límite RAM", "type": "select", "options": ["auto", "manual"]},
    {"key": "disk_limit_mode", "label": "Modo límite disco", "type": "select", "options": ["auto", "manual"]},
    {"key": "large_file_uploader", "label": "Subidor >2 GB", "type": "select", "options": ["gofile", "buzzheavier", "direct_http", "split"]},
    {"key": "error_alerts", "label": "Alertas de error (0/1)", "type": "select", "options": ["0", "1"]},
    {"key": "futbol_domain", "label": "Dominio fútbol (sin query)", "type": "text"},
    {"key": "futbol_tz", "label": "Zona horaria fútbol", "type": "text"},
    {"key": "futbol_tg_autorecord", "label": "Autograbación fútbol (0/1)", "type": "select", "options": ["0", "1"]},
    {"key": "public_download_base_url", "label": "URL base descargas /dl/", "type": "text"},
    {"key": "dump_chat_id", "label": "ID chat dump", "type": "int"},
)

_EDITABLE_KEYS = frozenset(item["key"] for item in EDITABLE_SETTINGS_META)


def _is_protected_name(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return True
    if low in _PROTECTED_NAMES:
        return True
    return low.endswith(_PROTECTED_SUFFIXES)


def _normalize_rel_input(raw: Any, *, allow_root: bool = False) -> str:
    if not isinstance(raw, str):
        raise ValueError("Ruta inválida.")
    text = raw.strip()
    if "\x00" in text or "\\" in text or text.startswith("/"):
        raise PermissionError("Ruta no permitida.")
    parts = [p for p in text.split("/") if p]
    if any(p in {".", ".."} for p in parts):
        raise PermissionError("Ruta fuera del espacio permitido.")
    if not parts:
        if allow_root:
            return ""
        raise ValueError("Debes indicar una ruta válida.")
    for p in parts:
        if _is_protected_name(p):
            raise PermissionError("Acceso denegado a archivo protegido del sistema.")
    return "/".join(parts)


def resolve_strict_workspace_path(
    ws_root: Path,
    raw_rel: Any,
    *,
    allow_root: bool = False,
    reject_symlink: bool = True,
) -> tuple[str, Path]:
    """Valida ruta relativa, bloquea traversal y rechaza cualquier enlace simbólico en la cadena."""
    norm_rel = _normalize_rel_input(raw_rel, allow_root=allow_root)
    root_resolved = ws_root.resolve()
    root_resolved.mkdir(parents=True, exist_ok=True)
    if norm_rel and reject_symlink:
        cur = root_resolved
        for part in norm_rel.split("/"):
            cur = cur / part
            if cur.is_symlink():
                raise PermissionError("No se permiten enlaces simbólicos dentro del explorador.")
    target = resolve_workspace_path(root_resolved, norm_rel)
    target_resolved = target.resolve()
    if target_resolved != root_resolved:
        try:
            target_resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise PermissionError("Ruta fuera del espacio autorizado.") from exc
    if norm_rel and reject_symlink and target.is_symlink():
        raise PermissionError("No se permiten enlaces simbólicos.")
    return norm_rel, target


def _validate_setting_value(key: str, raw_value: Any) -> str:
    clean_key = str(key or "").strip()
    if not clean_key:
        raise ValueError("Debes indicar la clave del ajuste.")
    if is_sensitive_setting_key(clean_key):
        raise PermissionError("No está permitido modificar claves sensibles.")
    if clean_key not in _EDITABLE_KEYS or clean_key not in SAFE_BACKUP_SETTING_KEYS:
        raise PermissionError("Esta clave de ajuste no está autorizada para edición.")
    if not is_safe_backup_setting_key(clean_key):
        raise PermissionError("Clave bloqueada por política de seguridad.")
    if clean_key == "futbol_tg_autorecord":
        val = str(raw_value if raw_value is not None else "").strip()
        if val not in {"0", "1"}:
            raise ValueError("futbol_tg_autorecord debe ser '0' o '1'.")
        return val
    return _clean_safe_setting_value(clean_key, raw_value)


def _private_subdir(data_dir: Path, name: str) -> Path:
    resolved = data_dir.resolve()
    if any(part.lower() in {"public", "assets"} for part in resolved.parts):
        raise ValueError("El almacenamiento privado de la Mini App no puede estar en public/ ni assets/.")
    out = resolved / name
    out.mkdir(parents=True, exist_ok=True)
    return out


class WebAppActions:
    """Controlador de acciones operativas seguras reutilizando los motores originales de HydroCompress."""

    def __init__(self, api: Any) -> None:
        self.api = api
        self._rate_buckets: dict[tuple[int, str], deque[float]] = {}
        self._inflight: set[str] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._media_tasks: dict[str, dict[str, Any]] = {}
        self._system_op_active: str | None = None
        self._system_state: dict[str, Any] = {
            "state": "idle",
            "message": "Sin operaciones del sistema en curso.",
            "changed": False,
            "updated_at": 0,
            "detail": "",
        }

    def register_routes(self, app: web.Application) -> None:
        # CORS preflight seguro para cabeceras X-Telegram-Init-Data / Content-Type
        app.router.add_route("OPTIONS", "/webapp/api/{tail:.*}", self.handle_preflight)

        # Operaciones (cancelación)
        app.router.add_post("/webapp/api/operations/cancel", self.handle_cancel_job)
        app.router.add_post("/webapp/api/operations/cancel-mine", self.handle_cancel_mine)
        app.router.add_post("/webapp/api/operations/cancel-all", self.handle_cancel_all)

        # Explorador de archivos (/ls)
        app.router.add_get("/webapp/api/fs/dirs", self.handle_fs_dirs)
        app.router.add_post("/webapp/api/fs/mkdir", self.handle_fs_mkdir)
        app.router.add_post("/webapp/api/fs/rename", self.handle_fs_rename)
        app.router.add_post("/webapp/api/fs/move", self.handle_fs_move)
        app.router.add_post("/webapp/api/fs/pin", self.handle_fs_pin)
        app.router.add_post("/webapp/api/fs/delete", self.handle_fs_delete)

        # Enlaces temporales (/dl/)
        app.router.add_get("/webapp/api/links", self.handle_links_list)
        app.router.add_post("/webapp/api/links/create", self.handle_links_create)
        app.router.add_post("/webapp/api/links/revoke", self.handle_links_revoke)

        # Herramientas multimedia (motores existentes: media_probe, remux_planner, media_tools)
        app.router.add_get("/webapp/api/media/tasks", self.handle_media_tasks)
        app.router.add_post("/webapp/api/media/mediainfo", self.handle_media_mediainfo)
        app.router.add_post("/webapp/api/media/screenshots", self.handle_media_screenshots)
        app.router.add_post("/webapp/api/media/remux", self.handle_media_remux)
        app.router.add_post("/webapp/api/media/audio", self.handle_media_audio)
        app.router.add_post("/webapp/api/media/tasks/cancel", self.handle_media_task_cancel)
        app.router.add_get("/webapp/api/media/artifact/{name}", self.handle_media_artifact)

        # Administración: configuración, usuarios, copias de seguridad y sistema
        app.router.add_get("/webapp/api/admin/settings/schema", self.handle_admin_settings_schema)
        app.router.add_post("/webapp/api/admin/settings", self.handle_admin_settings_update)
        app.router.add_post("/webapp/api/admin/users/add", self.handle_admin_users_add)
        app.router.add_post("/webapp/api/admin/users/remove", self.handle_admin_users_remove)
        app.router.add_get("/webapp/api/admin/backups", self.handle_admin_backups_list)
        app.router.add_post("/webapp/api/admin/backups/create", self.handle_admin_backups_create)
        app.router.add_post("/webapp/api/admin/backups/validate-merge", self.handle_admin_backups_merge)
        app.router.add_get("/webapp/api/admin/backups/{name}/download", self.handle_admin_backups_download)
        app.router.add_get("/webapp/api/admin/system/status", self.handle_admin_system_status)
        app.router.add_post("/webapp/api/admin/system/update", self.handle_admin_system_update)
        app.router.add_post("/webapp/api/admin/system/restart", self.handle_admin_system_restart)

    def _track_task(self, task: asyncio.Task[Any], label: str) -> None:
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    logger.warning("Tarea en segundo plano Mini App (%s) falló: %s", label, exc)

        task.add_done_callback(_done)

    def _audit(self, identity: WebAppIdentity, action: str, target: str, result: str, detail: str = "") -> None:
        safe_target = redact_secrets(str(target or ""))[:240]
        safe_detail = redact_secrets(str(detail or ""))[:300]
        entry = {
            "ts": int(time.time()),
            "user_id": identity.user_id,
            "role": identity.role,
            "action": action,
            "target": safe_target,
            "result": result,
            "detail": safe_detail,
        }
        logger.info("webapp_audit action=%s uid=%s role=%s result=%s target=%s", action, identity.user_id, identity.role, result, safe_target)
        try:
            data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
            if any(part.lower() in {"public", "assets"} for part in data_dir.resolve().parts):
                return
            data_dir.mkdir(parents=True, exist_ok=True)
            log_path = data_dir / "webapp_audit.log"
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("No se pudo escribir webapp_audit.log: %s", exc)

    def _rate_guard(self, request: web.Request, identity: WebAppIdentity, action: str, max_calls: int, window_sec: float) -> web.Response | None:
        now = time.monotonic()
        key = (identity.user_id, action)
        bucket = self._rate_buckets.setdefault(key, deque())
        while bucket and (now - bucket[0]) >= window_sec:
            bucket.popleft()
        if len(bucket) >= max_calls:
            self._audit(identity, action, "", "rate_limited")
            return self.api._json(
                request,
                {"error": "rate_limited", "message": "Demasiadas solicitudes seguidas. Espera unos segundos."},
                status=429,
            )
        bucket.append(now)
        return None

    async def _read_json_body(self, request: web.Request, *, max_bytes: int = _MAX_JSON_BODY_BYTES) -> tuple[dict[str, Any] | None, web.Response | None]:
        try:
            raw = await request.content.read(max_bytes + 1)
        except Exception as exc:
            logger.warning("Error leyendo cuerpo JSON en Mini App: %s", exc)
            return None, self.api._json(request, {"error": "invalid_body", "message": "Cuerpo de solicitud inválido."}, status=400)
        if len(raw) > max_bytes:
            return None, self.api._json(request, {"error": "payload_too_large", "message": "La solicitud excede el tamaño máximo permitido."}, status=413)
        if not raw:
            return {}, None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            logger.warning("JSON inválido en Mini App: %s", exc)
            return None, self.api._json(request, {"error": "invalid_json", "message": "Formato JSON inválido."}, status=400)
        if not isinstance(parsed, dict):
            return None, self.api._json(request, {"error": "invalid_json", "message": "Se esperaba un objeto JSON."}, status=400)
        return parsed, None

    def _begin_inflight(self, request: web.Request, key: str) -> web.Response | None:
        if key in self._inflight:
            return self.api._json(
                request,
                {"error": "duplicate_request", "message": "Ya hay una operación idéntica en curso."},
                status=409,
            )
        self._inflight.add(key)
        return None

    def _end_inflight(self, key: str) -> None:
        self._inflight.discard(key)

    async def handle_preflight(self, request: web.Request) -> web.Response:
        origin = self.api._cors_origin(request)
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }
        if origin:
            headers["Access-Control-Allow-Origin"] = origin
            headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            headers["Access-Control-Allow-Headers"] = "X-Telegram-Init-Data, Authorization, Content-Type"
            headers["Access-Control-Max-Age"] = "600"
            headers["Vary"] = "Origin"
        return web.Response(status=204, headers=headers)

    # ------------------------------------------------------------------
    # OPERACIONES (QueueManager real)
    # ------------------------------------------------------------------
    async def handle_cancel_job(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "ops:cancel", max_calls=20, window_sec=30.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]

        job_id = str(body.get("job_id") or "").strip()
        if not job_id or len(job_id) > 80:
            return self.api._json(request, {"error": "invalid_job_id", "message": "Identificador de tarea inválido."}, status=400)
        if self.api.queue_mgr is None:
            return self.api._json(request, {"error": "queue_unavailable", "message": "La cola no está disponible."}, status=503)

        dedup_key = f"cancel_job:{identity.user_id}:{job_id}"
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup
        try:
            active, pending = self.api.queue_mgr.get_queue_snapshot()
            target = next((j for j in (*active, *pending) if str(getattr(j, "job_id", "")) == job_id), None)
            if target is None:
                return self.api._json(request, {"error": "job_not_found", "message": "La tarea ya no está activa ni en cola."}, status=404)
            target_uid = int(getattr(target, "user_id", 0) or 0)
            if identity.role != "owner" and target_uid != identity.user_id:
                self._audit(identity, "ops:cancel", job_id, "denied_other_user")
                return self.api._json(
                    request,
                    {"error": "forbidden_other_job", "message": "No puedes cancelar tareas de otro usuario."},
                    status=403,
                )
            ok = bool(self.api.queue_mgr.cancel_job(job_id))
            self._audit(identity, "ops:cancel", job_id, "ok" if ok else "not_found")
            self.api.notify_sse_update()
            return self.api._json(request, {"status": "ok", "cancelled": ok, "job_id": job_id})
        finally:
            self._end_inflight(dedup_key)

    async def handle_cancel_mine(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "ops:cancel_mine", max_calls=6, window_sec=30.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        if body.get("confirm") is not True:
            return self.api._json(request, {"error": "confirmation_required", "message": "Debes confirmar la cancelación."}, status=400)
        if self.api.queue_mgr is None:
            return self.api._json(request, {"error": "queue_unavailable", "message": "La cola no está disponible."}, status=503)

        dedup_key = f"cancel_mine:{identity.user_id}"
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup
        try:
            count = int(await self.api.queue_mgr.cancel_user_jobs(identity.user_id))
            self._audit(identity, "ops:cancel_mine", str(identity.user_id), "ok", f"count={count}")
            self.api.notify_sse_update()
            return self.api._json(request, {"status": "ok", "cancelled_count": count})
        finally:
            self._end_inflight(dedup_key)

    async def handle_cancel_all(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "ops:cancel_all", max_calls=4, window_sec=30.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        if body.get("confirm") is not True:
            return self.api._json(request, {"error": "confirmation_required", "message": "Debes confirmar la cancelación global de la cola."}, status=400)
        if self.api.queue_mgr is None:
            return self.api._json(request, {"error": "queue_unavailable", "message": "La cola no está disponible."}, status=503)

        dedup_key = "cancel_all"
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup
        try:
            count = int(await self.api.queue_mgr.cancel_all())
            self._audit(identity, "ops:cancel_all", "global", "ok", f"count={count}")
            self.api.notify_sse_update()
            return self.api._json(request, {"status": "ok", "cancelled_count": count})
        finally:
            self._end_inflight(dedup_key)

    # ------------------------------------------------------------------
    # EXPLORADOR DE ARCHIVOS (/ls)
    # ------------------------------------------------------------------
    async def handle_fs_dirs(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        raw_excl = str(request.query.get("exclude") or "").strip()
        excl: set[str] = set()
        if raw_excl:
            try:
                norm_ex, _ = resolve_strict_workspace_path(
                    Path(getattr(self.api.config, "workspace_dir", Path("."))),
                    raw_excl,
                    allow_root=False,
                )
                excl.add(norm_ex)
            except (PermissionError, ValueError):
                return self.api._json(request, {"error": "invalid_path", "message": "Ruta de exclusión no permitida."}, status=403)
        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        dirs = await asyncio.to_thread(list_workspace_dirs_recursive, ws_root, exclude_rels=excl, max_dirs=80)
        return self.api._json(request, {"status": "ok", "dirs": dirs})

    async def handle_fs_mkdir(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "fs:mkdir", max_calls=20, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]

        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        folder_name = str(body.get("name") or "").strip()
        if (
            not folder_name
            or len(folder_name) > 100
            or "\x00" in folder_name
            or "/" in folder_name
            or "\\" in folder_name
            or ".." in folder_name
            or _is_protected_name(folder_name)
        ):
            return self.api._json(request, {"error": "invalid_name", "message": "Nombre de carpeta inválido o reservado."}, status=400)
        try:
            parent_rel, parent_dir = resolve_strict_workspace_path(ws_root, str(body.get("parent_path") or ""), allow_root=True)
        except (PermissionError, ValueError) as exc:
            self._audit(identity, "fs:mkdir", str(body.get("parent_path") or ""), "denied_path")
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        if not parent_dir.is_dir():
            return self.api._json(request, {"error": "not_found", "message": "La carpeta padre no existe."}, status=404)

        dedup_key = f"mkdir:{parent_rel}:{folder_name.lower()}"
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup
        try:
            candidate = parent_dir / folder_name
            if candidate.exists():
                return self.api._json(request, {"error": "already_exists", "message": "Ya existe una carpeta o archivo con ese nombre."}, status=409)
            rel_created, _ = await asyncio.to_thread(create_workspace_folder, ws_root, parent_rel, folder_name)
            self._audit(identity, "fs:mkdir", rel_created, "ok")
            self.api.notify_sse_update()
            return self.api._json(request, {"status": "ok", "rel_path": rel_created})
        except PermissionError as exc:
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        except ValueError as exc:
            return self.api._json(request, {"error": "invalid_name", "message": str(exc)}, status=400)
        except FileNotFoundError as exc:
            return self.api._json(request, {"error": "not_found", "message": str(exc)}, status=404)
        finally:
            self._end_inflight(dedup_key)

    async def handle_fs_rename(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "fs:rename", max_calls=25, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]

        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        new_name = str(body.get("new_name") or "").strip()
        if not new_name or len(new_name) > 160 or _is_protected_name(new_name):
            return self.api._json(request, {"error": "invalid_name", "message": "Nombre nuevo inválido o reservado."}, status=400)
        try:
            old_rel, old_target = resolve_strict_workspace_path(ws_root, str(body.get("path") or ""), allow_root=False)
        except (PermissionError, ValueError) as exc:
            self._audit(identity, "fs:rename", str(body.get("path") or ""), "denied_path")
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        if not old_target.exists():
            return self.api._json(request, {"error": "not_found", "message": "El elemento no existe."}, status=404)

        dedup_key = f"rename:{old_rel}"
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup
        try:
            new_rel, _ = await asyncio.to_thread(rename_workspace_entry, ws_root, data_dir, old_rel, new_name)
            if self.api.direct_store is not None and hasattr(self.api.direct_store, "rename_workspace_path"):
                self.api.direct_store.rename_workspace_path(old_rel, new_rel)
            self._audit(identity, "fs:rename", f"{old_rel} -> {new_rel}", "ok")
            self.api.notify_sse_update()
            return self.api._json(request, {"status": "ok", "old_path": old_rel, "new_path": new_rel})
        except FileExistsError as exc:
            return self.api._json(request, {"error": "conflict", "message": str(exc)}, status=409)
        except PermissionError as exc:
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        except FileNotFoundError as exc:
            return self.api._json(request, {"error": "not_found", "message": str(exc)}, status=404)
        except ValueError as exc:
            return self.api._json(request, {"error": "invalid_name", "message": str(exc)}, status=400)
        finally:
            self._end_inflight(dedup_key)

    async def handle_fs_move(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "fs:move", max_calls=25, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]

        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        try:
            src_rel, src_target = resolve_strict_workspace_path(ws_root, str(body.get("path") or ""), allow_root=False)
            dest_rel, dest_dir = resolve_strict_workspace_path(ws_root, str(body.get("dest_dir") or ""), allow_root=True)
        except (PermissionError, ValueError) as exc:
            self._audit(identity, "fs:move", str(body.get("path") or ""), "denied_path")
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        if not src_target.exists():
            return self.api._json(request, {"error": "not_found", "message": "El elemento de origen no existe."}, status=404)
        if not dest_dir.is_dir():
            return self.api._json(request, {"error": "not_found", "message": "La carpeta destino no existe."}, status=404)

        dedup_key = f"move:{src_rel}"
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup
        try:
            new_rel, _ = await asyncio.to_thread(move_workspace_entry, ws_root, data_dir, src_rel, dest_rel)
            if self.api.direct_store is not None and hasattr(self.api.direct_store, "rename_workspace_path"):
                self.api.direct_store.rename_workspace_path(src_rel, new_rel)
            self._audit(identity, "fs:move", f"{src_rel} -> {new_rel}", "ok")
            self.api.notify_sse_update()
            return self.api._json(request, {"status": "ok", "old_path": src_rel, "new_path": new_rel})
        except FileExistsError as exc:
            return self.api._json(request, {"error": "conflict", "message": str(exc)}, status=409)
        except PermissionError as exc:
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        except FileNotFoundError as exc:
            return self.api._json(request, {"error": "not_found", "message": str(exc)}, status=404)
        except ValueError as exc:
            return self.api._json(request, {"error": "invalid_move", "message": str(exc)}, status=400)
        finally:
            self._end_inflight(dedup_key)

    async def handle_fs_pin(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "fs:pin", max_calls=30, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]

        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        if not isinstance(body.get("pinned"), bool):
            return self.api._json(request, {"error": "invalid_param", "message": "El campo 'pinned' debe ser booleano."}, status=400)
        pinned = bool(body["pinned"])
        try:
            rel_path, target = resolve_strict_workspace_path(ws_root, str(body.get("path") or ""), allow_root=False)
        except (PermissionError, ValueError) as exc:
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        if not target.exists():
            return self.api._json(request, {"error": "not_found", "message": "El elemento no existe."}, status=404)

        if pinned:
            await asyncio.to_thread(pin_workspace_path, ws_root, data_dir, rel_path)
        else:
            await asyncio.to_thread(unpin_workspace_path, data_dir, rel_path)
        if self.api.direct_store is not None and hasattr(self.api.direct_store, "set_workspace_pin"):
            self.api.direct_store.set_workspace_pin(rel_path, pinned)
        self._audit(identity, "fs:pin" if pinned else "fs:unpin", rel_path, "ok")
        self.api.notify_sse_update()
        return self.api._json(request, {"status": "ok", "path": rel_path, "pinned": pinned})

    async def handle_fs_delete(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "fs:delete", max_calls=12, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        if body.get("confirm") is not True:
            return self.api._json(request, {"error": "confirmation_required", "message": "Debes confirmar la eliminación."}, status=400)
        raw_paths = body.get("paths")
        if not isinstance(raw_paths, list) or not raw_paths or len(raw_paths) > 50:
            return self.api._json(request, {"error": "invalid_paths", "message": "Indica entre 1 y 50 rutas válidas."}, status=400)

        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        validated: list[str] = []
        for rp in raw_paths:
            try:
                norm_rel, _ = resolve_strict_workspace_path(ws_root, rp, allow_root=False)
                if norm_rel not in validated:
                    validated.append(norm_rel)
            except (PermissionError, ValueError) as exc:
                self._audit(identity, "fs:delete", str(rp), "denied_path")
                return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)

        dedup_key = "delete:" + "|".join(sorted(validated))
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup
        try:
            deleted, freed_bytes, failed = await asyncio.to_thread(delete_workspace_entries, ws_root, data_dir, validated)
            if self.api.direct_store is not None and hasattr(self.api.direct_store, "revoke_workspace_path"):
                for rel in validated:
                    self.api.direct_store.revoke_workspace_path(rel)
            self._audit(identity, "fs:delete", ",".join(validated[:5]), "ok", f"deleted={deleted} failed={len(failed)}")
            self.api.notify_sse_update()
            return self.api._json(
                request,
                {
                    "status": "ok",
                    "deleted": deleted,
                    "freed_bytes": freed_bytes,
                    "failed": failed,
                },
            )
        finally:
            self._end_inflight(dedup_key)

    # ------------------------------------------------------------------
    # ENLACES TEMPORALES (/dl/)
    # ------------------------------------------------------------------
    async def handle_links_list(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        store = self.api.direct_store
        if store is None:
            return self.api._json(request, {"status": "ok", "links": []})
        now = time.time()
        base = store.get_effective_base_url().rstrip("/") if hasattr(store, "get_effective_base_url") else ""
        links: list[dict[str, Any]] = []
        raw_map = dict(getattr(store, "_ws_tokens", {}) or {})
        for tok, meta in raw_map.items():
            if not isinstance(meta, dict):
                continue
            rel = str(meta.get("rel_path") or "")
            exp = float(meta.get("expires_at") or 0)
            pinned = bool(meta.get("pinned"))
            owner_uid = int(meta.get("owner_id") or 0)
            if not pinned and exp <= now:
                continue
            if identity.role != "owner" and owner_uid not in {0, identity.user_id}:
                continue
            name = Path(rel).name
            stream_url = f"{base}/dl/{tok}/{name}" if base else f"/dl/{tok}/{name}"
            links.append({
                "token": tok,
                "rel_path": rel,
                "name": name,
                "expires_at": exp,
                "pinned": pinned,
                "owner_id": owner_uid,
                "stream_url": stream_url,
                "download_url": f"{stream_url}?dl=1",
            })
        links.sort(key=lambda x: (not x["pinned"], -x["expires_at"]))
        return self.api._json(request, {"status": "ok", "links": links})

    async def handle_links_create(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "links:create", max_calls=20, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        store = self.api.direct_store
        if store is None or not getattr(store, "enabled", False):
            return self.api._json(request, {"error": "links_disabled", "message": "El servidor de enlaces directos está deshabilitado."}, status=503)

        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        try:
            rel_path, target = resolve_strict_workspace_path(ws_root, str(body.get("path") or ""), allow_root=False)
        except (PermissionError, ValueError) as exc:
            self._audit(identity, "links:create", str(body.get("path") or ""), "denied_path")
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        if not target.is_file():
            return self.api._json(request, {"error": "not_found", "message": "Solo se pueden generar enlaces para archivos existentes."}, status=404)

        try:
            token, stream_url, download_url, exp = store.register_workspace_file(rel_path, owner_id=identity.user_id)
        except PermissionError as exc:
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        except FileNotFoundError as exc:
            return self.api._json(request, {"error": "not_found", "message": str(exc)}, status=404)

        # No guardar token de enlace en log de auditoría
        self._audit(identity, "links:create", rel_path, "ok")
        return self.api._json(
            request,
            {
                "status": "ok",
                "token": token,
                "rel_path": rel_path,
                "stream_url": stream_url,
                "download_url": download_url,
                "expires_at": exp,
            },
        )

    async def handle_links_revoke(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "links:revoke", max_calls=25, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        store = self.api.direct_store
        if store is None:
            return self.api._json(request, {"error": "links_disabled", "message": "Servidor de enlaces no disponible."}, status=503)

        token = str(body.get("token") or "").strip()
        raw_path = body.get("path")
        if token:
            meta = store.get_workspace_entry_by_token(token)
            if meta is None:
                return self.api._json(request, {"error": "not_found", "message": "El enlace no existe o ya expiró."}, status=404)
            owner_uid = int(meta.get("owner_id") or 0)
            if identity.role != "owner" and owner_uid not in {0, identity.user_id}:
                self._audit(identity, "links:revoke", str(meta.get("rel_path") or ""), "denied_other_user")
                return self.api._json(request, {"error": "forbidden", "message": "No puedes revocar enlaces de otro usuario."}, status=403)
            removed = bool(store.revoke_token(token))
            self._audit(identity, "links:revoke", str(meta.get("rel_path") or ""), "ok" if removed else "not_found")
            return self.api._json(request, {"status": "ok", "revoked": 1 if removed else 0})

        if raw_path is not None:
            ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
            try:
                rel_path, _ = resolve_strict_workspace_path(ws_root, raw_path, allow_root=False)
            except (PermissionError, ValueError) as exc:
                return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
            raw_map = dict(getattr(store, "_ws_tokens", {}) or {})
            if identity.role != "owner":
                for tok, meta in raw_map.items():
                    if str(meta.get("rel_path") or "") == rel_path and int(meta.get("owner_id") or 0) not in {0, identity.user_id}:
                        return self.api._json(request, {"error": "forbidden", "message": "No puedes revocar enlaces de otro usuario."}, status=403)
            removed_cnt = int(store.revoke_workspace_path(rel_path))
            self._audit(identity, "links:revoke", rel_path, "ok", f"removed={removed_cnt}")
            return self.api._json(request, {"status": "ok", "revoked": removed_cnt})

        return self.api._json(request, {"error": "missing_target", "message": "Debes indicar 'token' o 'path'."}, status=400)

    # ------------------------------------------------------------------
    # REGISTRO PERSISTENTE DE PROPIEDAD DE ARTEFACTOS MULTIMEDIA
    # ------------------------------------------------------------------
    def _artifacts_registry_path(self) -> Path:
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        art_dir = _private_subdir(data_dir, "webapp_artifacts")
        return art_dir.parent / "webapp_artifacts_registry.json"

    def _load_artifacts_registry(self) -> dict[str, dict[str, Any]]:
        reg_path = self._artifacts_registry_path()
        if not reg_path.exists():
            return {}
        try:
            raw = json.loads(reg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("No se pudo leer el registro de artefactos multimedia (%s); denegando por defecto: %s", reg_path.name, exc)
            return {}
        if not isinstance(raw, dict):
            logger.warning("Formato inválido en el registro de artefactos multimedia (%s); denegando por defecto.", reg_path.name)
            return {}
        out: dict[str, dict[str, Any]] = {}
        for key, val in raw.items():
            if isinstance(key, str) and _SAFE_ARTIFACT_RE.fullmatch(key) and isinstance(val, dict):
                out[key] = val
        return out

    def _save_artifacts_registry(self, data: dict[str, dict[str, Any]]) -> None:
        reg_path = self._artifacts_registry_path()
        reg_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2)
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(reg_path.parent),
                prefix=".artreg_",
                suffix=".tmp",
                delete=False,
            ) as tmp_f:
                tmp_name = tmp_f.name
                tmp_f.write(payload)
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
            os.replace(tmp_name, reg_path)
            tmp_name = None
            try:
                os.chmod(reg_path, 0o600)
            except OSError as exc:
                logger.warning("No se pudieron ajustar permisos 0600 en %s: %s", reg_path.name, exc)
        finally:
            if tmp_name is not None:
                try:
                    Path(tmp_name).unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("No se pudo limpiar temporal del registro de artefactos (%s): %s", tmp_name, exc)

    def register_artifact(
        self,
        *,
        filename: str,
        task_id: str,
        owner_id: int,
        rel_path: str = "",
        status: str = "available",
    ) -> dict[str, Any]:
        if not _SAFE_ARTIFACT_RE.fullmatch(filename):
            raise ValueError("Nombre de artefacto inválido.")
        oid = int(owner_id)
        if oid <= 0:
            raise ValueError("owner_id inválido para el artefacto.")
        record: dict[str, Any] = {
            "filename": filename,
            "task_id": str(task_id or "").strip(),
            "owner_id": oid,
            "created_at": int(time.time()),
            "status": str(status or "available").strip(),
            "rel_path": str(rel_path or "").strip(),
        }
        registry = self._load_artifacts_registry()
        registry[filename] = record
        self._save_artifacts_registry(registry)
        return record

    def _cleanup_missing_artifact(self, filename: str) -> None:
        registry = self._load_artifacts_registry()
        if filename in registry:
            registry.pop(filename, None)
            self._save_artifacts_registry(registry)

    def delete_artifact(self, filename: str) -> bool:
        if not _SAFE_ARTIFACT_RE.fullmatch(filename):
            return False
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        art_dir = _private_subdir(data_dir, "webapp_artifacts")
        raw_candidate = art_dir / filename
        removed_file = False
        if raw_candidate.exists() and not raw_candidate.is_symlink():
            candidate = raw_candidate.resolve()
            try:
                candidate.relative_to(art_dir.resolve())
                if candidate.is_file():
                    candidate.unlink(missing_ok=True)
                    removed_file = True
            except ValueError as exc:
                logger.warning("Intento de eliminar artefacto fuera de directorio permitido (%s): %s", filename, exc)
        registry = self._load_artifacts_registry()
        removed_entry = registry.pop(filename, None) is not None
        if removed_entry:
            self._save_artifacts_registry(registry)
        return removed_file or removed_entry

    # ------------------------------------------------------------------
    # HERRAMIENTAS MULTIMEDIA (reutiliza media_probe, remux_planner, media_tools)
    # ------------------------------------------------------------------
    async def handle_media_tasks(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        items = []
        for task_info in sorted(self._media_tasks.values(), key=lambda t: t["created_at"], reverse=True)[:30]:
            if identity.role != "owner" and task_info["user_id"] != identity.user_id:
                continue
            items.append({
                "task_id": task_info["task_id"],
                "kind": task_info["kind"],
                "source_path": task_info["source_path"],
                "output_path": task_info.get("output_path", ""),
                "artifact_url": task_info.get("artifact_url", ""),
                "status": task_info["status"],
                "message": task_info["message"],
                "created_at": task_info["created_at"],
                "finished_at": task_info.get("finished_at", 0),
                "is_mine": task_info["user_id"] == identity.user_id,
            })
        return self.api._json(request, {"status": "ok", "tasks": items})

    async def handle_media_task_cancel(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        task_id = str(body.get("task_id") or "").strip()
        info = self._media_tasks.get(task_id)
        if info is None:
            return self.api._json(request, {"error": "not_found", "message": "Tarea multimedia no encontrada."}, status=404)
        if identity.role != "owner" and info["user_id"] != identity.user_id:
            return self.api._json(request, {"error": "forbidden", "message": "No puedes cancelar tareas ajenas."}, status=403)
        current_status = str(info.get("status") or "")
        if current_status in {"completed", "failed", "cancelled"}:
            return self.api._json(
                request,
                {
                    "status": "ok",
                    "task_id": task_id,
                    "task_status": current_status,
                    "already_finished": True,
                    "message": "La tarea ya había finalizado.",
                },
            )
        if current_status == "cancelling":
            return self.api._json(
                request,
                {
                    "status": "ok",
                    "task_id": task_id,
                    "task_status": "cancelling",
                    "already_cancelling": True,
                    "message": "La cancelación ya está en curso.",
                },
            )
        ev = info.get("cancel_event")
        if ev is not None:
            ev.set()
        info["status"] = "cancelling"
        info["message"] = "Cancelación solicitada..."
        self._audit(identity, "media:cancel", task_id, "ok")
        self.api.notify_sse_update()
        return self.api._json(
            request,
            {
                "status": "ok",
                "task_id": task_id,
                "task_status": "cancelling",
                "message": "Cancelación solicitada.",
            },
        )

    async def handle_media_mediainfo(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "media:mediainfo", max_calls=12, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        try:
            rel_path, target = resolve_strict_workspace_path(ws_root, str(body.get("path") or ""), allow_root=False)
        except (PermissionError, ValueError) as exc:
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        if not target.is_file():
            return self.api._json(request, {"error": "not_found", "message": "Archivo no encontrado."}, status=404)

        try:
            info = await probe_media(target)
            report_md = format_mediainfo_report(info, filename=target.name)
            full_txt = format_mediainfo_full_txt(info, filename=target.name)
        except Exception as exc:
            logger.warning("Error ejecutando probe_media en Mini App (%s): %s", rel_path, exc)
            return self.api._json(request, {"error": "mediainfo_failed", "message": f"No se pudo analizar el archivo: {exc}"}, status=500)

        self._audit(identity, "media:mediainfo", rel_path, "ok")
        return self.api._json(
            request,
            {
                "status": "ok",
                "rel_path": rel_path,
                "filename": target.name,
                "file_size": int(info.file_size or 0),
                "duration_sec": float(info.duration or 0.0),
                "format_name": str(info.format_name or ""),
                "bitrate_kbps": int(info.bitrate_kbps or 0),
                "video_count": len(info.video_streams),
                "audio_count": len(info.audio_streams),
                "subtitle_count": len(info.subtitle_streams),
                "report": redact_secrets(report_md),
                "full_txt": redact_secrets(full_txt),
            },
        )

    async def handle_media_screenshots(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "media:screenshots", max_calls=6, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        try:
            rel_path, target = resolve_strict_workspace_path(ws_root, str(body.get("path") or ""), allow_root=False)
        except (PermissionError, ValueError) as exc:
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        if not target.is_file():
            return self.api._json(request, {"error": "not_found", "message": "Video no encontrado."}, status=404)

        dedup_key = f"screenshots:{rel_path}"
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup
        out_img: Path | None = None
        try:
            info = await probe_media(target, include_sha256=False)
            if not info.video_streams:
                return self.api._json(request, {"error": "not_a_video", "message": "El archivo no contiene pista de video."}, status=400)
            art_dir = _private_subdir(data_dir, "webapp_artifacts")
            registry = self._load_artifacts_registry()
            task_id = f"ss_{secrets.token_hex(6)}"
            art_name = ""
            for _ in range(10):
                cand_name = f"grid_{int(time.time())}_{secrets.token_hex(8)}.jpg"
                if cand_name not in registry and not (art_dir / cand_name).exists():
                    art_name = cand_name
                    break
            if not art_name:
                return self.api._json(request, {"error": "artifact_collision", "message": "No se pudo asignar un nombre único."}, status=500)
            out_img = art_dir / art_name
            await generate_screenshot_grid(target, out_img, float(info.duration or 60.0), cols=3, rows=3)
            if not out_img.is_file():
                raise RuntimeError("No se generó la imagen de capturas.")
            self.register_artifact(
                filename=art_name,
                task_id=task_id,
                owner_id=identity.user_id,
                rel_path=rel_path,
                status="available",
            )
            self._audit(identity, "media:screenshots", rel_path, "ok")
            return self.api._json(
                request,
                {
                    "status": "ok",
                    "task_id": task_id,
                    "rel_path": rel_path,
                    "artifact_name": art_name,
                    "artifact_url": f"/webapp/api/media/artifact/{art_name}",
                },
            )
        except Exception as exc:
            if out_img is not None:
                try:
                    out_img.unlink(missing_ok=True)
                except OSError as rm_exc:
                    logger.warning("No se pudo limpiar captura parcial (%s): %s", out_img.name, rm_exc)
            logger.warning("Error generando capturas 3x3 en Mini App (%s): %s", rel_path, exc)
            return self.api._json(request, {"error": "screenshots_failed", "message": f"No se pudieron generar las capturas: {exc}"}, status=500)
        finally:
            self._end_inflight(dedup_key)

    async def handle_media_artifact(self, request: web.Request) -> web.StreamResponse:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        name = str(request.match_info.get("name") or "").strip()
        if not _SAFE_ARTIFACT_RE.fullmatch(name):
            return self.api._json(request, {"error": "invalid_name", "message": "Nombre de recurso inválido."}, status=400)
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        art_dir = _private_subdir(data_dir, "webapp_artifacts")
        raw_candidate = art_dir / name
        if raw_candidate.is_symlink():
            return self.api._json(request, {"error": "forbidden", "message": "Acceso denegado."}, status=403)
        candidate = raw_candidate.resolve()
        try:
            candidate.relative_to(art_dir.resolve())
        except ValueError:
            return self.api._json(request, {"error": "forbidden", "message": "Acceso denegado."}, status=403)
        registry = self._load_artifacts_registry()
        record = registry.get(name)
        if record is None or str(record.get("status") or "") != "available":
            return self.api._json(request, {"error": "not_found", "message": "Recurso no encontrado."}, status=404)
        if candidate.is_symlink() or not candidate.is_file():
            self._cleanup_missing_artifact(name)
            return self.api._json(request, {"error": "not_found", "message": "Recurso no encontrado."}, status=404)
        try:
            art_owner_id = int(record.get("owner_id") or 0)
        except (TypeError, ValueError):
            art_owner_id = 0
        if identity.role != "owner" and (art_owner_id <= 0 or art_owner_id != identity.user_id):
            self._audit(identity, "media:artifact", name, "denied_other_user")
            return self.api._json(request, {"error": "forbidden", "message": "No tienes permiso para acceder a este recurso."}, status=403)
        ctype = "image/png" if candidate.suffix.lower() == ".png" else "image/jpeg"
        return web.FileResponse(
            candidate,
            headers={
                "Content-Type": ctype,
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer",
            },
        )

    async def handle_media_remux(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "media:remux", max_calls=6, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        container = str(body.get("container") or "mp4").strip().lower()
        if container not in {"mp4", "mkv"}:
            return self.api._json(request, {"error": "invalid_container", "message": "El contenedor debe ser 'mp4' o 'mkv'."}, status=400)

        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        try:
            rel_path, target = resolve_strict_workspace_path(ws_root, str(body.get("path") or ""), allow_root=False)
        except (PermissionError, ValueError) as exc:
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        if not target.is_file():
            return self.api._json(request, {"error": "not_found", "message": "Video no encontrado."}, status=404)

        dedup_key = f"remux:{rel_path}:{container}"
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup

        task_id = f"mx_{secrets.token_hex(4)}"
        cancel_event = asyncio.Event()
        self._media_tasks[task_id] = {
            "task_id": task_id,
            "user_id": identity.user_id,
            "kind": f"remux_{container}",
            "source_path": rel_path,
            "output_path": "",
            "status": "queued",
            "message": f"Remux a {container.upper()} en cola...",
            "created_at": int(time.time()),
            "finished_at": 0,
            "cancel_event": cancel_event,
        }

        async def _worker() -> None:
            out_path: Path | None = None
            try:
                if cancel_event.is_set():
                    raise asyncio.CancelledError("Remux cancelado antes de iniciar.")
                self._media_tasks[task_id].update({
                    "status": "running",
                    "message": f"Preparando remux a {container.upper()}...",
                })
                self.api.notify_sse_update()
                info = await probe_media(target, include_sha256=False)
                if cancel_event.is_set():
                    raise asyncio.CancelledError("Remux cancelado antes de ejecutar FFmpeg.")
                if not info.video_streams:
                    raise ValueError("El archivo no contiene pista de video.")
                plan = build_default_remux_plan(info, preferred_container=container)
                compat = check_remux_compatibility(info, plan)
                out_name = f"{target.stem}_remux.{container}"
                out_path = unique_workspace_path(target.parent, out_name)
                if not compat.ok:
                    self._media_tasks[task_id]["message"] = f"Remux con avisos: {'; '.join(compat.warnings)[:140]}"
                else:
                    self._media_tasks[task_id]["message"] = f"Remuxeando sin recodificar a {container.upper()}..."
                cmd, _ = build_remux_ffmpeg_cmd(target, out_path, info, plan)
                await remux_container(target, out_path, ffmpeg_cmd=cmd, cancel_event=cancel_event)
                if cancel_event.is_set():
                    raise asyncio.CancelledError("Remux cancelado al finalizar.")
                await asyncio.to_thread(register_workspace_ttl, ws_root, data_dir, out_path)
                out_rel = out_path.resolve().relative_to(ws_root.resolve()).as_posix()
                self._media_tasks[task_id].update({
                    "status": "completed",
                    "output_path": out_rel,
                    "message": f"Remux completado: {out_path.name}",
                    "finished_at": int(time.time()),
                })
                self._audit(identity, "media:remux", f"{rel_path} -> {out_rel}", "ok")
            except asyncio.CancelledError:
                if out_path is not None:
                    out_path.unlink(missing_ok=True)
                self._media_tasks[task_id].update({
                    "status": "cancelled",
                    "output_path": "",
                    "message": "Remux cancelado.",
                    "finished_at": int(time.time()),
                })
                self._audit(identity, "media:remux", rel_path, "cancelled")
            except Exception as exc:
                if out_path is not None:
                    out_path.unlink(missing_ok=True)
                self._media_tasks[task_id].update({
                    "status": "failed",
                    "output_path": "",
                    "message": redact_secrets(str(exc))[:220],
                    "finished_at": int(time.time()),
                })
                logger.warning("Error en remux Mini App (%s): %s", rel_path, exc)
                self._audit(identity, "media:remux", rel_path, "failed", str(exc))
            finally:
                self._media_tasks[task_id]["cancel_event"] = None
                self._end_inflight(dedup_key)
                self.api.notify_sse_update()

        self._track_task(asyncio.create_task(_worker()), f"media_remux_{task_id}")
        self.api.notify_sse_update()
        return self.api._json(request, {"status": "accepted", "task_id": task_id, "kind": f"remux_{container}"}, status=202)

    async def handle_media_audio(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "media:audio", max_calls=6, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        codec = str(body.get("codec") or "opus").strip().lower()
        if codec not in {"opus", "mp3"}:
            return self.api._json(request, {"error": "invalid_codec", "message": "El códec debe ser 'opus' o 'mp3'."}, status=400)

        ws_root = Path(getattr(self.api.config, "workspace_dir", Path(".")))
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        try:
            rel_path, target = resolve_strict_workspace_path(ws_root, str(body.get("path") or ""), allow_root=False)
        except (PermissionError, ValueError) as exc:
            return self.api._json(request, {"error": "path_traversal", "message": str(exc)}, status=403)
        if not target.is_file():
            return self.api._json(request, {"error": "not_found", "message": "Archivo no encontrado."}, status=404)

        dedup_key = f"audio:{rel_path}:{codec}"
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup

        task_id = f"au_{secrets.token_hex(4)}"
        cancel_event = asyncio.Event()
        self._media_tasks[task_id] = {
            "task_id": task_id,
            "user_id": identity.user_id,
            "kind": f"audio_{codec}",
            "source_path": rel_path,
            "output_path": "",
            "status": "queued",
            "message": f"Extracción de audio ({codec.upper()}) en cola...",
            "created_at": int(time.time()),
            "finished_at": 0,
            "cancel_event": cancel_event,
        }

        async def _worker() -> None:
            out_path: Path | None = None
            try:
                if cancel_event.is_set():
                    raise asyncio.CancelledError("Extracción de audio cancelada antes de iniciar.")
                self._media_tasks[task_id].update({
                    "status": "running",
                    "message": f"Extrayendo audio ({codec.upper()})...",
                })
                self.api.notify_sse_update()
                out_path = unique_workspace_path(target.parent, f"{target.stem}.{codec}")
                await extract_audio_track(target, out_path, codec=codec, cancel_event=cancel_event)
                if cancel_event.is_set():
                    raise asyncio.CancelledError("Extracción de audio cancelada al finalizar.")
                await asyncio.to_thread(register_workspace_ttl, ws_root, data_dir, out_path)
                out_rel = out_path.resolve().relative_to(ws_root.resolve()).as_posix()
                self._media_tasks[task_id].update({
                    "status": "completed",
                    "output_path": out_rel,
                    "message": f"Audio extraído: {out_path.name}",
                    "finished_at": int(time.time()),
                })
                self._audit(identity, "media:audio", f"{rel_path} -> {out_rel}", "ok")
            except asyncio.CancelledError:
                if out_path is not None:
                    out_path.unlink(missing_ok=True)
                self._media_tasks[task_id].update({
                    "status": "cancelled",
                    "output_path": "",
                    "message": "Extracción de audio cancelada.",
                    "finished_at": int(time.time()),
                })
                self._audit(identity, "media:audio", rel_path, "cancelled")
            except Exception as exc:
                if out_path is not None:
                    out_path.unlink(missing_ok=True)
                self._media_tasks[task_id].update({
                    "status": "failed",
                    "output_path": "",
                    "message": redact_secrets(str(exc))[:220],
                    "finished_at": int(time.time()),
                })
                logger.warning("Error extrayendo audio Mini App (%s): %s", rel_path, exc)
                self._audit(identity, "media:audio", rel_path, "failed", str(exc))
            finally:
                self._media_tasks[task_id]["cancel_event"] = None
                self._end_inflight(dedup_key)
                self.api.notify_sse_update()

        self._track_task(asyncio.create_task(_worker()), f"media_audio_{task_id}")
        self.api.notify_sse_update()
        return self.api._json(request, {"status": "accepted", "task_id": task_id, "kind": f"audio_{codec}"}, status=202)

    # ------------------------------------------------------------------
    # ADMINISTRACIÓN: AJUSTES SEGUROS
    # ------------------------------------------------------------------
    async def handle_admin_settings_schema(self, request: web.Request) -> web.Response:
        _, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None:
            return denied
        return self.api._json(request, {"status": "ok", "editable": list(EDITABLE_SETTINGS_META)})

    def _apply_runtime_setting(self, key: str, value: str) -> None:
        cfg = self.api.config
        try:
            if key == "access_mode":
                cfg.default_access_mode = value
            elif key == "max_concurrent_jobs":
                v = int(value)
                cfg.max_concurrent_jobs = v
                if self.api.queue_mgr is not None and hasattr(self.api.queue_mgr, "set_concurrency_limit"):
                    self.api.queue_mgr.set_concurrency_limit(v)
            elif key == "max_user_concurrent_jobs":
                v = int(value)
                cfg.max_user_concurrent_jobs = v
            elif key == "max_threads":
                cfg.max_cpu_threads = int(value)
            elif key == "max_ram_gb":
                cfg.max_ram_gb = float(value)
            elif key == "max_disk_gb":
                cfg.max_disk_gb = float(value)
            elif key == "large_file_uploader":
                cfg.large_file_uploader = value
            elif key == "public_download_base_url" and self.api.direct_store is not None:
                self.api.direct_store.set_public_base_url(value)
        except Exception as exc:
            logger.warning("No se pudo reflejar ajuste %s en memoria: %s", key, exc)

    async def handle_admin_settings_update(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "admin:settings:write", max_calls=20, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        if body.get("confirm") is not True:
            return self.api._json(request, {"error": "confirmation_required", "message": "Debes confirmar el cambio de ajuste."}, status=400)
        if self.api.db is None:
            return self.api._json(request, {"error": "db_unavailable", "message": "Base de datos no disponible."}, status=503)

        key = str(body.get("key") or "").strip()
        try:
            clean_val = _validate_setting_value(key, body.get("value"))
        except PermissionError as exc:
            self._audit(identity, "admin:settings:write", key, "denied_sensitive")
            return self.api._json(request, {"error": "forbidden_setting_key", "message": str(exc)}, status=403)
        except ValueError as exc:
            return self.api._json(request, {"error": "invalid_setting_value", "message": str(exc)}, status=400)

        await self.api.db.set_setting(key, clean_val)
        self._apply_runtime_setting(key, clean_val)
        self._audit(identity, "admin:settings:write", key, "ok", f"value={redact_secrets(clean_val)[:80]}")
        self.api.notify_sse_update()
        return self.api._json(request, {"status": "ok", "key": key, "value": clean_val})

    # ------------------------------------------------------------------
    # ADMINISTRACIÓN: USUARIOS
    # ------------------------------------------------------------------
    async def handle_admin_users_add(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "admin:users:add", max_calls=15, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        if self.api.db is None:
            return self.api._json(request, {"error": "db_unavailable", "message": "Base de datos no disponible."}, status=503)

        raw_uid = body.get("user_id")
        if isinstance(raw_uid, bool):
            return self.api._json(request, {"error": "invalid_user_id", "message": "ID de usuario inválido."}, status=400)
        try:
            uid = int(str(raw_uid).strip())
        except (TypeError, ValueError):
            return self.api._json(request, {"error": "invalid_user_id", "message": "ID de usuario debe ser numérico."}, status=400)
        if uid <= 0 or uid > 10**15:
            return self.api._json(request, {"error": "invalid_user_id", "message": "ID de usuario fuera de rango."}, status=400)
        username = str(body.get("username") or "").strip().lstrip("@")[:64]

        await self.api.db.add_user(uid, added_by=identity.user_id, username=username)
        self._audit(identity, "admin:users:add", str(uid), "ok", username)
        return self.api._json(request, {"status": "ok", "user_id": uid, "username": username})

    async def handle_admin_users_remove(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "admin:users:remove", max_calls=15, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        if body.get("confirm") is not True:
            return self.api._json(request, {"error": "confirmation_required", "message": "Debes confirmar la revocación del usuario."}, status=400)
        if self.api.db is None:
            return self.api._json(request, {"error": "db_unavailable", "message": "Base de datos no disponible."}, status=503)

        raw_uid = body.get("user_id")
        if isinstance(raw_uid, bool):
            return self.api._json(request, {"error": "invalid_user_id", "message": "ID de usuario inválido."}, status=400)
        try:
            uid = int(str(raw_uid).strip())
        except (TypeError, ValueError):
            return self.api._json(request, {"error": "invalid_user_id", "message": "ID de usuario debe ser numérico."}, status=400)
        owner_id = int(getattr(self.api.config, "owner_id", 0) or 0)
        if uid <= 0:
            return self.api._json(request, {"error": "invalid_user_id", "message": "ID de usuario inválido."}, status=400)
        if uid == owner_id or uid == identity.user_id:
            self._audit(identity, "admin:users:remove", str(uid), "blocked_owner_protection")
            return self.api._json(request, {"error": "cannot_remove_owner", "message": "No se puede revocar ni degradar al propietario."}, status=403)

        removed = bool(await self.api.db.remove_user(uid))
        self._audit(identity, "admin:users:remove", str(uid), "ok" if removed else "not_found")
        return self.api._json(request, {"status": "ok", "user_id": uid, "removed": removed})

    # ------------------------------------------------------------------
    # ADMINISTRACIÓN: COPIAS DE SEGURIDAD SEGURAS
    # ------------------------------------------------------------------
    async def handle_admin_backups_list(self, request: web.Request) -> web.Response:
        _, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None:
            return denied
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        backup_dir = _private_subdir(data_dir, "backups")
        items: list[dict[str, Any]] = []
        for fp in sorted(backup_dir.iterdir(), key=lambda p: p.name, reverse=True):
            if fp.is_symlink() or not fp.is_file() or not _SAFE_BACKUP_FILE_RE.fullmatch(fp.name):
                continue
            st = fp.stat(follow_symlinks=False)
            items.append({
                "name": fp.name,
                "size": int(st.st_size),
                "created_at": int(st.st_mtime),
                "download_url": f"/webapp/api/admin/backups/{fp.name}/download",
            })
        return self.api._json(request, {"status": "ok", "backups": items[:30]})

    async def handle_admin_backups_create(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "admin:backups:create", max_calls=6, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        if body.get("confirm") is not True:
            return self.api._json(request, {"error": "confirmation_required", "message": "Debes confirmar la creación de la copia de seguridad."}, status=400)
        if self.api.db is None:
            return self.api._json(request, {"error": "db_unavailable", "message": "Base de datos no disponible."}, status=503)

        dedup_key = "backup_create"
        dup = self._begin_inflight(request, dedup_key)
        if dup is not None:
            return dup
        try:
            payload = await build_safe_backup_payload(self.api.db)
            data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
            backup_dir = _private_subdir(data_dir, "backups")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            out_path: Path | None = None
            for _ in range(5):
                cand = backup_dir / f"hydrocompress_backup_{stamp}_{secrets.token_hex(3)}.json"
                try:
                    with cand.open("x", encoding="utf-8") as fh:
                        fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
                    out_path = cand
                    break
                except FileExistsError:
                    continue
            if out_path is None:
                return self.api._json(request, {"error": "backup_collision", "message": "No se pudo generar un nombre único para la copia."}, status=409)
            size = int(out_path.stat(follow_symlinks=False).st_size)
            self._audit(identity, "admin:backups:create", out_path.name, "ok", f"size={size}")
            return self.api._json(
                request,
                {
                    "status": "ok",
                    "name": out_path.name,
                    "size": size,
                    "download_url": f"/webapp/api/admin/backups/{out_path.name}/download",
                    "summary": {
                        "settings_count": len(payload.get("settings") or {}),
                        "omitted_sensitive_keys_count": int(payload.get("omitted_sensitive_keys_count") or 0),
                        "users_count": len(payload.get("users") or []),
                        "watched_channels_count": len(payload.get("watched_channels") or []),
                    },
                },
            )
        except Exception as exc:
            logger.warning("Error creando copia de seguridad desde Mini App: %s", exc)
            return self.api._json(request, {"error": "backup_failed", "message": "No se pudo generar la copia de seguridad."}, status=500)
        finally:
            self._end_inflight(dedup_key)

    async def handle_admin_backups_download(self, request: web.Request) -> web.StreamResponse:
        identity, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        name = str(request.match_info.get("name") or "").strip()
        if not _SAFE_BACKUP_FILE_RE.fullmatch(name):
            return self.api._json(request, {"error": "invalid_name", "message": "Nombre de copia inválido."}, status=400)
        data_dir = Path(getattr(self.api.config, "data_dir", Path(".")))
        backup_dir = _private_subdir(data_dir, "backups")
        raw_candidate = backup_dir / name
        if raw_candidate.is_symlink():
            return self.api._json(request, {"error": "forbidden", "message": "Acceso denegado."}, status=403)
        candidate = raw_candidate.resolve()
        try:
            candidate.relative_to(backup_dir.resolve())
        except ValueError:
            return self.api._json(request, {"error": "forbidden", "message": "Acceso denegado."}, status=403)
        if candidate.is_symlink() or not candidate.is_file():
            return self.api._json(request, {"error": "not_found", "message": "Copia de seguridad no encontrada."}, status=404)
        self._audit(identity, "admin:backups:download", name, "ok")
        return web.FileResponse(
            candidate,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Content-Disposition": f'attachment; filename="{name}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer",
            },
        )

    async def handle_admin_backups_merge(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "admin:backups:merge", max_calls=4, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request, max_bytes=_MAX_BACKUP_UPLOAD_BYTES)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        if body.get("confirm") is not True:
            return self.api._json(request, {"error": "confirmation_required", "message": "Debes confirmar la validación e importación."}, status=400)
        if self.api.db is None:
            return self.api._json(request, {"error": "db_unavailable", "message": "Base de datos no disponible."}, status=503)
        raw_payload = body.get("payload")
        try:
            report = await validate_and_merge_backup_payload(self.api.db, raw_payload)
        except ValueError as exc:
            return self.api._json(request, {"error": "invalid_backup", "message": str(exc)}, status=400)
        self._audit(identity, "admin:backups:merge", "payload", "ok", f"settings+={report.settings_added} users+={report.users_added}")
        return self.api._json(
            request,
            {
                "status": "ok",
                "summary": format_restore_report(report),
                "settings_added": report.settings_added,
                "users_added": report.users_added,
                "skipped_sensitive_or_unknown": report.skipped_sensitive_or_unknown,
            },
        )

    # ------------------------------------------------------------------
    # ADMINISTRACIÓN: ACTUALIZACIONES Y REINICIO SEGURO
    # ------------------------------------------------------------------
    async def handle_admin_system_status(self, request: web.Request) -> web.Response:
        _, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None:
            return denied
        return self.api._json(
            request,
            redact_structure({
                "status": "ok",
                "active_operation": self._system_op_active,
                "can_restart": self.api.on_restart_requested is not None,
                **self._system_state,
            }),
        )

    async def handle_admin_system_update(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "admin:system:update", max_calls=2, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        if body.get("confirm") is not True:
            return self.api._json(request, {"error": "confirmation_required", "message": "Debes confirmar la actualización del bot."}, status=400)
        if self._system_op_active is not None:
            return self.api._json(
                request,
                {"error": "system_op_in_progress", "message": f"Ya hay una operación en curso ({self._system_op_active})."},
                status=409,
            )

        custom_note = str(body.get("custom_note") or "").strip()[:200]
        self._system_op_active = "update"
        self._system_state = {
            "state": "updating",
            "message": "Descargando última versión desde GitHub...",
            "changed": False,
            "updated_at": int(time.time()),
            "detail": "",
        }
        self._audit(identity, "admin:system:update", "bot", "started")

        async def _run_update() -> None:
            try:
                base_dir = Path(getattr(self.api.config, "base_dir", Path(".")))
                ok, msg, changed, _summary = await pull_from_github_detailed(
                    Path.cwd(),
                    app_dir=base_dir,
                    custom_note=custom_note,
                )
                if not ok:
                    self._system_state = {
                        "state": "error",
                        "message": redact_secrets(msg)[:260],
                        "changed": False,
                        "updated_at": int(time.time()),
                        "detail": "",
                    }
                    self._audit(identity, "admin:system:update", "bot", "error", msg)
                    return
                if not changed:
                    self._system_state = {
                        "state": "up_to_date",
                        "message": redact_secrets(msg)[:260],
                        "changed": False,
                        "updated_at": int(time.time()),
                        "detail": "",
                    }
                    self._audit(identity, "admin:system:update", "bot", "up_to_date")
                    return

                self._system_state = {
                    "state": "validating",
                    "message": "Actualización descargada. Validando sintaxis e imports...",
                    "changed": True,
                    "updated_at": int(time.time()),
                    "detail": "",
                }
                valid, errs = await pre_restart_validate(base_dir)
                if not valid:
                    self._system_state = {
                        "state": "error",
                        "message": "Actualización descargada pero falló validación pre-reinicio.",
                        "changed": True,
                        "updated_at": int(time.time()),
                        "detail": redact_secrets("; ".join(errs[:6]))[:400],
                    }
                    self._audit(identity, "admin:system:update", "bot", "validation_failed", "; ".join(errs[:3]))
                    return

                if self.api.db is not None:
                    await self.api.db.set_setting("pending_post_update_audit", "1")
                    await self.api.db.set_setting("pending_update_channel_notice", custom_note)
                    if hasattr(self.api.db, "checkpoint"):
                        await self.api.db.checkpoint(backup=True)

                if self.api.on_restart_requested is not None:
                    self._system_state = {
                        "state": "restarting",
                        "message": "Validación OK. Reiniciando bot ahora (la conexión se interrumpirá brevemente).",
                        "changed": True,
                        "updated_at": int(time.time()),
                        "detail": redact_secrets(msg)[:260],
                    }
                    self._audit(identity, "admin:system:update", "bot", "restarting")
                    await asyncio.sleep(1.0)
                    await self.api.on_restart_requested()
                else:
                    self._system_state = {
                        "state": "updated_no_restart",
                        "message": "Actualización aplicada. Reinicio automático no conectado en este entorno.",
                        "changed": True,
                        "updated_at": int(time.time()),
                        "detail": redact_secrets(msg)[:260],
                    }
                    self._audit(identity, "admin:system:update", "bot", "updated_no_restart")
            except Exception as exc:
                logger.warning("Error durante actualización desde Mini App: %s", exc)
                self._system_state = {
                    "state": "error",
                    "message": redact_secrets(str(exc))[:260],
                    "changed": False,
                    "updated_at": int(time.time()),
                    "detail": "",
                }
                self._audit(identity, "admin:system:update", "bot", "exception", str(exc))
            finally:
                if self._system_state.get("state") != "restarting":
                    self._system_op_active = None

        self._track_task(asyncio.create_task(_run_update()), "system_update")
        return self.api._json(request, {"status": "accepted", **self._system_state}, status=202)

    async def handle_admin_system_restart(self, request: web.Request) -> web.Response:
        identity, denied = await self.api._require_identity(request, require_owner=True)
        if denied is not None or identity is None:
            return denied  # type: ignore[return-value]
        rg = self._rate_guard(request, identity, "admin:system:restart", max_calls=2, window_sec=60.0)
        if rg is not None:
            return rg
        body, err = await self._read_json_body(request)
        if err is not None or body is None:
            return err  # type: ignore[return-value]
        if body.get("confirm") is not True:
            return self.api._json(request, {"error": "confirmation_required", "message": "Debes confirmar el reinicio del bot."}, status=400)
        if self._system_op_active is not None:
            return self.api._json(
                request,
                {"error": "system_op_in_progress", "message": f"No se puede reiniciar mientras hay una operación en curso ({self._system_op_active})."},
                status=409,
            )
        if self.api.on_restart_requested is None:
            return self.api._json(request, {"error": "restart_unavailable", "message": "El supervisor de reinicio no está disponible."}, status=503)

        self._system_op_active = "restart"
        self._system_state = {
            "state": "restarting",
            "message": "Reinicio iniciado. La conexión puede interrumpirse durante unos segundos.",
            "changed": False,
            "updated_at": int(time.time()),
            "detail": "",
        }
        self._audit(identity, "admin:system:restart", "bot", "scheduled")

        async def _do_restart() -> None:
            try:
                if self.api.db is not None and hasattr(self.api.db, "checkpoint"):
                    await self.api.db.checkpoint(backup=True)
                await asyncio.sleep(1.0)
                await self.api.on_restart_requested()
            except Exception as exc:
                logger.warning("Error ejecutando reinicio desde Mini App: %s", exc)
                self._system_op_active = None
                self._system_state = {
                    "state": "error",
                    "message": redact_secrets(str(exc))[:260],
                    "changed": False,
                    "updated_at": int(time.time()),
                    "detail": "",
                }

        self._track_task(asyncio.create_task(_do_restart()), "system_restart")
        return self.api._json(request, {"status": "accepted", **self._system_state}, status=202)
