"""Planificador de limpieza de pistas y remux sin recodificar (-c copy)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hydrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.media_probe import AudioStreamInfo, MediaInfo, SubtitleStreamInfo
from core.ui_helpers import DIVIDER, human_size, safe_code

# Códecs aceptados en MP4 para copia directa o con advertencia leve de compatibilidad
MP4_SAFE_VIDEO_CODECS = frozenset(
    {"h264", "hevc", "h265", "mpeg4", "mpeg2video", "mpeg1video", "mjpeg", "prores"}
)
MP4_WARN_VIDEO_CODECS = frozenset({"vp9", "av1"})

MP4_SAFE_AUDIO_CODECS = frozenset({"aac", "mp3", "mp2", "alac"})
MP4_WARN_AUDIO_CODECS = frozenset({"opus", "flac", "ac3", "eac3"})

MP4_TEXT_SUB_CONVERT_CODECS = frozenset({"subrip", "srt", "webvtt", "text"})
MP4_COPY_SUB_CODECS = frozenset({"mov_text"})
MP4_UNSUPPORTED_SUB_CODECS = frozenset(
    {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "ass", "ssa", "jacosub", "sami"}
)

SPANISH_LANG_CODES = frozenset(
    {"spa", "es", "es-419", "es-es", "es-mx", "es-la", "es-ar", "es-co", "lat", "cast", "esp"}
)
SPANISH_TITLE_TOKENS = (
    "latino",
    "espanol",
    "español",
    "castellano",
    "spanish",
    "es-419",
    "es-la",
    "es-es",
    "[lat]",
    "(lat)",
)

_LANG_LABEL_MAP = {
    "spa": "SPA",
    "es": "SPA",
    "es-419": "LAT",
    "es-la": "LAT",
    "es-mx": "LAT",
    "es-es": "ESP",
    "eng": "ENG",
    "en": "ENG",
    "jpn": "JPN",
    "ja": "JPN",
    "por": "POR",
    "pt": "POR",
    "fra": "FRA",
    "fre": "FRA",
    "fr": "FRA",
    "deu": "GER",
    "ger": "GER",
    "ita": "ITA",
    "kor": "KOR",
    "zho": "ZHO",
    "chi": "ZHO",
    "rus": "RUS",
    "und": "UND",
}


@dataclass(slots=True)
class RemuxPlan:
    container: str = "mp4"  # "mp4" | "mkv"
    video_indices: list[int] = field(default_factory=list)
    audio_indices: list[int] = field(default_factory=list)
    default_audio_index: int | None = None
    subtitle_indices: list[int] = field(default_factory=list)
    default_subtitle_index: int | None = None
    keep_chapters: bool = True

    def normalized(self) -> RemuxPlan:
        cont = "mkv" if str(self.container or "").lower() == "mkv" else "mp4"
        v_idx = list(dict.fromkeys(int(i) for i in self.video_indices))
        a_idx = list(dict.fromkeys(int(i) for i in self.audio_indices))
        s_idx = list(dict.fromkeys(int(i) for i in self.subtitle_indices))
        def_a = int(self.default_audio_index) if self.default_audio_index is not None else None
        if def_a is not None and def_a not in a_idx:
            def_a = a_idx[0] if a_idx else None
        if def_a is None and a_idx:
            def_a = a_idx[0]
        def_s = int(self.default_subtitle_index) if self.default_subtitle_index is not None else None
        if def_s is not None and def_s not in s_idx:
            def_s = None
        return RemuxPlan(
            container=cont,
            video_indices=v_idx,
            audio_indices=a_idx,
            default_audio_index=def_a,
            subtitle_indices=s_idx,
            default_subtitle_index=def_s,
            keep_chapters=bool(self.keep_chapters),
        )

    def to_dict(self) -> dict[str, Any]:
        norm = self.normalized()
        return {
            "container": norm.container,
            "video_indices": norm.video_indices,
            "audio_indices": norm.audio_indices,
            "default_audio_index": norm.default_audio_index,
            "subtitle_indices": norm.subtitle_indices,
            "default_subtitle_index": norm.default_subtitle_index,
            "keep_chapters": norm.keep_chapters,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> RemuxPlan | None:
        if not isinstance(data, dict):
            return None
        return cls(
            container=str(data.get("container") or "mp4"),
            video_indices=[int(i) for i in (data.get("video_indices") or [])],
            audio_indices=[int(i) for i in (data.get("audio_indices") or [])],
            default_audio_index=(
                int(data["default_audio_index"])
                if data.get("default_audio_index") is not None
                else None
            ),
            subtitle_indices=[int(i) for i in (data.get("subtitle_indices") or [])],
            default_subtitle_index=(
                int(data["default_subtitle_index"])
                if data.get("default_subtitle_index") is not None
                else None
            ),
            keep_chapters=bool(data.get("keep_chapters", True)),
        ).normalized()


@dataclass(slots=True)
class RemuxCompatibility:
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    incompatible_sub_indices: list[int] = field(default_factory=list)
    subtitle_codec_map: dict[int, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.blockers


def is_spanish_stream(language: str, title: str = "") -> bool:
    """Detecta si una pista de audio o subtítulo corresponde a español."""
    lang = str(language or "").strip().lower().replace("_", "-")
    if lang in SPANISH_LANG_CODES or lang.startswith("es-"):
        return True
    ttl = str(title or "").strip().lower()
    if ttl and any(tok in ttl for tok in SPANISH_TITLE_TOKENS):
        return True
    return False


def format_lang_short(language: str, title: str = "") -> str:
    raw = str(language or "und").strip().lower().replace("_", "-")
    ttl = str(title or "").strip().lower()
    if raw in {"spa", "es", "und"} and any(t in ttl for t in ("latino", "es-419", "es-la", "[lat]", "(lat)")):
        return "LAT"
    if raw in {"spa", "es", "und"} and any(t in ttl for t in ("castellano", "españa", "espana", "es-es")):
        return "ESP"
    return _LANG_LABEL_MAP.get(raw, raw.upper()[:4] or "UND")


def _audio_by_index(info: MediaInfo) -> dict[int, AudioStreamInfo]:
    return {st.index: st for st in info.audio_streams}


def _sub_by_index(info: MediaInfo) -> dict[int, SubtitleStreamInfo]:
    return {st.index: st for st in info.subtitle_streams}


def _video_by_index(info: MediaInfo) -> dict[int, Any]:
    return {st.index: st for st in info.video_streams}


def _channels_tag(ch: int) -> str:
    if ch == 1:
        return "1.0"
    if ch == 2:
        return "2.0"
    if ch == 6:
        return "5.1"
    if ch == 8:
        return "7.1"
    return f"{ch}ch" if ch > 0 else ""


def check_remux_compatibility(info: MediaInfo, plan: RemuxPlan) -> RemuxCompatibility:
    """Evalúa compatibilidad real de cada pista seleccionada con el contenedor destino."""
    norm = plan.normalized()
    compat = RemuxCompatibility()
    if not norm.video_indices and not norm.audio_indices:
        compat.blockers.append("Debes conservar al menos una pista de video o audio.")
        return compat

    v_map = _video_by_index(info)
    a_map = _audio_by_index(info)
    s_map = _sub_by_index(info)

    for idx in norm.video_indices:
        vst = v_map.get(idx)
        if vst is None:
            compat.blockers.append(f"La pista de video #{idx} no existe en el archivo.")
            continue
        codec = str(vst.codec or "").lower()
        if norm.container == "mp4":
            if codec in MP4_SAFE_VIDEO_CODECS:
                continue
            if codec in MP4_WARN_VIDEO_CODECS:
                compat.warnings.append(
                    f"Video {codec.upper()} en MP4: algunos reproductores antiguos no lo muestran bien (MKV es más seguro)."
                )
            else:
                compat.blockers.append(
                    f"Video {codec.upper() or 'desconocido'} no es compatible con remux directo a MP4. Usa MKV."
                )

    for idx in norm.audio_indices:
        ast = a_map.get(idx)
        if ast is None:
            compat.blockers.append(f"La pista de audio #{idx} no existe en el archivo.")
            continue
        codec = str(ast.codec or "").lower()
        if norm.container == "mp4":
            if codec in MP4_SAFE_AUDIO_CODECS:
                continue
            if codec in MP4_WARN_AUDIO_CODECS:
                compat.warnings.append(
                    f"Audio {codec.upper()} (#{idx}) en MP4: podría no sonar en apps/móviles antiguos (MKV es más seguro)."
                )
            else:
                compat.blockers.append(
                    f"Audio {codec.upper() or 'desconocido'} (#{idx}) no es compatible con remux directo a MP4. Usa MKV o desmarca esta pista."
                )

    for idx in norm.subtitle_indices:
        sst = s_map.get(idx)
        if sst is None:
            compat.blockers.append(f"La pista de subtítulo #{idx} no existe en el archivo.")
            continue
        codec = str(sst.codec or "").lower()
        if norm.container == "mp4":
            if codec in MP4_COPY_SUB_CODECS:
                compat.subtitle_codec_map[idx] = "copy"
            elif codec in MP4_TEXT_SUB_CONVERT_CODECS:
                compat.subtitle_codec_map[idx] = "mov_text"
                compat.warnings.append(
                    f"Subtítulo {codec.upper()} (#{idx}) se convertirá a mov_text para MP4 (video y audio sin tocar)."
                )
            elif codec in MP4_UNSUPPORTED_SUB_CODECS or not codec:
                compat.incompatible_sub_indices.append(idx)
                compat.blockers.append(
                    f"Subtítulo {codec.upper() or 'desconocido'} (#{idx}) no cabe en MP4. Quítalo o cambia salida a MKV."
                )
            else:
                compat.incompatible_sub_indices.append(idx)
                compat.blockers.append(
                    f"Subtítulo {codec.upper()} (#{idx}) no es seguro en MP4. Quítalo o cambia salida a MKV."
                )
        else:
            compat.subtitle_codec_map[idx] = "copy"

    return compat


def build_default_remux_plan(
    info: MediaInfo,
    preferred_container: str | None = None,
) -> RemuxPlan:
    """Construye un plan inicial conservando video principal, todos los audios y subtítulos."""
    v_idx = [info.video_streams[0].index] if info.video_streams else []
    a_idx = [st.index for st in info.audio_streams]
    s_idx = [st.index for st in info.subtitle_streams]

    def_a = next((st.index for st in info.audio_streams if st.is_default), None)
    if def_a is None and a_idx:
        def_a = a_idx[0]
    def_s = next((st.index for st in info.subtitle_streams if st.is_default), None)

    target_cont = "mp4"
    if preferred_container in {"mp4", "mkv"}:
        target_cont = preferred_container
    else:
        mp4_probe = RemuxPlan(
            container="mp4",
            video_indices=v_idx,
            audio_indices=a_idx,
            default_audio_index=def_a,
            subtitle_indices=s_idx,
            default_subtitle_index=def_s,
            keep_chapters=bool(info.chapters),
        )
        compat = check_remux_compatibility(info, mp4_probe)
        if not compat.ok:
            target_cont = "mkv"

    return RemuxPlan(
        container=target_cont,
        video_indices=v_idx,
        audio_indices=a_idx,
        default_audio_index=def_a,
        subtitle_indices=s_idx,
        default_subtitle_index=def_s,
        keep_chapters=bool(info.chapters),
    ).normalized()


def apply_spanish_only_preset(info: MediaInfo, plan: RemuxPlan) -> tuple[RemuxPlan, int, int]:
    """Filtra a pistas en español. Devuelve (nuevo_plan, audios_es, subs_es)."""
    es_audio = [st.index for st in info.audio_streams if is_spanish_stream(st.language, st.title)]
    es_subs = [st.index for st in info.subtitle_streams if is_spanish_stream(st.language, st.title)]

    if not es_audio and not es_subs:
        return plan.normalized(), 0, 0

    new_audio = es_audio if es_audio else list(plan.audio_indices)
    new_def_a = es_audio[0] if es_audio else plan.default_audio_index
    new_subs = es_subs
    new_def_s = es_subs[0] if es_subs else None

    updated = RemuxPlan(
        container=plan.container,
        video_indices=list(plan.video_indices),
        audio_indices=new_audio,
        default_audio_index=new_def_a,
        subtitle_indices=new_subs,
        default_subtitle_index=new_def_s,
        keep_chapters=plan.keep_chapters,
    ).normalized()
    return updated, len(es_audio), len(es_subs)


def build_remux_ffmpeg_cmd(
    input_path: Path,
    output_path: Path,
    info: MediaInfo,
    plan: RemuxPlan,
) -> tuple[list[str], RemuxCompatibility]:
    """Construye el comando FFmpeg estricto de copia de streams según el plan elegido."""
    norm = plan.normalized()
    compat = check_remux_compatibility(info, norm)
    if not compat.ok:
        raise ValueError(compat.blockers[0])

    # Ordenar audios poniendo la pista predeterminada al frente si el usuario eligió una
    ordered_audio = list(norm.audio_indices)
    if norm.default_audio_index is not None and norm.default_audio_index in ordered_audio:
        ordered_audio.remove(norm.default_audio_index)
        ordered_audio.insert(0, norm.default_audio_index)

    cmd: list[str] = ["ffmpeg", "-y", "-hide_banner", "-i", str(input_path)]

    # Mapeo explícito por índice de ffprobe
    for v_i in norm.video_indices:
        cmd.extend(["-map", f"0:{v_i}"])
    for a_i in ordered_audio:
        cmd.extend(["-map", f"0:{a_i}"])
    for s_i in norm.subtitle_indices:
        cmd.extend(["-map", f"0:{s_i}"])

    # Capítulos
    cmd.extend(["-map_chapters", "0" if norm.keep_chapters else "-1"])

    # Copia estricta de video y audio (sin recodificar)
    if norm.video_indices:
        cmd.extend(["-c:v", "copy"])
    else:
        cmd.append("-vn")

    if ordered_audio:
        cmd.extend(["-c:a", "copy"])
        for out_pos, a_i in enumerate(ordered_audio):
            disp_val = "default" if a_i == norm.default_audio_index else "0"
            cmd.extend([f"-disposition:a:{out_pos}", disp_val])
    else:
        cmd.append("-an")

    # Subtítulos: copia directa, o mov_text solo para texto compatible hacia MP4
    if norm.subtitle_indices:
        for out_pos, s_i in enumerate(norm.subtitle_indices):
            scodec = compat.subtitle_codec_map.get(s_i, "copy")
            cmd.extend([f"-c:s:{out_pos}", scodec])
            disp_val = "default" if (norm.default_subtitle_index is not None and s_i == norm.default_subtitle_index) else "0"
            cmd.extend([f"-disposition:s:{out_pos}", disp_val])
    else:
        cmd.append("-sn")

    if norm.container == "mp4":
        cmd.extend(["-movflags", "+faststart"])

    cmd.append(str(output_path))
    return cmd, compat


def format_remux_action_label(plan: RemuxPlan) -> str:
    norm = plan.normalized()
    a_cnt = len(norm.audio_indices)
    s_cnt = len(norm.subtitle_indices)
    return f"Remux {norm.container.upper()} ({a_cnt}A · {s_cnt}S · -c copy)"


def format_remux_summary(
    info: MediaInfo,
    plan: RemuxPlan,
    filename: str,
    *,
    save_to_server: bool = False,
) -> str:
    """Renderiza el mensaje de estado del panel interactivo de remux."""
    norm = plan.normalized()
    compat = check_remux_compatibility(info, norm)

    src_fmt = Path(filename).suffix.lstrip(".").upper() or (info.format_name.split(",")[0].upper() if info.format_name else "MEDIA")
    v_desc = "Sin video"
    if info.video_streams and norm.video_indices:
        v0 = info.video_streams[0]
        dim = f"{v0.width}x{v0.height}" if v0.width and v0.height else ""
        v_desc = f"{(v0.codec or 'video').upper()} {dim}".strip()

    dest_lbl = "Servidor (/ls · 48h)" if save_to_server else "Enviar a Telegram"
    lines = [
        "🧹 **Limpieza de Pistas y Remux (`-c copy`)**",
        f"`{DIVIDER}`",
        f"├ **Archivo:** `{safe_code(filename, 46)}`",
        f"├ **Origen:** `{src_fmt}` · `{human_size(info.file_size)}` · `{v_desc}`",
        f"├ **Salida:** `{norm.container.upper()}` *(sin recodificar video/audio)*",
        f"├ **Audio:** `{len(norm.audio_indices)}/{len(info.audio_streams)}` · **Subs:** `{len(norm.subtitle_indices)}/{len(info.subtitle_streams)}`",
        f"└ **Destino:** `{dest_lbl}`",
    ]

    if compat.blockers:
        lines.append("")
        lines.append("🚫 **Incompatibilidad detectada:**")
        for msg in compat.blockers[:3]:
            lines.append(f"• {safe_code(msg, 120)}")
    elif compat.warnings:
        lines.append("")
        lines.append("⚠️ **Avisos de compatibilidad:**")
        # Deduplicar mensajes repetidos para no saturar la tarjeta
        seen_w: set[str] = set()
        for msg in compat.warnings:
            if msg not in seen_w:
                seen_w.add(msg)
                lines.append(f"• {safe_code(msg, 120)}")
                if len(seen_w) >= 3:
                    break

    return "\n".join(lines)


def build_remux_keyboard(
    job_id: str,
    info: MediaInfo,
    plan: RemuxPlan,
    *,
    save_to_server: bool = False,
) -> InlineKeyboardMarkup:
    """Construye el teclado inline para seleccionar contenedor, audios y subtítulos."""
    norm = plan.normalized()
    compat = check_remux_compatibility(info, norm)
    rows: list[list[InlineKeyboardButton]] = []

    rows.append(
        [
            InlineKeyboardButton(
                f"📦 Salida: {norm.container.upper()}{' (+faststart)' if norm.container == 'mp4' else ''}",
                callback_data=f"rmx:cont:{job_id}",
            ),
        ]
    )

    rows.append(
        [
            InlineKeyboardButton("🇪🇸 Solo Español", callback_data=f"rmx:es:{job_id}"),
            InlineKeyboardButton("🔇 Sin Subs", callback_data=f"rmx:nosub:{job_id}"),
            InlineKeyboardButton("🔁 Todas", callback_data=f"rmx:all:{job_id}"),
        ]
    )

    # Audios (hasta 8 botones para respetar límite compacto de Telegram)
    for num, ast in enumerate(info.audio_streams[:8], start=1):
        on = ast.index in norm.audio_indices
        mark = "✅" if on else "⬜"
        star = " ★" if on and ast.index == norm.default_audio_index else ""
        lang = format_lang_short(ast.language, ast.title)
        ch = _channels_tag(ast.channels)
        codec = (ast.codec or "aud").upper()
        label = f"{mark} 🔊 A{num} {lang} · {codec}{(' ' + ch) if ch else ''}{star}"
        rows.append([InlineKeyboardButton(label[:48], callback_data=f"rmx:a:{job_id}:{ast.index}")])

    if len(norm.audio_indices) >= 2:
        def_pos = norm.audio_indices.index(norm.default_audio_index) + 1 if norm.default_audio_index in norm.audio_indices else 1
        a_map = _audio_by_index(info)
        def_st = a_map.get(norm.default_audio_index or -1)
        def_lang = format_lang_short(def_st.language, def_st.title) if def_st else ""
        rows.append(
            [
                InlineKeyboardButton(
                    f"📌 Audio Default: #{def_pos} {def_lang}".strip(),
                    callback_data=f"rmx:defa:{job_id}",
                )
            ]
        )

    # Subtítulos (hasta 8 botones)
    for num, sst in enumerate(info.subtitle_streams[:8], start=1):
        on = sst.index in norm.subtitle_indices
        mark = "✅" if on else "⬜"
        lang = format_lang_short(sst.language, sst.title)
        codec = (sst.codec or "sub").upper()
        forced = " (F)" if sst.is_forced else ""
        warn_flag = " ⚠️" if (on and sst.index in compat.incompatible_sub_indices) else ""
        label = f"{mark} 💬 S{num} {lang} · {codec}{forced}{warn_flag}"
        rows.append([InlineKeyboardButton(label[:48], callback_data=f"rmx:s:{job_id}:{sst.index}")])

    # Botones de corrección rápida si MP4 presenta bloqueadores
    if compat.blockers:
        fix_row: list[InlineKeyboardButton] = []
        if compat.incompatible_sub_indices:
            fix_row.append(
                InlineKeyboardButton("🧹 Quitar subs incompatibles", callback_data=f"rmx:fixsubs:{job_id}")
            )
        if norm.container == "mp4":
            fix_row.append(
                InlineKeyboardButton("🔄 Cambiar a MKV", callback_data=f"rmx:tomkv:{job_id}")
            )
        if fix_row:
            rows.append(fix_row)

    extra_row: list[InlineKeyboardButton] = []
    if info.chapters:
        extra_row.append(
            InlineKeyboardButton(
                f"{'✅' if norm.keep_chapters else '⬜'} Capítulos ({len(info.chapters)})",
                callback_data=f"rmx:chap:{job_id}",
            )
        )
    extra_row.append(
        InlineKeyboardButton(
            "💾 /ls (48h)" if save_to_server else "📤 Telegram",
            callback_data=f"rmx:dest:{job_id}",
        )
    )
    rows.append(extra_row)

    go_label = "⚡ Remuxar ahora (-c copy)" if compat.ok else "⛔ Corrige incompatibilidad"
    rows.append(
        [
            InlineKeyboardButton(go_label, callback_data=f"rmx:go:{job_id}"),
            InlineKeyboardButton("❌ Cancelar", callback_data=f"rmx:cancel:{job_id}"),
        ]
    )

    return InlineKeyboardMarkup(rows)
