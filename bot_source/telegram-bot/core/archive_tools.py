"""Explorador seguro de archivos /ls y extractor rootless ZIP/TAR/7z/RAR."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import tarfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

from core.ffmpeg_bootstrap import _detect_unrar, ensure_7zz, ensure_rar, ensure_unrar

logger = logging.getLogger("hydrocompress.archives")

ARCHIVE_EXTENSIONS = {
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".gz",
    ".tgz",
    ".bz2",
    ".xz",
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".z01",
    ".r00",
    ".001",
}
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".ts", ".m4v", ".3gp"}

_MULTIPART_RAR_RE = re.compile(r"^(.+)\.part0*(\d+)\.rar$", re.IGNORECASE)
_MULTIPART_SEQ_RE = re.compile(r"^(.+\.(?:zip|7z|rar|tar))\.(0*\d{2,3})$", re.IGNORECASE)
_MULTIPART_GENERIC_001_RE = re.compile(r"^(.+)\.(0*\d{3})$", re.IGNORECASE)
_MULTIPART_Z_RE = re.compile(r"^(.+)\.z(\d{2})$", re.IGNORECASE)
_MULTIPART_R_RE = re.compile(r"^(.+)\.r(\d{2})$", re.IGNORECASE)

SPLIT_ARCHIVE_PRESETS_MB: tuple[int, ...] = (0, 100, 500, 1024, 1900, 3900)


def is_secondary_multipart_member(path: Path) -> bool:
    """Devuelve True si el archivo es una parte secundaria (ej. .part2.rar, .002, .r00, .z01)."""
    name = path.name
    m_rar = _MULTIPART_RAR_RE.match(name)
    if m_rar:
        return int(m_rar.group(2)) > 1
    m_seq = _MULTIPART_SEQ_RE.match(name)
    if m_seq:
        return int(m_seq.group(2)) > 1
    m_gen = _MULTIPART_GENERIC_001_RE.match(name)
    if m_gen:
        return int(m_gen.group(2)) > 1
    if _MULTIPART_Z_RE.match(name) or _MULTIPART_R_RE.match(name):
        return True
    return False


def format_archive_split_label(split_mb: int) -> str:
    """Formatea el tamaño de volumen para etiquetas de UI."""
    mb = int(split_mb or 0)
    if mb <= 0:
        return "Sin dividir"
    if mb == 1024:
        return "1 GB"
    if mb == 1900:
        return "1.9 GB"
    if mb == 3900:
        return "3.9 GB"
    if mb >= 1024 and mb % 1024 == 0:
        return f"{mb // 1024} GB"
    return f"{mb} MB"


def format_archive_preview_name(stem: str, fmt: str, split_mb: int = 0) -> str:
    """Genera vista previa del nombre de salida (incluyendo sufijo de primera parte si se divide)."""
    norm_fmt = (fmt or "zip").strip().lower()
    if norm_fmt not in {"zip", "7z", "rar"}:
        norm_fmt = "zip"
    if int(split_mb or 0) > 0:
        if norm_fmt == "rar":
            return f"{stem}.part1.rar"
        return f"{stem}.{norm_fmt}.001"
    return f"{stem}.{norm_fmt}"


def _is_rar_archive(path: Path, fmt: str = "") -> bool:
    if (fmt or "").strip().lower() == "rar":
        return True
    low = path.name.lower()
    return low.endswith(".rar") or bool(_MULTIPART_RAR_RE.match(path.name)) or bool(_MULTIPART_R_RE.match(path.name))


def _natural_part_sort_key(path: Path) -> tuple[str, int, str]:
    name = path.name
    m_rar = _MULTIPART_RAR_RE.match(name)
    if m_rar:
        return (m_rar.group(1).lower(), int(m_rar.group(2)), name.lower())
    m_seq = _MULTIPART_SEQ_RE.match(name)
    if m_seq:
        return (m_seq.group(1).lower(), int(m_seq.group(2)), name.lower())
    m_gen = _MULTIPART_GENERIC_001_RE.match(name)
    if m_gen:
        return (m_gen.group(1).lower(), int(m_gen.group(2)), name.lower())
    return (name.lower(), 0, name.lower())


def _mask_secret(text: str, secret: str | None) -> str:
    clean = (secret or "").strip()
    if not clean:
        return text
    return text.replace(clean, "***")


DEFAULT_WORKSPACE_TTL_HOURS: float = 48.0
_TTL_FILENAME = "workspace_ttl.json"
_PINS_FILENAME = "workspace_pins.json"
_APK_EXTENSIONS = {".apk", ".xapk", ".apkm", ".apks"}
_GAME_ARCHIVE_EXTRA_EXTS = {".iso", ".img", ".bin", ".exe", ".msi"}


@dataclass(slots=True)
class WorkspaceEntry:
    name: str
    rel_path: str
    is_dir: bool
    size: int
    is_archive: bool
    is_video: bool
    ttl_remaining_sec: int = 0
    is_pinned: bool = False
    category: str = "other"  # dir | apk | video | archive | other
    mtime: float = 0.0


def unique_workspace_path(workspace_root: Path, filename: str) -> Path:
    """Devuelve una ruta segura y sin colisiones dentro de workspace_root."""
    root = workspace_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    raw = (filename or "archivo.bin").strip()
    raw = re.sub(r"[®™©]+", "", raw)
    raw = re.sub(r"[:/\\|]+", " ", raw)
    clean = "".join(c if c.isalnum() or c in " -_.()[]" else " " for c in raw)
    clean = re.sub(r"_+", "_", clean)
    clean = " ".join(clean.split()).strip(" ._")
    if not clean:
        clean = "archivo.bin"
    candidate = resolve_workspace_path(root, clean)
    if not candidate.exists():
        return candidate
    stem = candidate.stem[:96] or "archivo"
    suffix = candidate.suffix
    idx = 2
    while True:
        alt = resolve_workspace_path(root, f"{stem} ({idx}){suffix}")
        if not alt.exists():
            return alt
        idx += 1


def _ttl_file(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / _TTL_FILENAME


def _pins_file(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / _PINS_FILENAME


def _norm_rel_posix(rel_path: str) -> str:
    return (rel_path or "").strip().replace("\\", "/").strip("/")


def load_workspace_pins(data_dir: Path) -> set[str]:
    fp = _pins_file(data_dir)
    if not fp.is_file():
        return set()
    try:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return set()
        return {_norm_rel_posix(str(x)) for x in raw if _norm_rel_posix(str(x))}
    except Exception:
        return set()


def _save_workspace_pins(data_dir: Path, pins: set[str]) -> None:
    fp = _pins_file(data_dir)
    tmp = fp.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(sorted(pins), indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(fp)
    except OSError as exc:
        logger.debug("No se pudo guardar %s: %s", fp, exc)
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def is_workspace_pinned(data_dir: Path, rel_path: str) -> bool:
    norm = _norm_rel_posix(rel_path)
    if not norm:
        return False
    pins = load_workspace_pins(data_dir)
    if norm in pins:
        return True
    parts = norm.split("/")
    for i in range(1, len(parts)):
        if "/".join(parts[:i]) in pins:
            return True
    return False


def pin_workspace_path(workspace_root: Path, data_dir: Path, rel_path: str) -> str:
    target = resolve_workspace_path(workspace_root, rel_path)
    if not target.exists():
        raise FileNotFoundError("El archivo solicitado no existe en /ls.")
    norm = target.resolve().relative_to(workspace_root.resolve()).as_posix()
    pins = load_workspace_pins(data_dir)
    pins.add(norm)
    _save_workspace_pins(data_dir, pins)
    return norm


def unpin_workspace_path(data_dir: Path, rel_path: str) -> None:
    norm = _norm_rel_posix(rel_path)
    if not norm:
        return
    pins = load_workspace_pins(data_dir)
    prefix = f"{norm}/"
    changed = False
    for p in list(pins):
        if p == norm or p.startswith(prefix):
            pins.discard(p)
            changed = True
    if changed:
        _save_workspace_pins(data_dir, pins)


def load_workspace_ttl(data_dir: Path) -> dict[str, float]:
    fp = _ttl_file(data_dir)
    if not fp.is_file():
        return {}
    try:
        raw = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        out: dict[str, float] = {}
        for k, v in raw.items():
            key = str(k or "").strip().replace("\\", "/").lstrip("/")
            if not key:
                continue
            with contextlib.suppress(TypeError, ValueError):
                ts = float(v)
                if ts > 0:
                    out[key] = ts
        return out
    except Exception:
        return {}


def _save_workspace_ttl(data_dir: Path, mapping: dict[str, float]) -> None:
    fp = _ttl_file(data_dir)
    tmp = fp.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(mapping, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(fp)
    except OSError as exc:
        logger.debug("No se pudo guardar %s: %s", fp, exc)
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def register_workspace_ttl(
    workspace_root: Path,
    data_dir: Path,
    saved_path: Path,
    ttl_hours: float = DEFAULT_WORKSPACE_TTL_HOURS,
) -> float:
    """Registra la expiración (48h por defecto) de un archivo guardado en /ls."""
    root = workspace_root.resolve()
    rel = saved_path.resolve().relative_to(root).as_posix()
    expires_at = time.time() + max(0.01, float(ttl_hours)) * 3600.0
    mapping = load_workspace_ttl(data_dir)
    mapping[rel] = expires_at
    _save_workspace_ttl(data_dir, mapping)
    return expires_at


def remove_workspace_ttl(data_dir: Path, rel_path: str) -> None:
    norm = _norm_rel_posix(rel_path)
    if not norm:
        return
    mapping = load_workspace_ttl(data_dir)
    changed = False
    prefix = f"{norm}/"
    for k in list(mapping.keys()):
        if k == norm or k.startswith(prefix):
            mapping.pop(k, None)
            changed = True
    if changed:
        _save_workspace_ttl(data_dir, mapping)
    unpin_workspace_path(data_dir, norm)


def rename_workspace_entry(
    workspace_root: Path,
    data_dir: Path,
    old_rel_path: str,
    new_name: str,
) -> tuple[str, Path]:
    """Renombra un archivo o carpeta dentro de /ls preservando extensión y metadatos (TTL y pin)."""
    root = workspace_root.resolve()
    old_target = resolve_workspace_path(root, old_rel_path)
    if not old_target.exists():
        raise FileNotFoundError("El elemento original ya no existe en /ls.")
    old_rel = old_target.resolve().relative_to(root).as_posix()

    raw_new = (new_name or "").strip()
    if not raw_new or "/" in raw_new or "\\" in raw_new or raw_new in {".", ".."} or ".." in raw_new:
        raise ValueError("Nombre inválido (no uses barras ni '..').")
    clean_new = re.sub(r"[®™©]+", "", raw_new)
    clean_new = re.sub(r"[:*?\"><|]+", " ", clean_new)
    clean_new = "".join(c if c.isalnum() or c in " -_.()[]" else " " for c in clean_new)
    clean_new = re.sub(r"_+", "_", clean_new)
    clean_new = " ".join(clean_new.split()).strip(" .")
    if not clean_new:
        raise ValueError("El nombre nuevo no contiene caracteres válidos.")

    if old_target.is_file() and old_target.suffix and not Path(clean_new).suffix:
        clean_new = f"{clean_new}{old_target.suffix}"

    new_target = (old_target.parent / clean_new).resolve()
    try:
        new_target.relative_to(root)
    except ValueError as exc:
        raise PermissionError("Ruta resultante fuera del espacio de trabajo permitido.") from exc

    new_rel = new_target.relative_to(root).as_posix()
    if new_target == old_target:
        return new_rel, new_target
    if new_target.exists():
        raise FileExistsError(f"Ya existe un elemento llamado '{clean_new}' en esa carpeta.")

    old_target.replace(new_target)
    _migrate_workspace_meta_prefix(data_dir, old_rel, new_rel)
    return new_rel, new_target


def _migrate_workspace_meta_prefix(data_dir: Path, old_rel: str, new_rel: str) -> None:
    """Migra entradas de TTL y pines tras renombrar o mover un archivo/carpeta."""
    old_norm = _norm_rel_posix(old_rel)
    new_norm = _norm_rel_posix(new_rel)
    if not old_norm or not new_norm or old_norm == new_norm:
        return
    old_prefix = f"{old_norm}/"
    ttl_map = load_workspace_ttl(data_dir)
    ttl_changed = False
    for k in list(ttl_map.keys()):
        if k == old_norm:
            ttl_map[new_norm] = ttl_map.pop(k)
            ttl_changed = True
        elif k.startswith(old_prefix):
            ttl_map[f"{new_norm}/{k[len(old_prefix):]}"] = ttl_map.pop(k)
            ttl_changed = True
    if ttl_changed:
        _save_workspace_ttl(data_dir, ttl_map)

    pins = load_workspace_pins(data_dir)
    pins_changed = False
    for p in list(pins):
        if p == old_norm:
            pins.discard(p)
            pins.add(new_norm)
            pins_changed = True
        elif p.startswith(old_prefix):
            pins.discard(p)
            pins.add(f"{new_norm}/{p[len(old_prefix):]}")
            pins_changed = True
    if pins_changed:
        _save_workspace_pins(data_dir, pins)


def create_workspace_folder(
    workspace_root: Path,
    parent_rel: str,
    folder_name: str,
) -> tuple[str, Path]:
    """Crea una subcarpeta segura dentro de workspace_root."""
    root = workspace_root.resolve()
    parent_dir = resolve_workspace_path(root, parent_rel)
    if not parent_dir.exists() or not parent_dir.is_dir():
        raise FileNotFoundError("La carpeta padre no existe en /ls.")
    raw = (folder_name or "").strip()
    if not raw or "/" in raw or "\\" in raw or raw in {".", ".."} or ".." in raw:
        raise ValueError("Nombre de carpeta inválido (no uses barras ni '..').")
    clean = re.sub(r"[®™©]+", "", raw)
    clean = re.sub(r"[:*?\"><|]+", " ", clean)
    clean = "".join(c if c.isalnum() or c in " -_.()[]" else " " for c in clean)
    clean = re.sub(r"_+", "_", clean)
    clean = " ".join(clean.split()).strip(" .")
    if not clean:
        raise ValueError("El nombre de la carpeta no contiene caracteres válidos.")
    target = (parent_dir / clean).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise PermissionError("Ruta resultante fuera del espacio de trabajo permitido.") from exc
    target.mkdir(parents=True, exist_ok=True)
    return target.relative_to(root).as_posix(), target


def move_workspace_entry(
    workspace_root: Path,
    data_dir: Path,
    src_rel_path: str,
    dest_dir_rel: str,
) -> tuple[str, Path]:
    """Mueve un archivo o carpeta hacia dest_dir_rel preservando TTL y pines."""
    root = workspace_root.resolve()
    src = resolve_workspace_path(root, src_rel_path)
    if not src.exists():
        raise FileNotFoundError("El elemento de origen no existe en /ls.")
    dest_dir = resolve_workspace_path(root, dest_dir_rel)
    if not dest_dir.exists() or not dest_dir.is_dir():
        raise FileNotFoundError("La carpeta de destino no existe en /ls.")
    src_resolved = src.resolve()
    dest_resolved = dest_dir.resolve()
    if src_resolved.is_dir():
        if dest_resolved == src_resolved or src_resolved in dest_resolved.parents:
            raise ValueError("No puedes mover una carpeta dentro de sí misma.")
    old_rel = src_resolved.relative_to(root).as_posix()
    new_target = (dest_resolved / src_resolved.name).resolve()
    try:
        new_target.relative_to(root)
    except ValueError as exc:
        raise PermissionError("Ruta de destino fuera del espacio de trabajo permitido.") from exc
    new_rel = new_target.relative_to(root).as_posix()
    if new_target == src_resolved:
        return new_rel, new_target
    if new_target.exists():
        raise FileExistsError(f"Ya existe '{src_resolved.name}' en la carpeta de destino.")
    shutil.move(str(src_resolved), str(new_target))
    _migrate_workspace_meta_prefix(data_dir, old_rel, new_rel)
    return new_rel, new_target


def list_workspace_dirs_recursive(
    workspace_root: Path,
    *,
    exclude_rels: set[str] | None = None,
    max_dirs: int = 40,
) -> list[str]:
    """Lista rutas relativas de carpetas disponibles (incluye raíz '') excluyendo las bloqueadas."""
    root = workspace_root.resolve()
    result: list[str] = [""]
    if not root.exists():
        return result
    excl_norms = {_norm_rel_posix(r) for r in (exclude_rels or set()) if _norm_rel_posix(r)}
    for r_dir, dirs, _files in os.walk(root, followlinks=False):
        dirs.sort(key=str.lower)
        for d_name in list(dirs):
            cand = (Path(r_dir) / d_name).resolve()
            if cand.is_symlink():
                dirs.remove(d_name)
                continue
            try:
                rel_p = cand.relative_to(root).as_posix()
            except ValueError:
                dirs.remove(d_name)
                continue
            if any(rel_p == ex or rel_p.startswith(f"{ex}/") for ex in excl_norms):
                dirs.remove(d_name)
                continue
            result.append(rel_p)
            if len(result) >= max_dirs:
                return result
    return result


def delete_workspace_entries(
    workspace_root: Path,
    data_dir: Path,
    rel_paths: list[str],
) -> tuple[int, int, list[str]]:
    """Elimina múltiples elementos en /ls y devuelve (borrados, bytes_liberados, fallidos)."""
    deleted = 0
    freed_bytes = 0
    failed: list[str] = []
    for rel in rel_paths:
        try:
            target = resolve_workspace_path(workspace_root, rel)
            if not target.exists():
                remove_workspace_ttl(data_dir, rel)
                continue
            if target.is_dir():
                item_bytes = _dir_size_bytes(target)
                shutil.rmtree(target)
            else:
                item_bytes = int(target.stat(follow_symlinks=False).st_size)
                target.unlink(missing_ok=True)
            remove_workspace_ttl(data_dir, rel)
            freed_bytes += item_bytes
            deleted += 1
        except Exception as exc:
            logger.warning("No se pudo borrar elemento de /ls (%s): %s", rel, exc)
            failed.append(Path(rel).name or rel)
    return deleted, freed_bytes, failed


def cleanup_expired_workspace_files(workspace_root: Path, data_dir: Path) -> int:
    """Elimina archivos de /ls cuya ventana de 48h haya vencido (respetando pines) y limpia el registro TTL."""
    mapping = load_workspace_ttl(data_dir)
    if not mapping:
        return 0
    pins = load_workspace_pins(data_dir)
    root = workspace_root.resolve()
    now = time.time()
    removed = 0
    changed = False
    for rel, expires_at in list(mapping.items()):
        norm_rel = _norm_rel_posix(rel)
        if norm_rel in pins or any(norm_rel.startswith(f"{p}/") for p in pins):
            continue
        try:
            target = resolve_workspace_path(root, rel)
        except PermissionError:
            mapping.pop(rel, None)
            changed = True
            continue
        if not target.exists():
            mapping.pop(rel, None)
            changed = True
            continue
        if expires_at <= now:
            try:
                if target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    target.unlink(missing_ok=True)
                removed += 1
            except OSError as exc:
                logger.debug("No se pudo eliminar archivo expirado %s: %s", target, exc)
            if not target.exists():
                mapping.pop(rel, None)
                changed = True
    if changed:
        _save_workspace_ttl(data_dir, mapping)
    return removed


def resolve_workspace_path(workspace_root: Path, rel_path: str) -> Path:
    """Resuelve una ruta relativa dentro de workspace_root bloqueando path traversal."""
    root = workspace_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    clean_rel = (rel_path or "").strip().replace("\\", "/").lstrip("/")
    candidate = (root / clean_rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise PermissionError("Ruta fuera del espacio de trabajo permitido.") from exc
    return candidate


def is_archive_file(path: Path) -> bool:
    low = path.name.lower()
    if any(low.endswith(ext) for ext in ARCHIVE_EXTENSIONS):
        return True
    return bool(
        _MULTIPART_RAR_RE.match(low)
        or _MULTIPART_Z_RE.match(low)
        or _MULTIPART_R_RE.match(low)
        or _MULTIPART_SEQ_RE.match(low)
    )


def is_video_file(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTENSIONS


def classify_workspace_entry(path: Path, is_dir: bool) -> str:
    if is_dir:
        return "dir"
    suf = path.suffix.lower()
    if suf in _APK_EXTENSIONS:
        return "apk"
    if is_video_file(path):
        return "video"
    if is_archive_file(path) or suf in _GAME_ARCHIVE_EXTRA_EXTS:
        return "archive"
    return "other"


def filter_workspace_entries(
    entries: list[WorkspaceEntry],
    active_filter: str,
    *,
    search_query: str = "",
    sort_by: str = "name",
) -> list[WorkspaceEntry]:
    flt = (active_filter or "all").strip().lower()
    if flt == "all":
        filtered = list(entries)
    elif flt == "pinned":
        filtered = [e for e in entries if getattr(e, "is_pinned", False)]
    elif flt == "dir":
        filtered = [e for e in entries if getattr(e, "is_dir", False)]
    elif flt == "apk":
        filtered = [e for e in entries if getattr(e, "category", "") == "apk"]
    elif flt == "video":
        filtered = [e for e in entries if getattr(e, "is_video", False)]
    elif flt == "archive":
        filtered = [e for e in entries if getattr(e, "is_archive", False) or getattr(e, "category", "") == "archive"]
    elif flt == "other":
        filtered = [
            e
            for e in entries
            if not getattr(e, "is_dir", False)
            and not getattr(e, "is_video", False)
            and not getattr(e, "is_archive", False)
            and getattr(e, "category", "") not in {"archive", "dir", "video"}
        ]
    else:
        filtered = list(entries)

    q = (search_query or "").strip().lower()
    if q:
        filtered = [e for e in filtered if q in str(getattr(e, "name", "")).lower()]

    norm_sort = (sort_by or "name").strip().lower()
    if norm_sort == "size":
        filtered.sort(key=lambda e: (bool(e.is_dir), not bool(e.is_pinned), -int(e.size or 0), e.name.lower()))
    elif norm_sort == "date":
        filtered.sort(key=lambda e: (not bool(e.is_pinned), -float(getattr(e, "mtime", 0.0) or 0.0), e.name.lower()))
    else:
        filtered.sort(key=lambda e: (not bool(e.is_dir), not bool(e.is_pinned), e.name.lower()))
    return filtered


def get_workspace_usage_bytes(workspace_root: Path) -> tuple[int, int]:
    """Devuelve (bytes_usados, cantidad_archivos) dentro de workspace_root."""
    root = workspace_root.resolve()
    if not root.exists():
        return 0, 0
    total_b = 0
    total_f = 0
    for r_dir, _, files in os.walk(root, followlinks=False):
        for fn in files:
            p = Path(r_dir) / fn
            if p.is_symlink():
                continue
            with contextlib.suppress(OSError):
                total_b += p.stat(follow_symlinks=False).st_size
                total_f += 1
    return total_b, total_f


def list_workspace_dir(
    workspace_root: Path,
    rel_path: str = "",
    data_dir: Path | None = None,
) -> list[WorkspaceEntry]:
    target = resolve_workspace_path(workspace_root, rel_path)
    if not target.exists() or not target.is_dir():
        return []
    root = workspace_root.resolve()
    ttl_map = load_workspace_ttl(data_dir) if data_dir is not None else {}
    pins = load_workspace_pins(data_dir) if data_dir is not None else set()
    now = time.time()
    entries: list[WorkspaceEntry] = []
    with os.scandir(target) as it:
        for item in it:
            if item.is_symlink():
                continue
            p = Path(item.path)
            is_dir = item.is_dir(follow_symlinks=False)
            st = item.stat(follow_symlinks=False)
            size = 0 if is_dir else st.st_size
            mtime = float(getattr(st, "st_mtime", 0.0) or 0.0)
            rel_posix = p.relative_to(root).as_posix()
            rel = str(p.relative_to(root))
            pinned = rel_posix in pins
            exp = ttl_map.get(rel_posix, 0.0)
            rem_sec = 0 if pinned else (max(0, int(exp - now)) if exp > now else 0)
            entries.append(
                WorkspaceEntry(
                    name=item.name,
                    rel_path=rel,
                    is_dir=is_dir,
                    size=size,
                    is_archive=(not is_dir and is_archive_file(p)),
                    is_video=(not is_dir and is_video_file(p)),
                    ttl_remaining_sec=rem_sec,
                    is_pinned=pinned,
                    category=classify_workspace_entry(p, is_dir),
                    mtime=mtime,
                )
            )
    entries.sort(key=lambda e: (not e.is_dir, not e.is_pinned, e.name.lower()))
    return entries


def _max_extract_bytes(max_extract_gb: float | None = None) -> tuple[int, float]:
    gb = max_extract_gb
    if gb is None:
        raw = os.getenv("MAX_EXTRACT_GB", "20").strip()
        try:
            gb = float(raw) if raw else 20.0
        except ValueError:
            gb = 20.0
    gb = max(1e-6, float(gb))
    return int(gb * (1024**3)), gb


def _detect_multipart_archive(archive_path: Path) -> tuple[bool, Path]:
    """Detecta archivos divididos (.part1.rar, .z01, .r00, .001) y resuelve su volumen inicial."""
    name = archive_path.name
    parent = archive_path.parent

    m_rar = _MULTIPART_RAR_RE.match(name)
    if m_rar:
        stem, num_str = m_rar.group(1), m_rar.group(2)
        if int(num_str) == 1:
            return True, archive_path
        for cand_num in ("1", "01", "001"):
            cand = parent / f"{stem}.part{cand_num}.rar"
            if cand.is_file():
                return True, cand
        raise RuntimeError(f"Archivo dividido detectado ({name}), pero falta el volumen inicial (.part1.rar).")

    m_z = _MULTIPART_Z_RE.match(name)
    if m_z:
        stem = m_z.group(1)
        cand = parent / f"{stem}.zip"
        if cand.is_file():
            return True, cand
        raise RuntimeError(f"Archivo ZIP dividido detectado ({name}), pero falta el volumen principal {stem}.zip.")

    m_r = _MULTIPART_R_RE.match(name)
    if m_r:
        stem = m_r.group(1)
        cand = parent / f"{stem}.rar"
        if cand.is_file():
            return True, cand
        raise RuntimeError(f"Archivo RAR dividido detectado ({name}), pero falta el volumen principal {stem}.rar.")

    m_seq = _MULTIPART_SEQ_RE.match(name) or _MULTIPART_GENERIC_001_RE.match(name)
    if m_seq:
        stem, num_str = m_seq.group(1), m_seq.group(2)
        if int(num_str) == 1:
            return True, archive_path
        cand = parent / f"{stem}.001"
        if cand.is_file():
            return True, cand
        raise RuntimeError(f"Archivo dividido detectado ({name}), pero falta la primera parte ({stem}.001).")

    # Comprobar si un .zip o .rar tiene partes compañeras (.z01 / .r00)
    low = name.lower()
    if low.endswith(".zip") and (parent / f"{archive_path.stem}.z01").is_file():
        return True, archive_path
    if low.endswith(".rar") and (parent / f"{archive_path.stem}.r00").is_file():
        return True, archive_path

    return False, archive_path


def _cleanup_symlinks(dest_dir: Path) -> int:
    """Elimina cualquier enlace simbólico o ruta fuera de dest_dir creada durante la extracción."""
    removed = 0
    dest_root = dest_dir.resolve()
    for root, dirs, files in os.walk(dest_root, topdown=False, followlinks=False):
        root_p = Path(root)
        for fn in files:
            p = root_p / fn
            try:
                if p.is_symlink():
                    p.unlink(missing_ok=True)
                    removed += 1
                    continue
                p.resolve().relative_to(dest_root)
            except (OSError, ValueError):
                with contextlib.suppress(OSError):
                    p.unlink(missing_ok=True)
                removed += 1
        for dn in dirs:
            p = root_p / dn
            if p.is_symlink():
                with contextlib.suppress(OSError):
                    p.unlink(missing_ok=True)
                removed += 1
    return removed


def _dir_size_bytes(dest_dir: Path) -> int:
    total = 0
    for root, _, files in os.walk(dest_dir, followlinks=False):
        for fn in files:
            p = Path(root) / fn
            if p.is_symlink():
                continue
            with contextlib.suppress(OSError):
                total += p.stat(follow_symlinks=False).st_size
    return total


def _is_password_error_text(text: str) -> bool:
    low = (text or "").lower()
    if any(k in low for k in ("unexpected end of data", "unexpected end of archive", "can not open the file as archive")):
        if "wrong password" not in low and "encrypted" not in low:
            return False
    return any(
        k in low
        for k in (
            "wrong password",
            "can not open encrypted",
            "encrypted",
            "password",
            "contraseña",
            "data error in encrypted",
            "crc failed in encrypted",
            "headers error",
        )
    )


def _is_missing_volume_text(text: str) -> bool:
    low = (text or "").lower()
    return any(
        k in low
        for k in (
            "missing volume",
            "cannot find volume",
            "can not find volume",
            "next volume",
            "falta el volumen",
            "falta la primera parte",
        )
    )


def _is_corrupt_archive_text(text: str) -> bool:
    low = (text or "").lower()
    return any(
        k in low
        for k in (
            "unexpected end of data",
            "unexpected end of archive",
            "can not open the file as archive",
            "is not archive",
            "bad zipfile",
            "file is not a zip file",
            "truncated",
        )
    )


COMMON_SITE_ARCHIVE_PASSWORDS: tuple[str, ...] = (
    "www.gamezfull.com",
    "gamezfull.com",
    "gamezfull",
    "www.compucalitv.com",
    "compucalitv.com",
    "hackstore.ac",
    "www.hackstore.ac",
    "dodi-repacks.site",
    "www.dodi-repacks.site",
    "elamigos",
    "fitgirl-repacks.site",
)


def collect_candidate_archive_passwords(
    archive_path: Path,
    *,
    hint_passwords: list[str] | tuple[str, ...] | None = None,
    extra_texts: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Reúne contraseñas candidatas desde pistas, .txt/.nfo vecinos, nombre de archivo y portales conocidos."""
    try:
        from core.compucalitv import extract_archive_passwords_from_text
    except ImportError:
        extract_archive_passwords_from_text = None  # type: ignore

    def _extract_from_text(raw: str) -> list[str]:
        if extract_archive_passwords_from_text is not None:
            return list(extract_archive_passwords_from_text(raw))
        out_re: list[str] = []
        for m in re.finditer(
            r"(?:contrase(?:ñ|n)a|password|clave|pass)\s*[:=\-]\s*([^\r\n]{2,64})",
            raw or "",
            re.IGNORECASE,
        ):
            tok = m.group(1).strip().split()[0]
            if tok:
                out_re.append(tok)
        return out_re

    cands: list[str] = []
    seen: set[str] = set()

    def _push(val: str | None) -> None:
        clean = (val or "").strip()
        if clean and 2 <= len(clean) <= 64 and clean not in seen:
            seen.add(clean)
            cands.append(clean)

    for hp in hint_passwords or ():
        _push(hp)

    for txt in extra_texts or ():
        for pw in _extract_from_text(txt):
            _push(pw)

    try:
        parent = archive_path.parent
        if parent.is_dir():
            sidecars: list[Path] = []
            for item in sorted(parent.iterdir(), key=lambda p: p.name.lower()):
                if item.is_file() and not item.is_symlink() and item.suffix.lower() in {".txt", ".nfo"}:
                    sidecars.append(item)
                    if len(sidecars) >= 12:
                        break
            for sc in sidecars:
                try:
                    if sc.stat(follow_symlinks=False).st_size <= 65536:
                        raw_sc = sc.read_text(encoding="utf-8", errors="replace")
                        for pw in _extract_from_text(raw_sc):
                            _push(pw)
                except OSError as exc:
                    logger.debug("No se pudo leer archivo auxiliar de contraseñas %s: %s", sc.name, exc)
    except OSError as exc:
        logger.debug("No se pudo inspeccionar carpeta de contraseñas para %s: %s", archive_path.name, exc)

    path_hint = f"{archive_path.parent.name} {archive_path.name}".lower()
    if "gamezfull" in path_hint or "gf.com" in path_hint:
        for pw in ("www.gamezfull.com", "gamezfull.com", "gamezfull"):
            _push(pw)
    elif "compucali" in path_hint or "hackstore" in path_hint:
        for pw in ("hackstore.ac", "www.compucalitv.com", "compucalitv.com", "compucalitv.tv"):
            _push(pw)
    elif "dodi" in path_hint:
        for pw in ("dodi-repacks.site", "www.dodi-repacks.site"):
            _push(pw)

    for pw in COMMON_SITE_ARCHIVE_PASSWORDS:
        _push(pw)

    return cands


@dataclass(slots=True)
class ArchiveProbeResult:
    status: str  # ok | needs_password | wrong_password | missing_volume | corrupt | html | error
    detail: str
    is_encrypted: bool = False
    format_name: str = "unknown"


def _detect_archive_magic(archive_path: Path) -> tuple[str, bytes]:
    with contextlib.suppress(OSError):
        with archive_path.open("rb") as fh:
            head = fh.read(64)
        low_head = head.lstrip().lower()
        if low_head.startswith((b"<!doctype", b"<html", b"<head", b"<title", b"<?xml")):
            return ("html", head)
        if head.startswith(b"Rar!\x1a\x07\x01\x00") or head.startswith(b"Rar!\x1a\x07\x00"):
            return ("rar", head)
        if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            return ("zip", head)
        if head.startswith(b"7z\xbc\xaf\x27\x1c"):
            return ("7z", head)
        if head.startswith(b"\x1f\x8b"):
            return ("tar.gz", head)
        if head.startswith(b"\xfd7zXZ\x00"):
            return ("tar.xz", head)
        if head.startswith(b"BZh"):
            return ("tar.bz2", head)
        return ("unknown", head)
    return ("unknown", b"")


async def probe_archive_status(
    archive_path: Path,
    bin_dir: Path,
    password: str | None = None,
    *,
    timeout_sec: float = 45.0,
) -> ArchiveProbeResult:
    """Inspecciona rápidamente un archivo comprimido para distinguir contraseña, corrupción o volumen faltante."""
    if not archive_path.is_file():
        return ArchiveProbeResult("corrupt", "El archivo comprimido no existe en disco.")
    try:
        if archive_path.stat().st_size <= 0:
            return ArchiveProbeResult("corrupt", "El archivo descargado está vacío (0 bytes).")
    except OSError as exc:
        return ArchiveProbeResult("error", f"No se pudo leer el archivo: {exc}")

    fmt, _ = _detect_archive_magic(archive_path)
    if fmt == "html":
        return ArchiveProbeResult(
            "html",
            "El servidor devolvió una página HTML en lugar del archivo comprimido.",
            format_name="html",
        )

    low_name = archive_path.name.lower()
    if fmt == "unknown" and low_name.endswith((".rar", ".zip", ".7z")):
        # No descartar .tar ni formatos poco comunes si no termina en rar/zip/7z
        return ArchiveProbeResult(
            "corrupt",
            f"El archivo {archive_path.name} no tiene una cabecera válida o quedó incompleto.",
            format_name=Path(low_name).suffix.lstrip("."),
        )

    try:
        is_multipart, target_archive = _detect_multipart_archive(archive_path)
    except Exception as exc:
        msg = str(exc)
        st = "missing_volume" if _is_missing_volume_text(msg) else "error"
        return ArchiveProbeResult(st, msg, format_name=fmt)

    low_target = target_archive.name.lower()
    if not is_multipart and low_target.endswith(".zip"):
        try:
            def _probe_zip() -> ArchiveProbeResult:
                with zipfile.ZipFile(target_archive, "r") as zf:
                    infos = [i for i in zf.infolist() if not i.is_dir()]
                    encrypted = any(bool(i.flag_bits & 0x1) for i in infos)
                    if encrypted and not password:
                        return ArchiveProbeResult(
                            "needs_password",
                            f"El archivo {target_archive.name} exige contraseña.",
                            is_encrypted=True,
                            format_name="zip",
                        )
                    pwd_b = password.encode("utf-8") if password else None
                    for info in infos:
                        if info.file_size <= 0 and not encrypted:
                            continue
                        try:
                            with zf.open(info, "r", pwd=pwd_b) as src:
                                src.read(4096)
                            return ArchiveProbeResult("ok", "Archivo ZIP verificado.", is_encrypted=encrypted, format_name="zip")
                        except NotImplementedError:
                            return ArchiveProbeResult("needs_7zz", "ZIP AES", is_encrypted=encrypted, format_name="zip")
                        except RuntimeError as zexc:
                            if _is_password_error_text(str(zexc)):
                                return ArchiveProbeResult(
                                    "wrong_password" if password else "needs_password",
                                    "Contraseña incorrecta para el archivo ZIP." if password else f"El archivo {target_archive.name} exige contraseña.",
                                    is_encrypted=True,
                                    format_name="zip",
                                )
                            return ArchiveProbeResult("corrupt", f"Archivo ZIP dañado: {zexc}", format_name="zip")
                    return ArchiveProbeResult("ok", "Archivo ZIP verificado.", is_encrypted=encrypted, format_name="zip")

            zip_res = await asyncio.to_thread(_probe_zip)
            if zip_res.status != "needs_7zz":
                return zip_res
        except zipfile.BadZipFile:
            return ArchiveProbeResult("corrupt", f"El archivo {target_archive.name} está dañado o incompleto.", format_name="zip")
        except Exception as exc:
            return ArchiveProbeResult("error", str(exc)[:180], format_name="zip")

    if not is_multipart and any(low_target.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
        return ArchiveProbeResult("ok", "Archivo TAR válido.", format_name="tar")

    is_rar = _is_rar_archive(target_archive, fmt)
    exe: str | None = None
    if is_rar:
        exe = await asyncio.to_thread(_detect_unrar, bin_dir)
        if not exe:
            exe = await asyncio.to_thread(ensure_7zz, bin_dir)
        if not exe:
            exe = await asyncio.to_thread(ensure_unrar, bin_dir)
    else:
        exe = await asyncio.to_thread(ensure_7zz, bin_dir)
    if not exe:
        return ArchiveProbeResult(
            "error",
            "No hay herramienta 7zz o unrar/rar disponible para este formato.",
            format_name=fmt,
        )

    exe_name = Path(exe).name.lower()
    is_rar_tool = exe_name in {"unrar", "rar"}
    if not is_rar_tool and password is None:
        list_cmd = [exe, "l", "-slt", "-y", "-p", str(target_archive)]
        list_proc = await asyncio.create_subprocess_exec(
            *list_cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            l_out_b, l_err_b = await asyncio.wait_for(list_proc.communicate(), timeout=min(timeout_sec, 20.0))
            l_out = (l_out_b or b"").decode("utf-8", errors="replace")
            l_err = (l_err_b or b"").decode("utf-8", errors="replace")
            l_comb = l_err + "\n" + l_out
            if list_proc.returncode == 0:
                if "encrypted = +" in l_out.lower():
                    return ArchiveProbeResult(
                        "needs_password",
                        f"El archivo {target_archive.name} exige contraseña.",
                        is_encrypted=True,
                        format_name=fmt,
                    )
                if "headers error" in l_comb.lower():
                    return ArchiveProbeResult(
                        "corrupt",
                        f"La cabecera de {target_archive.name} está dañada o incompleta.",
                        format_name=fmt,
                    )
                return ArchiveProbeResult("ok", "Archivo listo para descomprimir.", is_encrypted=False, format_name=fmt)
            if _is_missing_volume_text(l_comb):
                return ArchiveProbeResult("missing_volume", f"Falta parte siguiente para {target_archive.name}.", format_name=fmt)
            if _is_corrupt_archive_text(l_comb):
                return ArchiveProbeResult("corrupt", f"El archivo {target_archive.name} está dañado o incompleto.", format_name=fmt)
            if _is_password_error_text(l_comb):
                return ArchiveProbeResult(
                    "needs_password",
                    f"El archivo {target_archive.name} exige contraseña.",
                    is_encrypted=True,
                    format_name=fmt,
                )
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                list_proc.kill()
            with contextlib.suppress(Exception):
                await list_proc.wait()

    if is_rar_tool:
        pwd_arg = f"-p{password}" if password else "-p-"
        cmd = [exe, "t", "-y", pwd_arg, str(target_archive)]
    else:
        pwd_arg = f"-p{password}" if password else "-p"
        cmd = [exe, "t", "-y", pwd_arg, str(target_archive)]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return ArchiveProbeResult(
            "needs_password" if not password else "error",
            f"Tiempo límite ({int(timeout_sec)}s) verificando {target_archive.name}.",
            is_encrypted=not bool(password),
            format_name=fmt,
        )

    combined = (err_b or b"").decode("utf-8", errors="replace") + "\n" + (out_b or b"").decode("utf-8", errors="replace")
    if proc.returncode == 0:
        return ArchiveProbeResult("ok", "Archivo verificado.", is_encrypted=bool(password), format_name=fmt)
    if _is_missing_volume_text(combined):
        return ArchiveProbeResult("missing_volume", f"Falta parte siguiente para {target_archive.name}.", format_name=fmt)
    if _is_corrupt_archive_text(combined):
        return ArchiveProbeResult("corrupt", f"El archivo {target_archive.name} está dañado o incompleto.", format_name=fmt)
    if _is_password_error_text(combined):
        if password:
            return ArchiveProbeResult(
                "wrong_password",
                "La contraseña proporcionada es incorrecta.",
                is_encrypted=True,
                format_name=fmt,
            )
        return ArchiveProbeResult(
            "needs_password",
            f"El archivo {target_archive.name} exige contraseña.",
            is_encrypted=True,
            format_name=fmt,
        )
    detail = combined.strip()[:200] or f"código {proc.returncode}"
    return ArchiveProbeResult("error", f"No se pudo verificar {target_archive.name}: {detail}", format_name=fmt)


def _safe_extract_zip(
    archive_path: Path,
    dest_dir: Path,
    password: str | None = None,
    max_bytes: int = 20 * (1024**3),
    max_gb: float = 20.0,
) -> list[Path]:
    extracted: list[Path] = []
    dest_root = dest_dir.resolve()
    total_written = 0
    pwd_bytes = password.encode("utf-8") if password else None

    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            # Ignorar enlaces simbólicos POSIX dentro de ZIP
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                continue
            if info.file_size > 0 and (total_written + info.file_size) > max_bytes:
                raise RuntimeError(
                    f"El contenido descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
                )
            target = (dest_root / info.filename).resolve()
            target.relative_to(dest_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with zf.open(info, "r", pwd=pwd_bytes) as src, target.open("wb") as dst:
                    while True:
                        chunk = src.read(256 * 1024)
                        if not chunk:
                            break
                        total_written += len(chunk)
                        if total_written > max_bytes:
                            raise RuntimeError(
                                f"El contenido descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
                            )
                        dst.write(chunk)
            except RuntimeError as exc:
                if _is_password_error_text(str(exc)):
                    if password:
                        raise RuntimeError("Contraseña incorrecta para el archivo ZIP.") from exc
                    raise RuntimeError("El archivo ZIP exige contraseña. Indica una contraseña para extraerlo.") from exc
                raise
            extracted.append(target)
    return extracted


def _safe_extract_tar(
    archive_path: Path,
    dest_dir: Path,
    max_bytes: int = 20 * (1024**3),
    max_gb: float = 20.0,
) -> list[Path]:
    extracted: list[Path] = []
    dest_root = dest_dir.resolve()
    total_written = 0
    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            if member.size > 0 and (total_written + member.size) > max_bytes:
                raise RuntimeError(
                    f"El contenido descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
                )
            target = (dest_root / member.name).resolve()
            target.relative_to(dest_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is not None:
                with src, target.open("wb") as dst:
                    while True:
                        chunk = src.read(256 * 1024)
                        if not chunk:
                            break
                        total_written += len(chunk)
                        if total_written > max_bytes:
                            raise RuntimeError(
                                f"El contenido descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
                            )
                        dst.write(chunk)
                extracted.append(target)
    return extracted


def _sum_archive_volume_bytes(target_archive: Path, is_multipart: bool) -> int:
    """Suma el tamaño en bytes del archivo o de sus volúmenes hermanos en la misma carpeta."""
    total = 0
    with contextlib.suppress(OSError):
        total = target_archive.stat().st_size
    if not is_multipart:
        return total
    parent = target_archive.parent
    name = target_archive.name
    m_rar = _MULTIPART_RAR_RE.match(name)
    if m_rar:
        stem = m_rar.group(1).lower()
        sib_sum = 0
        with contextlib.suppress(OSError):
            for p in parent.iterdir():
                if not p.is_file():
                    continue
                ms = _MULTIPART_RAR_RE.match(p.name)
                if ms and ms.group(1).lower() == stem:
                    with contextlib.suppress(OSError):
                        sib_sum += p.stat().st_size
        return max(total, sib_sum)
    stem_low = target_archive.stem.lower()
    low_name = name.lower()
    if low_name.endswith(".rar") or low_name.endswith(".zip"):
        sib_re = _MULTIPART_R_RE if low_name.endswith(".rar") else _MULTIPART_Z_RE
        sib_sum = total
        with contextlib.suppress(OSError):
            for p in parent.iterdir():
                if not p.is_file() or p == target_archive:
                    continue
                ms = sib_re.match(p.name)
                if ms and ms.group(1).lower() == stem_low:
                    with contextlib.suppress(OSError):
                        sib_sum += p.stat().st_size
        return sib_sum
    m_seq = _MULTIPART_SEQ_RE.match(name) or _MULTIPART_GENERIC_001_RE.match(name)
    if m_seq:
        seq_stem = m_seq.group(1).lower()
        sib_sum = 0
        with contextlib.suppress(OSError):
            for p in parent.iterdir():
                if not p.is_file():
                    continue
                ms = _MULTIPART_SEQ_RE.match(p.name) or _MULTIPART_GENERIC_001_RE.match(p.name)
                if ms and ms.group(1).lower() == seq_stem:
                    with contextlib.suppress(OSError):
                        sib_sum += p.stat().st_size
        return max(total, sib_sum)
    return total


def _estimate_extract_timeout_sec(target_archive: Path, is_multipart: bool) -> float:
    """Calcula un timeout dinámico (300s..3600s) proporcional al tamaño total del archivo."""
    total_bytes = _sum_archive_volume_bytes(target_archive, is_multipart)
    total_mb = total_bytes / (1024.0 * 1024.0)
    return max(300.0, min(3600.0, 180.0 + (total_mb / 5.0)))


async def extract_archive(
    archive_path: Path,
    dest_dir: Path,
    bin_dir: Path,
    password: str | None = None,
    max_extract_gb: float | None = None,
    timeout_sec: float | None = None,
) -> list[Path]:
    """Descomprime .zip, .tar.*, .7z o .rar (incluyendo multiparte y contraseña) con límite MAX_EXTRACT_GB y sin symlinks."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    max_bytes, max_gb = _max_extract_bytes(max_extract_gb)
    is_multipart, target_archive = _detect_multipart_archive(archive_path)
    low = target_archive.name.lower()
    archive_total_bytes = _sum_archive_volume_bytes(target_archive, is_multipart)
    effective_timeout = (
        float(timeout_sec)
        if timeout_sec is not None
        else _estimate_extract_timeout_sec(target_archive, is_multipart)
    )

    if not is_multipart and low.endswith(".zip"):
        try:
            return await asyncio.to_thread(
                _safe_extract_zip, target_archive, dest_dir, password, max_bytes, max_gb
            )
        except NotImplementedError:
            # ZIP con cifrado AES/Deflate64 no soportado por zipfile stdlib: usar 7zz
            pass

    if not is_multipart and any(low.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
        return await asyncio.to_thread(_safe_extract_tar, target_archive, dest_dir, max_bytes, max_gb)

    is_rar = _is_rar_archive(target_archive)
    exe: str | None = None
    if is_rar:
        exe = await asyncio.to_thread(_detect_unrar, bin_dir)
        if not exe:
            exe = await asyncio.to_thread(ensure_7zz, bin_dir)
        if not exe:
            exe = await asyncio.to_thread(ensure_unrar, bin_dir)
    else:
        exe = await asyncio.to_thread(ensure_7zz, bin_dir)
    if not exe:
        raise RuntimeError("No hay herramienta 7zz o unrar/rar disponible para este formato.")

    async def _run_extract_tool(tool_exe: str) -> tuple[int, str, str]:
        tool_name = Path(tool_exe).name.lower()
        if tool_name in {"unrar", "rar"}:
            pwd_arg = f"-p{password}" if password else "-p-"
            cmd = [tool_exe, "x", "-o+", "-y", pwd_arg, str(target_archive), str(dest_dir)]
        else:
            pwd_arg = f"-p{password}" if password else "-p"
            cmd = [tool_exe, "x", "-y", pwd_arg, f"-o{dest_dir}", str(target_archive)]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def _watch_size() -> str | None:
            while proc.returncode is None:
                await asyncio.sleep(0.5)
                cur_bytes = await asyncio.to_thread(_dir_size_bytes, dest_dir)
                if cur_bytes > max_bytes:
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    return (
                        f"El tamaño descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
                    )
            return None

        watcher = asyncio.create_task(_watch_size())
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=effective_timeout)
        except asyncio.TimeoutError as exc:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            watcher.cancel()
            extracted_so_far = await asyncio.to_thread(_dir_size_bytes, dest_dir)
            logger.warning(
                "Timeout extrayendo %s tras %ds | herramienta=%s | partes=%.1f MiB | extraido=%.1f MiB | con_password=%s",
                target_archive.name,
                int(effective_timeout),
                tool_name,
                archive_total_bytes / (1024.0 * 1024.0),
                extracted_so_far / (1024.0 * 1024.0),
                bool(password),
            )
            if not password:
                raise RuntimeError(
                    f"Tiempo límite ({int(effective_timeout)}s) agotado: el archivo puede exigir contraseña y no se proporcionó ninguna."
                ) from exc
            raise RuntimeError(
                f"Tiempo límite ({int(effective_timeout)}s) agotado extrayendo {target_archive.name} "
                f"(extraídos {extracted_so_far / (1024.0 * 1024.0):.1f} MiB con {tool_name})."
            ) from exc

        size_err = await watcher if watcher.done() else None
        if not watcher.done():
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher

        _cleanup_symlinks(dest_dir)
        if size_err:
            await asyncio.to_thread(shutil.rmtree, dest_dir, True)
            raise RuntimeError(size_err)

        out_s = (out_b or b"").decode("utf-8", errors="replace")
        err_s = (err_b or b"").decode("utf-8", errors="replace")
        return int(proc.returncode or 0), out_s, err_s

    rc, out_s, err_s = await _run_extract_tool(exe)
    combined = err_s + "\n" + out_s

    # Respaldo automático: si 7zz falló con un .rar por método no soportado (ej. RAR5 complejo), intentar con unrar/rar
    if (
        rc != 0
        and is_rar
        and Path(exe).name.lower() not in {"unrar", "rar"}
        and not _is_password_error_text(combined)
        and not _is_missing_volume_text(combined)
    ):
        alt_unrar = await asyncio.to_thread(ensure_unrar, bin_dir)
        if alt_unrar and Path(alt_unrar).resolve() != Path(exe).resolve():
            logger.info("Reintentando extracción RAR de %s con %s tras fallo de %s", target_archive.name, alt_unrar, exe)
            rc, out_s, err_s = await _run_extract_tool(alt_unrar)
            combined = err_s + "\n" + out_s

    if rc != 0:
        if _is_missing_volume_text(combined):
            raise RuntimeError(f"Falta una parte compañera para descomprimir {target_archive.name}.")
        if _is_corrupt_archive_text(combined):
            raise RuntimeError(f"El archivo {target_archive.name} está dañado o incompleto.")
        if _is_password_error_text(combined):
            if password:
                raise RuntimeError("La contraseña proporcionada es incorrecta o el archivo está dañado.")
            raise RuntimeError(
                f"El archivo {target_archive.name} exige contraseña y no se proporcionó ninguna."
            )
        detail = _mask_secret((err_s or out_s).strip(), password)[:240]
        raise RuntimeError(f"Error descomprimiendo {target_archive.name}: {detail}")

    total_after = await asyncio.to_thread(_dir_size_bytes, dest_dir)
    if total_after > max_bytes:
        await asyncio.to_thread(shutil.rmtree, dest_dir, True)
        raise RuntimeError(
            f"El tamaño descomprimido supera el límite configurado (MAX_EXTRACT_GB={max_gb:.1f} GB)."
        )

    def _scan_extracted() -> list[Path]:
        items: list[Path] = []
        for root, _, files in os.walk(dest_dir, followlinks=False):
            for fn in files:
                p = Path(root) / fn
                if not p.is_symlink():
                    items.append(p)
        return sorted(items)

    return await asyncio.to_thread(_scan_extracted)


def sanitize_archive_stem(name: str, fallback: str = "lote") -> str:
    """Limpia un nombre de archivo base para empaquetado seguro dentro de /ls."""
    raw = (name or "").strip()
    for ext in (".7z", ".zip", ".rar", ".tar.gz", ".tar"):
        if raw.lower().endswith(ext):
            raw = raw[: -len(ext)].strip()
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")
    if not cleaned:
        cleaned = fallback
    return cleaned[:96]


def measure_workspace_items(
    workspace_root: Path,
    rel_paths: list[str],
) -> tuple[int, int]:
    """Calcula (bytes_totales, cantidad_archivos) de rutas válidas dentro de /ls sin seguir symlinks."""
    total_bytes = 0
    total_files = 0
    seen: set[Path] = set()
    for rel in rel_paths:
        try:
            target = resolve_workspace_path(workspace_root, rel)
        except PermissionError:
            continue
        if not target.exists() or target.is_symlink() or target in seen:
            continue
        seen.add(target)
        if target.is_file():
            with contextlib.suppress(OSError):
                total_bytes += target.stat(follow_symlinks=False).st_size
                total_files += 1
        elif target.is_dir():
            for r_dir, _, files in os.walk(target, followlinks=False):
                for fn in files:
                    p = Path(r_dir) / fn
                    if p.is_symlink():
                        continue
                    with contextlib.suppress(OSError):
                        total_bytes += p.stat(follow_symlinks=False).st_size
                        total_files += 1
    return total_bytes, total_files


def _zip_pack_sync(
    workspace_root: Path,
    sources: list[Path],
    tmp_out: Path,
    level: str,
) -> None:
    comp_map = {
        "store": zipfile.ZIP_STORED,
        "normal": zipfile.ZIP_DEFLATED,
        "max": zipfile.ZIP_DEFLATED,
    }
    comp_method = comp_map.get(level, zipfile.ZIP_DEFLATED)
    comp_lvl = 0 if level == "store" else (9 if level == "max" else 6)
    root_res = workspace_root.resolve()
    tmp_res = tmp_out.resolve()

    with zipfile.ZipFile(
        tmp_out,
        mode="w",
        compression=comp_method,
        compresslevel=comp_lvl if comp_method == zipfile.ZIP_DEFLATED else None,
        allowZip64=True,
    ) as zf:
        for src in sources:
            if src.is_symlink():
                continue
            if src.is_file():
                if src.resolve() == tmp_res:
                    continue
                arcname = src.relative_to(root_res).as_posix()
                zf.write(src, arcname=arcname)
            elif src.is_dir():
                for r_dir, _, files in os.walk(src, followlinks=False):
                    for fn in files:
                        p = Path(r_dir) / fn
                        if p.is_symlink():
                            continue
                        if p.resolve() == tmp_res:
                            continue
                        arcname = p.relative_to(root_res).as_posix()
                        zf.write(p, arcname=arcname)


def _allocate_unique_volume_targets(
    dest_dir: Path,
    base_stem: str,
    generated: list[Path],
) -> list[Path]:
    """Asigna nombres de destino sin colisiones preservando la numeración multipart de los volúmenes."""
    if len(generated) == 1:
        return [unique_workspace_path(dest_dir, generated[0].name)]
    candidate_stem = base_stem
    idx = 0
    while True:
        targets: list[Path] = []
        collision = False
        for g in generated:
            if candidate_stem == base_stem:
                new_name = g.name
            elif g.name.startswith(base_stem):
                new_name = candidate_stem + g.name[len(base_stem) :]
            else:
                new_name = f"{candidate_stem}_{g.name}"
            tgt = dest_dir / new_name
            if tgt.exists():
                collision = True
                break
            targets.append(tgt)
        if not collision:
            return targets
        idx += 1
        candidate_stem = f"{base_stem}_{idx}"


async def create_workspace_archive_parts(
    workspace_root: Path,
    rel_paths: list[str],
    output_rel_dir: str,
    archive_name: str,
    bin_dir: Path,
    *,
    fmt: str = "zip",
    level: str = "store",
    password: str | None = None,
    split_mb: int = 0,
    timeout_sec: float = 900.0,
    min_free_reserve_bytes: int = 256 * 1024 * 1024,
) -> list[Path]:
    """Empaqueta archivos/carpetas de /ls en ZIP, 7z o RAR (con clave y división por tamaño opcionales)."""
    norm_fmt = (fmt or "zip").strip().lower()
    if norm_fmt not in {"zip", "7z", "rar"}:
        raise ValueError(f"Formato no soportado: {norm_fmt}")
    norm_level = (level or "store").strip().lower()
    if norm_level not in {"store", "normal", "max"}:
        norm_level = "store"
    norm_split_mb = max(0, int(split_mb or 0))

    root_res = workspace_root.resolve()
    dest_dir = resolve_workspace_path(root_res, output_rel_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    sources: list[Path] = []
    seen: set[Path] = set()
    for rel in rel_paths:
        target = resolve_workspace_path(root_res, rel)
        if target == root_res:
            raise ValueError("No se puede empaquetar la raíz completa del workspace.")
        if not target.exists() or target.is_symlink():
            continue
        resolved_t = target.resolve()
        if resolved_t in seen:
            continue
        seen.add(resolved_t)
        sources.append(resolved_t)

    if not sources:
        raise ValueError("No hay archivos válidos seleccionados para empaquetar.")

    stem = sanitize_archive_stem(archive_name, fallback=f"lote_{time.strftime('%Y%m%d_%H%M')}")
    preview_name = format_archive_preview_name(stem, norm_fmt, norm_split_mb)
    tmp_dir = dest_dir / f".pack_{os.getpid()}_{secrets.token_hex(4)}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_base_out = tmp_dir / f"{stem}.{norm_fmt}"

    total_src_bytes, _ = measure_workspace_items(
        root_res,
        [str(p.relative_to(root_res)) for p in sources],
    )
    usage = shutil.disk_usage(dest_dir)
    est_needed = int(total_src_bytes * (1.05 if norm_level == "store" else 1.0)) + min_free_reserve_bytes
    if total_src_bytes > 0 and usage.free < est_needed:
        await asyncio.to_thread(shutil.rmtree, tmp_dir, True)
        raise RuntimeError(
            f"Espacio insuficiente en disco para crear el paquete (libre: {usage.free // (1024**2)} MB, requerido aprox.: {est_needed // (1024**2)} MB)."
        )

    clean_pwd = (password or "").strip()
    rel_sources = [p.relative_to(root_res).as_posix() for p in sources]

    try:
        if norm_fmt == "rar":
            rar_bin = await asyncio.to_thread(ensure_rar, bin_dir)
            if not rar_bin:
                raise RuntimeError(
                    "El binario oficial rar de RARLab no está disponible en este servidor "
                    "(solo compatible con Linux x86_64 y acceso de descarga). Usa 7z o ZIP."
                )
            rar_lvl_map = {"store": "0", "normal": "3", "max": "5"}
            cmd = [rar_bin, "a", f"-m{rar_lvl_map[norm_level]}", "-r", "-y", "-idq"]
            if clean_pwd:
                cmd.append(f"-hp{clean_pwd}")
            if norm_split_mb > 0:
                cmd.append(f"-v{norm_split_mb}m")
            cmd.append(str(tmp_base_out))
            cmd.extend(rel_sources)
            tool_label = "rar"
        else:
            seven_bin = await asyncio.to_thread(ensure_7zz, bin_dir)
            if norm_fmt == "7z" and not seven_bin:
                raise RuntimeError("El binario 7zz no está disponible en este servidor para crear archivos .7z.")
            if norm_split_mb > 0 and not seven_bin:
                raise RuntimeError("Se requiere 7zz para crear paquetes .zip divididos en partes.")
            if clean_pwd and not seven_bin:
                raise RuntimeError("Se requiere 7zz para crear paquetes protegidos con contraseña.")

            if seven_bin:
                mx_map = {"store": "0", "normal": "5", "max": "9"}
                cmd = [
                    seven_bin,
                    "a",
                    f"-t{norm_fmt}",
                    f"-mx={mx_map[norm_level]}",
                    "-y",
                    "-bd",
                    "-bb0",
                ]
                if clean_pwd:
                    cmd.append(f"-p{clean_pwd}")
                    cmd.append("-mhe=on" if norm_fmt == "7z" else "-mem=AES256")
                if norm_split_mb > 0:
                    cmd.append(f"-v{norm_split_mb}m")
                cmd.append(str(tmp_base_out))
                cmd.extend(rel_sources)
                tool_label = "7zz"
            else:
                cmd = []
                tool_label = "zipfile"

        if cmd:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(root_res),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
            except asyncio.TimeoutError as exc:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
                raise RuntimeError(
                    f"Tiempo límite ({int(timeout_sec)}s) agotado creando {preview_name}."
                ) from exc

            if proc.returncode != 0:
                detail_raw = (err_b or out_b).decode("utf-8", errors="replace").strip()
                detail_raw = _mask_secret(detail_raw, clean_pwd)
                detail = detail_raw[:240] or f"código {proc.returncode}"
                logger.warning("Fallo creando paquete %s con %s: %s", preview_name, tool_label, detail)
                raise RuntimeError(f"Error empaquetando {preview_name}: {detail}")
        else:
            await asyncio.to_thread(_zip_pack_sync, root_res, sources, tmp_base_out, norm_level)

        generated = sorted(
            (p for p in tmp_dir.iterdir() if p.is_file() and not p.is_symlink()),
            key=_natural_part_sort_key,
        )
        if not generated or any(p.stat().st_size == 0 for p in generated):
            raise RuntimeError(f"El paquete {preview_name} resultó vacío o no se pudo crear.")

        targets = _allocate_unique_volume_targets(dest_dir, stem, generated)
        moved: list[Path] = []
        try:
            for src_p, tgt_p in zip(generated, targets):
                src_p.replace(tgt_p)
                moved.append(tgt_p)
        except Exception:
            for done_p in moved:
                with contextlib.suppress(OSError):
                    done_p.unlink(missing_ok=True)
            raise
        return moved
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp_dir, True)


async def create_workspace_archive(
    workspace_root: Path,
    rel_paths: list[str],
    output_rel_dir: str,
    archive_name: str,
    bin_dir: Path,
    *,
    fmt: str = "zip",
    level: str = "store",
    password: str | None = None,
    split_mb: int = 0,
    timeout_sec: float = 900.0,
    min_free_reserve_bytes: int = 256 * 1024 * 1024,
) -> Path:
    """Envoltorio retrocompatible que devuelve el primer archivo generado al empaquetar."""
    parts = await create_workspace_archive_parts(
        workspace_root,
        rel_paths,
        output_rel_dir,
        archive_name,
        bin_dir,
        fmt=fmt,
        level=level,
        password=password,
        split_mb=split_mb,
        timeout_sec=timeout_sec,
        min_free_reserve_bytes=min_free_reserve_bytes,
    )
    return parts[0]

