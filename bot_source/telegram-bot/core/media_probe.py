"""Inspección técnica avanzada vía ffprobe JSON, rango HTTP remoto y paquetes APK/ZIP/RAR."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import aiohttp

from core import net_guard
from core.ui_helpers import DIVIDER, human_duration, human_size, safe_code
from core.web_sniffer import _validate_external_url


@dataclass(slots=True)
class VideoStreamInfo:
    index: int
    codec: str = ""
    profile: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    pix_fmt: str = ""
    bit_depth: int = 8
    color_space: str = ""
    color_transfer: str = ""
    color_primaries: str = ""
    hdr_label: str = "SDR"
    aspect_ratio: str = ""
    bitrate_kbps: int = 0
    language: str = ""
    title: str = ""


@dataclass(slots=True)
class AudioStreamInfo:
    index: int
    codec: str = ""
    channels: int = 0
    channel_layout: str = ""
    sample_rate: int = 0
    bitrate_kbps: int = 0
    language: str = "und"
    title: str = ""
    is_default: bool = False


@dataclass(slots=True)
class SubtitleStreamInfo:
    index: int
    codec: str = ""
    language: str = "und"
    title: str = ""
    is_forced: bool = False
    is_default: bool = False


@dataclass(slots=True)
class ChapterInfo:
    title: str = ""
    start_sec: float = 0.0
    end_sec: float = 0.0


@dataclass(slots=True)
class ArchiveEntrySummary:
    format_name: str = ""
    file_count: int = 0
    dir_count: int = 0
    total_uncompressed_bytes: int = 0
    sample_entries: list[str] = field(default_factory=list)
    is_apk: bool = False
    has_manifest: bool = False
    has_obb_or_splits: bool = False
    sha256_short: str = ""


@dataclass(slots=True)
class MediaInfo:
    path: Path
    file_size: int = 0
    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    video_codec: str = ""
    pix_fmt: str = ""
    bitrate_kbps: int = 0
    is_hdr: bool = False
    has_audio: bool = False
    audio_codec: str = ""
    audio_channels: int = 0
    audio_sample_rate: int = 0
    has_subtitles: bool = False
    subtitle_langs: list[str] = field(default_factory=list)
    format_name: str = ""
    # Extensiones Pro
    video_streams: list[VideoStreamInfo] = field(default_factory=list)
    audio_streams: list[AudioStreamInfo] = field(default_factory=list)
    subtitle_streams: list[SubtitleStreamInfo] = field(default_factory=list)
    chapters: list[ChapterInfo] = field(default_factory=list)
    source_label: str = ""
    sha256_short: str = ""
    archive_summary: ArchiveEntrySummary | None = None


def _parse_fps(raw: str) -> float:
    if not raw or "/" not in raw:
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 0.0
    num, den = raw.split("/", 1)
    try:
        n = float(num)
        d = float(den)
        return round(n / d, 3) if d > 0 else 0.0
    except ValueError:
        return 0.0


def _infer_bit_depth(st: dict[str, Any], pix_fmt: str) -> int:
    try:
        bprs = int(st.get("bits_per_raw_sample") or 0)
        if bprs >= 8:
            return bprs
    except (TypeError, ValueError):
        pass
    low = (pix_fmt or "").lower()
    if "12le" in low or "12be" in low or "p12" in low:
        return 12
    if "10le" in low or "10be" in low or "p010" in low or "p10" in low:
        return 10
    return 8


def _infer_hdr_label(st: dict[str, Any]) -> tuple[bool, str]:
    trc = str(st.get("color_transfer") or "").lower()
    prim = str(st.get("color_primaries") or "").lower()
    side_data = st.get("side_data_list") or []
    side_blob = json.dumps(side_data, ensure_ascii=False).lower() if side_data else ""
    if "dovi" in side_blob or "dolby vision" in side_blob or "dv_profile" in side_blob:
        return True, "Dolby Vision"
    if trc == "smpte2084":
        return True, "HDR10"
    if trc == "arib-std-b67":
        return True, "HLG"
    if "2020" in prim:
        return True, "HDR (BT.2020)"
    return False, "SDR"


def _compute_aspect_ratio(st: dict[str, Any], width: int, height: int) -> str:
    dar = str(st.get("display_aspect_ratio") or "").strip()
    if dar and dar not in {"0:1", "0:0", "N/A"}:
        return dar
    if width > 0 and height > 0:
        g = math.gcd(width, height)
        return f"{width // g}:{height // g}"
    return ""


def compute_short_sha256(file_path: Path, *, max_bytes: int = 512 * 1024 * 1024) -> str:
    """Calcula huella corta SHA-256 (16 hex) para archivos locales <= max_bytes."""
    if not file_path.is_file():
        return ""
    try:
        sz = file_path.stat().st_size
        if sz <= 0 or sz > max_bytes:
            return ""
        h = hashlib.sha256()
        with file_path.open("rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()[:16].upper()
    except OSError:
        return ""


def _inspect_zip_like_sync(file_path: Path) -> ArchiveEntrySummary | None:
    suf = file_path.suffix.lower()
    is_apk = suf in {".apk", ".xapk", ".apkm", ".apks"}
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            infos = zf.infolist()
            files = [i for i in infos if not i.is_dir()]
            dirs = [i for i in infos if i.is_dir()]
            total_uncomp = sum(max(0, int(i.file_size or 0)) for i in files)
            names = [i.filename for i in files]
            low_names = [n.lower() for n in names]
            has_manifest = any(n == "androidmanifest.xml" or n.endswith("/androidmanifest.xml") for n in low_names)
            has_obb_splits = any(
                n.endswith((".apk", ".obb")) or "config." in n or n == "manifest.json"
                for n in low_names
            )
            samples = [Path(n).name or n for n in names[:8]]
            sha_s = compute_short_sha256(file_path)
            return ArchiveEntrySummary(
                format_name=suf.lstrip(".").upper() or "ZIP",
                file_count=len(files),
                dir_count=len(dirs),
                total_uncompressed_bytes=total_uncomp,
                sample_entries=samples,
                is_apk=is_apk or has_manifest,
                has_manifest=has_manifest,
                has_obb_or_splits=has_obb_splits and suf in {".xapk", ".apkm", ".apks"},
                sha256_short=sha_s,
            )
    except Exception:
        return None


async def probe_archive_or_package(file_path: Path) -> ArchiveEntrySummary | None:
    """Inspecciona paquetes .apk/.xapk/.zip o archivos binarios/comprimidos locales."""
    if not file_path.is_file():
        return None
    suf = file_path.suffix.lower()
    if suf in {".zip", ".apk", ".xapk", ".apkm", ".apks"}:
        res = await asyncio.to_thread(_inspect_zip_like_sync, file_path)
        if res is not None:
            return res

    sha_s = await asyncio.to_thread(compute_short_sha256, file_path)
    fmt = suf.lstrip(".").upper() or "BIN"
    if suf in {".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".iso", ".exe", ".bin", ".img"}:
        return ArchiveEntrySummary(
            format_name=fmt,
            file_count=0,
            dir_count=0,
            total_uncompressed_bytes=0,
            sample_entries=[],
            is_apk=False,
            sha256_short=sha_s,
        )
    if sha_s:
        return ArchiveEntrySummary(format_name=fmt, sha256_short=sha_s)
    return None


def _populate_mediainfo_from_ffprobe_dict(info: MediaInfo, data: dict[str, Any]) -> None:
    fmt = data.get("format") or {}
    info.format_name = str(fmt.get("format_name") or "")
    if info.file_size <= 0:
        with contextlib.suppress(TypeError, ValueError):
            info.file_size = int(fmt.get("size") or 0)
    try:
        info.duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        info.duration = 0.0
    try:
        br = int(fmt.get("bit_rate") or 0)
        info.bitrate_kbps = br // 1000 if br > 0 else 0
    except (TypeError, ValueError):
        info.bitrate_kbps = 0

    for st in data.get("streams") or []:
        ctype = st.get("codec_type")
        idx = int(st.get("index") or 0)
        tags = st.get("tags") or {}
        disp = st.get("disposition") or {}
        lang = str(tags.get("language") or tags.get("LANGUAGE") or "und").strip()
        title = str(tags.get("title") or tags.get("handler_name") or "").strip()

        if ctype == "video":
            vcodec = str(st.get("codec_name") or "")
            prof = str(st.get("profile") or "")
            w = int(st.get("width") or 0)
            h = int(st.get("height") or 0)
            pfmt = str(st.get("pix_fmt") or "")
            fps = _parse_fps(str(st.get("avg_frame_rate") or st.get("r_frame_rate") or ""))
            bdepth = _infer_bit_depth(st, pfmt)
            is_hdr, hdr_lbl = _infer_hdr_label(st)
            ar = _compute_aspect_ratio(st, w, h)
            vbr = 0
            with contextlib.suppress(TypeError, ValueError):
                vbr = int(st.get("bit_rate") or 0) // 1000
            v_item = VideoStreamInfo(
                index=idx,
                codec=vcodec,
                profile=prof,
                width=w,
                height=h,
                fps=fps,
                pix_fmt=pfmt,
                bit_depth=bdepth,
                color_space=str(st.get("color_space") or ""),
                color_transfer=str(st.get("color_transfer") or ""),
                color_primaries=str(st.get("color_primaries") or ""),
                hdr_label=hdr_lbl,
                aspect_ratio=ar,
                bitrate_kbps=vbr,
                language=lang,
                title=title,
            )
            info.video_streams.append(v_item)
            if not info.video_codec:
                info.video_codec = vcodec
                info.width = w
                info.height = h
                info.pix_fmt = pfmt
                info.fps = fps
                info.is_hdr = is_hdr
                if info.duration <= 0:
                    with contextlib.suppress(TypeError, ValueError):
                        info.duration = float(st.get("duration") or 0.0)
        elif ctype == "audio":
            acodec = str(st.get("codec_name") or "")
            ch = int(st.get("channels") or 0)
            clayout = str(st.get("channel_layout") or "")
            sr = int(st.get("sample_rate") or 0)
            abr = 0
            with contextlib.suppress(TypeError, ValueError):
                abr = int(st.get("bit_rate") or 0) // 1000
            a_item = AudioStreamInfo(
                index=idx,
                codec=acodec,
                channels=ch,
                channel_layout=clayout,
                sample_rate=sr,
                bitrate_kbps=abr,
                language=lang or "und",
                title=title,
                is_default=bool(disp.get("default")),
            )
            info.audio_streams.append(a_item)
            if not info.has_audio:
                info.has_audio = True
                info.audio_codec = acodec
                info.audio_channels = ch
                info.audio_sample_rate = sr
        elif ctype == "subtitle":
            info.has_subtitles = True
            scodec = str(st.get("codec_name") or "")
            s_item = SubtitleStreamInfo(
                index=idx,
                codec=scodec,
                language=lang or "und",
                title=title,
                is_forced=bool(disp.get("forced")),
                is_default=bool(disp.get("default")),
            )
            info.subtitle_streams.append(s_item)
            if (lang or "und") not in info.subtitle_langs:
                info.subtitle_langs.append(lang or "und")

    for ch in data.get("chapters") or []:
        ch_tags = ch.get("tags") or {}
        ch_title = str(ch_tags.get("title") or "").strip()
        try:
            st_s = float(ch.get("start_time") or 0.0)
            en_s = float(ch.get("end_time") or 0.0)
        except (TypeError, ValueError):
            st_s, en_s = 0.0, 0.0
        info.chapters.append(ChapterInfo(title=ch_title, start_sec=st_s, end_sec=en_s))


async def _run_ffprobe_json(target: str, *, timeout_sec: float = 25.0) -> dict[str, Any] | None:
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        target,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        return None
    if proc.returncode != 0:
        return None
    try:
        parsed = json.loads(out.decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


async def probe_media(file_path: Path, *, include_sha256: bool = True) -> MediaInfo:
    """Ejecuta ffprobe JSON (o inspección de paquete/archivo) y construye MediaInfo completo."""
    size = file_path.stat().st_size if file_path.is_file() else 0
    info = MediaInfo(path=file_path, file_size=size)

    suf = file_path.suffix.lower()
    skip_ffprobe = suf in {".apk", ".xapk", ".apkm", ".apks", ".zip", ".rar", ".7z", ".iso", ".exe"}
    if not skip_ffprobe:
        data = await _run_ffprobe_json(str(file_path), timeout_sec=30.0)
        if data:
            _populate_mediainfo_from_ffprobe_dict(info, data)

    if not info.video_streams and not info.audio_streams:
        arc = await probe_archive_or_package(file_path)
        if arc is not None:
            info.archive_summary = arc
            info.sha256_short = arc.sha256_short
            if not info.format_name:
                info.format_name = arc.format_name
    elif include_sha256 and size > 0 and size <= 256 * 1024 * 1024:
        info.sha256_short = await asyncio.to_thread(compute_short_sha256, file_path)

    return info


async def probe_media_url(
    url: str,
    temp_dir: Path,
    *,
    max_sample_bytes: int = 12 * 1024 * 1024,
) -> MediaInfo:
    """Inspecciona una URL multimedia por rango HTTP sin descargar el archivo completo."""
    safe_u = _validate_external_url(url)
    temp_dir.mkdir(parents=True, exist_ok=True)
    guessed_name = Path(unquote(urlparse(safe_u).path)).name or "remoto.bin"

    remote_size = 0
    remote_name = guessed_name
    hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"}

    # 1) HEAD rápido para obtener tamaño real y Content-Disposition
    with contextlib.suppress(Exception):
        connector = net_guard.build_aiohttp_connector(limit=4)
        timeout = aiohttp.ClientTimeout(total=10, connect=6)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout, headers=hdrs) as sess:
            async with sess.head(safe_u, allow_redirects=True) as resp:
                if resp.status < 400:
                    cl = int(resp.headers.get("Content-Length") or 0)
                    if cl > 0:
                        remote_size = cl
                    cd = resp.headers.get("Content-Disposition") or ""
                    m_cd = re.search(r'filename\*?=(?:UTF-8\'\')?["\']?([^";\r\n]+)', cd, re.IGNORECASE)
                    if m_cd:
                        remote_name = Path(unquote(m_cd.group(1).strip())).name or remote_name

    # 2) ffprobe remoto directo (usa HTTP Range automáticamente)
    data = await _run_ffprobe_json(safe_u, timeout_sec=20.0)
    if data and (data.get("streams") or []):
        info = MediaInfo(
            path=Path(remote_name),
            file_size=remote_size,
            source_label="URL Remota (HTTP Range ffprobe)",
        )
        _populate_mediainfo_from_ffprobe_dict(info, data)
        if remote_size > 0:
            info.file_size = remote_size
        return info

    # 3) Respaldo: descargar muestra acotada de hasta 12 MiB con Range
    sample_path = temp_dir / (remote_name[:80] or "sample_probe.bin")
    dl_hdrs = {**hdrs, "Range": f"bytes=0-{max(1024 * 1024, max_sample_bytes) - 1}"}
    connector = net_guard.build_aiohttp_connector(limit=4)
    timeout = aiohttp.ClientTimeout(total=22, connect=8, sock_read=12)
    written = 0
    async with aiohttp.ClientSession(connector=connector, timeout=timeout, headers=dl_hdrs) as sess:
        async with sess.get(safe_u, allow_redirects=True) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"El servidor devolvió HTTP {resp.status} al inspeccionar la URL.")
            if remote_size <= 0:
                cr = resp.headers.get("Content-Range") or ""
                m_cr = re.search(r"/(\d+)", cr)
                if m_cr:
                    remote_size = int(m_cr.group(1))
                elif resp.status == 200:
                    remote_size = int(resp.headers.get("Content-Length") or 0)
            with sample_path.open("wb") as fh:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    if not chunk:
                        break
                    remain = max_sample_bytes - written
                    if remain <= 0:
                        break
                    part = chunk[:remain]
                    fh.write(part)
                    written += len(part)
                    if written >= max_sample_bytes:
                        break

    info = await probe_media(sample_path, include_sha256=False)
    info.path = Path(remote_name)
    if remote_size > 0:
        info.file_size = remote_size
    info.source_label = f"Muestra HTTP ({human_size(written)})"
    return info


def _fmt_ch_layout(channels: int, layout: str) -> str:
    if layout:
        return layout
    if channels == 1:
        return "1.0 Mono"
    if channels == 2:
        return "2.0 Estéreo"
    if channels == 6:
        return "5.1"
    if channels == 8:
        return "7.1"
    return f"{channels}ch" if channels > 0 else "N/D"


def format_mediainfo_report(
    info: MediaInfo,
    filename: str | None = None,
    *,
    detailed: bool = True,
) -> str:
    name = safe_code(filename or info.path.name, 60, fallback="media")

    if info.archive_summary is not None and not info.video_streams and not info.audio_streams:
        arc = info.archive_summary
        icon = "📱" if arc.is_apk else "🗜️"
        lines = [
            f"{icon} **MediaInfo Paquete · `{name}`**",
            f"`{DIVIDER}`",
            f"├ **Tipo:** `{safe_code(arc.format_name or info.format_name, 20)}` · **Peso:** `{human_size(info.file_size)}`",
        ]
        if arc.file_count > 0:
            lines.append(
                f"├ **Contenido:** `{arc.file_count} archivo(s)` · **Descomprimido:** `{human_size(arc.total_uncompressed_bytes)}`"
            )
        if arc.is_apk:
            flags = []
            if arc.has_manifest:
                flags.append("AndroidManifest✓")
            if arc.has_obb_or_splits:
                flags.append("Splits/OBB")
            if flags:
                lines.append(f"├ **Android:** `{' · '.join(flags)}`")
        if info.sha256_short:
            lines.append(f"├ **SHA-256:** `{info.sha256_short}...`")
        if arc.sample_entries:
            preview = ", ".join(arc.sample_entries[:5])
            lines.append(f"└ **Muestra interna:** `{safe_code(preview, 96)}`")
        else:
            lines[-1] = "└ " + lines[-1][2:] if lines[-1].startswith("├ ") else lines[-1]
        return "\n".join(lines)

    fmt_lbl = safe_code(info.format_name or "N/A", 32)
    lines = [
        f"📋 **MediaInfo · `{name}`**",
        f"`{DIVIDER}`",
    ]
    if info.source_label:
        lines.append(f"├ **Origen:** `{safe_code(info.source_label, 44)}`")
    lines.append(f"├ **Tamaño:** `{human_size(info.file_size)}` · **Duración:** `{human_duration(info.duration)}`")
    lines.append(f"├ **Contenedor:** `{fmt_lbl}` · **Bitrate total:** `{info.bitrate_kbps} kbps`")

    v_streams = info.video_streams
    if v_streams:
        for i, vs in enumerate(v_streams[:3], 1):
            res = f"{vs.width}×{vs.height}" if vs.width and vs.height else "N/D"
            ar_txt = f" ({vs.aspect_ratio})" if vs.aspect_ratio else ""
            prof_txt = f" {vs.profile}" if vs.profile else ""
            v_br = f" · {vs.bitrate_kbps} kbps" if vs.bitrate_kbps > 0 else ""
            prefix_v = "Video" if len(v_streams) == 1 else f"Video #{i}"
            lines.append(
                f"├ **{prefix_v}:** `{safe_code((vs.codec or 'N/A').upper() + prof_txt, 24)}` · `{res}{ar_txt}` · `{vs.fps:.2f} fps{v_br}`"
            )
            lines.append(
                f"├ **Color:** `{safe_code(vs.pix_fmt or 'N/A', 18)}` · `{vs.bit_depth}-bit` · **Rango:** `{safe_code(vs.hdr_label, 20)}`"
            )
    else:
        res = f"{info.width}×{info.height}" if info.width and info.height else "Desconocida"
        hdr_lbl = "Sí (HDR10/HLG)" if info.is_hdr else "No (SDR)"
        vcodec_lbl = safe_code(info.video_codec.upper() or "N/A", 16)
        pix_lbl = safe_code(info.pix_fmt or "N/A", 24)
        lines.append(f"├ **Video:** `{vcodec_lbl}` · `{res}` · `{info.fps:.2f} fps`")
        lines.append(f"├ **Color:** `{pix_lbl}` · **HDR:** `{hdr_lbl}`")

    a_streams = info.audio_streams
    if a_streams:
        max_a = 6 if detailed else 3
        lines.append(f"├ **Audio ({len(a_streams)} pista(s)):**")
        for idx_a, aus in enumerate(a_streams[:max_a], 1):
            lang_b = (aus.language or "und").upper()
            ch_lbl = _fmt_ch_layout(aus.channels, aus.channel_layout)
            br_a = f" · {aus.bitrate_kbps} kbps" if aus.bitrate_kbps > 0 else ""
            sr_a = f" · {aus.sample_rate // 1000} kHz" if aus.sample_rate >= 1000 else ""
            def_a = " ★" if aus.is_default else ""
            lines.append(
                f"│  `#{idx_a}` `[{safe_code(lang_b, 8)}]` `{safe_code(aus.codec.upper(), 14)}` · `{safe_code(ch_lbl, 14)}{sr_a}{br_a}`{def_a}"
            )
        if len(a_streams) > max_a:
            lines.append(f"│  ... y `{len(a_streams) - max_a}` pista(s) más (exporta `.txt`)")
    elif info.has_audio:
        lines.append(
            f"├ **Audio:** `{safe_code(info.audio_codec.upper(), 16)} · {info.audio_channels}ch · {info.audio_sample_rate} Hz`"
        )
    else:
        lines.append("├ **Audio:** `Sin pista de audio`")

    s_streams = info.subtitle_streams
    if s_streams:
        max_s = 6 if detailed else 4
        sub_bits = []
        for idx_s, ss in enumerate(s_streams[:max_s], 1):
            flg = "*" if ss.is_forced else ""
            sub_bits.append(f"#{idx_s} {(ss.language or 'und').upper()}{flg} ({ss.codec or 'sub'})")
        extra_s = f" (+{len(s_streams) - max_s})" if len(s_streams) > max_s else ""
        lines.append(f"├ **Subtítulos ({len(s_streams)}):** `{safe_code(', '.join(sub_bits) + extra_s, 96)}`")
    else:
        subs_lbl = (
            safe_code(", ".join(info.subtitle_langs), 48)
            if info.subtitle_langs
            else ("Sí" if info.has_subtitles else "Ninguno")
        )
        lines.append(f"├ **Subtítulos:** `{subs_lbl}`")

    if info.chapters:
        lines.append(f"├ **Capítulos:** `{len(info.chapters)} marcados`")
    if info.sha256_short:
        lines.append(f"├ **SHA-256:** `{info.sha256_short}...`")

    if len(lines) > 2 and lines[-1].startswith("├ "):
        lines[-1] = "└ " + lines[-1][2:]
    return "\n".join(lines)


def format_mediainfo_full_txt(info: MediaInfo, filename: str | None = None) -> str:
    """Genera un informe técnico completo en texto plano para exportar como .txt."""
    name = filename or info.path.name
    out: list[str] = [
        f"MEDIAINFO DETALLADO: {name}",
        "=" * 60,
        f"Archivo        : {name}",
        f"Tamaño         : {human_size(info.file_size)} ({info.file_size} bytes)",
        f"Contenedor     : {info.format_name or 'N/D'}",
        f"Duración       : {human_duration(info.duration)} ({info.duration:.2f}s)",
        f"Bitrate global : {info.bitrate_kbps} kbps",
    ]
    if info.source_label:
        out.append(f"Origen         : {info.source_label}")
    if info.sha256_short:
        out.append(f"SHA-256 (pref) : {info.sha256_short}")

    if info.archive_summary is not None:
        arc = info.archive_summary
        out.extend([
            "",
            "[PAQUETE / COMPRIMIDO]",
            f"Formato        : {arc.format_name}",
            f"Archivos       : {arc.file_count} (Directorios: {arc.dir_count})",
            f"Descomprimido  : {human_size(arc.total_uncompressed_bytes)}",
            f"Es APK/Android : {'Sí' if arc.is_apk else 'No'} (Manifest: {'Sí' if arc.has_manifest else 'No'})",
        ])
        if arc.sample_entries:
            out.append("Muestra de entradas:")
            for se in arc.sample_entries:
                out.append(f"  - {se}")

    for idx_v, vs in enumerate(info.video_streams, 1):
        out.extend([
            "",
            f"[VIDEO #{idx_v}] (stream #{vs.index})",
            f"Códec / Perfil : {vs.codec.upper()} {vs.profile}".strip(),
            f"Resolución     : {vs.width}x{vs.height} (AR: {vs.aspect_ratio or 'N/D'})",
            f"FPS            : {vs.fps:.3f}",
            f"Color / Bits   : {vs.pix_fmt or 'N/D'} / {vs.bit_depth}-bit / {vs.hdr_label}",
            f"Primarias/Trc  : {vs.color_primaries or 'N/D'} / {vs.color_transfer or 'N/D'}",
            f"Bitrate        : {vs.bitrate_kbps} kbps" if vs.bitrate_kbps else "Bitrate        : Variable / N/D",
        ])

    for idx_a, aus in enumerate(info.audio_streams, 1):
        out.extend([
            "",
            f"[AUDIO #{idx_a}] (stream #{aus.index})",
            f"Idioma         : {aus.language}",
            f"Códec          : {aus.codec.upper()}",
            f"Canales        : {_fmt_ch_layout(aus.channels, aus.channel_layout)} ({aus.channels}ch)",
            f"Frecuencia     : {aus.sample_rate} Hz",
            f"Bitrate        : {aus.bitrate_kbps} kbps" if aus.bitrate_kbps else "Bitrate        : N/D",
            f"Título         : {aus.title or 'N/D'}",
        ])

    for idx_s, ss in enumerate(info.subtitle_streams, 1):
        out.extend([
            "",
            f"[SUBTÍTULO #{idx_s}] (stream #{ss.index})",
            f"Idioma         : {ss.language}",
            f"Formato        : {ss.codec or 'N/D'}",
            f"Forzado/Def    : forced={ss.is_forced}, default={ss.is_default}",
            f"Título         : {ss.title or 'N/D'}",
        ])

    if info.chapters:
        out.extend(["", f"[CAPÍTULOS ({len(info.chapters)})]"])
        for idx_c, ch in enumerate(info.chapters[:50], 1):
            out.append(
                f"  {idx_c:02d}. {human_duration(ch.start_sec)} -> {human_duration(ch.end_sec)} | {ch.title or 'Capítulo'}"
            )
    return "\n".join(out) + "\n"
