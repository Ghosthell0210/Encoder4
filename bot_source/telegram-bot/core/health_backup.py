"""Monitor proactivo de salud del bot/dominios y respaldo JSON sanitizado (solo dueño)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse, urlunparse

from config import BotConfig
from core import net_guard
from core.database import (
    SAFE_BACKUP_SETTING_KEYS,
    SENSITIVE_KEY_TOKENS,
    Database,
    is_sensitive_setting_key,
)
from core.futbollibre import DEFAULT_FUTBOL_BASE, FUTBOL_FALLBACK_BASES
from core.gatonplayseries import GATONPLAY_BASE
from core.resource_monitor import OwnerTelemetry, quick_owner_telemetry
from core.rtmp_streamer import mask_url_credentials
from core.ui_helpers import DIVIDER, human_size, safe_code, safe_send_message
from core.web_sniffer import _validate_external_url

logger = logging.getLogger("hydrocompress.health_backup")

SYSTEM_INTERVAL_SEC = 300.0   # 5 min: disco y RAM
NETWORK_INTERVAL_SEC = 900.0  # 15 min: proxies y dominios espejo
REMINDER_COOLDOWN_SEC = 6 * 3600.0  # 6 h anti-spam mientras siga fallando

DISK_WARN_FREE_BYTES = 2 * 1024**3  # 2.0 GB
DISK_WARN_FREE_PCT = 10.0
RAM_WARN_USED_PCT = 90.0

BACKUP_SCHEMA_VERSION = 1


def sanitize_url_for_log(url: str) -> str:
    """Elimina credenciales y query string (?token=...) para mostrar/registrar URLs sin secretos."""
    raw = (url or "").strip()
    if not raw:
        return ""
    masked = mask_url_credentials(raw)
    if "://" not in masked and (
        any(ch.isspace() for ch in masked)
        or (("[" in masked or "]" in masked) and not masked.startswith("["))
    ):
        return masked
    try:
        parsed = urlparse(masked if "://" in masked else f"https://{masked}")
        if not parsed.hostname:
            return masked
        scheme = (parsed.scheme or "https").lower()
        netloc = parsed.hostname
        if ":" in netloc:
            netloc = f"[{netloc}]"
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        path = (parsed.path or "").rstrip("/")
        return urlunparse((scheme, netloc, path, "", "", ""))
    except Exception as exc:
        logger.warning("No se pudo sanitizar URL para salud: %s", exc)
        return "[url-invalida]"


def sanitize_settings_for_backup(settings: dict[str, str]) -> tuple[dict[str, str], int]:
    """Aplica lista blanca + filtro de claves sensibles. Retorna (seguras, omitidas_sensibles)."""
    safe_out: dict[str, str] = {}
    omitted_sensitive = 0
    for key, val in sorted(settings.items()):
        if is_sensitive_setting_key(key):
            omitted_sensitive += 1
            continue
        if key not in SAFE_BACKUP_SETTING_KEYS:
            continue
        str_val = str(val)
        if key in {"futbol_domain", "public_download_base_url"} and str_val:
            str_val = sanitize_url_for_log(str_val)
        safe_out[key] = str_val
    return safe_out, omitted_sensitive


async def build_safe_backup_payload(db: Database) -> dict[str, Any]:
    """Construye el payload JSON sanitizado (sin tokens, sesiones, RTMP keys ni proxies)."""
    all_settings = await db.get_all_settings()
    safe_settings, omitted_sensitive = sanitize_settings_for_backup(all_settings)

    users = await db.list_users()
    watched = await db.list_watched_channels()
    favs = await db.list_futbol_favorites()
    scheds = await db.list_futbol_schedules(limit=200)

    return {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "omitted_sensitive_keys_count": omitted_sensitive,
        "settings": safe_settings,
        "users": [
            {
                "user_id": int(u.user_id),
                "username": str(u.username or ""),
                "added_by": int(u.added_by),
                "added_at": int(u.added_at),
                "send_as_document": bool(u.send_as_document),
                "auto_mode": bool(u.auto_mode),
                "watermark_text": str(u.watermark_text or ""),
                "watermark_pos": str(u.watermark_pos or "br"),
                "output_channel_id": u.output_channel_id,
                "output_channel_title": str(u.output_channel_title or ""),
            }
            for u in users
        ],
        "watched_channels": [
            {
                "id": int(w.id),
                "user_id": int(w.user_id),
                "chat_id": int(w.chat_id),
                "channel_url": sanitize_url_for_log(w.channel_url),
                "channel_name": str(w.channel_name or ""),
                "post_action": str(w.post_action or ""),
                "max_height": w.max_height,
                "enabled": bool(w.enabled),
                "watch_kind": str(w.watch_kind or "live"),
                "last_episode_num": int(w.last_episode_num or 0),
                "audio_lang": str(w.audio_lang or ""),
            }
            for w in watched
        ],
        "futbol_favorites": [
            {
                "id": int(f.id),
                "user_id": int(f.user_id),
                "chat_id": int(f.chat_id),
                "keyword": str(f.keyword or ""),
                "keyword_norm": str(f.keyword_norm or ""),
                "lead_minutes": int(f.lead_minutes),
                "action": str(f.action or "alert"),
                "target_height": f.target_height,
                "enabled": bool(f.enabled),
                "created_at": int(f.created_at),
            }
            for f in favs
        ],
        "futbol_schedules": [
            {
                "schedule_id": str(s.schedule_id),
                "user_id": int(s.user_id),
                "chat_id": int(s.chat_id),
                "event_key": str(s.event_key or ""),
                "match_title": str(s.match_title or ""),
                "sport": str(s.sport or ""),
                "time_str": str(s.time_str or ""),
                "start_ts": int(s.start_ts),
                "lead_minutes": int(s.lead_minutes),
                "action": str(s.action or "alert"),
                "target_height": s.target_height,
                "channel_hint": str(s.channel_hint or ""),
                "status": str(s.status or "pending"),
                "source": str(s.source or "manual"),
            }
            for s in scheds
        ],
    }


def write_backup_json_temp(work_dir: Path, payload: dict[str, Any]) -> Path:
    """Escribe el respaldo JSON en la carpeta privada work_dir (nunca public/ ni assets/)."""
    resolved = work_dir.resolve()
    if any(part.lower() in {"public", "assets"} for part in resolved.parts):
        raise ValueError("La carpeta de respaldo temporal no puede ubicarse en public/ ni assets/.")
    work_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = work_dir / f"hydrocompress_backup_{stamp}.json"
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return out_path


MAX_RESTORE_JSON_BYTES = 5 * 1024 * 1024


@dataclass(slots=True)
class RestoreMergeReport:
    schema_version: int
    exported_at: str
    settings_added: int = 0
    settings_skipped_existing: int = 0
    users_added: int = 0
    users_skipped_existing: int = 0
    channels_added: int = 0
    channels_skipped_existing: int = 0
    favorites_added: int = 0
    favorites_skipped_existing: int = 0
    schedules_added: int = 0
    schedules_skipped_existing: int = 0
    skipped_sensitive_or_unknown: int = 0
    skipped_invalid_or_expired: int = 0


def _clean_safe_setting_value(key: str, raw_val: Any) -> str:
    val = str(raw_val if raw_val is not None else "").strip()
    if key == "access_mode":
        if val not in {"private", "public"}:
            raise ValueError("access_mode inválido")
        return val
    if key == "error_alerts":
        if val not in {"0", "1"}:
            raise ValueError("error_alerts inválido")
        return val
    if key in {"cpu_limit_mode", "ram_limit_mode", "disk_limit_mode"}:
        if val not in {"auto", "manual"}:
            raise ValueError(f"{key} inválido")
        return val
    if key in {"max_concurrent_jobs", "max_user_concurrent_jobs", "max_threads", "dump_chat_id"}:
        num = int(val)
        if key in {"max_concurrent_jobs", "max_user_concurrent_jobs"}:
            return str(max(1, min(12, num)))
        if key == "max_threads":
            return str(max(1, min(32, num)))
        return str(num)
    if key in {"max_ram_gb", "max_disk_gb", "disk_reserve_gb", "max_extract_gb"}:
        fval = float(val)
        if key == "max_ram_gb":
            return f"{round(max(0.5, min(512.0, fval)), 2):g}"
        if key == "max_disk_gb":
            return f"{round(max(5.0, min(100000.0, fval)), 1):g}"
        if key == "disk_reserve_gb":
            return f"{round(max(0.25, min(500.0, fval)), 2):g}"
        return f"{round(max(1.0, min(1000.0, fval)), 1):g}"
    if key == "large_file_uploader":
        if val not in {"gofile", "buzzheavier", "direct_http", "split"}:
            raise ValueError("large_file_uploader inválido")
        return val
    if key in {"futbol_domain", "public_download_base_url"}:
        if not val:
            return ""
        safe_url = _validate_external_url(val)
        return sanitize_url_for_log(safe_url)
    if key == "futbol_tz":
        return val[:64]
    raise ValueError(f"Clave no permitida: {key}")


async def validate_and_merge_backup_payload(
    db: Database,
    raw_data: Any,
    *,
    now_ts: int | None = None,
) -> RestoreMergeReport:
    """Valida el respaldo JSON y combina datos nuevos en SQLite sin borrar ni sobrescribir existentes."""
    if not isinstance(raw_data, dict):
        raise ValueError("El archivo JSON debe contener un objeto raíz.")

    raw_ver = raw_data.get("schema_version")
    try:
        schema_ver = int(raw_ver)
    except (TypeError, ValueError) as exc:
        raise ValueError("El campo 'schema_version' no es válido.") from exc
    if schema_ver != BACKUP_SCHEMA_VERSION:
        raise ValueError(f"Versión de esquema no soportada ({schema_ver}).")

    report = RestoreMergeReport(
        schema_version=schema_ver,
        exported_at=str(raw_data.get("exported_at") or "")[:32],
    )
    ref_now = int(now_ts if now_ts is not None else time.time())

    # 1. Settings (lista blanca + bloqueo de secretos, solo rellena faltantes/vacíos)
    raw_settings = raw_data.get("settings")
    if isinstance(raw_settings, dict):
        existing_settings = await db.get_all_settings()
        for raw_k, raw_v in raw_settings.items():
            key = str(raw_k or "").strip()
            if is_sensitive_setting_key(key) or key not in SAFE_BACKUP_SETTING_KEYS:
                report.skipped_sensitive_or_unknown += 1
                continue
            cur_val = str(existing_settings.get(key, "") or "").strip()
            if cur_val:
                report.settings_skipped_existing += 1
                continue
            try:
                clean_val = _clean_safe_setting_value(key, raw_v)
            except Exception as exc:
                logger.warning("Ajuste inválido omitido en /restore (%s): %s", key, exc)
                report.skipped_invalid_or_expired += 1
                continue
            if not clean_val:
                continue
            await db.set_setting(key, clean_val)
            report.settings_added += 1

    # 2. Usuarios autorizados (solo agrega faltantes)
    raw_users = raw_data.get("users")
    if isinstance(raw_users, list):
        for item in raw_users[:500]:
            if not isinstance(item, dict):
                report.skipped_invalid_or_expired += 1
                continue
            try:
                uid = int(item.get("user_id") or 0)
            except (TypeError, ValueError):
                report.skipped_invalid_or_expired += 1
                continue
            if uid == 0:
                report.skipped_invalid_or_expired += 1
                continue
            out_cid_raw = item.get("output_channel_id")
            out_cid: int | None = None
            if out_cid_raw is not None and str(out_cid_raw).strip() != "":
                try:
                    out_cid = int(out_cid_raw)
                except (TypeError, ValueError):
                    out_cid = None
            inserted = await db.insert_user_if_missing(
                uid,
                username=str(item.get("username") or ""),
                added_by=int(item.get("added_by") or 0),
                added_at=int(item.get("added_at") or 0),
                send_as_document=bool(item.get("send_as_document", False)),
                auto_mode=bool(item.get("auto_mode", False)),
                watermark_text=str(item.get("watermark_text") or ""),
                watermark_pos=str(item.get("watermark_pos") or "br"),
                output_channel_id=out_cid,
                output_channel_title=str(item.get("output_channel_title") or ""),
            )
            if inserted:
                report.users_added += 1
            else:
                report.users_skipped_existing += 1

    # 3. Canales / series seguidos (solo agrega URLs válidas no registradas)
    raw_channels = raw_data.get("watched_channels")
    if isinstance(raw_channels, list):
        existing_ch = await db.list_watched_channels()
        seen_ch = {
            (int(w.user_id), sanitize_url_for_log(w.channel_url))
            for w in existing_ch
        }
        for item in raw_channels[:500]:
            if not isinstance(item, dict):
                report.skipped_invalid_or_expired += 1
                continue
            try:
                uid = int(item.get("user_id") or 0)
                cid = int(item.get("chat_id") or uid)
                safe_url = sanitize_url_for_log(_validate_external_url(str(item.get("channel_url") or "")))
            except Exception as exc:
                logger.warning("Canal inválido omitido en /restore: %s", exc)
                report.skipped_invalid_or_expired += 1
                continue
            if uid == 0 or not safe_url:
                report.skipped_invalid_or_expired += 1
                continue
            key_pair = (uid, safe_url)
            if key_pair in seen_ch:
                report.channels_skipped_existing += 1
                continue
            max_h_raw = item.get("max_height")
            max_h = int(max_h_raw) if isinstance(max_h_raw, int) and max_h_raw > 0 else None
            rec = await db.add_watched_channel(
                user_id=uid,
                chat_id=cid,
                channel_url=safe_url,
                channel_name=str(item.get("channel_name") or ""),
                post_action=str(item.get("post_action") or "raw"),
                max_height=max_h,
                watch_kind=str(item.get("watch_kind") or "live"),
                last_episode_num=max(0, int(item.get("last_episode_num") or 0)),
                audio_lang=str(item.get("audio_lang") or ""),
            )
            if item.get("enabled") is False:
                await db.toggle_watched_channel(rec.id)
            seen_ch.add(key_pair)
            report.channels_added += 1

    # 4. Favoritos /futbol (solo agrega palabras clave faltantes)
    raw_favs = raw_data.get("futbol_favorites")
    if isinstance(raw_favs, list):
        existing_favs = await db.list_futbol_favorites()
        seen_favs = {
            (int(f.user_id), str(f.keyword_norm or "").strip().lower())
            for f in existing_favs
        }
        for item in raw_favs[:500]:
            if not isinstance(item, dict):
                report.skipped_invalid_or_expired += 1
                continue
            kw = str(item.get("keyword") or "").strip()[:60]
            kw_norm = str(item.get("keyword_norm") or kw).strip().lower()[:60]
            try:
                uid = int(item.get("user_id") or 0)
                cid = int(item.get("chat_id") or uid)
            except (TypeError, ValueError):
                report.skipped_invalid_or_expired += 1
                continue
            if uid == 0 or not kw or not kw_norm:
                report.skipped_invalid_or_expired += 1
                continue
            if (uid, kw_norm) in seen_favs:
                report.favorites_skipped_existing += 1
                continue
            th_raw = item.get("target_height")
            th = int(th_raw) if isinstance(th_raw, int) and th_raw > 0 else None
            fav = await db.add_futbol_favorite(
                user_id=uid,
                chat_id=cid,
                keyword=kw,
                keyword_norm=kw_norm,
                lead_minutes=int(item.get("lead_minutes") or 10),
                action=str(item.get("action") or "alert"),
                target_height=th,
            )
            if item.get("enabled") is False:
                await db.toggle_futbol_favorite(fav.id, user_id=uid)
            seen_favs.add((uid, kw_norm))
            report.favorites_added += 1

    # 5. Programaciones /futbol (solo futuras pendientes no existentes)
    raw_scheds = raw_data.get("futbol_schedules")
    if isinstance(raw_scheds, list):
        existing_scheds = await db.list_futbol_schedules(limit=200)
        seen_scheds = {
            (int(s.user_id), str(s.event_key or "").strip())
            for s in existing_scheds
        }
        for item in raw_scheds[:300]:
            if not isinstance(item, dict):
                report.skipped_invalid_or_expired += 1
                continue
            try:
                uid = int(item.get("user_id") or 0)
                cid = int(item.get("chat_id") or uid)
                start_ts = int(item.get("start_ts") or 0)
            except (TypeError, ValueError):
                report.skipped_invalid_or_expired += 1
                continue
            ev_key = str(item.get("event_key") or "").strip()[:160]
            sched_id = str(item.get("schedule_id") or "").strip()[:32]
            match_title = str(item.get("match_title") or "").strip()[:120]
            status = str(item.get("status") or "pending").strip().lower()
            if uid == 0 or not ev_key or not sched_id or not match_title:
                report.skipped_invalid_or_expired += 1
                continue
            if status != "pending" or start_ts < (ref_now - 300):
                report.skipped_invalid_or_expired += 1
                continue
            if (uid, ev_key) in seen_scheds:
                report.schedules_skipped_existing += 1
                continue
            th_raw = item.get("target_height")
            th = int(th_raw) if isinstance(th_raw, int) and th_raw > 0 else None
            await db.upsert_futbol_schedule(
                schedule_id=sched_id,
                user_id=uid,
                chat_id=cid,
                event_key=ev_key,
                match_title=match_title,
                sport=str(item.get("sport") or "")[:48],
                time_str=str(item.get("time_str") or "")[:24],
                start_ts=start_ts,
                lead_minutes=int(item.get("lead_minutes") or 10),
                action=str(item.get("action") or "alert"),
                target_height=th,
                channel_hint=str(item.get("channel_hint") or "")[:64],
                source=str(item.get("source") or "manual"),
            )
            seen_scheds.add((uid, ev_key))
            report.schedules_added += 1

    return report


def format_restore_report(report: RestoreMergeReport) -> str:
    """Formatea el resumen de restauración por combinación aditiva."""
    exp_tag = f" (`{report.exported_at}`)" if report.exported_at else ""
    return (
        f"♻️ **Restauración Segura Completada (Fusión)**{exp_tag}\n"
        f"`{DIVIDER}`\n"
        f"├ **Ajustes seguros:** `+{report.settings_added}` nuevos · `{report.settings_skipped_existing}` ya existentes\n"
        f"├ **Usuarios:** `+{report.users_added}` nuevos · `{report.users_skipped_existing}` ya existentes\n"
        f"├ **Canales/Series:** `+{report.channels_added}` nuevos · `{report.channels_skipped_existing}` ya existentes\n"
        f"├ **Favoritos /futbol:** `+{report.favorites_added}` nuevos · `{report.favorites_skipped_existing}` ya existentes\n"
        f"├ **Programados futuros:** `+{report.schedules_added}` nuevos · `{report.schedules_skipped_existing}` ya existentes\n"
        f"├ **Claves sensibles/desconocidas bloqueadas:** `{report.skipped_sensitive_or_unknown}`\n"
        f"└ **Entradas inválidas o caducadas omitidas:** `{report.skipped_invalid_or_expired}`\n\n"
        "_Los datos previos del bot se mantuvieron intactos._"
    )


@dataclass(slots=True)
class HealthCheckResult:
    key: str
    label: str
    status: str  # "ok" | "warn" | "fail"
    detail: str
    hint: str = ""
    latency_ms: float = 0.0
    checked_at: float = 0.0


async def probe_domain_http(url: str, timeout_sec: float = 10.0, retries: int = 1) -> tuple[str, str, float]:
    """Comprueba accesibilidad HTTP de un dominio externo sin filtrar query strings ni credenciales."""
    try:
        safe_url = _validate_external_url(url)
    except ValueError as exc:
        return "fail", f"URL inválida: {exc}", 0.0

    display_url = sanitize_url_for_log(safe_url)
    try:
        import aiohttp  # Lazy para permitir pruebas aisladas sin aiohttp instalado
    except ImportError as exc:
        logger.warning("aiohttp no disponible para sondear dominio %s: %s", display_url, exc)
        return "warn", f"aiohttp no disponible para probar {display_url}", 0.0

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    }
    max_attempts = max(1, 1 + int(retries))
    last_result: tuple[str, str, float] = ("fail", f"Sin respuesta ({display_url})", 0.0)
    for attempt in range(max_attempts):
        t0 = time.monotonic()
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        proxy_url = net_guard.get_active_proxy(safe_url)
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(safe_url, allow_redirects=True, proxy=proxy_url) as resp:
                    ms = (time.monotonic() - t0) * 1000.0
                    code = int(resp.status)
                    if 200 <= code < 400:
                        return "ok", f"HTTP {code} ({display_url})", ms
                    if code in {403, 429, 503}:
                        return "warn", f"HTTP {code} / posible reto anti-bot ({display_url})", ms
                    if code >= 500:
                        last_result = ("fail", f"HTTP {code} error del servidor ({display_url})", ms)
                    else:
                        return "warn", f"HTTP {code} ({display_url})", ms
        except asyncio.TimeoutError:
            ms = (time.monotonic() - t0) * 1000.0
            logger.warning("Timeout sondeando dominio %s tras %.0f ms (intento %d/%d)", display_url, ms, attempt + 1, max_attempts)
            last_result = ("fail", f"Timeout tras {timeout_sec:.0f}s ({display_url})", ms)
        except Exception as exc:
            ms = (time.monotonic() - t0) * 1000.0
            err_name = type(exc).__name__
            logger.warning("Error sondeando dominio %s: %s: %s (intento %d/%d)", display_url, err_name, exc, attempt + 1, max_attempts)
            last_result = ("fail", f"{err_name}: {str(exc)[:90]} ({display_url})", ms)
        if attempt + 1 < max_attempts:
            await asyncio.sleep(0.5)
    return last_result


async def probe_futbol_domain_with_fallback(
    primary_url: str,
    probe_fn: Callable[[str], Awaitable[tuple[str, str, float]]] | None = None,
) -> tuple[str, str, float]:
    """Sondea el dominio /futbol principal y, si falla, comprueba espejos alternativos antes de alertar."""
    fn = probe_fn or probe_domain_http
    st, det, ms = await fn(primary_url)
    if st != "fail":
        return st, det, ms
    prim_norm = primary_url.rstrip("/").lower()
    for alt in FUTBOL_FALLBACK_BASES:
        if alt.rstrip("/").lower() == prim_norm:
            continue
        alt_st, alt_det, alt_ms = await fn(alt)
        if alt_st == "ok":
            return "ok", f"Primario lento/caído; espejo OK ({sanitize_url_for_log(alt)})", alt_ms
    return st, det, ms


class HealthMonitor:
    """Monitor periódico de disco, RAM, proxies y dominios con alertas anti-spam al dueño."""

    def __init__(
        self,
        *,
        client: Any,
        config: BotConfig,
        db: Database,
        domain_probe_fn: Callable[[str], Awaitable[tuple[str, str, float]]] | None = None,
        telemetry_fn: Callable[[Path, int], OwnerTelemetry] | None = None,
        proxy_summary_fn: Callable[[], dict[str, Any]] | None = None,
        proxy_test_fn: Callable[[str], Awaitable[tuple[bool, int, str]]] | None = None,
        poll_interval_sec: float = 60.0,
        system_interval_sec: float = SYSTEM_INTERVAL_SEC,
        network_interval_sec: float = NETWORK_INTERVAL_SEC,
        reminder_cooldown_sec: float = REMINDER_COOLDOWN_SEC,
        domain_fail_threshold: int = 1,
    ) -> None:
        self._client = client
        self._config = config
        self._db = db
        self._custom_domain_probe = domain_probe_fn is not None
        self._domain_probe_fn = domain_probe_fn or probe_domain_http
        self._telemetry_fn = telemetry_fn or quick_owner_telemetry
        self._proxy_summary_fn = proxy_summary_fn or (lambda: net_guard.get_net_guard().proxy_status_summary())
        self._proxy_test_fn = proxy_test_fn or net_guard.test_proxy_connectivity
        self._poll_interval_sec = max(5.0, float(poll_interval_sec))
        self._system_interval_sec = max(10.0, float(system_interval_sec))
        self._network_interval_sec = max(30.0, float(network_interval_sec))
        self._reminder_cooldown_sec = max(60.0, float(reminder_cooldown_sec))
        self._domain_fail_threshold = max(1, int(domain_fail_threshold))

        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._lock = asyncio.Lock()
        self._last_system_check = 0.0
        self._last_network_check = 0.0
        self._last_results: dict[str, HealthCheckResult] = {}
        self._last_status: dict[str, str] = {}
        self._last_alert_ts: dict[str, float] = {}
        self._domain_fail_streaks: dict[str, int] = {}

    def get_last_results(self) -> list[HealthCheckResult]:
        order = ("disk", "ram", "proxies", "futbol_domain", "gatonplay_domain")
        items = [self._last_results[k] for k in order if k in self._last_results]
        for k, v in self._last_results.items():
            if k not in order:
                items.append(v)
        return items

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="health_monitor_loop")
        logger.info(
            "HealthMonitor iniciado (sistema=%.0fs, red/dominios=%.0fs, enfriamiento=%.0fs).",
            self._system_interval_sec,
            self._network_interval_sec,
            self._reminder_cooldown_sec,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Error deteniendo HealthMonitor: %s", exc)

    async def _loop(self) -> None:
        # Pequeña espera inicial para no saturar el arranque del bot.
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=20.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            now = time.monotonic()
            need_sys = (now - self._last_system_check) >= self._system_interval_sec
            need_net = (now - self._last_network_check) >= self._network_interval_sec
            if need_sys or need_net:
                try:
                    await self.run_checks(
                        include_system=need_sys,
                        include_network=need_net,
                        notify=True,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Fallo en ciclo de HealthMonitor: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_interval_sec)
            except asyncio.TimeoutError:
                continue

    def _eval_system_checks(self, now_wall: float) -> list[HealthCheckResult]:
        telem = self._telemetry_fn(self._config.work_dir, 0)
        results: list[HealthCheckResult] = []

        # Disco (respeta límite exacto manual si fue fijado por el administrador)
        disk_mode = str(getattr(self._config, "disk_limit_mode", "auto") or "auto").lower()
        cfg_disk_gb = float(getattr(self._config, "max_disk_gb", 0.0) or 0.0)
        cfg_reserve_bytes = int(float(getattr(self._config, "disk_reserve_gb", 2.0) or 2.0) * (1024**3))
        warn_free_bytes = max(DISK_WARN_FREE_BYTES, cfg_reserve_bytes)

        if telem.disk_total_bytes > 0:
            eff_free = telem.disk_free_bytes
            eff_total = telem.disk_total_bytes
            if disk_mode == "manual" and cfg_disk_gb > 0:
                manual_total = int(cfg_disk_gb * (1024**3))
                if manual_total < eff_total:
                    eff_total = manual_total
                    eff_free = min(eff_free, eff_total)
            free_pct = (eff_free / eff_total) * 100.0 if eff_total > 0 else 0.0
            budget_tag = f" · tope {cfg_disk_gb:.1f} GiB" if disk_mode == "manual" and cfg_disk_gb > 0 else ""
            detail = f"{human_size(eff_free)} libres ({free_pct:.1f}%{budget_tag})"
            if eff_free < warn_free_bytes or free_pct < DISK_WARN_FREE_PCT:
                status = "fail" if eff_free < max(512 * 1024**2, warn_free_bytes // 2) else "warn"
                hint = "Ejecuta /purge para limpiar temporales y revisa descargas antiguas."
            else:
                status = "ok"
                hint = ""
        else:
            status = "warn"
            detail = "No se pudo leer el espacio en disco."
            hint = "Revisa permisos de work_dir."
        results.append(
            HealthCheckResult(
                key="disk",
                label="Disco libre",
                status=status,
                detail=detail,
                hint=hint,
                checked_at=now_wall,
            )
        )

        # RAM (si ram_limit_mode=="manual", evalúa el consumo real del árbol del bot contra el tope exacto asignado)
        ram_mode = str(getattr(self._config, "ram_limit_mode", "auto") or "auto").lower()
        cfg_ram_gb = float(getattr(self._config, "max_ram_gb", 0.0) or 0.0)
        if ram_mode == "manual" and cfg_ram_gb > 0:
            budget_ram_bytes = int(cfg_ram_gb * (1024**3))
            bot_used = max(0, int(telem.bot_ram_bytes))
            used_pct = (bot_used / budget_ram_bytes) * 100.0 if budget_ram_bytes > 0 else 0.0
            detail = (
                f"Bot {human_size(bot_used)} / {human_size(budget_ram_bytes)} exactos "
                f"({used_pct:.1f}% · host {human_size(telem.ram_used_bytes)})"
            )
            if used_pct >= 96.0:
                status = "fail"
                hint = "RAM del bot crítica respecto al límite exacto. Reduce concurrencia o usa /restart."
            elif used_pct > RAM_WARN_USED_PCT:
                status = "warn"
                hint = "RAM del bot alta (>90% del límite exacto). Revisa trabajos activos con /live."
            else:
                status = "ok"
                hint = ""
        elif telem.ram_total_bytes > 0:
            used_pct = (telem.ram_used_bytes / telem.ram_total_bytes) * 100.0
            detail = (
                f"{human_size(telem.ram_used_bytes)} / {human_size(telem.ram_total_bytes)} "
                f"({used_pct:.1f}% · bot {human_size(telem.bot_ram_bytes)})"
            )
            if used_pct >= 96.0:
                status = "fail"
                hint = "RAM crítica. Evita múltiples descargas/FFmpeg en paralelo o reinicia con /restart."
            elif used_pct > RAM_WARN_USED_PCT:
                status = "warn"
                hint = "RAM alta (>90%). Revisa trabajos activos con /live."
            else:
                status = "ok"
                hint = ""
        else:
            status = "warn"
            detail = "No se pudo leer el uso de RAM."
            hint = ""
        results.append(
            HealthCheckResult(
                key="ram",
                label="Memoria RAM",
                status=status,
                detail=detail,
                hint=hint,
                checked_at=now_wall,
            )
        )
        return results

    async def _eval_network_checks(self, now_wall: float) -> list[HealthCheckResult]:
        results: list[HealthCheckResult] = []

        # Proxies
        try:
            px_sum = self._proxy_summary_fn()
        except Exception as exc:
            logger.warning("No se pudo obtener resumen de proxies: %s", exc)
            px_sum = {"enabled": False, "count": 0, "active_masked": "", "proxies": []}

        if not px_sum.get("enabled"):
            results.append(
                HealthCheckResult(
                    key="proxies",
                    label="Proxies Web",
                    status="ok",
                    detail="Desactivados (conexión directa)",
                    checked_at=now_wall,
                )
            )
        else:
            active_proxy = net_guard.get_active_proxy()
            masked = str(px_sum.get("active_masked") or "[proxy]")
            if active_proxy:
                try:
                    ok, ms, det = await self._proxy_test_fn(active_proxy)
                    if ok:
                        results.append(
                            HealthCheckResult(
                                key="proxies",
                                label="Proxies Web",
                                status="ok",
                                detail=f"{px_sum.get('count', 1)} activo(s) · {masked} OK",
                                latency_ms=float(ms),
                                checked_at=now_wall,
                            )
                        )
                    else:
                        results.append(
                            HealthCheckResult(
                                key="proxies",
                                label="Proxies Web",
                                status="fail",
                                detail=f"{masked} falló: {str(det)[:100]}",
                                hint="Revisa con /proxy test o cambia de proxy con /proxy set.",
                                latency_ms=float(ms),
                                checked_at=now_wall,
                            )
                        )
                except Exception as exc:
                    logger.warning("Error probando proxy activo %s: %s", masked, exc)
                    results.append(
                        HealthCheckResult(
                            key="proxies",
                            label="Proxies Web",
                            status="fail",
                            detail=f"Error probando {masked}: {type(exc).__name__}",
                            hint="Revisa con /proxy test.",
                            checked_at=now_wall,
                        )
                    )
            else:
                results.append(
                    HealthCheckResult(
                        key="proxies",
                        label="Proxies Web",
                        status="warn",
                        detail="Pool configurado pero sin proxy activo disponible.",
                        hint="Revisa con /proxy.",
                        checked_at=now_wall,
                    )
                )

        # Dominio /futbol
        futbol_base = (await self._db.get_setting("futbol_domain", DEFAULT_FUTBOL_BASE)).strip() or DEFAULT_FUTBOL_BASE
        if self._custom_domain_probe:
            st_f, det_f, ms_f = await self._domain_probe_fn(futbol_base)
        else:
            st_f, det_f, ms_f = await probe_futbol_domain_with_fallback(futbol_base, self._domain_probe_fn)
        results.append(
            HealthCheckResult(
                key="futbol_domain",
                label="Dominio /futbol",
                status=st_f if st_f in {"ok", "warn", "fail"} else "warn",
                detail=det_f,
                hint="Si cambió el espejo, prueba otro dominio en /futbol." if st_f != "ok" else "",
                latency_ms=float(ms_f),
                checked_at=now_wall,
            )
        )

        # Dominio GatonPlay
        st_g, det_g, ms_g = await self._domain_probe_fn(GATONPLAY_BASE)
        results.append(
            HealthCheckResult(
                key="gatonplay_domain",
                label="Dominio GatonPlay",
                status=st_g if st_g in {"ok", "warn", "fail"} else "warn",
                detail=det_g,
                hint="Si está bloqueado por Cloudflare/mirror, verifica /proxy o disponibilidad." if st_g != "ok" else "",
                latency_ms=float(ms_g),
                checked_at=now_wall,
            )
        )

        return results

    async def run_checks(
        self,
        *,
        include_system: bool = True,
        include_network: bool = True,
        notify: bool = True,
    ) -> list[HealthCheckResult]:
        async with self._lock:
            now_mono = time.monotonic()
            now_wall = time.time()
            batch: list[HealthCheckResult] = []
            if include_system:
                batch.extend(self._eval_system_checks(now_wall))
                self._last_system_check = now_mono
            if include_network:
                batch.extend(await self._eval_network_checks(now_wall))
                self._last_network_check = now_mono

            events: list[tuple[str, HealthCheckResult]] = []
            for res in batch:
                prev = self._last_status.get(res.key, "ok")
                self._last_results[res.key] = res

                if res.key in {"futbol_domain", "gatonplay_domain"}:
                    if res.status in {"warn", "fail"}:
                        streak = self._domain_fail_streaks.get(res.key, 0) + 1
                        self._domain_fail_streaks[res.key] = streak
                        if streak < self._domain_fail_threshold and prev == "ok":
                            # Confirmar fallo en el siguiente ciclo antes de alertar al dueño
                            continue
                    else:
                        self._domain_fail_streaks[res.key] = 0

                self._last_status[res.key] = res.status

                if res.status in {"warn", "fail"}:
                    last_sent = self._last_alert_ts.get(res.key, 0.0)
                    transitioned = prev == "ok" or (prev == "warn" and res.status == "fail")
                    cooled_down = (now_mono - last_sent) >= self._reminder_cooldown_sec
                    if transitioned or (last_sent > 0.0 and cooled_down) or (prev == res.status and last_sent == 0.0):
                        events.append(("alert", res))
                        self._last_alert_ts[res.key] = now_mono
                elif res.status == "ok" and prev in {"warn", "fail"}:
                    events.append(("recovered", res))
                    self._last_alert_ts.pop(res.key, None)

            if notify and events:
                alerts_on = (await self._db.get_setting("error_alerts", "1")) == "1"
                if alerts_on:
                    await self._dispatch_notifications(events)
            return batch

    async def _dispatch_notifications(self, events: list[tuple[str, HealthCheckResult]]) -> None:
        lines: list[str] = []
        has_alert = any(kind == "alert" for kind, _ in events)
        header = "🚨 **Alerta de Salud del Bot**" if has_alert else "✅ **Recuperación de Salud del Bot**"
        lines.append(header)
        lines.append(f"`{DIVIDER}`")
        for kind, res in events:
            if kind == "recovered":
                icon = "✅"
                tag = "Recuperado"
            elif res.status == "fail":
                icon = "❌"
                tag = "Fallo"
            else:
                icon = "⚠️"
                tag = "Aviso"
            lat = f" · `{res.latency_ms:.0f} ms`" if res.latency_ms > 0 else ""
            lines.append(f"{icon} **{safe_code(res.label, 32)}** (`{tag}`{lat}): `{safe_code(res.detail, 140)}`")
            if kind == "alert" and res.hint:
                lines.append(f"   ↳ _{safe_code(res.hint, 140)}_")
        lines.append("\n*(Usa `/salud` para ver el panel completo o silencia alertas en `/admin`)*")
        try:
            await safe_send_message(
                self._client,
                self._config.owner_id,
                "\n".join(lines),
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning("No se pudo enviar alerta de salud al dueño %s: %s", self._config.owner_id, exc)

    def format_health_report(self, *, alerts_enabled: bool) -> str:
        results = self.get_last_results()
        alert_lbl = "ACTIVAS" if alerts_enabled else "DESACTIVADAS"
        if not results:
            return "\\n".join([
                "🩺 **HYDROCOMPRESS · ESTADO DE SALUD**",
                f"`{DIVIDER}`",
                "📊 **RESUMEN**",
                "└ ⚠️ Aún no se han ejecutado comprobaciones.",
                "",
                f"🔔 Alertas automáticas: `{alert_lbl}`",
                "💡 Pulsa **Comprobar ahora** para iniciar el diagnóstico.",
            ])
        ok_count = sum(1 for item in results if item.status == "ok")
        warn_count = sum(1 for item in results if item.status == "warn")
        error_count = sum(1 for item in results if item.status not in {"ok", "warn"})
        overall_icon = "❌" if error_count else ("⚠️" if warn_count else "✅")
        overall_label = "Requiere atención" if error_count or warn_count else "Todo correcto"
        lines = [
            "🩺 **HYDROCOMPRESS · ESTADO DE SALUD**",
            f"`{DIVIDER}`",
            "📊 **RESUMEN DEL DIAGNÓSTICO**",
            f"├ Estado general: {overall_icon} **{overall_label}**",
            f"├ Comprobaciones: `{len(results)}`",
            f"└ Correctas: `{ok_count}` · Avisos: `{warn_count}` · Errores: `{error_count}`",
            "",
            "🔔 **ALERTAS AUTOMÁTICAS**",
            f"└ {alert_lbl} · Sistema cada 5 min · Red cada 15 min",
            "",
            "🔎 **COMPROBACIONES**",
        ]
        for idx, res in enumerate(results):
            prefix = "└" if idx == len(results) - 1 else "├"
            icon = "✅" if res.status == "ok" else ("⚠️" if res.status == "warn" else "❌")
            lat = f" · `{res.latency_ms:.0f} ms`" if res.latency_ms > 0 else ""
            lines.append(f"{prefix} {icon} **{safe_code(res.label, 28)}:** `{safe_code(res.detail, 120)}`{lat}")
            if res.status != "ok" and res.hint:
                lines.append(f"   ↳ _{safe_code(res.hint, 120)}_")
        return "\\n".join(lines)
