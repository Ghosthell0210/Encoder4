"""Herramientas multimedia rápidas: capturas 3x3, remux copy, audio, split y hashing."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import shutil
import tempfile
from pathlib import Path

logger = logging.getLogger("hydrocompress.media_tools")


async def _terminate_subprocess(proc: asyncio.subprocess.Process, *, timeout_sec: float = 5.0) -> None:
    """Detiene de forma controlada un subproceso FFmpeg propio y espera su finalización."""
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            return
        await proc.wait()


async def _run_cancellable_ffmpeg(
    cmd: list[str],
    output_path: Path,
    *,
    cancel_event: asyncio.Event | None,
    label: str,
) -> tuple[int, bytes]:
    """Ejecuta FFmpeg sin shell con soporte de cancelación real antes, durante y al cierre."""
    if cancel_event is not None and cancel_event.is_set():
        output_path.unlink(missing_ok=True)
        raise asyncio.CancelledError(f"{label} cancelado antes de iniciar.")

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    if cancel_event is None:
        _, err = await proc.communicate()
        return int(proc.returncode or 0), err or b""

    comm_task = asyncio.create_task(proc.communicate())
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, _ = await asyncio.wait(
            {comm_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task in done and cancel_event.is_set():
            await _terminate_subprocess(proc)
            if not comm_task.done():
                comm_task.cancel()
            try:
                await comm_task
            except (asyncio.CancelledError, OSError):
                pass
            output_path.unlink(missing_ok=True)
            raise asyncio.CancelledError(f"{label} cancelado por el usuario.")

        cancel_task.cancel()
        try:
            await cancel_task
        except asyncio.CancelledError:
            pass
        _, err = await comm_task
        if cancel_event.is_set():
            output_path.unlink(missing_ok=True)
            raise asyncio.CancelledError(f"{label} cancelado por el usuario.")
        return int(proc.returncode or 0), err or b""
    except asyncio.CancelledError:
        await _terminate_subprocess(proc)
        if not comm_task.done():
            comm_task.cancel()
        try:
            await comm_task
        except (asyncio.CancelledError, OSError):
            pass
        output_path.unlink(missing_ok=True)
        raise
    finally:
        for tk in (comm_task, cancel_task):
            if not tk.done():
                tk.cancel()
                try:
                    await tk
                except (asyncio.CancelledError, OSError):
                    pass


async def generate_screenshot_grid(
    video_path: Path,
    output_image: Path,
    duration_sec: float,
    cols: int = 3,
    rows: int = 3,
) -> Path:
    """Genera una cuadrícula 3x3 con temporales aislados por operación."""
    output_image.parent.mkdir(parents=True, exist_ok=True)
    total = max(1, cols * rows)
    dur = max(10.0, duration_sec)
    step = dur / (total + 1)
    tmp_dir = Path(tempfile.mkdtemp(prefix="ss_grid_", dir=str(output_image.parent)))
    extracted_count = 0

    try:
        for i in range(1, total + 1):
            ts = step * i
            next_idx = extracted_count + 1
            frame_path = tmp_dir / f"frame_{next_idx}.jpg"
            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-ss",
                f"{ts:.2f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=480:-2",
                "-q:v",
                "3",
                str(frame_path),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            await proc.wait()
            if proc.returncode == 0 and frame_path.is_file() and frame_path.stat().st_size > 0:
                extracted_count = next_idx
            else:
                frame_path.unlink(missing_ok=True)

        if extracted_count == 0:
            raise RuntimeError("No se pudieron extraer capturas del video.")

        pattern = str(tmp_dir / "frame_%d.jpg")
        tmp_out = tmp_dir / "grid_out.jpg"
        tile_cmd = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-i",
            pattern,
            "-filter_complex",
            f"tile={cols}x{rows}:padding=6:color=black",
            "-q:v",
            "2",
            str(tmp_out),
        ]
        proc = await asyncio.create_subprocess_exec(
            *tile_cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        _, err = await proc.communicate()
        if proc.returncode != 0 or not tmp_out.is_file():
            raise RuntimeError(f"Error creando mosaico 3×3: {err.decode('utf-8', errors='replace')[:200]}")
        os.replace(tmp_out, output_image)
        return output_image
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp_dir, True)


async def generate_hd_frames(
    video_path: Path,
    out_dir: Path,
    duration_sec: float,
    count: int = 4,
) -> list[Path]:
    """Extrae 4 capturas individuales en HD repartidas por el video."""
    out_dir.mkdir(parents=True, exist_ok=True)
    dur = max(8.0, duration_sec)
    step = dur / (count + 1)
    results: list[Path] = []
    for i in range(1, count + 1):
        ts = step * i
        out_p = out_dir / f"hd_frame_{i}.jpg"
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-ss", f"{ts:.2f}", "-i", str(video_path),
            "-frames:v", "1", "-q:v", "2", str(out_p),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        await proc.wait()
        if out_p.is_file():
            results.append(out_p)
    return results


async def generate_thumbnail_frame(video_path: Path, thumb_path: Path, duration_sec: float) -> Path | None:
    seek_at = max(1.0, min(duration_sec * 0.25, 30.0)) if duration_sec > 4 else 0.0
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-ss", f"{seek_at:.2f}", "-i", str(video_path),
        "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "4", str(thumb_path),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await proc.wait()
    return thumb_path if thumb_path.is_file() else None


async def remux_container(
    input_path: Path,
    output_path: Path,
    *,
    ffmpeg_cmd: list[str] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> Path:
    """Remux instantáneo sin recodificar (-c copy)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if ffmpeg_cmd:
        cmd = list(ffmpeg_cmd)
    else:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-i", str(input_path),
            "-map", "0:v:0?", "-map", "0:a?", "-c", "copy",
        ]
        if output_path.suffix.lower() == ".mp4":
            cmd.extend(["-movflags", "+faststart"])
        else:
            cmd.extend(["-map", "0:s?", "-c:s", "copy"])
        cmd.append(str(output_path))
    rc, err = await _run_cancellable_ffmpeg(
        cmd,
        output_path,
        cancel_event=cancel_event,
        label="Remux",
    )
    if rc != 0 or not output_path.is_file():
        output_path.unlink(missing_ok=True)
        err_txt = err.decode("utf-8", errors="replace").strip()
        logger.warning("remux_container falló (rc=%s) para %s -> %s: %s", rc, input_path.name, output_path.name, err_txt[:300])
        raise RuntimeError(f"Remux falló: {err_txt[:240]}")
    return output_path


async def extract_audio_track(
    input_path: Path,
    output_path: Path,
    codec: str = "opus",
    *,
    cancel_event: asyncio.Event | None = None,
) -> Path:
    """Extrae únicamente la pista de audio en Opus o MP3 con cancelación real."""
    clean_codec = str(codec or "opus").strip().lower()
    if clean_codec not in {"opus", "mp3"}:
        raise ValueError("Códec de audio inválido; usa 'opus' o 'mp3'.")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if clean_codec == "mp3":
        a_args = ["-c:a", "libmp3lame", "-b:a", "192k"]
    else:
        a_args = ["-c:a", "libopus", "-b:a", "128k"]
    cmd = ["ffmpeg", "-y", "-hide_banner", "-i", str(input_path), "-vn", *a_args, str(output_path)]
    rc, err = await _run_cancellable_ffmpeg(
        cmd,
        output_path,
        cancel_event=cancel_event,
        label="Extracción de audio",
    )
    if rc != 0 or not output_path.is_file():
        output_path.unlink(missing_ok=True)
        err_txt = err.decode("utf-8", errors="replace").strip()
        logger.warning("extract_audio_track falló (rc=%s) para %s -> %s: %s", rc, input_path.name, output_path.name, err_txt[:300])
        raise RuntimeError(f"Extracción de audio falló: {err_txt[:240]}")
    return output_path


async def split_video_parts(
    input_path: Path,
    out_dir: Path,
    duration_sec: float,
    max_part_bytes: int = 1900 * 1024 * 1024,
) -> list[Path]:
    """Divide un video largo en segmentos sin recodificar (-c copy) por debajo del límite de Telegram."""
    out_dir.mkdir(parents=True, exist_ok=True)
    size = input_path.stat().st_size
    if size <= max_part_bytes or duration_sec <= 5:
        return [input_path]

    num_parts = max(2, math.ceil(size / max_part_bytes))
    seg_time = max(10, int(duration_sec / num_parts))
    ext = input_path.suffix or ".mp4"
    pattern = out_dir / f"{input_path.stem}.part%03d{ext}"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-i", str(input_path),
        "-c", "copy", "-map", "0", "-f", "segment",
        "-segment_time", str(seg_time), "-reset_timestamps", "1",
        str(pattern),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"Split FFmpeg falló: {err.decode('utf-8', errors='replace')[:240]}")
    parts = sorted(out_dir.glob(f"{input_path.stem}.part*{ext}"))
    return parts or [input_path]


async def split_file_parts(
    input_path: Path,
    out_dir: Path,
    duration_sec: float = 0.0,
    max_part_bytes: int = 1900 * 1024 * 1024,
) -> list[Path]:
    """Divide un archivo grande (video o binario/zip) en partes por debajo de max_part_bytes."""
    out_dir.mkdir(parents=True, exist_ok=True)
    size = input_path.stat().st_size
    if size <= max_part_bytes:
        return [input_path]

    if duration_sec > 5 and input_path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".ts", ".avi"}:
        try:
            parts = await split_video_parts(input_path, out_dir, duration_sec, max_part_bytes=max_part_bytes)
            if len(parts) > 1 and all(p.is_file() for p in parts):
                return parts
        except Exception as split_exc:
            logger.warning("split_video_parts falló, usando división binaria: %s", split_exc)

    parts: list[Path] = []
    ext = input_path.suffix or ".bin"
    stem = input_path.stem or "file"
    buf_size = 4 * 1024 * 1024
    with input_path.open("rb") as src:
        part_idx = 1
        while True:
            part_path = out_dir / f"{stem}.part{part_idx:03d}{ext}"
            bytes_written = 0
            with part_path.open("wb") as dst:
                while bytes_written < max_part_bytes:
                    chunk = src.read(min(buf_size, max_part_bytes - bytes_written))
                    if not chunk:
                        break
                    dst.write(chunk)
                    bytes_written += len(chunk)
            if bytes_written == 0:
                part_path.unlink(missing_ok=True)
                break
            parts.append(part_path)
            part_idx += 1
            if bytes_written < max_part_bytes:
                break
    return parts or [input_path]



def copy_file_slice(src_path: Path, dst_path: Path, offset: int, length: int) -> int:
    """Copia un segmento exacto de bytes desde src_path a dst_path."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    copied = 0
    buf_size = 1024 * 1024
    with src_path.open("rb") as src, dst_path.open("wb") as dst:
        src.seek(offset)
        remaining = length
        while remaining > 0:
            chunk = src.read(min(buf_size, remaining))
            if not chunk:
                break
            dst.write(chunk)
            copied += len(chunk)
            remaining -= len(chunk)
    return copied


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


async def verify_video_segment(segment_path: Path) -> tuple[bool, str]:
    """Verifica que un segmento comprimido es legible, tiene video y no está truncado/corrupto."""
    if not segment_path.is_file():
        return False, "El archivo del segmento no existe."
    try:
        sz = segment_path.stat().st_size
    except OSError as exc:
        return False, f"No se pudo leer el tamaño del segmento ({exc})."
    if sz < 1024:
        return False, f"Segmento demasiado pequeño ({sz} bytes)."

    probe_cmd = [
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_entries", "stream=codec_type,width,height:format=duration",
        str(segment_path),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *probe_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=20)
        if proc.returncode != 0:
            tail = err.decode("utf-8", errors="replace").strip()[:160]
            return False, f"ffprobe rechazó el segmento ({tail or proc.returncode})."
        data = json.loads(out.decode("utf-8", errors="replace"))
        streams = data.get("streams") or []
        v_streams = [s for s in streams if s.get("codec_type") == "video"]
        if not v_streams:
            return False, "El segmento no contiene pista de video."
        if int(v_streams[0].get("width") or 0) <= 0 or int(v_streams[0].get("height") or 0) <= 0:
            return False, "Dimensiones de video inválidas en el segmento."
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        if dur <= 0.2:
            return False, "Duración nula o corrupta en el segmento."
    except Exception as exc:
        return False, f"Error inspeccionando segmento ({exc})."

    # Comprobación rápida de cabecera y cola de frames para detectar moov/tramas corruptas
    for args in (
        ["ffmpeg", "-v", "error", "-t", "1.0", "-i", str(segment_path), "-f", "null", "-"],
        ["ffmpeg", "-v", "error", "-sseof", "-1.5", "-i", str(segment_path), "-f", "null", "-"],
    ):
        try:
            dproc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, derr = await asyncio.wait_for(dproc.communicate(), timeout=25)
            if dproc.returncode != 0:
                msg = derr.decode("utf-8", errors="replace").strip()[:160]
                return False, f"Trama corrupta detectada ({msg or dproc.returncode})."
        except Exception as exc:
            return False, f"Fallo verificando tramas ({exc})."

    return True, ""
