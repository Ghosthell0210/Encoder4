"""Monitor de consumo real de RAM, CPU y disco por video + telemetría instantánea /live."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import posixpath
import re
import shutil
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

logger = logging.getLogger(__name__)

_MAX_SANE_CGROUP_BYTES = 1 << 45
_MIN_SANE_CGROUP_BYTES = 128 * 1024 * 1024
_DEFAULT_STORAGE_CACHE_TTL_SEC = 30.0
_ERROR_STORAGE_CACHE_TTL_SEC = 5.0
_STORAGE_CACHE_LOCK = threading.Lock()
_STORAGE_CACHE: dict[tuple[str, ...], tuple[float, dict[str, Any]]] = {}


@dataclass(slots=True)
class JobResourceMetrics:
    peak_ram_bytes: int = 0
    avg_ram_bytes: int = 0
    peak_cpu_pct: float = 0.0
    avg_cpu_pct: float = 0.0
    peak_disk_bytes: int = 0
    samples: int = 0


@dataclass(slots=True)
class LiveProcUsage:
    cpu_pct: float = 0.0
    ram_bytes: int = 0


@dataclass(slots=True)
class LiveSnapshot:
    bot_tree_cpu_pct: float
    host_cpu_pct: float
    bot_tree_ram_bytes: int
    host_ram_used_bytes: int
    host_ram_total_bytes: int
    temp_disk_bytes: int
    cache_disk_bytes: int
    cache_count: int
    disk_free_bytes: int
    uptime_sec: float
    per_job: dict[str, LiveProcUsage] = field(default_factory=dict)


@dataclass(slots=True)
class OwnerTelemetry:
    cpu_pct: float
    ram_used_bytes: int
    ram_total_bytes: int
    bot_ram_bytes: int
    disk_free_bytes: int
    disk_total_bytes: int
    active_threads: int = 0
    container_ram_bytes: int | None = None
    container_ram_limit_bytes: int | None = None
    container_ram_source: str = "unavailable"
    container_ram_limit_source: str = "unavailable"
    bot_ram_available: bool = True
    bot_disk_used_bytes: int | None = None
    bot_disk_limit_bytes: int | None = None
    bot_disk_limit_source: str = "unavailable"
    bot_disk_error: str | None = None
    bot_disk_cached: bool = False
    bot_disk_age_sec: float = 0.0


_CPU_PRIMED = False


def reset_bot_storage_cache() -> None:
    """Limpia la caché TTL de escaneo de almacenamiento del bot."""
    with _STORAGE_CACHE_LOCK:
        _STORAGE_CACHE.clear()


def _read_cgroup_inactive_file_bytes(stat_path: Path, keys: tuple[str, ...]) -> int:
    """Lee memoria caché inactiva de cgroup memory.stat si el archivo existe y es legible."""
    if not stat_path.is_file():
        return 0
    try:
        content = stat_path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.debug("No se pudo leer %s: %s", stat_path, exc)
        return 0
    for line in content.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in keys:
            try:
                val = int(parts[1])
                if val >= 0:
                    return val
            except ValueError as exc:
                logger.warning("Valor inválido en %s (%s): %s", stat_path, parts[0], exc)
                return 0
    return 0


def _normalize_cgroup_posix_path(raw: str) -> str | None:
    cleaned = str(raw or "").strip()
    if not cleaned.startswith("/"):
        return None
    norm = posixpath.normpath(cleaned)
    if not norm.startswith("/"):
        return None
    parts = [p for p in norm.split("/") if p]
    if any(p == ".." for p in parts):
        return None
    return norm


def _resolve_relative_cgroup_subpath(mount_root: str, cgroup_path: str) -> str | None:
    """Calcula la ruta relativa del proceso dentro del montaje cgroup o None si no es verificable."""
    m_root = _normalize_cgroup_posix_path(mount_root)
    cg_path = _normalize_cgroup_posix_path(cgroup_path)
    if m_root is None or cg_path is None:
        return None
    if cg_path == "/" or cg_path == m_root:
        return ""
    if m_root == "/":
        return cg_path.lstrip("/")
    prefix = m_root.rstrip("/") + "/"
    if cg_path.startswith(prefix):
        return cg_path[len(prefix) :]
    return None


def _parse_proc_cgroup(proc_cgroup_path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    content = proc_cgroup_path.read_text(encoding="utf-8")
    for line in content.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hier_id, controllers, cg_path = parts
        if hier_id == "0" and controllers == "":
            result["v2"] = cg_path.strip()
        elif "memory" in [c.strip() for c in controllers.split(",") if c.strip()]:
            result["v1"] = cg_path.strip()
    return result


def _unescape_mountinfo_field(raw: str) -> str:
    """Decodifica escapes octales de /proc/self/mountinfo (ej. \\040 -> espacio, \\134 -> \\)."""
    if "\\" not in raw:
        return raw
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), raw)


def _cgroup_dir_has_memory_files(version: str, target: Path) -> bool:
    if version == "v2":
        return (target / "memory.current").is_file() or (target / "memory.max").is_file()
    if version == "v1":
        return (target / "memory.usage_in_bytes").is_file() or (target / "memory.limit_in_bytes").is_file()
    return False


def _parse_proc_mountinfo(mountinfo_path: Path) -> dict[str, tuple[str, str]]:
    mounts: dict[str, tuple[str, str]] = {}
    content = mountinfo_path.read_text(encoding="utf-8")
    for line in content.splitlines():
        if " - " not in line:
            continue
        left_raw, right_raw = line.split(" - ", 1)
        left = left_raw.split()
        right = right_raw.split()
        if len(left) < 5 or len(right) < 3:
            continue
        mount_root = _unescape_mountinfo_field(left[3])
        mount_point = _unescape_mountinfo_field(left[4])
        fstype = right[0]
        super_opts = {opt.strip() for opt in right[2].split(",") if opt.strip()}
        if fstype == "cgroup2" and "v2" not in mounts:
            mounts["v2"] = (mount_root, mount_point)
        elif fstype == "cgroup" and "memory" in super_opts and "v1" not in mounts:
            mounts["v1"] = (mount_root, mount_point)
    return mounts


def _resolve_effective_cgroup_dir(
    *,
    cgroup_root: Path | None = None,
    proc_cgroup_path: Path | None = None,
    mountinfo_path: Path | None = None,
) -> tuple[str | None, Path | None, str]:
    """Resuelve (versión, directorio_cgroup_del_proceso, motivo_si_falla) sin caer en la raíz del host."""
    # Si un test pasa cgroup_root explícito sin archivos proc, usar ese directorio sintético directo.
    if cgroup_root is not None and proc_cgroup_path is None and mountinfo_path is None:
        cg_override = Path(cgroup_root)
        if (cg_override / "memory.current").is_file() or (cg_override / "memory.max").is_file():
            return "v2", cg_override, ""
        if (cg_override / "memory").is_dir():
            return "v1", cg_override / "memory", ""
        return None, None, "cgroup_override_sin_archivos"

    p_cg = Path(proc_cgroup_path) if proc_cgroup_path is not None else Path("/proc/self/cgroup")
    p_mi = Path(mountinfo_path) if mountinfo_path is not None else Path("/proc/self/mountinfo")
    try:
        cg_entries = _parse_proc_cgroup(p_cg)
    except OSError as exc:
        logger.warning("No se pudo leer %s para resolver cgroup del proceso: %s", p_cg, exc)
        return None, None, "proc_cgroup_ilegible"
    try:
        mounts = _parse_proc_mountinfo(p_mi)
    except OSError as exc:
        logger.warning("No se pudo leer %s para resolver montaje cgroup: %s", p_mi, exc)
        return None, None, "mountinfo_ilegible"

    last_reason = "cgroup_no_detectado"
    saw_candidate = False
    for version in ("v2", "v1"):
        cg_path = cg_entries.get(version)
        mount_info = mounts.get(version)
        if not cg_path or not mount_info:
            continue
        saw_candidate = True
        mount_root, mount_point = mount_info
        sub = _resolve_relative_cgroup_subpath(mount_root, cg_path)
        if sub is None:
            logger.warning(
                "No se pudo mapear cgroup %s (%s) dentro de mount_root=%s; se evita leer la raíz del host.",
                version,
                cg_path,
                mount_root,
            )
            last_reason = "cgroup_mount_mismatch"
            continue
        if cgroup_root is not None:
            base = Path(cgroup_root) if version == "v2" else (Path(cgroup_root) / "memory")
        else:
            base = Path(mount_point)
        try:
            base_resolved = base.resolve()
            target = (base / sub).resolve() if sub else base_resolved
        except OSError as exc:
            logger.warning("No se pudo resolver directorio cgroup (%s/%s): %s", base, sub, exc)
            last_reason = "cgroup_resolve_error"
            continue
        if target != base_resolved and base_resolved not in target.parents:
            logger.warning("Ruta cgroup fuera del montaje esperado (%s -> %s); descartada.", base_resolved, target)
            last_reason = "cgroup_path_escape"
            continue
        if not target.is_dir():
            logger.warning(
                "Directorio cgroup efectivo (%s) no existe o no es accesible; se evita leer la raíz del host.",
                target,
            )
            last_reason = "cgroup_dir_inaccesible"
            continue
        if not _cgroup_dir_has_memory_files(version, target):
            logger.warning(
                "Directorio cgroup %s (%s) no expone archivos de memoria; se continúa comprobando alternativa.",
                version,
                target,
            )
            last_reason = f"cgroup_{version}_sin_metricas_memoria"
            continue
        return version, target, ""

    if not saw_candidate:
        logger.warning("No se detectó entrada cgroup de memoria válida en %s / %s.", p_cg, p_mi)
    return None, None, last_reason


def read_container_ram_metrics(
    *,
    config: Any = None,
    cgroup_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
    proc_cgroup_path: Path | None = None,
    mountinfo_path: Path | None = None,
) -> dict[str, Any]:
    """Lee consumo RAM del contenedor (cgroup v2/v1 resuelto vía proc) y límite asignado sin mezclar RAM física del host."""
    env = environ if environ is not None else os.environ
    cg_version, cg_dir, cg_reason = _resolve_effective_cgroup_dir(
        cgroup_root=cgroup_root,
        proc_cgroup_path=proc_cgroup_path,
        mountinfo_path=mountinfo_path,
    )

    used_bytes: int | None = None
    used_source = "unavailable"
    limit_bytes: int | None = None
    limit_source = "unavailable"

    if cg_version == "v2" and cg_dir is not None:
        v2_cur = cg_dir / "memory.current"
        if v2_cur.is_file():
            try:
                raw_val = int(v2_cur.read_text(encoding="utf-8").strip())
                if raw_val >= 0:
                    inactive = _read_cgroup_inactive_file_bytes(cg_dir / "memory.stat", ("inactive_file",))
                    used_bytes = max(0, raw_val - inactive) if inactive <= raw_val else raw_val
                    used_source = "cgroup_v2"
            except (OSError, ValueError) as exc:
                logger.warning("No se pudo leer consumo RAM cgroup v2 (%s): %s", v2_cur, exc)
        v2_max = cg_dir / "memory.max"
        if v2_max.is_file():
            try:
                raw_max = v2_max.read_text(encoding="utf-8").strip()
                if raw_max and raw_max != "max":
                    parsed_max = int(raw_max)
                    if _MIN_SANE_CGROUP_BYTES <= parsed_max < _MAX_SANE_CGROUP_BYTES:
                        limit_bytes = parsed_max
                        limit_source = "cgroup_v2"
            except (OSError, ValueError) as exc:
                logger.warning("No se pudo leer límite RAM cgroup v2 (%s): %s", v2_max, exc)
    elif cg_version == "v1" and cg_dir is not None:
        v1_cur = cg_dir / "memory.usage_in_bytes"
        if v1_cur.is_file():
            try:
                raw_val = int(v1_cur.read_text(encoding="utf-8").strip())
                if raw_val >= 0:
                    inactive = _read_cgroup_inactive_file_bytes(
                        cg_dir / "memory.stat",
                        ("total_inactive_file", "inactive_file"),
                    )
                    used_bytes = max(0, raw_val - inactive) if inactive <= raw_val else raw_val
                    used_source = "cgroup_v1"
            except (OSError, ValueError) as exc:
                logger.warning("No se pudo leer consumo RAM cgroup v1 (%s): %s", v1_cur, exc)
        v1_max = cg_dir / "memory.limit_in_bytes"
        if v1_max.is_file():
            try:
                parsed_max = int(v1_max.read_text(encoding="utf-8").strip())
                if _MIN_SANE_CGROUP_BYTES <= parsed_max < _MAX_SANE_CGROUP_BYTES:
                    limit_bytes = parsed_max
                    limit_source = "cgroup_v1"
            except (OSError, ValueError) as exc:
                logger.warning("No se pudo leer límite RAM cgroup v1 (%s): %s", v1_max, exc)
    elif cg_reason:
        logger.debug("Consumo RAM de contenedor no disponible (%s).", cg_reason)

    if limit_bytes is None:
        srv_mem_raw = str(env.get("SERVER_MEMORY", "") or "").strip()
        if srv_mem_raw:
            try:
                mib = float(srv_mem_raw)
                if math.isfinite(mib) and 128.0 <= mib < 1024 * 1024:
                    limit_bytes = int(round(mib * 1024 * 1024))
                    limit_source = "env_server_memory"
            except ValueError as exc:
                logger.warning("SERVER_MEMORY inválido (%r): %s", srv_mem_raw, exc)

    if limit_bytes is None and config is not None:
        ram_mode = str(getattr(config, "ram_limit_mode", "auto") or "auto").strip().lower()
        max_ram_gb = float(getattr(config, "max_ram_gb", 0.0) or 0.0)
        if ram_mode == "manual" and math.isfinite(max_ram_gb) and max_ram_gb > 0:
            limit_bytes = int(round(max_ram_gb * (1024**3)))
            limit_source = "config_manual"

    return {
        "container_ram_bytes": used_bytes,
        "container_ram_limit_bytes": limit_bytes,
        "container_ram_source": used_source,
        "container_ram_limit_source": limit_source,
    }


def _filter_and_deduplicate_storage_roots(paths: list[Path | str | None]) -> tuple[list[Path], list[Path]]:
    """Excluye raíces symlink (y descendientes léxicos de estas) antes de resolver y deduplicar."""
    raw_entries: list[Path] = []
    for raw in paths:
        if raw is None or str(raw).strip() == "":
            continue
        raw_entries.append(Path(os.path.normpath(os.path.abspath(str(raw)))))

    symlink_roots: list[Path] = []
    for p in raw_entries:
        try:
            if os.path.islink(p):
                if p not in symlink_roots:
                    symlink_roots.append(p)
                logger.warning("Raíz de almacenamiento symlink excluida sin seguir destino: %s", p)
        except OSError as exc:
            logger.warning("No se pudo comprobar si la ruta es symlink (%s): %s", p, exc)

    unique: list[Path] = []
    for p in raw_entries:
        if any(p == sr or sr in p.parents for sr in symlink_roots):
            if p not in symlink_roots:
                logger.warning("Subruta bajo raíz symlink excluida sin seguir destino: %s", p)
            continue
        try:
            resolved = p.resolve()
        except OSError as exc:
            logger.warning("No se pudo resolver ruta de almacenamiento (%s): %s", p, exc)
            continue
        if resolved not in unique:
            unique.append(resolved)

    top_dirs: list[Path] = []
    for cand in sorted(unique, key=lambda item: len(item.parts)):
        if any(cand == parent or parent in cand.parents for parent in top_dirs):
            continue
        top_dirs.append(cand)
    return top_dirs, symlink_roots


def deduplicate_storage_roots(paths: list[Path | str | None]) -> list[Path]:
    """Resuelve rutas candidatas seguras (sin raíces symlink) y elimina subdirectorios anidados."""
    top_dirs, _ = _filter_and_deduplicate_storage_roots(paths)
    return top_dirs


def _scan_path_bytes_checked(path: Path) -> tuple[int, int, str | None]:
    """Suma bytes reales dentro de un directorio/archivo sin seguir symlinks y reporta errores."""
    try:
        st = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return 0, 0, None
    except OSError as exc:
        logger.warning("Error accediendo a ruta de almacenamiento (%s): %s", path, exc)
        return 0, 1, str(exc)

    if os.path.islink(path):
        logger.warning("Enlace simbólico omitido en escaneo de almacenamiento: %s", path)
        return 0, 0, None
    if not os.path.isdir(path):
        return int(st.st_size), 0, None

    total = 0
    errors = 0
    first_err: str | None = None
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError as exc:
                        errors += 1
                        if first_err is None:
                            first_err = str(exc)
                        logger.warning("Error leyendo entrada de almacenamiento (%s): %s", entry.path, exc)
        except OSError as exc:
            errors += 1
            if first_err is None:
                first_err = str(exc)
            logger.warning("Error escaneando directorio (%s): %s", current, exc)
    return total, errors, first_err


def _compute_bot_disk_quota(config: Any, environ: Mapping[str, str]) -> tuple[int | None, str]:
    quota_bytes: int | None = None
    quota_source = "unavailable"
    srv_disk_raw = str(environ.get("SERVER_DISK", "") or "").strip()
    if srv_disk_raw:
        try:
            mib = float(srv_disk_raw)
            if math.isfinite(mib) and mib >= 128.0:
                quota_bytes = int(round(mib * 1024 * 1024))
                quota_source = "env_server_disk"
        except ValueError as exc:
            logger.warning("SERVER_DISK inválido (%r): %s", srv_disk_raw, exc)

    if quota_bytes is None and config is not None:
        disk_mode = str(getattr(config, "disk_limit_mode", "auto") or "auto").strip().lower()
        max_disk_gb = float(getattr(config, "max_disk_gb", 0.0) or 0.0)
        if disk_mode == "manual" and math.isfinite(max_disk_gb) and max_disk_gb > 0:
            quota_bytes = int(round(max_disk_gb * (1024**3)))
            quota_source = "config_manual"

    return quota_bytes, quota_source


def measure_bot_storage_metrics(
    *,
    config: Any = None,
    storage_paths: list[Path | str | None] | None = None,
    environ: Mapping[str, str] | None = None,
    cache_ttl_sec: float = 0.0,
) -> dict[str, Any]:
    """Mide almacenamiento ocupado por la instancia completa del bot y cuota real si existe."""
    env = environ if environ is not None else os.environ

    if storage_paths is not None:
        raw_candidates = list(storage_paths)
    elif config is not None:
        raw_candidates = [
            getattr(config, "base_dir", None),
            getattr(config, "data_dir", None),
            getattr(config, "workspace_dir", None),
            getattr(config, "work_dir", None),
            getattr(config, "links_dir", None),
            getattr(config, "bin_dir", None),
        ]
    else:
        raw_candidates = []

    quota_bytes, quota_source = _compute_bot_disk_quota(config, env)
    ttl = max(0.0, float(cache_ttl_sec or 0.0))
    cache_key = tuple(os.path.normpath(os.path.abspath(str(p))) for p in raw_candidates if p is not None and str(p).strip() != "")
    now_mono = time.monotonic()

    if ttl > 0.0:
        with _STORAGE_CACHE_LOCK:
            cached_entry = _STORAGE_CACHE.get(cache_key)
            if cached_entry is not None:
                cached_ts, cached_scan = cached_entry
                age_sec = max(0.0, now_mono - cached_ts)
                eff_ttl = min(ttl, _ERROR_STORAGE_CACHE_TTL_SEC) if cached_scan.get("bot_disk_error") else ttl
                if age_sec < eff_ttl:
                    return {
                        "bot_disk_used_bytes": cached_scan["bot_disk_used_bytes"],
                        "bot_disk_limit_bytes": quota_bytes,
                        "bot_disk_limit_source": quota_source,
                        "bot_disk_error": cached_scan["bot_disk_error"],
                        "bot_disk_cached": True,
                        "bot_disk_age_sec": round(age_sec, 1),
                    }

    roots, symlink_roots = _filter_and_deduplicate_storage_roots(raw_candidates)
    total_used = 0
    total_errors = 0
    first_error: str | None = None
    readable_roots = 0

    for root in roots:
        root_bytes, root_errs, root_err_msg = _scan_path_bytes_checked(root)
        total_used += root_bytes
        if root_errs == 0 and root.exists():
            readable_roots += 1
        elif root_bytes > 0:
            readable_roots += 1
        total_errors += root_errs
        if first_error is None and root_err_msg:
            first_error = root_err_msg

    if not roots and symlink_roots:
        bot_disk_used_bytes: int | None = None
        bot_disk_error: str | None = f"raíces symlink excluidas ({len(symlink_roots)})"
    elif not roots:
        bot_disk_used_bytes = None
        bot_disk_error = "sin_rutas_configuradas"
    elif total_errors > 0 and readable_roots == 0:
        bot_disk_used_bytes = None
        bot_disk_error = first_error or "error_lectura_almacenamiento"
    elif total_errors > 0:
        bot_disk_used_bytes = total_used
        bot_disk_error = f"lectura parcial ({total_errors} entrada(s) inaccesibles)"
    elif symlink_roots:
        bot_disk_used_bytes = total_used
        bot_disk_error = f"raíz symlink excluida ({len(symlink_roots)})"
    else:
        bot_disk_used_bytes = total_used
        bot_disk_error = None

    scan_result = {
        "bot_disk_used_bytes": bot_disk_used_bytes,
        "bot_disk_error": bot_disk_error,
    }
    if ttl > 0.0:
        with _STORAGE_CACHE_LOCK:
            _STORAGE_CACHE[cache_key] = (now_mono, scan_result)

    return {
        "bot_disk_used_bytes": bot_disk_used_bytes,
        "bot_disk_limit_bytes": quota_bytes,
        "bot_disk_limit_source": quota_source,
        "bot_disk_error": bot_disk_error,
        "bot_disk_cached": False,
        "bot_disk_age_sec": 0.0,
    }


def quick_owner_telemetry(
    work_dir: Path,
    active_threads: int = 0,
    *,
    config: Any = None,
    cgroup_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
    proc_cgroup_path: Path | None = None,
    mountinfo_path: Path | None = None,
    storage_cache_ttl_sec: float = _DEFAULT_STORAGE_CACHE_TTL_SEC,
) -> OwnerTelemetry:
    """Captura telemetría instantánea (host legacy + métricas reales de contenedor/bot)."""
    global _CPU_PRIMED
    if not _CPU_PRIMED:
        with contextlib.suppress(Exception):
            psutil.cpu_percent(interval=None)
        _CPU_PRIMED = True

    host_cpu = 0.0
    try:
        host_cpu = float(psutil.cpu_percent(interval=None))
    except Exception as exc:
        logger.debug("No se pudo leer CPU host: %s", exc)

    vm_used = 0
    vm_total = 0
    try:
        vm = psutil.virtual_memory()
        vm_used = int(vm.used)
        vm_total = int(vm.total)
    except Exception as exc:
        logger.debug("No se pudo leer RAM virtual host: %s", exc)

    bot_ram = 0
    bot_ram_available = True
    try:
        root = psutil.Process()
        bot_ram += int(root.memory_info().rss)
        for child in root.children(recursive=True):
            try:
                bot_ram += int(child.memory_info().rss)
            except psutil.Error:
                continue
    except psutil.Error as exc:
        bot_ram_available = False
        logger.warning("No se pudo leer RSS del árbol de procesos del bot: %s", exc)

    disk_free = 0
    disk_total = 0
    try:
        du = shutil.disk_usage(work_dir if work_dir.exists() else Path.cwd())
        disk_free = int(du.free)
        disk_total = int(du.total)
    except OSError as exc:
        logger.debug("No se pudo leer statvfs en %s: %s", work_dir, exc)

    ram_metrics = read_container_ram_metrics(
        config=config,
        cgroup_root=cgroup_root,
        environ=environ,
        proc_cgroup_path=proc_cgroup_path,
        mountinfo_path=mountinfo_path,
    )
    storage_paths = None if config is not None else [work_dir]
    disk_metrics = measure_bot_storage_metrics(
        config=config,
        storage_paths=storage_paths,
        environ=environ,
        cache_ttl_sec=storage_cache_ttl_sec,
    )

    return OwnerTelemetry(
        cpu_pct=round(max(0.0, host_cpu), 1),
        ram_used_bytes=vm_used,
        ram_total_bytes=vm_total,
        bot_ram_bytes=bot_ram,
        disk_free_bytes=disk_free,
        disk_total_bytes=disk_total,
        active_threads=max(0, int(active_threads)),
        container_ram_bytes=ram_metrics["container_ram_bytes"],
        container_ram_limit_bytes=ram_metrics["container_ram_limit_bytes"],
        container_ram_source=ram_metrics["container_ram_source"],
        container_ram_limit_source=ram_metrics["container_ram_limit_source"],
        bot_ram_available=bot_ram_available,
        bot_disk_used_bytes=disk_metrics["bot_disk_used_bytes"],
        bot_disk_limit_bytes=disk_metrics["bot_disk_limit_bytes"],
        bot_disk_limit_source=disk_metrics["bot_disk_limit_source"],
        bot_disk_error=disk_metrics["bot_disk_error"],
        bot_disk_cached=bool(disk_metrics["bot_disk_cached"]),
        bot_disk_age_sec=float(disk_metrics["bot_disk_age_sec"]),
    )


def fast_dir_bytes(path: Path | None) -> int:
    """Calcula el tamaño de una carpeta/archivo usando os.scandir (bajo overhead)."""
    if path is None:
        return 0
    try:
        st = path.stat()
    except OSError:
        return 0
    if not os.path.isdir(path):
        return int(st.st_size)

    total = 0
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def recommended_panel_specs(
    max_ram_bytes: int,
    max_cpu_pct: float,
    max_disk_bytes: int,
) -> tuple[float, int, float]:
    """Calcula especificaciones seguras sugeridas para Pelican/Pterodactyl."""
    ram_gib_raw = (max_ram_bytes * 1.5 + 256 * 1024 * 1024) / (1024**3)
    ram_gib = max(1.0, math.ceil(ram_gib_raw * 2.0) / 2.0)

    cpu_pct = max(100, int(math.ceil(max(max_cpu_pct, 50.0) / 100.0) * 100))

    disk_gib_raw = (max_disk_bytes * 1.5) / (1024**3) + 2.0
    disk_gib = max(5.0, float(math.ceil(disk_gib_raw)))
    return ram_gib, cpu_pct, disk_gib


def _sample_live_sync(
    work_dir: Path,
    links_dir: Path,
    bot_start_time: float,
    job_pids: dict[str, int],
) -> LiveSnapshot:
    root = psutil.Process()
    procs: list[psutil.Process] = [root]
    with contextlib.suppress(psutil.Error):
        procs.extend(root.children(recursive=True))

    proc_by_pid: dict[int, psutil.Process] = {p.pid: p for p in procs}
    psutil.cpu_percent(interval=None)
    for p in procs:
        with contextlib.suppress(psutil.Error):
            p.cpu_percent(interval=None)

    time.sleep(0.25)

    host_cpu = float(psutil.cpu_percent(interval=None))
    total_cpu = 0.0
    total_ram = 0
    pid_metrics: dict[int, LiveProcUsage] = {}

    max_sane_cpu = float(max(1, os.cpu_count() or 16) * 100)
    for pid, p in proc_by_pid.items():
        try:
            cpu_v = min(max_sane_cpu, max(0.0, float(p.cpu_percent(interval=None))))
            ram_v = int(p.memory_info().rss)
            total_cpu += cpu_v
            total_ram += ram_v
            pid_metrics[pid] = LiveProcUsage(cpu_pct=round(cpu_v, 1), ram_bytes=ram_v)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    total_cpu = min(max_sane_cpu, total_cpu)

    per_job: dict[str, LiveProcUsage] = {}
    for jid, pid in job_pids.items():
        if pid in pid_metrics:
            per_job[jid] = pid_metrics[jid]

    vm = psutil.virtual_memory()
    disk = shutil.disk_usage(work_dir)
    temp_bytes = fast_dir_bytes(work_dir) + fast_dir_bytes(links_dir)
    cache_root = work_dir / "_cache"
    cache_bytes = fast_dir_bytes(cache_root)
    cache_count = 0
    if cache_root.exists():
        with contextlib.suppress(OSError):
            cache_count = sum(1 for _ in os.scandir(cache_root))

    return LiveSnapshot(
        bot_tree_cpu_pct=round(total_cpu, 1),
        host_cpu_pct=round(host_cpu, 1),
        bot_tree_ram_bytes=total_ram,
        host_ram_used_bytes=int(vm.used),
        host_ram_total_bytes=int(vm.total),
        temp_disk_bytes=temp_bytes,
        cache_disk_bytes=cache_bytes,
        cache_count=cache_count,
        disk_free_bytes=int(disk.free),
        uptime_sec=max(0.0, time.time() - bot_start_time),
        per_job=per_job,
    )


async def sample_live_resources(
    work_dir: Path,
    links_dir: Path,
    bot_start_time: float,
    job_pids: dict[str, int],
) -> LiveSnapshot:
    """Toma una fotografía no bloqueante de CPU, RAM, disco y procesos FFmpeg para /live."""
    return await asyncio.to_thread(
        _sample_live_sync,
        work_dir,
        links_dir,
        bot_start_time,
        dict(job_pids),
    )


class JobResourceMonitor:
    """Mide en segundo plano picos y promedios de RAM, CPU y disco de un trabajo."""

    def __init__(
        self,
        watch_dirs: list[Path],
        interval_sec: float = 1.0,
    ) -> None:
        self._watch_dirs = watch_dirs
        self._interval = max(0.5, interval_sec)
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._root_proc = psutil.Process()
        self._tracked_procs: dict[int, psutil.Process] = {}
        self._last_cpu_ts: dict[int, float] = {}
        self._max_sane_cpu = float(max(1, os.cpu_count() or 16) * 100)

        self._peak_ram = 0
        self._sum_ram = 0
        self._peak_cpu = 0.0
        self._sum_cpu = 0.0
        self._peak_disk = 0
        self._samples = 0

    def add_watch_path(self, path: Path) -> None:
        if path not in self._watch_dirs:
            self._watch_dirs.append(path)

    def start(self) -> None:
        now = time.monotonic()
        with contextlib.suppress(psutil.Error):
            self._root_proc.cpu_percent(interval=None)
        self._tracked_procs[self._root_proc.pid] = self._root_proc
        self._last_cpu_ts[self._root_proc.pid] = now
        self._task = asyncio.create_task(self._sample_loop())

    def _collect_once(self) -> None:
        now = time.monotonic()
        current_procs: list[psutil.Process] = [self._root_proc]
        with contextlib.suppress(psutil.Error):
            current_procs.extend(self._root_proc.children(recursive=True))

        alive_pids: set[int] = set()
        total_ram = 0
        total_cpu = 0.0

        for proc in current_procs:
            pid = proc.pid
            alive_pids.add(pid)
            cached = self._tracked_procs.get(pid)
            if cached is None:
                try:
                    proc.cpu_percent(interval=None)
                    total_ram += int(proc.memory_info().rss)
                    self._tracked_procs[pid] = proc
                    self._last_cpu_ts[pid] = now
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    pass
                continue

            try:
                mem = cached.memory_info()
                total_ram += int(mem.rss)
                last_ts = self._last_cpu_ts.get(pid, 0.0)
                if now - last_ts >= 0.25:
                    cpu_val = float(cached.cpu_percent(interval=None))
                    self._last_cpu_ts[pid] = now
                    if 0.0 <= cpu_val <= self._max_sane_cpu:
                        total_cpu += cpu_val
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                self._tracked_procs.pop(pid, None)
                self._last_cpu_ts.pop(pid, None)

        for stale_pid in list(self._tracked_procs.keys()):
            if stale_pid not in alive_pids:
                self._tracked_procs.pop(stale_pid, None)
                self._last_cpu_ts.pop(stale_pid, None)

        total_cpu = min(self._max_sane_cpu, total_cpu)

        seen_paths: set[Path] = set()
        total_disk = 0
        for p in self._watch_dirs:
            rp = p.resolve()
            if rp not in seen_paths:
                seen_paths.add(rp)
                total_disk += fast_dir_bytes(rp)

        self._samples += 1
        self._sum_ram += total_ram
        self._sum_cpu += total_cpu
        if total_ram > self._peak_ram:
            self._peak_ram = total_ram
        if total_cpu > self._peak_cpu:
            self._peak_cpu = total_cpu
        if total_disk > self._peak_disk:
            self._peak_disk = total_disk

    async def _sample_loop(self) -> None:
        while not self._stop_event.is_set():
            await asyncio.to_thread(self._collect_once)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                continue

    async def stop(self) -> JobResourceMetrics:
        self._stop_event.set()
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

        if self._samples == 0:
            await asyncio.to_thread(self._collect_once)

        count = max(1, self._samples)
        return JobResourceMetrics(
            peak_ram_bytes=self._peak_ram,
            avg_ram_bytes=int(self._sum_ram / count),
            peak_cpu_pct=round(self._peak_cpu, 1),
            avg_cpu_pct=round(self._sum_cpu / count, 1),
            peak_disk_bytes=self._peak_disk,
            samples=self._samples,
        )
