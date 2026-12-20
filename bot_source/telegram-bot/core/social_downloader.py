"""Descargador de redes sociales sin marca de agua (/social).

Soporta:
- TikTok (vía API pública TikWM sin marca de agua, con respaldo yt-dlp; video HD, carruseles y audio MP3)
- Instagram, X/Twitter, Facebook, Pinterest y Reddit (vía yt-dlp)
Incluye validación SSRF con _validate_external_url y limpieza automática de temporales.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any
from urllib.parse import urlparse

import aiohttp

from core.ffmpeg_bootstrap import build_disk_safe_env, ensure_ffmpeg, ensure_ytdlp
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.social_downloader")

TIKWM_API_URL = "https://www.tikwm.com/api/"
MAX_GALLERY_ITEMS = 10
MAX_ASSET_BYTES = 1900 * 1024 * 1024
DEFAULT_SOCIAL_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

PLATFORM_LABELS: dict[str, str] = {
    "tiktok": "TikTok (sin marca)",
    "instagram": "Instagram",
    "twitter": "X / Twitter",
    "facebook": "Facebook",
    "pinterest": "Pinterest",
    "reddit": "Reddit",
}

PLATFORM_ICONS: dict[str, str] = {
    "tiktok": "🎵",
    "instagram": "📸",
    "twitter": "🐦",
    "facebook": "📘",
    "pinterest": "📌",
    "reddit": "🤖",
}

_UNSAFE_FILE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


@dataclass(slots=True)
class SocialMediaResult:
    platform: str
    url: str
    title: str = ""
    author: str = ""
    duration_sec: int = 0
    video_url: str = ""
    video_hd_url: str = ""
    audio_url: str = ""
    images: list[str] = field(default_factory=list)
    thumbnail_url: str = ""
    source: str = "yt-dlp"

    @property
    def best_video_url(self) -> str:
        return self.video_hd_url or self.video_url

    @property
    def has_video(self) -> bool:
        return bool(self.best_video_url)

    @property
    def has_gallery(self) -> bool:
        return bool(self.images)

    @property
    def has_audio(self) -> bool:
        return bool(self.audio_url or self.best_video_url)

    @property
    def platform_label(self) -> str:
        return PLATFORM_LABELS.get(self.platform, self.platform.title())

    @property
    def platform_icon(self) -> str:
        return PLATFORM_ICONS.get(self.platform, "🌐")


def identify_social_platform(url: str) -> str | None:
    """Identifica la red social soportada a partir de una URL."""
    raw = (url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"https://{raw}"
    host = (urlparse(raw).hostname or "").strip().lower().rstrip(".")
    if not host:
        return None

    def _matches(domains: tuple[str, ...]) -> bool:
        return any(host == d or host.endswith(f".{d}") for d in domains)

    if _matches(("tiktok.com", "vm.tiktok.com", "vt.tiktok.com")):
        return "tiktok"
    if _matches(("instagram.com", "instagr.am")):
        return "instagram"
    if _matches(("twitter.com", "x.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com")):
        return "twitter"
    if _matches(("facebook.com", "fb.watch", "fb.com")):
        return "facebook"
    if _matches(("pinterest.com", "pin.it")):
        return "pinterest"
    if _matches(("reddit.com", "redd.it", "v.redd.it")):
        return "reddit"
    return None


def is_social_url(url: str) -> bool:
    return identify_social_platform(url) is not None


def sanitize_social_filename(title: str, platform: str, ext: str) -> str:
    clean_ext = (ext or "mp4").strip().lower().lstrip(".")
    base = (title or "").strip() or f"{platform}_media"
    base = _UNSAFE_FILE_RE.sub(" ", base)
    base = re.sub(r"\s+", " ", base).strip(" .-_")
    if not base:
        base = f"{platform}_media"
    return f"{base[:100]}.{clean_ext}"


def _abs_tikwm_url(raw_val: Any) -> str:
    val = str(raw_val or "").strip()
    if not val:
        return ""
    if val.startswith("/"):
        return f"https://www.tikwm.com{val}"
    if val.startswith(("http://", "https://")):
        return val
    return ""


def parse_tikwm_response(payload: dict[str, Any], original_url: str) -> SocialMediaResult:
    """Convierte la respuesta JSON de TikWM a SocialMediaResult (sin marca de agua)."""
    if not isinstance(payload, dict):
        raise ValueError("Respuesta inválida de TikWM.")
    code = payload.get("code")
    if code not in (0, "0"):
        msg = str(payload.get("msg") or "").strip()
        raise ValueError(msg or "TikTok no permitió obtener este video (¿es privado o fue eliminado?).")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("TikWM no devolvió datos del video.")

    raw_images = data.get("images")
    images: list[str] = []
    if isinstance(raw_images, list):
        for img in raw_images:
            u = _abs_tikwm_url(img)
            if u and u not in images:
                images.append(u)
            if len(images) >= MAX_GALLERY_ITEMS:
                break

    # Nunca usar wmplay (con marca de agua): priorizar hdplay y play.
    hdplay = _abs_tikwm_url(data.get("hdplay"))
    play = _abs_tikwm_url(data.get("play"))
    music = _abs_tikwm_url(data.get("music"))
    if not music and isinstance(data.get("music_info"), dict):
        music = _abs_tikwm_url(data["music_info"].get("play"))
    cover = _abs_tikwm_url(data.get("origin_cover") or data.get("cover"))

    author_obj = data.get("author") if isinstance(data.get("author"), dict) else {}
    author = str(author_obj.get("unique_id") or author_obj.get("nickname") or "").strip()
    if author and not author.startswith("@"):
        author = f"@{author}"
    title = str(data.get("title") or "").strip()[:240]
    duration = int(round(float(data.get("duration") or 0)))

    # Si es carrusel de fotos, no confundir el video fantasma con un clip si no hay play real.
    if images:
        play = ""
        hdplay = ""

    return SocialMediaResult(
        platform="tiktok",
        url=original_url,
        title=title or "Video de TikTok",
        author=author,
        duration_sec=duration,
        video_url=play,
        video_hd_url=hdplay,
        audio_url=music,
        images=images,
        thumbnail_url=cover,
        source="tikwm",
    )


def _friendly_social_error(raw_err: str, platform: str) -> str:
    low = (raw_err or "").lower()
    plat_name = PLATFORM_LABELS.get(platform, platform.title())
    if any(k in low for k in ("private", "login required", "cookies", "sign in", "logged-in")):
        return f"Esta publicación de {plat_name} es privada o requiere iniciar sesión."
    if any(k in low for k in ("not found", "404", "removed", "deleted", "unavailable", "does not exist")):
        return f"El enlace de {plat_name} fue eliminado, expiró o no está disponible."
    if any(k in low for k in ("age-restricted", "nsfw", "mature")):
        return f"Esta publicación de {plat_name} tiene restricción de edad."
    return f"No se pudo obtener el contenido de {plat_name}. Verifica que el enlace sea público."


async def _run_ytdlp_social(args: list[str], bin_dir: Path, timeout: float = 60.0) -> tuple[int, str, str]:
    ytdlp_bin = await asyncio.to_thread(ensure_ytdlp, bin_dir)
    if not ytdlp_bin:
        return 1, "", "yt-dlp no está disponible en el servidor."
    env = build_disk_safe_env(bin_dir)
    cmd = [ytdlp_bin, "--no-warnings", "--no-check-certificates", *args]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", "La consulta tardó demasiado."
    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


def _parse_ytdlp_social_json(stdout_text: str, platform: str, original_url: str) -> SocialMediaResult:
    entries: list[dict[str, Any]] = []
    for raw_ln in (stdout_text or "").splitlines():
        ln = raw_ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                entries.append(obj)
        except Exception:
            continue
    if not entries:
        raise ValueError(_friendly_social_error("not found", platform))

    first = entries[0]
    title = str(first.get("title") or first.get("description") or "").strip().splitlines()[0][:200]
    author = str(first.get("uploader_id") or first.get("uploader") or first.get("channel") or "").strip()[:80]
    duration = int(round(float(first.get("duration") or 0)))
    thumb = str(first.get("thumbnail") or "").strip()

    images: list[str] = []
    video_url = ""
    for item in entries:
        ext = str(item.get("ext") or "").lower()
        u = str(item.get("url") or "").strip()
        vcodec = str(item.get("vcodec") or "").lower()
        if ext in {"jpg", "jpeg", "png", "webp"} or (vcodec == "none" and u and ext not in {"mp3", "m4a", "opus", "ogg", "wav"}):
            if u.startswith(("http://", "https://")) and u not in images:
                images.append(u)
        elif not video_url:
            if u.startswith(("http://", "https://")):
                video_url = u
            elif item.get("formats"):
                # yt-dlp manejará la descarga directa por URL original
                video_url = original_url
        if len(images) >= MAX_GALLERY_ITEMS:
            break

    # Si hay formatos pero ningún url plano en el root, delegar a original_url con yt-dlp
    if not video_url and not images and first.get("formats"):
        video_url = original_url

    return SocialMediaResult(
        platform=platform,
        url=original_url,
        title=title or f"Publicación de {PLATFORM_LABELS.get(platform, platform.title())}",
        author=author,
        duration_sec=duration,
        video_url=video_url,
        images=images[:MAX_GALLERY_ITEMS],
        thumbnail_url=thumb,
        source="yt-dlp",
    )


async def resolve_social_media(
    url: str,
    bin_dir: Path,
    *,
    session: aiohttp.ClientSession | None = None,
) -> SocialMediaResult:
    """Resuelve una publicación pública de redes sociales sin marca de agua cuando aplica."""
    safe_url = _validate_external_url(url)
    platform = identify_social_platform(safe_url)
    if not platform:
        raise ValueError("Enlace no reconocido como red social compatible.")

    if platform == "tiktok":
        owns_session = session is None
        sess = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        try:
            async with sess.post(
                TIKWM_API_URL,
                data={"url": safe_url, "hd": "1"},
                headers={"User-Agent": DEFAULT_SOCIAL_UA, "Accept": "application/json"},
            ) as resp:
                if resp.status == 200:
                    payload = await resp.json(content_type=None)
                    result = parse_tikwm_response(payload, safe_url)
                    if result.has_video or result.has_gallery or result.has_audio:
                        return result
        except Exception as exc:
            logger.info("TikWM falló para %s, probando yt-dlp: %s", safe_url, exc)
        finally:
            if owns_session:
                await sess.close()

    rc, out, err = await _run_ytdlp_social(
        ["--dump-json", "--no-check-certificates", safe_url],
        bin_dir,
        timeout=60.0,
    )
    if rc != 0 and not out.strip():
        raise ValueError(_friendly_social_error(err, platform))
    return _parse_ytdlp_social_json(out, platform, safe_url)


async def _stream_download_url(
    url: str,
    dest_path: Path,
    *,
    max_bytes: int = MAX_ASSET_BYTES,
    referer: str = "",
) -> Path:
    safe_url = _validate_external_url(url)
    headers = {"User-Agent": DEFAULT_SOCIAL_UA}
    if referer:
        headers["Referer"] = referer
    timeout = aiohttp.ClientTimeout(total=180)
    total = 0
    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async with sess.get(safe_url, headers=headers, allow_redirects=True) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"Error HTTP {resp.status} descargando archivo.")
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            with dest_path.open("wb") as fp:
                async for chunk in resp.content.iter_chunked(128 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError("El archivo supera el límite permitido para descarga.")
                    fp.write(chunk)
    if total == 0:
        dest_path.unlink(missing_ok=True)
        raise RuntimeError("El servidor devolvió un archivo vacío.")
    return dest_path


async def download_social_video(result: SocialMediaResult, dest_dir: Path, bin_dir: Path) -> Path:
    """Descarga el video social (sin marca en TikTok) a dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    target_path = dest_dir / sanitize_social_filename(result.title, result.platform, "mp4")

    if result.source == "tikwm" and result.best_video_url:
        try:
            return await _stream_download_url(
                result.best_video_url,
                target_path,
                referer="https://www.tiktok.com/",
            )
        except Exception as exc:
            logger.warning("Descarga directa TikWM falló, intentando respaldo yt-dlp: %s", exc)
            if result.video_url and result.video_url != result.best_video_url:
                try:
                    return await _stream_download_url(
                        result.video_url,
                        target_path,
                        referer="https://www.tiktok.com/",
                    )
                except Exception:
                    pass

    work_dir = Path(tempfile.mkdtemp(prefix="socv_", dir=str(dest_dir)))
    try:
        safe_url = _validate_external_url(result.url)
        rc, _out, err = await _run_ytdlp_social(
            [
                "--no-playlist",
                "-f",
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "--merge-output-format",
                "mp4",
                "-o",
                str(work_dir / "video.%(ext)s"),
                safe_url,
            ],
            bin_dir,
            timeout=180.0,
        )
        if rc != 0:
            raise RuntimeError(_friendly_social_error(err, result.platform))
        files = [p for p in work_dir.iterdir() if p.is_file() and p.stat().st_size > 0]
        if not files:
            raise RuntimeError("No se generó ningún archivo de video.")
        src = files[0]
        final_path = dest_dir / sanitize_social_filename(result.title, result.platform, src.suffix.lstrip(".") or "mp4")
        shutil.move(str(src), str(final_path))
        return final_path
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


async def download_social_audio_mp3(result: SocialMediaResult, dest_dir: Path, bin_dir: Path) -> Path:
    """Descarga o extrae únicamente el audio en formato MP3."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    final_path = dest_dir / sanitize_social_filename(result.title, result.platform, "mp3")
    work_dir = Path(tempfile.mkdtemp(prefix="soca_", dir=str(dest_dir)))
    try:
        src_path: Path | None = None
        if result.audio_url:
            try:
                src_path = await _stream_download_url(
                    result.audio_url,
                    work_dir / "raw_audio",
                    referer="https://www.tiktok.com/" if result.platform == "tiktok" else "",
                )
            except Exception as exc:
                logger.debug("Descarga directa de audio social falló: %s", exc)

        if src_path is None:
            safe_url = _validate_external_url(result.url)
            rc, _out, err = await _run_ytdlp_social(
                [
                    "--no-playlist",
                    "-f",
                    "bestaudio/best",
                    "-o",
                    str(work_dir / "audio.%(ext)s"),
                    safe_url,
                ],
                bin_dir,
                timeout=150.0,
            )
            if rc != 0:
                raise RuntimeError(_friendly_social_error(err, result.platform))
            found = [p for p in work_dir.iterdir() if p.is_file() and p.stat().st_size > 0]
            if not found:
                raise RuntimeError("No se pudo extraer audio de la publicación.")
            src_path = found[0]

        ffmpeg_bin, _ = await asyncio.to_thread(ensure_ffmpeg, bin_dir)
        if not ffmpeg_bin:
            raise RuntimeError("FFmpeg no está disponible para convertir a MP3.")
        cmd = [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src_path), "-vn",
            "-c:a", "libmp3lame", "-b:a", "192k",
            str(final_path),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _o, ff_err = await asyncio.wait_for(proc.communicate(), timeout=120.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError("La conversión a MP3 tardó demasiado.")
        if proc.returncode != 0 or not final_path.is_file() or final_path.stat().st_size == 0:
            raise RuntimeError(ff_err.decode("utf-8", errors="replace").strip()[:200] or "Error convirtiendo audio.")
        return final_path
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


async def download_social_gallery(result: SocialMediaResult, dest_dir: Path) -> list[Path]:
    """Descarga hasta 10 imágenes de un carrusel social."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for idx, img_url in enumerate(result.images[:MAX_GALLERY_ITEMS], start=1):
        try:
            p = await _stream_download_url(
                img_url,
                dest_dir / f"img_{idx:02d}.jpg",
                max_bytes=25 * 1024 * 1024,
            )
            paths.append(p)
        except Exception as exc:
            logger.debug("No se pudo descargar imagen %d de galería: %s", idx, exc)
    return paths
