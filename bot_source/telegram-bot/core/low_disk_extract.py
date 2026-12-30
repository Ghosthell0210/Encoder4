"""Extracción segura de archivos partidos con poco disco usando PTY nativo + asyncio."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass, field
import errno
import logging
import os
from pathlib import Path
import pty
import re
import shutil
import signal
import tarfile
import time
from typing import Literal
import zipfile

from core.archive_tools import (
    _MULTIPART_GENERIC_001_RE,
    _MULTIPART_R_RE,
    _MULTIPART_RAR_RE,
    _MULTIPART_SEQ_RE,
    _MULTIPART_Z_RE,
    _cleanup_symlinks,
    _dir_size_bytes,
    _is_corrupt_archive_text,
    _is_missing_volume_text,
    _is_password_error_text,
    _mask_secret,
)
from core.ffmpeg_bootstrap import _detect_unrar, ensure_7zz, ensure_unrar

logger = logging.getLogger("hydrocompress.low_disk_extract")

RESERVE_FREE_BYTES = 5 * 1024**3
EMERGENCY_MIN_FREE_BYTES = 2 * 1024**3
DISK_POLL_INTERVAL_SEC = 0.25

FormatKind = Literal["rar_part", "rar_old", "7z_split", "zip_split", "split_001", "single"]
PlanMode = Literal["normal", "low_disk_rar", "insufficient", "needs_password", "missing_parts", "error"]

_PERCENT_RE = re.compile(r"\b(\d{1,3})%")
_INSERT_DISK_RE = re.compile(
    r"(?:insert\s+disk\s+with|inserte\s+el\s+disco\s+con)\s+(.+?)(?=\s*\[C\]ontinue|\s*\[S\]|\s+Press\s+Enter|\r|\n|$)",
    re.IGNORECASE,
)
_PRESS_ENTER_RE = re.compile(
    r"(?:\[C\]ontinue,\s*\[Q\]uit|press\s+enter\s+(?:when\s+ready|to\s+continue)|presione\s+enter\s+para\s+continuar)",
    re.IGNORECASE,
)
_TRAILING_PROMPT_SUFFIX_RE = re.compile(
    r"\s*(?:\[C\]ontinue.*|\[Q\]uit.*|Press\s+Enter.*|Presione\s+Enter.*)$",
    re.IGNORECASE,
)
_UNRAR_PW_PROMPT_RE = re.compile(
    r"(?:enter\s+password|introduzca\s+la\s+contrase(?:ñ|n)a|password\s*\(will\s+not\s+be\s+echoed\))",
    re.IGNORECASE,
)
_RAR_ENC_HEADER_RE = re.compile(
    r"(?:encrypted\s+headers|details:.*encrypted|password\s+is\s+incorrect|wrong\s+password|checksum\s+error\s+in\s+the\s+encrypted)",
    re.IGNORECASE,
)


@dataclass(slots=True)
class MultipartArchiveInfo:
    """Resumen previo de un archivo (simple o partido) antes de extraer."""

    archive_path: Path
    format_kind: FormatKind
    is_multipart: bool
    is_rar_volume: bool
    parts: list[Path] = field(default_factory=list)
    missing_parts: list[str] = field(default_factory=list)
    total_parts_bytes: int = 0
    max_part_bytes: int = 0
    uncompressed_bytes: int = 0
    size_known: bool = False
    requires_password: bool = False
    headers_encrypted: bool = False
    error: str = ""


@dataclass(slots=True)
class SpacePlan:
    """Decisión de espacio libre para extraer en modo normal o poco disco."""

    mode: PlanMode
    free_bytes: int
    required_bytes: int
    shortfall_bytes: int
    reserve_bytes: int
    message: str


@dataclass(slots=True)
class LowDiskExtractProgress:
    """Estado emitido en vivo durante la extracción progresiva RAR."""

    percent: int
    current_part_index: int
    total_parts: int
    current_part_name: str
    deleted_parts: list[str]
    extracted_bytes: int
    free_bytes: int


@dataclass(slots=True)
class LowDiskExtractResult:
    """Resultado final de una extracción progresiva RAR."""

    extracted_files: list[Path]
    deleted_parts: list[str]
    remaining_parts: list[str]
    used_low_disk: bool = True


class LowDiskExtractError(RuntimeError):
    """Error controlado durante extracción con poco disco preservando el detalle de partes."""

    def __init__(
        self,
        message: str,
        *,
        deleted_parts: list[str] | None = None,
        remaining_parts: list[str] | None = None,
        error_kind: str = "error",
    ) -> None:
        super().__init__(message)
        self.deleted_parts: list[str] = list(deleted_parts or [])
        self.remaining_parts: list[str] = list(remaining_parts or [])
        self.error_kind = error_kind


def _fmt_bytes(num_bytes: int) -> str:
    val = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TB"


def _safe_stat_size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError as exc:
        logger.warning("No se pudo leer tamaño de %s: %s", path.name, exc)
        return 0


def _kill_process_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return
    except OSError as exc:
        logger.warning("No se pudo enviar señal %s al grupo de procesos %s: %s", sig, pid, exc)


def discover_multipart_volumes(archive_path: Path) -> tuple[FormatKind, Path, list[Path], list[str]]:
    """Descubre todas las partes de un archivo partido y detecta huecos en la secuencia."""
    name = archive_path.name
    parent = archive_path.parent
    low = name.lower()

    m_rar = _MULTIPART_RAR_RE.match(name)
    if m_rar:
        stem, num_str = m_rar.group(1), m_rar.group(2)
        pad_width = len(num_str)
        found: dict[int, Path] = {}
        if parent.is_dir():
            for entry in parent.iterdir():
                if not entry.is_file():
                    continue
                em = _MULTIPART_RAR_RE.match(entry.name)
                if em and em.group(1).lower() == stem.lower():
                    idx = int(em.group(2))
                    found[idx] = entry
                    pad_width = max(pad_width, len(em.group(2)))
        if not found:
            return "rar_part", archive_path, [], [f"{stem}.part{str(1).zfill(pad_width)}.rar"]
        max_n = max(found)
        # Normalizar si se indicó una parte intermedia
        if 1 in found:
            first_path = found[1]
        else:
            first_path = found[min(found)]
        parts = [found[i] for i in sorted(found)]
        missing = [
            f"{stem}.part{str(i).zfill(pad_width)}.rar"
            for i in range(1, max_n + 1)
            if i not in found
        ]
        # Si solo existe .part1.rar, puede faltar .part2.rar (se comprobará también al listar)
        return "rar_part", first_path, parts, missing

    m_r = _MULTIPART_R_RE.match(name)
    if m_r or (low.endswith(".rar") and (parent / f"{archive_path.stem}.r00").is_file()):
        stem = m_r.group(1) if m_r else archive_path.stem
        main_rar: Path | None = None
        found_r: dict[int, Path] = {}
        if parent.is_dir():
            for entry in parent.iterdir():
                if not entry.is_file():
                    continue
                if entry.name.lower() == f"{stem.lower()}.rar":
                    main_rar = entry
                    continue
                em = _MULTIPART_R_RE.match(entry.name)
                if em and em.group(1).lower() == stem.lower():
                    found_r[int(em.group(2))] = entry
        parts: list[Path] = []
        missing: list[str] = []
        if main_rar is not None:
            parts.append(main_rar)
            first_path = main_rar
        else:
            missing.append(f"{stem}.rar")
            first_path = found_r[min(found_r)] if found_r else archive_path
        if found_r:
            max_r = max(found_r)
            for i in range(0, max_r + 1):
                if i in found_r:
                    parts.append(found_r[i])
                else:
                    missing.append(f"{stem}.r{i:02d}")
        return "rar_old", first_path, parts, missing

    m_z = _MULTIPART_Z_RE.match(name)
    if m_z or (low.endswith(".zip") and (parent / f"{archive_path.stem}.z01").is_file()):
        stem = m_z.group(1) if m_z else archive_path.stem
        main_zip: Path | None = None
        found_z: dict[int, Path] = {}
        if parent.is_dir():
            for entry in parent.iterdir():
                if not entry.is_file():
                    continue
                if entry.name.lower() == f"{stem.lower()}.zip":
                    main_zip = entry
                    continue
                em = _MULTIPART_Z_RE.match(entry.name)
                if em and em.group(1).lower() == stem.lower():
                    found_z[int(em.group(2))] = entry
        parts = []
        missing = []
        if found_z:
            max_z = max(found_z)
            for i in range(1, max_z + 1):
                if i in found_z:
                    parts.append(found_z[i])
                else:
                    missing.append(f"{stem}.z{i:02d}")
        if main_zip is not None:
            parts.append(main_zip)
            first_path = main_zip
        else:
            missing.append(f"{stem}.zip")
            first_path = parts[0] if parts else archive_path
        return "zip_split", first_path, parts, missing

    m_seq = _MULTIPART_SEQ_RE.match(name) or _MULTIPART_GENERIC_001_RE.match(name)
    if m_seq:
        seq_stem, num_str = m_seq.group(1), m_seq.group(2)
        pad_width = max(3, len(num_str))
        found_s: dict[int, Path] = {}
        if parent.is_dir():
            for entry in parent.iterdir():
                if not entry.is_file():
                    continue
                em = _MULTIPART_SEQ_RE.match(entry.name) or _MULTIPART_GENERIC_001_RE.match(entry.name)
                if em and em.group(1).lower() == seq_stem.lower():
                    found_s[int(em.group(2))] = entry
                    pad_width = max(pad_width, len(em.group(2)))
        low_stem = seq_stem.lower()
        if low_stem.endswith(".7z"):
            fmt_kind: FormatKind = "7z_split"
        elif low_stem.endswith(".zip"):
            fmt_kind = "zip_split"
        else:
            fmt_kind = "split_001"
        if not found_s:
            return fmt_kind, archive_path, [], [f"{seq_stem}.{str(1).zfill(pad_width)}"]
        max_s = max(found_s)
        parts = [found_s[i] for i in sorted(found_s)]
        missing = [
            f"{seq_stem}.{str(i).zfill(pad_width)}"
            for i in range(1, max_s + 1)
            if i not in found_s
        ]
        first_path = found_s[1] if 1 in found_s else parts[0]
        return fmt_kind, first_path, parts, missing

    return "single", archive_path, ([archive_path] if archive_path.is_file() else []), []


def parse_unrar_lt_output(output: str) -> tuple[int, bool, bool, bool]:
    """Parsea la salida de `unrar lt` sin duplicar archivos repartidos entre volúmenes.

    Devuelve ``(total_bytes, size_known, requires_password, headers_encrypted)``.
    """
    text = output or ""
    low = text.lower()
    headers_encrypted = bool(
        "encrypted headers" in low
        or "cannot list" in low
        or _UNRAR_PW_PROMPT_RE.search(text)
    )
    requires_password = headers_encrypted or bool(_RAR_ENC_HEADER_RE.search(text))

    seen_full: set[tuple[str, int]] = set()
    total_bytes = 0
    saw_entry = False

    cur_name = ""
    cur_type = ""
    cur_size: int | None = None
    cur_flags = ""

    def _flush_entry() -> None:
        nonlocal total_bytes, saw_entry, requires_password
        if not cur_name:
            return
        if "encrypted" in cur_flags.lower():
            requires_password = True
        if cur_type.lower() == "file" and cur_size is not None and cur_size >= 0:
            saw_entry = True
            is_cont = "split before" in cur_flags.lower()
            key = (cur_name.strip(), cur_size)
            if not is_cont and key not in seen_full:
                seen_full.add(key)
                total_bytes += cur_size

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            _flush_entry()
            cur_name = ""
            cur_type = ""
            cur_size = None
            cur_flags = ""
            continue
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key_low = k.strip().lower()
        val = v.strip()
        if key_low == "name":
            _flush_entry()
            cur_name = val
            cur_type = ""
            cur_size = None
            cur_flags = ""
        elif key_low == "type":
            cur_type = val
        elif key_low == "size":
            digits = re.sub(r"[^\d]", "", val)
            if digits:
                cur_size = int(digits)
        elif key_low in {"flags", "details", "attributes"}:
            cur_flags = f"{cur_flags} {val}".strip()

    _flush_entry()
    if headers_encrypted and not saw_entry:
        return 0, False, True, True
    return total_bytes, saw_entry, requires_password, headers_encrypted


def parse_7zz_l_slt_output(output: str) -> tuple[int, bool, bool, bool]:
    """Parsea la salida de `7zz l -slt`.

    Devuelve ``(total_bytes, size_known, requires_password, headers_encrypted)``.
    """
    text = output or ""
    low = text.lower()
    headers_encrypted = bool(
        "can not open encrypted" in low
        or "cannot open encrypted" in low
        or "wrong password" in low
    )
    requires_password = headers_encrypted or ("encrypted = +" in low)

    total_bytes = 0
    saw_entry = False
    in_body = False
    cur_path = ""
    cur_size: int | None = None
    cur_folder = False
    cur_enc = False

    def _flush() -> None:
        nonlocal total_bytes, saw_entry, requires_password
        if not cur_path or cur_folder:
            return
        if cur_enc:
            requires_password = True
        if cur_size is not None and cur_size >= 0:
            saw_entry = True
            total_bytes += cur_size

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line == "----------":
            in_body = True
            continue
        if not in_body:
            continue
        if not line:
            _flush()
            cur_path = ""
            cur_size = None
            cur_folder = False
            cur_enc = False
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        kl = k.strip().lower()
        val = v.strip()
        if kl == "path":
            cur_path = val
        elif kl == "size" and val.isdigit():
            cur_size = int(val)
        elif kl == "folder":
            cur_folder = val == "+"
        elif kl == "encrypted":
            cur_enc = val == "+"

    _flush()
    if headers_encrypted and not saw_entry:
        return 0, False, True, True
    return total_bytes, saw_entry, requires_password, headers_encrypted


async def inspect_multipart_archive(
    archive_path: Path,
    bin_dir: Path,
    *,
    password: str | None = None,
    timeout_sec: float = 45.0,
) -> MultipartArchiveInfo:
    """Lista un archivo (simple o partido), verifica sus partes, contraseña y tamaño descomprimido."""
    fmt_kind, first_part, parts, missing_parts = discover_multipart_volumes(archive_path)
    total_parts_bytes = sum(_safe_stat_size(p) for p in parts)
    max_part_bytes = max((_safe_stat_size(p) for p in parts), default=0)
    is_multipart = fmt_kind != "single"
    is_rar_vol = fmt_kind in {"rar_part", "rar_old"}

    info = MultipartArchiveInfo(
        archive_path=first_part,
        format_kind=fmt_kind,
        is_multipart=is_multipart,
        is_rar_volume=is_rar_vol,
        parts=parts,
        missing_parts=missing_parts,
        total_parts_bytes=total_parts_bytes,
        max_part_bytes=max_part_bytes,
    )
    if not parts:
        info.error = f"No se encontró el archivo {archive_path.name}."
        return info
    if missing_parts:
        return info

    low_name = first_part.name.lower()
    if fmt_kind == "single" and low_name.endswith(".zip"):
        try:
            def _list_zip() -> tuple[int, bool]:
                with zipfile.ZipFile(first_part, "r") as zf:
                    infos = [i for i in zf.infolist() if not i.is_dir()]
                    return sum(int(i.file_size) for i in infos), any(bool(i.flag_bits & 0x1) for i in infos)

            z_size, z_enc = await asyncio.to_thread(_list_zip)
            info.uncompressed_bytes = z_size
            info.size_known = True
            info.requires_password = z_enc
            return info
        except zipfile.BadZipFile:
            info.error = f"El archivo {first_part.name} está dañado o incompleto."
            return info
        except Exception as exc:
            logger.warning("Fallo listando ZIP %s: %s", first_part.name, exc)

    if fmt_kind == "single" and any(low_name.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
        try:
            def _list_tar() -> int:
                with tarfile.open(first_part, "r:*") as tf:
                    return sum(int(m.size) for m in tf.getmembers() if m.isfile())

            info.uncompressed_bytes = await asyncio.to_thread(_list_tar)
            info.size_known = True
            return info
        except Exception as exc:
            logger.warning("Fallo listando TAR %s: %s", first_part.name, exc)
            info.error = f"No se pudo listar {first_part.name}: {exc}"
            return info

    exe: str | None = None
    is_rar_tool = False
    if is_rar_vol or low_name.endswith(".rar"):
        exe = await asyncio.to_thread(_detect_unrar, bin_dir)
        if not exe:
            exe = await asyncio.to_thread(ensure_unrar, bin_dir)
        if exe:
            is_rar_tool = Path(exe).name.lower() in {"unrar", "rar"}
        else:
            exe = await asyncio.to_thread(ensure_7zz, bin_dir)
    else:
        exe = await asyncio.to_thread(ensure_7zz, bin_dir)

    if not exe:
        info.error = "No hay herramienta unrar/rar ni 7zz disponible para listar el archivo."
        return info

    if is_rar_tool:
        pwd_arg = f"-p{password}" if password else "-p-"
        cmd = [exe, "lt", "-c-", pwd_arg, str(first_part)]
    else:
        pwd_arg = f"-p{password}" if password else "-p"
        cmd = [exe, "l", "-slt", "-y", pwd_arg, str(first_part)]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        _kill_process_group(proc.pid, signal.SIGKILL)
        await proc.wait()
        info.error = f"Tiempo límite ({int(timeout_sec)}s) listando {first_part.name}."
        return info

    out_s = (out_b or b"").decode("utf-8", errors="replace")
    err_s = (err_b or b"").decode("utf-8", errors="replace")
    combined = f"{err_s}\n{out_s}"

    if is_rar_tool:
        total_b, size_ok, req_pw, hdr_enc = parse_unrar_lt_output(combined)
    else:
        total_b, size_ok, req_pw, hdr_enc = parse_7zz_l_slt_output(combined)

    if _is_missing_volume_text(combined):
        info.missing_parts.append("volumen siguiente no encontrado")
        return info
    if proc.returncode != 0 and _is_password_error_text(combined) and not size_ok:
        info.requires_password = True
        info.headers_encrypted = True
        info.size_known = False
        return info
    if proc.returncode != 0 and _is_corrupt_archive_text(combined):
        info.error = f"El archivo {first_part.name} está dañado o incompleto."
        return info

    info.uncompressed_bytes = total_b
    info.size_known = size_ok
    info.requires_password = req_pw
    info.headers_encrypted = hdr_enc
    if proc.returncode != 0 and not size_ok:
        safe_detail = _mask_secret((err_s or out_s).strip(), password)[:200]
        info.error = f"No se pudo listar {first_part.name}: {safe_detail or f'código {proc.returncode}'}"
    return info


def plan_extraction_space(
    info: MultipartArchiveInfo,
    free_bytes: int,
    *,
    reserve_bytes: int = RESERVE_FREE_BYTES,
) -> SpacePlan:
    """Evalúa si el archivo cabe en modo normal, modo RAR poco disco, o falta espacio."""
    free_b = max(0, int(free_bytes))
    if info.missing_parts:
        miss_txt = ", ".join(info.missing_parts[:5])
        return SpacePlan(
            mode="missing_parts",
            free_bytes=free_b,
            required_bytes=0,
            shortfall_bytes=0,
            reserve_bytes=reserve_bytes,
            message=f"Faltan partes del archivo ({miss_txt}). No se extraerá ni se borrará nada.",
        )
    if info.error:
        return SpacePlan(
            mode="error",
            free_bytes=free_b,
            required_bytes=0,
            shortfall_bytes=0,
            reserve_bytes=reserve_bytes,
            message=info.error,
        )
    if info.headers_encrypted and not info.size_known:
        return SpacePlan(
            mode="needs_password",
            free_bytes=free_b,
            required_bytes=0,
            shortfall_bytes=0,
            reserve_bytes=reserve_bytes,
            message=(
                f"Las cabeceras de {info.archive_path.name} están cifradas; "
                "se necesita la contraseña antes de calcular el espacio requerido."
            ),
        )
    if not info.size_known:
        # Sin tamaño conocido no se arriesga borrado progresivo.
        est_req = info.total_parts_bytes + reserve_bytes
        if free_b >= est_req:
            return SpacePlan(
                mode="normal",
                free_bytes=free_b,
                required_bytes=est_req,
                shortfall_bytes=0,
                reserve_bytes=reserve_bytes,
                message="No se pudo determinar tamaño descomprimido exacto; usando modo normal.",
            )
        return SpacePlan(
            mode="insufficient",
            free_bytes=free_b,
            required_bytes=est_req,
            shortfall_bytes=est_req - free_b,
            reserve_bytes=reserve_bytes,
            message=(
                f"No hay espacio suficiente ({_fmt_bytes(free_b)} libres; "
                f"faltan aprox. {_fmt_bytes(est_req - free_b)})."
            ),
        )

    normal_req = info.uncompressed_bytes + reserve_bytes
    if free_b >= normal_req:
        return SpacePlan(
            mode="normal",
            free_bytes=free_b,
            required_bytes=normal_req,
            shortfall_bytes=0,
            reserve_bytes=reserve_bytes,
            message=(
                f"Espacio suficiente para extracción normal "
                f"(libre {_fmt_bytes(free_b)} >= requerido {_fmt_bytes(normal_req)})."
            ),
        )

    if info.is_rar_volume and len(info.parts) >= 2:
        low_disk_req = max(0, info.uncompressed_bytes - info.total_parts_bytes) + info.max_part_bytes + reserve_bytes
        if free_b >= low_disk_req:
            return SpacePlan(
                mode="low_disk_rar",
                free_bytes=free_b,
                required_bytes=low_disk_req,
                shortfall_bytes=0,
                reserve_bytes=reserve_bytes,
                message=(
                    f"No cabe en modo normal (necesita {_fmt_bytes(normal_req)}, hay {_fmt_bytes(free_b)}). "
                    f"Sí cabe en modo poco disco para RAR ({_fmt_bytes(low_disk_req)} necesarios) "
                    f"borrando cada una de las {len(info.parts)} partes al avanzar."
                ),
            )
        shortfall = low_disk_req - free_b
        return SpacePlan(
            mode="insufficient",
            free_bytes=free_b,
            required_bytes=low_disk_req,
            shortfall_bytes=shortfall,
            reserve_bytes=reserve_bytes,
            message=(
                f"Espacio insuficiente incluso en modo poco disco RAR: "
                f"libre {_fmt_bytes(free_b)}, requerido {_fmt_bytes(low_disk_req)}, "
                f"faltan {_fmt_bytes(shortfall)}."
            ),
        )

    shortfall = normal_req - free_b
    return SpacePlan(
        mode="insufficient",
        free_bytes=free_b,
        required_bytes=normal_req,
        shortfall_bytes=shortfall,
        reserve_bytes=reserve_bytes,
        message=(
            f"Espacio insuficiente para extraer {info.archive_path.name} sin borrar partes: "
            f"libre {_fmt_bytes(free_b)}, requerido {_fmt_bytes(normal_req)}, "
            f"faltan {_fmt_bytes(shortfall)}."
        ),
    )


def format_low_disk_confirm_text(info: MultipartArchiveInfo, plan: SpacePlan) -> str:
    """Construye el aviso claro de confirmación antes de borrar partes progresivamente."""
    return (
        f"⚠️ **Poco disco — Se irán borrando las partes al extraer**\n"
        f"• **Archivo:** `{info.archive_path.name}` ({len(info.parts)} partes · {_fmt_bytes(info.total_parts_bytes)})\n"
        f"• **Tamaño descomprimido:** `{_fmt_bytes(info.uncompressed_bytes)}`\n"
        f"• **Espacio libre:** `{_fmt_bytes(plan.free_bytes)}`\n"
        f"• **Requerido (modo poco disco):** `{_fmt_bytes(plan.required_bytes)}`\n\n"
        f"Cada parte se borrará **solo cuando `unrar` ya haya pedido la siguiente**. "
        f"La última parte se borra **solo si todo termina sin errores**. "
        f"Si algo falla o el disco baja de {_fmt_bytes(EMERGENCY_MIN_FREE_BYTES)}, se detendrá sin borrar nada más."
    )


async def extract_rar_volumes_low_disk(
    info: MultipartArchiveInfo,
    dest_dir: Path,
    bin_dir: Path,
    *,
    password: str | None = None,
    cancel_event: asyncio.Event | None = None,
    on_progress: Callable[[LowDiskExtractProgress], Awaitable[None]] | None = None,
    emergency_min_free_bytes: int = EMERGENCY_MIN_FREE_BYTES,
    timeout_sec: float | None = None,
    unrar_exe: str | None = None,
) -> LowDiskExtractResult:
    """Ejecuta `unrar x -vp` vía PTY nativo borrando cada parte solo cuando unrar pide la siguiente."""
    if not info.is_rar_volume:
        raise LowDiskExtractError("El modo poco disco solo aplica a volúmenes RAR (.part1.rar o .rar/.r00).")
    if info.missing_parts:
        raise LowDiskExtractError(
            f"Faltan partes del archivo RAR: {', '.join(info.missing_parts[:5])}.",
            remaining_parts=[p.name for p in info.parts],
            error_kind="missing_parts",
        )
    if not info.parts or not info.parts[0].is_file():
        raise LowDiskExtractError("No se encontró la primera parte del archivo RAR.", error_kind="missing_parts")

    dest_dir.mkdir(parents=True, exist_ok=True)
    exe = unrar_exe or await asyncio.to_thread(_detect_unrar, bin_dir)
    if not exe:
        exe = await asyncio.to_thread(ensure_unrar, bin_dir)
    if not exe:
        raise LowDiskExtractError(
            "No hay binario unrar/rar disponible para la extracción con poco disco.",
            remaining_parts=[p.name for p in info.parts],
            error_kind="missing_tool",
        )

    free_now = int(shutil.disk_usage(dest_dir).free)
    if free_now < emergency_min_free_bytes:
        raise LowDiskExtractError(
            f"Espacio libre ({_fmt_bytes(free_now)}) ya está por debajo del piso de seguridad "
            f"({_fmt_bytes(emergency_min_free_bytes)}).",
            remaining_parts=[p.name for p in info.parts],
            error_kind="low_disk",
        )

    total_mb = info.total_parts_bytes / (1024.0 * 1024.0)
    eff_timeout = float(timeout_sec) if timeout_sec is not None else max(300.0, min(7200.0, 180.0 + (total_mb / 5.0)))
    pwd_arg = f"-p{password}" if password else "-p-"
    cmd = [exe, "x", "-vp", "-o+", "-y", pwd_arg, str(info.parts[0]), str(dest_dir)]

    master_fd, slave_fd = pty.openpty()
    proc: asyncio.subprocess.Process | None = None
    loop = asyncio.get_running_loop()
    chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
    reader_registered = False

    def _on_pty_readable() -> None:
        try:
            data = os.read(master_fd, 4096)
        except OSError as exc:
            if exc.errno in (errno.EIO, errno.EBADF):
                chunks.put_nowait(None)
                return
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return
            logger.warning("Error leyendo PTY de unrar: %s", exc)
            chunks.put_nowait(None)
            return
        if not data:
            chunks.put_nowait(None)
            return
        chunks.put_nowait(data)

    deleted_parts: list[str] = []
    current_idx = 0
    last_percent = -1
    last_emit = 0.0
    output_tail: list[str] = []
    rolling_buf = ""
    abort_reason = ""
    abort_kind = "error"
    handled_next_for_idx: set[int] = set()
    last_insert_handled_at = 0.0

    def _remaining_names() -> list[str]:
        return [p.name for p in info.parts if p.exists()]

    async def _emit(force: bool = False) -> None:
        nonlocal last_emit
        if on_progress is None:
            return
        now = time.monotonic()
        if not force and (now - last_emit) < 1.2:
            return
        last_emit = now
        cur_free = 0
        with contextlib.suppress(OSError):
            cur_free = int(shutil.disk_usage(dest_dir).free)
        ext_b = await asyncio.to_thread(_dir_size_bytes, dest_dir)
        cur_name = info.parts[min(current_idx, len(info.parts) - 1)].name
        try:
            await on_progress(
                LowDiskExtractProgress(
                    percent=max(0, min(100, last_percent if last_percent >= 0 else 0)),
                    current_part_index=min(current_idx + 1, len(info.parts)),
                    total_parts=len(info.parts),
                    current_part_name=cur_name,
                    deleted_parts=list(deleted_parts),
                    extracted_bytes=ext_b,
                    free_bytes=cur_free,
                )
            )
        except Exception as exc:
            logger.warning("Error emitiendo progreso de extracción poco disco: %s", exc)

    def _stop_proc() -> None:
        if proc is not None and proc.returncode is None:
            _kill_process_group(proc.pid, signal.SIGTERM)

    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
                start_new_session=True,
            )
        finally:
            with contextlib.suppress(OSError):
                os.close(slave_fd)

        loop.add_reader(master_fd, _on_pty_readable)
        reader_registered = True

        started_at = time.monotonic()
        eof_seen = False

        async def _watchdog() -> None:
            nonlocal abort_reason, abort_kind
            while proc is not None and proc.returncode is None and not abort_reason:
                await asyncio.sleep(DISK_POLL_INTERVAL_SEC)
                if cancel_event is not None and cancel_event.is_set():
                    abort_reason = "Extracción cancelada por el usuario."
                    abort_kind = "cancelled"
                    _stop_proc()
                    return
                if (time.monotonic() - started_at) >= eff_timeout:
                    abort_reason = f"Tiempo límite ({int(eff_timeout)}s) agotado durante la extracción."
                    abort_kind = "timeout"
                    _stop_proc()
                    return
                try:
                    free_chk = int(shutil.disk_usage(dest_dir).free)
                except OSError as exc:
                    logger.warning("No se pudo leer espacio libre en %s: %s", dest_dir, exc)
                    continue
                if free_chk < emergency_min_free_bytes:
                    abort_reason = (
                        f"Extracción detenida para evitar llenar el disco "
                        f"(libre {_fmt_bytes(free_chk)} < piso {_fmt_bytes(emergency_min_free_bytes)})."
                    )
                    abort_kind = "low_disk"
                    _stop_proc()
                    return

        watch_task = asyncio.create_task(_watchdog())
        try:
            while not eof_seen and not abort_reason:
                try:
                    chunk = await asyncio.wait_for(chunks.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    if proc.returncode is not None:
                        break
                    continue
                if chunk is None:
                    eof_seen = True
                    break
                text = chunk.decode("utf-8", errors="replace")
                output_tail.append(text)
                if len(output_tail) > 64:
                    output_tail = output_tail[-64:]
                rolling_buf = (rolling_buf + text)[-4096:]

                # Detectar porcentaje de progreso
                pct_matches = _PERCENT_RE.findall(text)
                if pct_matches:
                    new_pct = max(0, min(100, int(pct_matches[-1])))
                    if new_pct != last_percent:
                        last_percent = new_pct
                        await _emit(force=False)

                # Si unrar pide contraseña de forma interactiva, detener sin borrar nada más
                if _UNRAR_PW_PROMPT_RE.search(rolling_buf):
                    abort_reason = (
                        "Contraseña incorrecta o requerida."
                        if password
                        else "El archivo exige contraseña y no se proporcionó ninguna."
                    )
                    abort_kind = "password"
                    _stop_proc()
                    break

                # Detectar solicitud del siguiente volumen (`unrar x -vp`)
                # Ej.: "Insert disk with /ruta/juego.part2.rar [C]ontinue, [Q]uit"
                m_insert = _INSERT_DISK_RE.search(rolling_buf)
                has_continue_prompt = bool(_PRESS_ENTER_RE.search(rolling_buf))
                # Evitar disparar dos veces si "[C]ontinue, [Q]uit" llegó en un chunk posterior
                if m_insert is not None and not has_continue_prompt and not rolling_buf.rstrip().endswith("]"):
                    # Esperar un momento al cierre de la línea si es un path parcial sin confirmación aún
                    if not (".rar" in m_insert.group(1).lower() or re.search(r"\.r\d{2}\b", m_insert.group(1), re.I)):
                        m_insert = None
                cooldown_ok = (time.monotonic() - last_insert_handled_at) >= 0.4
                should_handle_prompt = (
                    (m_insert is not None)
                    or (has_continue_prompt and cooldown_ok)
                )
                if should_handle_prompt and current_idx not in handled_next_for_idx:
                    next_idx = current_idx + 1
                    if next_idx < len(info.parts):
                        next_part = info.parts[next_idx]
                        if m_insert is not None:
                            req_raw = _TRAILING_PROMPT_SUFFIX_RE.sub("", m_insert.group(1)).strip().strip("'\"")
                            req_name = Path(req_raw).name
                            if req_name and req_name.lower() != next_part.name.lower():
                                abort_reason = (
                                    f"unrar pidió un volumen inesperado ({req_name}); "
                                    f"se esperaba {next_part.name}."
                                )
                                abort_kind = "missing_volume"
                                _stop_proc()
                                break
                        if not next_part.is_file():
                            abort_reason = f"Falta la siguiente parte requerida ({next_part.name})."
                            abort_kind = "missing_volume"
                            _stop_proc()
                            break
                        cur_part = info.parts[current_idx]
                        handled_next_for_idx.add(current_idx)
                        last_insert_handled_at = time.monotonic()
                        rolling_buf = ""
                        try:
                            cur_part.unlink(missing_ok=False)
                            deleted_parts.append(cur_part.name)
                            logger.info(
                                "Parte eliminada tras solicitud de siguiente volumen: %s -> %s",
                                cur_part.name,
                                next_part.name,
                            )
                        except OSError as exc:
                            abort_reason = f"No se pudo borrar {cur_part.name} tras avanzar al siguiente volumen: {exc}"
                            abort_kind = "io_error"
                            _stop_proc()
                            break
                        current_idx = next_idx
                        await _emit(force=True)
                        try:
                            os.write(master_fd, b"c\n")
                        except OSError as exc:
                            abort_reason = f"No se pudo confirmar el siguiente volumen a unrar: {exc}"
                            abort_kind = "io_error"
                            _stop_proc()
                            break
                    else:
                        abort_reason = f"unrar solicitó un volumen adicional más allá de {info.parts[-1].name}."
                        abort_kind = "missing_volume"
                        _stop_proc()
                        break

            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    _kill_process_group(proc.pid, signal.SIGKILL)
                    await proc.wait()
        finally:
            if not watch_task.done():
                watch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watch_task
    finally:
        if reader_registered:
            with contextlib.suppress(Exception):
                loop.remove_reader(master_fd)
        with contextlib.suppress(OSError):
            os.close(master_fd)
        if proc is not None and proc.returncode is None:
            _kill_process_group(proc.pid, signal.SIGKILL)
            with contextlib.suppress(Exception):
                await proc.wait()

    _cleanup_symlinks(dest_dir)
    combined_out = _mask_secret("".join(output_tail), password)
    rc = int(proc.returncode or 0) if proc is not None else -1

    if abort_reason:
        raise LowDiskExtractError(
            abort_reason,
            deleted_parts=deleted_parts,
            remaining_parts=_remaining_names(),
            error_kind=abort_kind,
        )

    if rc != 0:
        if _is_missing_volume_text(combined_out):
            msg = f"Falta una parte compañera para descomprimir {info.archive_path.name}."
            kind = "missing_volume"
        elif _is_password_error_text(combined_out):
            msg = (
                "La contraseña proporcionada es incorrecta o el archivo está dañado."
                if password
                else f"El archivo {info.archive_path.name} exige contraseña."
            )
            kind = "password"
        elif _is_corrupt_archive_text(combined_out):
            msg = f"El archivo {info.archive_path.name} está dañado o incompleto."
            kind = "corrupt"
        else:
            snippet = combined_out.strip()[-240:] or f"código {rc}"
            msg = f"Error de unrar extrayendo {info.archive_path.name}: {snippet}"
            kind = "error"
        raise LowDiskExtractError(
            msg,
            deleted_parts=deleted_parts,
            remaining_parts=_remaining_names(),
            error_kind=kind,
        )

    # Terminó sin errores: recién ahora se borra la última (y cualquier restante) parte.
    for part in info.parts:
        if part.exists():
            try:
                part.unlink()
                deleted_parts.append(part.name)
            except OSError as exc:
                logger.warning("No se pudo borrar la parte final %s: %s", part.name, exc)

    last_percent = 100
    await _emit(force=True)
    def _scan_extracted() -> list[Path]:
        items: list[Path] = []
        for root, _, files in os.walk(dest_dir, followlinks=False):
            for fn in files:
                p = Path(root) / fn
                if not p.is_symlink():
                    items.append(p)
        return sorted(items)

    extracted_files = await asyncio.to_thread(_scan_extracted)
    return LowDiskExtractResult(
        extracted_files=extracted_files,
        deleted_parts=deleted_parts,
        remaining_parts=_remaining_names(),
        used_low_disk=True,
    )


def format_low_disk_error_report(exc: LowDiskExtractError) -> str:
    """Formatea un mensaje claro indicando qué falló, qué partes se borraron y cuáles siguen en disco."""
    del_txt = ", ".join(exc.deleted_parts) if exc.deleted_parts else "ninguna"
    rem_txt = ", ".join(exc.remaining_parts) if exc.remaining_parts else "ninguna"
    return f"{exc}\nPartes eliminadas antes del fallo: {del_txt}.\nPartes conservadas en disco: {rem_txt}."
