"""Utilidades y motor de descarga HLS / ffmpeg stream copy / descifrado AES-128."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp

from core import net_guard
from core.ffmpeg_bootstrap import has_curl_cffi
from core.ffmpeg_engine import JobCancelledError
from core.http_utils import is_safe_public_http_url, mask_url_for_log
from core.web_sniffer import _validate_external_url, parse_hls_master_text

logger = logging.getLogger("hydrocompress.hls_downloader")

DownloadProgressCb = Callable[[int, int, float], Awaitable[None]]

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


_MAX_HLS_REDIRECTS = 3
_HLS_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_STRICT_HLS_MAX_MANIFEST_BYTES = 4 * 1024 * 1024
_STRICT_HLS_MAX_KEY_BYTES = 1024
_STRICT_HLS_MAX_SEGMENT_BYTES = 64 * 1024 * 1024
_STRICT_HLS_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
_STRICT_HLS_MAX_SEGMENTS = 5000
_STRICT_HLS_MAX_TIME_SEC = 1800.0
_STRICT_HLS_URI_ATTR_RE = re.compile(r'URI\s*=\s*(?:"([^"]*)"|([^,\s]+))', re.IGNORECASE)
_STRICT_HLS_REMOTE_SCHEME_RE = re.compile(
    r"(?:https?|ftp|file|data|pipe|concat|gopher|rtmp|rtsp)://|^//|URI\s*=\s*['\"]?(?:https?:|//|file:)",
    re.IGNORECASE,
)


def _validate_hls_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] | set[str] | None = None,
    fail_closed_dns: bool = False,
) -> str:
    clean = (url or "").strip()
    if allowed_hosts is not None:
        try:
            parsed = urlparse(clean)
        except ValueError as exc:
            raise ValueError(f"URL HLS inválida ({mask_url_for_log(clean)}): {exc}") from exc
        if parsed.scheme.lower() not in {"http", "https"}:
            raise ValueError(f"Esquema HLS no permitido ({mask_url_for_log(clean)})")
        if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
            raise ValueError(f"Userinfo no permitido en URL HLS ({mask_url_for_log(clean)})")
        host = (parsed.hostname or "").lower()
        if host not in allowed_hosts:
            raise ValueError(f"Host HLS fuera de allowlist ({mask_url_for_log(clean)})")
    if fail_closed_dns and not is_safe_public_http_url(clean, fail_open_on_dns_error=False):
        raise ValueError(f"Validación DNS/IP fail-closed rechazó URL HLS ({mask_url_for_log(clean)})")
    return _validate_external_url(clean)


async def _fetch_text_with_validated_redirects(
    url: str,
    headers: dict[str, str] | None,
    *,
    request_once_fn: Callable[[str, dict[str, str]], Awaitable[tuple[int, dict[str, str], str]]],
    max_redirects: int = _MAX_HLS_REDIRECTS,
    allowed_hosts: frozenset[str] | set[str] | None = None,
    fail_closed_dns: bool = False,
) -> str:
    current = _validate_hls_url(url, allowed_hosts=allowed_hosts, fail_closed_dns=fail_closed_dns)
    hdrs = {"User-Agent": _UA, **(headers or {})}
    for _hop in range(max_redirects + 1):
        status, resp_headers, text = await request_once_fn(current, hdrs)
        if status in _HLS_REDIRECT_STATUSES:
            loc = ""
            for hk, hv in (resp_headers or {}).items():
                if hk.lower() == "location":
                    loc = str(hv or "").strip()
                    break
            if not loc or _hop >= max_redirects:
                logger.warning(
                    "Redirección HLS rechazada o límite excedido (%s).",
                    mask_url_for_log(current),
                )
                return ""
            current = _validate_hls_url(
                urljoin(current, loc),
                allowed_hosts=allowed_hosts,
                fail_closed_dns=fail_closed_dns,
            )
            continue
        if status >= 400:
            return ""
        return text
    return ""


async def _default_fetch_text(
    url: str,
    headers: dict[str, str] | None = None,
    *,
    max_redirects: int = _MAX_HLS_REDIRECTS,
    allowed_hosts: frozenset[str] | set[str] | None = None,
    fail_closed_dns: bool = False,
) -> str:
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async def _request_once(target_url: str, req_hdrs: dict[str, str]) -> tuple[int, dict[str, str], str]:
            async with sess.get(target_url, headers=req_hdrs, allow_redirects=False) as resp:
                return int(resp.status), dict(resp.headers), await resp.text(errors="replace")

        return await _fetch_text_with_validated_redirects(
            url,
            headers,
            request_once_fn=_request_once,
            max_redirects=max_redirects,
            allowed_hosts=allowed_hosts,
            fail_closed_dns=fail_closed_dns,
        )


async def _fetch_bytes_with_validated_redirects(
    url: str,
    headers: dict[str, str] | None,
    *,
    request_once_fn: Callable[[str, dict[str, str], int], Awaitable[tuple[int, dict[str, str], bytes]]],
    max_redirects: int = _MAX_HLS_REDIRECTS,
    max_bytes: int = _STRICT_HLS_MAX_SEGMENT_BYTES,
    allowed_hosts: frozenset[str] | set[str] | None = None,
    fail_closed_dns: bool = False,
) -> bytes:
    current = _validate_hls_url(url, allowed_hosts=allowed_hosts, fail_closed_dns=fail_closed_dns)
    hdrs = {"User-Agent": _UA, **(headers or {})}
    for _hop in range(max_redirects + 1):
        status, resp_headers, data = await request_once_fn(current, hdrs, max_bytes)
        if status in _HLS_REDIRECT_STATUSES:
            loc = ""
            for hk, hv in (resp_headers or {}).items():
                if hk.lower() == "location":
                    loc = str(hv or "").strip()
                    break
            if not loc or _hop >= max_redirects:
                raise ValueError(
                    f"Redirección HLS rechazada o límite excedido ({mask_url_for_log(current)})"
                )
            current = _validate_hls_url(
                urljoin(current, loc),
                allowed_hosts=allowed_hosts,
                fail_closed_dns=fail_closed_dns,
            )
            continue
        if status >= 400:
            raise RuntimeError(f"HTTP {status} descargando recurso HLS ({mask_url_for_log(current)})")
        if len(data) > max_bytes:
            raise ValueError(f"Recurso HLS excede límite de tamaño ({mask_url_for_log(current)})")
        return data
    raise ValueError(f"Límite de redirecciones HLS excedido ({mask_url_for_log(current)})")


async def _default_fetch_bytes(
    url: str,
    headers: dict[str, str] | None = None,
    *,
    max_redirects: int = _MAX_HLS_REDIRECTS,
    max_bytes: int = _STRICT_HLS_MAX_SEGMENT_BYTES,
    timeout_sec: float = 30.0,
    allowed_hosts: frozenset[str] | set[str] | None = None,
    fail_closed_dns: bool = False,
) -> bytes:
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async def _request_once(
            target_url: str,
            req_hdrs: dict[str, str],
            limit_bytes: int,
        ) -> tuple[int, dict[str, str], bytes]:
            async with sess.get(target_url, headers=req_hdrs, allow_redirects=False) as resp:
                status = int(resp.status)
                hdrs_d = dict(resp.headers)
                if status in _HLS_REDIRECT_STATUSES or status >= 400:
                    return status, hdrs_d, b""
                cl_raw = hdrs_d.get("Content-Length") or hdrs_d.get("content-length") or ""
                if cl_raw.isdigit() and int(cl_raw) > limit_bytes:
                    raise ValueError(
                        f"Recurso HLS excede Content-Length permitido ({mask_url_for_log(target_url)})"
                    )
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > limit_bytes:
                        raise ValueError(
                            f"Recurso HLS excede límite de tamaño ({mask_url_for_log(target_url)})"
                        )
                return status, hdrs_d, bytes(buf)

        return await _fetch_bytes_with_validated_redirects(
            url,
            headers,
            request_once_fn=_request_once,
            max_redirects=max_redirects,
            max_bytes=max_bytes,
            allowed_hosts=allowed_hosts,
            fail_closed_dns=fail_closed_dns,
        )


def _pick_hls_variant_url(m3u8_txt: str, base_url: str, max_height: int | None) -> str:
    variants = parse_hls_master_text(m3u8_txt, base_url)
    with_height = [v for v in variants if v.height > 0]
    if not with_height:
        if variants:
            best_bw = max(variants, key=lambda v: v.bandwidth)
            logger.info(
                "Variante HLS sin etiqueta de altura, seleccionada por ancho de banda (%d kbps): %s",
                best_bw.bandwidth // 1000,
                mask_url_for_log(best_bw.url),
            )
            return best_bw.url
        return base_url
    if max_height and max_height > 0:
        fitting = [v for v in with_height if v.height <= max_height]
        if fitting:
            chosen = max(fitting, key=lambda v: (v.height, v.bandwidth))
            logger.info(
                "Variante HLS seleccionada (%dp para tope %dp): %s",
                chosen.height,
                max_height,
                mask_url_for_log(chosen.url),
            )
            return chosen.url
        best_native = max(with_height, key=lambda v: (v.height, v.bandwidth))
        logger.info(
            "Sin variante <=%dp en HLS; usando mejor nativa (%dp) sin recodificar.",
            max_height,
            best_native.height,
        )
        return best_native.url
    best_native = max(with_height, key=lambda v: (v.height, v.bandwidth))
    logger.info(
        "Máxima resolución HLS seleccionada (%dp, %d kbps): %s",
        best_native.height,
        best_native.bandwidth // 1000,
        mask_url_for_log(best_native.url),
    )
    return best_native.url


async def _resolve_hls_variant_for_height(
    stream_url: str,
    headers: dict[str, str],
    max_height: int | None,
    *,
    fetch_text_fn: Callable[[str, dict[str, str]], Awaitable[str]] | None = None,
    is_hls: bool = False,
    allowed_hosts: frozenset[str] | set[str] | None = None,
    fail_closed_dns: bool = False,
) -> str:
    """Selecciona la variante HLS nativa <= max_height o la mejor nativa disponible sin recodificar."""
    if not is_hls and ".m3u8" not in stream_url.lower():
        return stream_url
    strict_mode = allowed_hosts is not None or fail_closed_dns
    if strict_mode:
        stream_url = _validate_hls_url(
            stream_url,
            allowed_hosts=allowed_hosts,
            fail_closed_dns=fail_closed_dns,
        )
    try:
        if fetch_text_fn is not None:
            m3u8_txt = await fetch_text_fn(stream_url, headers)
        else:
            m3u8_txt = await _default_fetch_text(
                stream_url,
                headers,
                allowed_hosts=allowed_hosts,
                fail_closed_dns=fail_closed_dns,
            )
        if strict_mode and (not m3u8_txt or "#EXTM3U" not in m3u8_txt.upper()):
            raise ValueError(f"Manifest HLS inválido o vacío ({mask_url_for_log(stream_url)})")
        chosen_url = _pick_hls_variant_url(m3u8_txt, stream_url, max_height)

        if strict_mode:
            chosen_url = _validate_hls_url(
                chosen_url,
                allowed_hosts=allowed_hosts,
                fail_closed_dns=fail_closed_dns,
            )
        return chosen_url
    except ValueError:
        if strict_mode:
            raise
        logger.warning("URL HLS inválida al seleccionar variante para %s.", max_height)
        return stream_url
    except Exception as exc:
        logger.warning("No se pudo seleccionar variante HLS para %s: %s", max_height, exc)
        return stream_url


async def _run_ffmpeg_cmd_cancellable(
    cmd: list[str],
    cancel_event: asyncio.Event,
    spawn_fn: Callable[..., Awaitable[Any]],
) -> tuple[int, str]:
    proc = await spawn_fn(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    comm_task = asyncio.ensure_future(proc.communicate())
    try:
        while not comm_task.done():
            if cancel_event.is_set():
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                comm_task.cancel()
                try:
                    await comm_task
                except asyncio.CancelledError:
                    pass
                except Exception as cleanup_exc:
                    logger.warning("Error limpiando proceso ffmpeg al cancelar: %s", cleanup_exc)
                await proc.wait()
                raise JobCancelledError("Descarga cancelada por el usuario.")
            await asyncio.wait({comm_task}, timeout=1.5)
        _out_b, err_b = await comm_task
        err_s = (err_b or b"").decode("utf-8", errors="replace").strip()
        return int(proc.returncode or 0), err_s
    except BaseException:
        if not comm_task.done():
            comm_task.cancel()
        raise


def _strict_hls_safe_seg_ext(seg_url: str, *, has_map: bool) -> str:
    low_path = (urlparse(seg_url).path or "").lower()
    for ext in (".m4s", ".mp4", ".aac", ".ts"):
        if low_path.endswith(ext):
            return ext
    return ".m4s" if has_map else ".ts"


async def _download_hls_strict_local_and_remux(
    stream_url: str,
    out_path: Path,
    headers: dict[str, str],
    cancel_event: asyncio.Event,
    *,
    allowed_hosts: frozenset[str] | set[str] | None,
    fail_closed_dns: bool,
    max_height: int | None = None,
    create_subprocess_exec_fn: Callable[..., Awaitable[Any]] | None = None,
    fetch_bytes_fn: Callable[[str, dict[str, str], int], Awaitable[bytes]] | None = None,
    max_total_bytes: int = _STRICT_HLS_MAX_TOTAL_BYTES,
    max_segments: int = _STRICT_HLS_MAX_SEGMENTS,
    max_time_sec: float = _STRICT_HLS_MAX_TIME_SEC,
) -> Path | None:
    """Descarga y valida todo el grafo HLS (master/media/KEY/MAP/segmentos/redirects) antes de remuxear offline con FFmpeg."""
    _spawn = create_subprocess_exec_fn or asyncio.create_subprocess_exec
    deadline = time.monotonic() + max_time_sec
    total_bytes = 0

    async def _fetch_checked(target_url: str, limit_bytes: int) -> bytes:
        nonlocal total_bytes
        if cancel_event.is_set():
            raise JobCancelledError("Descarga cancelada por el usuario.")
        if time.monotonic() > deadline:
            raise asyncio.TimeoutError("Tiempo límite excedido en descarga HLS estricta")
        valid_u = _validate_hls_url(
            target_url,
            allowed_hosts=allowed_hosts,
            fail_closed_dns=fail_closed_dns,
        )
        if fetch_bytes_fn is not None:
            data = await fetch_bytes_fn(valid_u, headers, limit_bytes)
        else:
            data = await _default_fetch_bytes(
                valid_u,
                headers,
                max_bytes=limit_bytes,
                allowed_hosts=allowed_hosts,
                fail_closed_dns=fail_closed_dns,
            )
        if len(data) > limit_bytes:
            raise ValueError(f"Recurso HLS excede límite de tamaño ({mask_url_for_log(valid_u)})")
        total_bytes += len(data)
        if total_bytes > max_total_bytes:
            raise ValueError(f"Descarga HLS excede tamaño total máximo ({mask_url_for_log(valid_u)})")
        return data

    media_url = _validate_hls_url(
        stream_url,
        allowed_hosts=allowed_hosts,
        fail_closed_dns=fail_closed_dns,
    )
    manifest_raw = await _fetch_checked(media_url, _STRICT_HLS_MAX_MANIFEST_BYTES)
    playlist_txt = manifest_raw.decode("utf-8", errors="replace")
    if not playlist_txt or "#EXTM3U" not in playlist_txt.upper():
        raise ValueError(f"Manifest HLS inválido o vacío ({mask_url_for_log(media_url)})")

    if "#EXT-X-STREAM-INF" in playlist_txt.upper():
        chosen_variant = _pick_hls_variant_url(playlist_txt, media_url, max_height)
        media_url = _validate_hls_url(
            chosen_variant,
            allowed_hosts=allowed_hosts,
            fail_closed_dns=fail_closed_dns,
        )
        manifest_raw = await _fetch_checked(media_url, _STRICT_HLS_MAX_MANIFEST_BYTES)
        playlist_txt = manifest_raw.decode("utf-8", errors="replace")
        if not playlist_txt or "#EXTM3U" not in playlist_txt.upper():
            raise ValueError(f"Media playlist HLS inválido o vacío ({mask_url_for_log(media_url)})")
        if "#EXT-X-STREAM-INF" in playlist_txt.upper():
            raise ValueError(f"Anidación excesiva de master playlist HLS ({mask_url_for_log(media_url)})")

    rewritten_lines: list[str] = []
    local_key_map: dict[str, str] = {}
    local_map_map: dict[str, str] = {}
    local_seg_map: dict[str, str] = {}
    has_aes_key = False
    has_map = False
    seg_count = 0

    with tempfile.TemporaryDirectory(prefix="hls_strict_") as tmp_dir_s:
        tmp_dir = Path(tmp_dir_s)
        for raw_ln in playlist_txt.splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            up_ln = ln.upper()
            if ln.startswith("#"):
                tag_name = up_ln.split(":", 1)[0]
                uri_matches = list(_STRICT_HLS_URI_ATTR_RE.finditer(ln))
                if tag_name == "#EXT-X-KEY":
                    m_meth = re.search(r"METHOD=([A-Z0-9-]+)", ln, re.IGNORECASE)
                    method = (m_meth.group(1).upper() if m_meth else "NONE")
                    if method == "NONE":
                        if uri_matches:
                            for um in uri_matches:
                                raw_u = um.group(1) if um.group(1) is not None else (um.group(2) or "")
                                _validate_hls_url(
                                    urljoin(media_url, raw_u),
                                    allowed_hosts=allowed_hosts,
                                    fail_closed_dns=fail_closed_dns,
                                )
                            raise ValueError("Directiva EXT-X-KEY con METHOD=NONE no debe contener URI en modo estricto")
                        rewritten_lines.append(ln)
                        continue
                    if method != "AES-128":
                        raise ValueError(f"Cifrado HLS no soportado en modo estricto: {method}")
                    m_kf = re.search(r'KEYFORMAT\s*=\s*"([^"]+)"', ln, re.IGNORECASE)
                    if m_kf and m_kf.group(1).strip().lower() != "identity":
                        raise ValueError(f"KEYFORMAT HLS no soportado en modo estricto: {m_kf.group(1)}")
                    if len(uri_matches) != 1:
                        raise ValueError("Directiva EXT-X-KEY AES-128 sin URI único válido")
                    raw_key_u = uri_matches[0].group(1) if uri_matches[0].group(1) is not None else (uri_matches[0].group(2) or "")
                    abs_key_u = _validate_hls_url(
                        urljoin(media_url, raw_key_u),
                        allowed_hosts=allowed_hosts,
                        fail_closed_dns=fail_closed_dns,
                    )
                    local_key_name = local_key_map.get(abs_key_u)
                    if local_key_name is None:
                        key_bytes = await _fetch_checked(abs_key_u, _STRICT_HLS_MAX_KEY_BYTES)
                        if len(key_bytes) != 16:
                            raise ValueError(f"Clave AES-128 HLS inválida ({len(key_bytes)} bytes)")
                        local_key_name = f"key_{len(local_key_map):03d}.key"
                        (tmp_dir / local_key_name).write_bytes(key_bytes)
                        local_key_map[abs_key_u] = local_key_name
                    has_aes_key = True
                    s_i, e_i = uri_matches[0].span()
                    rewritten_lines.append(f'{ln[:s_i]}URI="{local_key_name}"{ln[e_i:]}')
                    continue
                if tag_name == "#EXT-X-MAP":
                    if len(uri_matches) != 1:
                        raise ValueError("Directiva EXT-X-MAP sin URI único válido")
                    raw_map_u = uri_matches[0].group(1) if uri_matches[0].group(1) is not None else (uri_matches[0].group(2) or "")
                    abs_map_u = _validate_hls_url(
                        urljoin(media_url, raw_map_u),
                        allowed_hosts=allowed_hosts,
                        fail_closed_dns=fail_closed_dns,
                    )
                    local_map_name = local_map_map.get(abs_map_u)
                    if local_map_name is None:
                        map_bytes = await _fetch_checked(abs_map_u, _STRICT_HLS_MAX_SEGMENT_BYTES)
                        if not map_bytes:
                            raise ValueError(f"EXT-X-MAP HLS vacío ({mask_url_for_log(abs_map_u)})")
                        local_map_name = f"map_{len(local_map_map):03d}.mp4"
                        (tmp_dir / local_map_name).write_bytes(map_bytes)
                        local_map_map[abs_map_u] = local_map_name
                    has_map = True
                    s_i, e_i = uri_matches[0].span()
                    rewritten_lines.append(f'{ln[:s_i]}URI="{local_map_name}"{ln[e_i:]}')
                    continue
                if uri_matches:
                    for um in uri_matches:
                        raw_u = um.group(1) if um.group(1) is not None else (um.group(2) or "")
                        _validate_hls_url(
                            urljoin(media_url, raw_u),
                            allowed_hosts=allowed_hosts,
                            fail_closed_dns=fail_closed_dns,
                        )
                    raise ValueError(
                        f"Directiva HLS con URI no soportada en modo estricto ({tag_name})"
                    )
                if _STRICT_HLS_REMOTE_SCHEME_RE.search(ln):
                    raise ValueError(f"URI remoto inesperado en directiva HLS ({tag_name})")
                rewritten_lines.append(ln)
                continue

            abs_seg_u = _validate_hls_url(
                urljoin(media_url, ln),
                allowed_hosts=allowed_hosts,
                fail_closed_dns=fail_closed_dns,
            )
            seg_count += 1
            if seg_count > max_segments:
                raise ValueError(f"Playlist HLS excede límite de segmentos ({max_segments})")
            local_seg_name = local_seg_map.get(abs_seg_u)
            if local_seg_name is None:
                seg_bytes = await _fetch_checked(abs_seg_u, _STRICT_HLS_MAX_SEGMENT_BYTES)
                if not seg_bytes:
                    raise ValueError(f"Segmento HLS vacío ({mask_url_for_log(abs_seg_u)})")
                seg_ext = _strict_hls_safe_seg_ext(abs_seg_u, has_map=has_map)
                local_seg_name = f"seg_{len(local_seg_map):05d}{seg_ext}"
                (tmp_dir / local_seg_name).write_bytes(seg_bytes)
                local_seg_map[abs_seg_u] = local_seg_name
            rewritten_lines.append(local_seg_name)

        if seg_count == 0 or not local_seg_map:
            raise ValueError(f"Media playlist HLS sin segmentos válidos ({mask_url_for_log(media_url)})")
        for out_ln in rewritten_lines:
            if _STRICT_HLS_REMOTE_SCHEME_RE.search(out_ln):
                raise ValueError("Playlist local reescrito aún contiene referencia remota no permitida")

        local_playlist = tmp_dir / "index.m3u8"
        local_playlist.write_text("\n".join(rewritten_lines) + "\n", encoding="utf-8")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        proto_whitelist = "file,crypto" if has_aes_key else "file"

        async def _run_local_ff(*, use_aac_bsf: bool) -> tuple[int, str]:
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-protocol_whitelist", proto_whitelist,
                "-f", "hls",
                "-allowed_extensions", "ts,m4s,mp4,aac,key,m3u8",
                "-i", str(local_playlist),
                "-c", "copy",
            ]
            if use_aac_bsf and not has_map:
                cmd.extend(["-bsf:a", "aac_adtstoasc"])
            cmd.append(str(out_path))
            return await _run_ffmpeg_cmd_cancellable(cmd, cancel_event, _spawn)

        rc, err_txt = await _run_local_ff(use_aac_bsf=True)
        if rc != 0 and ("aac_adtstoasc" in err_txt.lower() or "bitstream" in err_txt.lower()):
            out_path.unlink(missing_ok=True)
            rc, err_txt = await _run_local_ff(use_aac_bsf=False)

        if rc == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            return out_path
        out_path.unlink(missing_ok=True)
        if err_txt:
            err_tail = " | ".join(ln.strip() for ln in err_txt.splitlines() if ln.strip())[-240:]
            logger.warning(
                "ffmpeg remux HLS estricto falló (%s): %s",
                mask_url_for_log(stream_url)[:100],
                err_tail,
            )
        return None


async def _ffmpeg_stream_copy_download(
    stream_url: str,
    out_path: Path,
    headers: dict[str, str],
    cancel_event: asyncio.Event,
    *,
    create_subprocess_exec_fn: Callable[..., Awaitable[Any]] | None = None,
    is_hls: bool = False,
    allowed_hosts: frozenset[str] | set[str] | None = None,
    fail_closed_dns: bool = False,
    fetch_bytes_fn: Callable[[str, dict[str, str], int], Awaitable[bytes]] | None = None,
    max_height: int | None = None,
) -> Path | None:
    if allowed_hosts is not None or fail_closed_dns:
        return await _download_hls_strict_local_and_remux(
            stream_url,
            out_path,
            headers,
            cancel_event,
            allowed_hosts=allowed_hosts,
            fail_closed_dns=fail_closed_dns,
            max_height=max_height,
            create_subprocess_exec_fn=create_subprocess_exec_fn,
            fetch_bytes_fn=fetch_bytes_fn,
        )
    _spawn = create_subprocess_exec_fn or asyncio.create_subprocess_exec
    ua_val = ""
    other_headers: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if not v:
            continue
        if k.lower() == "user-agent":
            ua_val = str(v)
        else:
            other_headers[k] = str(v)
    header_lines = "".join(f"{k}: {v}\r\n" for k, v in other_headers.items())
    parsed_u = urlparse(stream_url)
    low_u = stream_url.lower()
    low_path = (parsed_u.path or "").lower()
    is_m3u8 = ".m3u8" in low_u or ".m3u8" in low_path
    is_hls_like = is_hls or is_m3u8 or ".tar" in low_path or "r_file=" in low_u or "master.txt" in low_u or "playlist" in low_path

    async def _run_ff(*, allow_picky_off: bool = False, use_aac_bsf: bool = True) -> tuple[int, str]:
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        if ua_val:
            cmd.extend(["-user_agent", ua_val])
        if header_lines:
            cmd.extend(["-headers", header_lines])
        if is_hls_like:
            if not is_m3u8:
                cmd.extend(["-f", "hls"])
            cmd.extend(["-allowed_extensions", "ALL"])
            if allow_picky_off:
                cmd.extend(["-extension_picky", "0"])
        cmd.extend(["-i", stream_url, "-c", "copy"])
        if use_aac_bsf:
            cmd.extend(["-bsf:a", "aac_adtstoasc"])
        cmd.append(str(out_path))

        proc = await _spawn(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        comm_task = asyncio.ensure_future(proc.communicate())
        try:
            while not comm_task.done():
                if cancel_event.is_set():
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    comm_task.cancel()
                    try:
                        await comm_task
                    except asyncio.CancelledError:
                        pass
                    except Exception as cleanup_exc:
                        logger.warning("Error limpiando proceso ffmpeg al cancelar: %s", cleanup_exc)
                    await proc.wait()
                    raise JobCancelledError("Descarga cancelada por el usuario.")
                await asyncio.wait({comm_task}, timeout=1.5)
            _out_b, err_b = await comm_task
            err_s = (err_b or b"").decode("utf-8", errors="replace").strip()
            return int(proc.returncode or 0), err_s
        except BaseException:
            if not comm_task.done():
                comm_task.cancel()
            raise

    rc, err_txt = await _run_ff(allow_picky_off=False, use_aac_bsf=True)
    if rc != 0:
        low_err = err_txt.lower()
        if is_hls_like and (
            "extension_picky" in low_err
            or "allowed_extensions" in low_err
            or "common multimedia extension" in low_err
        ):
            out_path.unlink(missing_ok=True)
            rc, err_txt = await _run_ff(allow_picky_off=True, use_aac_bsf=True)
        if rc != 0 and ("aac_adtstoasc" in err_txt.lower() or "bitstream" in err_txt.lower()):
            out_path.unlink(missing_ok=True)
            rc, err_txt = await _run_ff(allow_picky_off=is_hls_like, use_aac_bsf=False)

    if rc == 0 and out_path.is_file() and out_path.stat().st_size > 0:
        return out_path
    out_path.unlink(missing_ok=True)
    if err_txt:
        err_tail = " | ".join(ln.strip() for ln in err_txt.splitlines() if ln.strip())[-240:]
        logger.warning("ffmpeg stream copy falló (%s): %s", stream_url.split("?", 1)[0][:80], err_tail)
    return None


def _is_audio_only_hls_url(url: str) -> bool:
    low = (url or "").lower().split("?", 1)[0]
    return bool(
        re.search(r"/(?:index-a\d+|audio[-_]?\d*|sound)\.m3u8$", low)
        or ("audio" in low and "-v" not in low and "video" not in low and ".m3u8" in low)
    )


def _hls_cdn_family_key(url: str) -> str:
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return ""
    for seg in reversed(parts[:-1]):
        clean_seg = re.split(r"[_,]", seg, maxsplit=1)[0]
        if len(clean_seg) >= 8 and clean_seg.lower() not in {"urlset", "master", "playlist"}:
            return f"{host}|{clean_seg.lower()}"
    return ""


def _hls_unpad_pkcs7(data: bytes) -> bytes:
    if not data or len(data) % 16 != 0:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and data.endswith(bytes([pad]) * pad):
        return data[:-pad]
    return data


def _decrypt_hls_aes128(data: bytes, key: bytes, iv: bytes) -> bytes:
    if len(key) != 16 or len(iv) != 16 or not data:
        return data
    trimmed = data[: len(data) - (len(data) % 16)] if (len(data) % 16) else data
    if not trimmed:
        return data
    try:
        from Cryptodome.Cipher import AES  # type: ignore

        plain = AES.new(key, AES.MODE_CBC, iv).decrypt(trimmed)
        return _hls_unpad_pkcs7(plain)
    except ImportError:
        pass
    try:
        from Crypto.Cipher import AES  # type: ignore

        plain = AES.new(key, AES.MODE_CBC, iv).decrypt(trimmed)
        return _hls_unpad_pkcs7(plain)
    except ImportError:
        pass
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        plain = dec.update(trimmed) + dec.finalize()
        return _hls_unpad_pkcs7(plain)
    except ImportError:
        pass
    raise RuntimeError("No hay librería AES disponible para descifrar HLS AES-128.")


def _parse_hls_iv(iv_raw: str, media_seq: int) -> bytes:
    clean = (iv_raw or "").strip()
    if clean:
        if clean.lower().startswith("0x"):
            clean = clean[2:]
        clean = clean.zfill(32)[-32:]
        try:
            return bytes.fromhex(clean)
        except ValueError as exc:
            logger.warning("IV HLS inválido (%r), usando media_seq=%d: %s", iv_raw, media_seq, exc)
    return int(max(0, media_seq)).to_bytes(16, "big")


async def _curl_cffi_hls_download(
    stream_url: str,
    out_path: Path,
    headers: dict[str, str],
    cancel_event: asyncio.Event,
    on_progress: DownloadProgressCb | None = None,
    *,
    has_curl_cffi_fn: Callable[[], bool] | None = None,
    fetch_text_fn: Callable[[str, dict[str, str]], Awaitable[str]] | None = None,
    decrypt_fn: Callable[[bytes, bytes, bytes], bytes] | None = None,
    parse_iv_fn: Callable[[str, int], bytes] | None = None,
    validate_url_fn: Callable[[str], str] | None = None,
    create_subprocess_exec_fn: Callable[..., Awaitable[Any]] | None = None,
) -> Path | None:
    """Respaldo HLS nativo con TLS Chrome (curl_cffi) cuando ffmpeg recibe HTTP 403/EOF."""
    _has_curl = has_curl_cffi_fn or has_curl_cffi
    if not _has_curl():
        return None
    _fetch_text = fetch_text_fn or _default_fetch_text
    _decrypt = decrypt_fn or _decrypt_hls_aes128
    _parse_iv = parse_iv_fn or _parse_hls_iv
    _validate_url = validate_url_fn or _validate_external_url
    _spawn = create_subprocess_exec_fn or asyncio.create_subprocess_exec
    try:
        stream_url = _validate_url(stream_url)
        eff_headers = dict(headers)
        header_variants: list[dict[str, str]] = [eff_headers]
        if any(k.lower() == "origin" for k in eff_headers):
            header_variants.append({k: v for k, v in eff_headers.items() if k.lower() != "origin"})
        if eff_headers.get("Referer") or eff_headers.get("referer"):
            ref_val = eff_headers.get("Referer") or eff_headers.get("referer") or ""
            ref_parsed = urlparse(ref_val)
            ua_val = eff_headers.get("User-Agent") or _UA
            if ref_parsed.scheme and ref_parsed.netloc:
                header_variants.append({"User-Agent": ua_val, "Referer": f"{ref_parsed.scheme}://{ref_parsed.netloc}/"})
            header_variants.append({"User-Agent": ua_val})

        playlist_txt = ""
        for cand_hdrs in header_variants:
            txt = await _fetch_text(stream_url, cand_hdrs)
            if txt and "#EXTM3U" in txt.upper():
                playlist_txt = txt
                eff_headers = cand_hdrs
                break
        if not playlist_txt or "#EXTM3U" not in playlist_txt.upper():
            logger.warning("Respaldo HLS curl_cffi sin playlist válida (%s)", stream_url.split("?", 1)[0][:70])
            return None

        media_url = stream_url
        if "#EXT-X-STREAM-INF" in playlist_txt.upper():
            variants = parse_hls_master_text(playlist_txt, stream_url)
            if not variants:
                return None
            best_v = max(variants, key=lambda v: (v.height, v.bandwidth))
            media_url = _validate_url(best_v.url)
            playlist_txt = await _fetch_text(media_url, eff_headers)
            if not playlist_txt or "#EXTM3U" not in playlist_txt.upper():
                return None

        media_seq = 0
        seg_entries: list[tuple[str, str, bytes | None]] = []
        init_entry: tuple[str, str, bytes | None] | None = None
        cur_method = "NONE"
        cur_key_uri = ""
        cur_iv_str = ""
        seg_idx_counter = 0

        for raw_ln in playlist_txt.splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            up_ln = ln.upper()
            if up_ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                val_s = ln.split(":", 1)[1].strip()
                if val_s.isdigit():
                    media_seq = int(val_s)
                continue
            if up_ln.startswith("#EXT-X-KEY:"):
                m_meth = re.search(r"METHOD=([A-Z0-9-]+)", ln, re.IGNORECASE)
                cur_method = (m_meth.group(1).upper() if m_meth else "NONE")
                if cur_method not in {"NONE", "AES-128"}:
                    logger.warning("Respaldo HLS curl_cffi no soporta cifrado %s.", cur_method)
                    return None
                m_uri = re.search(r'URI="([^"]+)"', ln, re.IGNORECASE)
                cur_key_uri = _validate_url(urljoin(media_url, m_uri.group(1))) if (m_uri and cur_method == "AES-128") else ""
                m_iv = re.search(r"IV=(0x[0-9a-fA-F]+)", ln, re.IGNORECASE)
                cur_iv_str = m_iv.group(1) if m_iv else ""
                continue
            if up_ln.startswith("#EXT-X-MAP:"):
                m_map = re.search(r'URI="([^"]+)"', ln, re.IGNORECASE)
                if m_map:
                    init_u = _validate_url(urljoin(media_url, m_map.group(1)))
                    iv_b = _parse_iv(cur_iv_str, media_seq) if (cur_method == "AES-128" and cur_key_uri) else None
                    init_entry = (init_u, cur_key_uri if cur_method == "AES-128" else "", iv_b)
                continue
            if ln.startswith("#"):
                continue
            seg_u = _validate_url(urljoin(media_url, ln))
            iv_b = (
                _parse_iv(cur_iv_str, media_seq + seg_idx_counter)
                if (cur_method == "AES-128" and cur_key_uri)
                else None
            )
            seg_entries.append((seg_u, cur_key_uri if cur_method == "AES-128" else "", iv_b))
            seg_idx_counter += 1

        if not seg_entries:
            return None
        if init_entry is not None:
            seg_entries = [init_entry, *seg_entries]

        from curl_cffi.requests import AsyncSession

        active_proxy = net_guard.get_active_proxy(media_url)
        tmp_raw = out_path.with_suffix(".fmp4.part" if init_entry is not None else ".ts.part")
        total_segs = len(seg_entries)
        results_buf: dict[int, bytes] = {}
        key_cache: dict[str, bytes] = {}
        key_lock = asyncio.Lock()
        sem = asyncio.Semaphore(8)
        t0 = time.monotonic()
        last_cb = 0.0
        bytes_written = 0

        async with AsyncSession(impersonate="chrome", timeout=35) as sess:
            async def _get_aes_key(k_uri: str) -> bytes:
                async with key_lock:
                    if k_uri in key_cache:
                        return key_cache[k_uri]
                    for att in range(3):
                        req_kw: dict[str, Any] = {"headers": eff_headers, "allow_redirects": True}
                        if active_proxy:
                            req_kw["proxy"] = active_proxy
                        resp = await sess.get(k_uri, **req_kw)
                        if resp.status_code < 400 and resp.content and len(resp.content) == 16:
                            key_cache[k_uri] = bytes(resp.content)
                            return key_cache[k_uri]
                        if att == 2:
                            raise RuntimeError(f"HLS key HTTP {resp.status_code}")
                        await asyncio.sleep(0.4 * (att + 1))
                    raise RuntimeError("HLS key inválida")

            async def _fetch_seg(idx: int, seg_u: str, k_uri: str, iv_b: bytes | None) -> None:
                async with sem:
                    if cancel_event.is_set():
                        raise JobCancelledError("Descarga cancelada por el usuario.")
                    for att in range(3):
                        req_kw: dict[str, Any] = {"headers": eff_headers, "allow_redirects": True}
                        if active_proxy:
                            req_kw["proxy"] = active_proxy
                        resp = await sess.get(seg_u, **req_kw)
                        if resp.status_code < 400 and resp.content:
                            raw_b = bytes(resp.content)
                            if k_uri and iv_b is not None:
                                aes_k = await _get_aes_key(k_uri)
                                raw_b = _decrypt(raw_b, aes_k, iv_b)
                            results_buf[idx] = raw_b
                            return
                        if att == 2:
                            raise RuntimeError(f"HLS seg HTTP {resp.status_code}")
                        await asyncio.sleep(0.5 * (att + 1))

            batch_sz = 24
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with tmp_raw.open("wb") as fp:
                for start_i in range(0, total_segs, batch_sz):
                    end_i = min(total_segs, start_i + batch_sz)
                    await asyncio.gather(
                        *(_fetch_seg(idx, *seg_entries[idx]) for idx in range(start_i, end_i))
                    )
                    for idx in range(start_i, end_i):
                        chunk = results_buf.pop(idx, b"")
                        fp.write(chunk)
                        bytes_written += len(chunk)
                    now = time.monotonic()
                    if on_progress and (now - last_cb >= 1.5 or end_i >= total_segs):
                        last_cb = now
                        est_total = int(bytes_written * total_segs / max(1, end_i))
                        await on_progress(bytes_written, est_total, bytes_written / max(0.2, now - t0))

        for use_bsf in (True, False):
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(tmp_raw), "-c", "copy",
            ]
            if use_bsf and init_entry is None:
                cmd.extend(["-bsf:a", "aac_adtstoasc"])
            cmd.append(str(out_path))
            proc = await _spawn(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            await proc.communicate()
            if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                tmp_raw.unlink(missing_ok=True)
                return out_path
            out_path.unlink(missing_ok=True)
        tmp_raw.unlink(missing_ok=True)
        return None
    except (JobCancelledError, ValueError):
        raise
    except Exception as exc:
        logger.warning("Respaldo HLS curl_cffi falló (%s): %s", stream_url.split("?", 1)[0][:70], exc)
        return None
