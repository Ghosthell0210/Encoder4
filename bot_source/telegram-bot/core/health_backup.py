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
from core.database import Database
from core.futbollibre import DEFAULT_FUTBOL_BASE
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

# Lista blanca estricta de claves de settings permitidas en el respaldo JSON.
SAFE_BACKUP_SETTING_KEYS: frozenset[str] = frozenset({
    "access_mode",
    "max_concurrent_jobs",
    "max_threads",
    "large_file_uploader",
    "error_alerts",
    "futbol_domain",
    "futbol_tz",
    "public_download_base_url",
    "dump_chat_id",
})

# Defensa en profundidad: si una clave contiene cualquiera de estos fragmentos, jamás se exporta.
SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "passwd",
    "cookie",
    "key",
    "session",
    "proxy",
    "auth",
    "credential",
    "rtmp",
    "hash",
)


def is_sensitive_setting_key(key: str) -> bool:
    """Devuelve True si el nombre de una clave de configuración sugiere datos sensibles."""
    low = (key or "").strip().lower()
    if not low:
        return True
    return any(tok in low for tok in SENSITIVE_KEY_TOKENS)


def sanitize_url_for_log(url: str) -> str:
    """Elimina credenciales y query string (?token=...) para mostrar/registrar URLs sin secretos."""
    raw = (url or "").strip()
    if not raw:
        return ""
    masked = mask_url_credentials(raw)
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


@dataclass(slots=True)
class HealthCheckResult:
    key: str
    label: str
    status: str  # "ok" | "warn" | "fail"
    detail: str
    hint: str = ""
    latency_ms: float = 0.0
    checked_at: float = 0.0


async def probe_domain_http(url: str, timeout_sec: float = 8.0) -> tuple[str, str, float]:
    """Comprueba accesibilidad HTTP de un dominio externo sin filtrar query strings ni credenciales."""
    try:
        safe_url = _validate_external_url(url)
    except ValueError as exc:
        return "fail", f"URL inválida: {exc}", 0.0

    display_url = sanitize_url_for_log(safe_url)
    t0 = time.monotonic()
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
                    return "fail", f"HTTP {code} error del servidor ({display_url})", ms
                return "warn", f"HTTP {code} ({display_url})", ms
    except asyncio.TimeoutError:
        ms = (time.monotonic() - t0) * 1000.0
        logger.warning("Timeout sondeando dominio %s tras %.0f ms", display_url, ms)
        return "fail", f"Timeout tras {timeout_sec:.0f}s ({display_url})", ms
    except Exception as exc:
        ms = (time.monotonic() - t0) * 1000.0
        err_name = type(exc).__name__
        logger.warning("Error sondeando dominio %s: %s: %s", display_url, err_name, exc)
        return "fail", f"{err_name}: {str(exc)[:90]} ({display_url})", ms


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
    ) -> None:
        self._client = client
        self._config = config
        self._db = db
        self._domain_probe_fn = domain_probe_fn or probe_domain_http
        self._telemetry_fn = telemetry_fn or quick_owner_telemetry
        self._proxy_summary_fn = proxy_summary_fn or (lambda: net_guard.get_net_guard().proxy_status_summary())
        self._proxy_test_fn = proxy_test_fn or net_guard.test_proxy_connectivity
        self._poll_interval_sec = max(5.0, float(poll_interval_sec))
        self._system_interval_sec = max(10.0, float(system_interval_sec))
        self._network_interval_sec = max(30.0, float(network_interval_sec))
        self._reminder_cooldown_sec = max(60.0, float(reminder_cooldown_sec))

        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._lock = asyncio.Lock()
        self._last_system_check = 0.0
        self._last_network_check = 0.0
        self._last_results: dict[str, HealthCheckResult] = {}
        self._last_status: dict[str, str] = {}
        self._last_alert_ts: dict[str, float] = {}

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

        # Disco
        if telem.disk_total_bytes > 0:
            free_pct = (telem.disk_free_bytes / telem.disk_total_bytes) * 100.0
            detail = f"{human_size(telem.disk_free_bytes)} libres ({free_pct:.1f}%)"
            if telem.disk_free_bytes < DISK_WARN_FREE_BYTES or free_pct < DISK_WARN_FREE_PCT:
                status = "fail" if telem.disk_free_bytes < (DISK_WARN_FREE_BYTES // 2) else "warn"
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

        # RAM
        if telem.ram_total_bytes > 0:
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
        st_f, det_f, ms_f = await self._domain_probe_fn(futbol_base)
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
        alert_lbl = "ON" if alerts_enabled else "OFF"
        lines = [
            "🩺 **Salud del Bot y Dominios** *(solo dueño)*",
            f"`{DIVIDER}`",
            f"├ **Alertas automáticas:** `{alert_lbl}` *(cada 5m sistema · 15m red)*",
        ]
        if not results:
            lines.append("└ Aún no se han ejecutado comprobaciones. Pulsa **Comprobar ahora**.")
            return "\n".join(lines)
        for idx, res in enumerate(results):
            prefix = "└" if idx == len(results) - 1 else "├"
            icon = "✅" if res.status == "ok" else ("⚠️" if res.status == "warn" else "❌")
            lat = f" · `{res.latency_ms:.0f} ms`" if res.latency_ms > 0 else ""
            lines.append(f"{prefix} {icon} **{safe_code(res.label, 28)}:** `{safe_code(res.detail, 120)}`{lat}")
            if res.status != "ok" and res.hint:
                lines.append(f"   ↳ _{safe_code(res.hint, 120)}_")
        return "\n".join(lines)
