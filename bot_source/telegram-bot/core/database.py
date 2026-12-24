"""Persistencia ligera en SQLite asíncrono (aiosqlite) con migración automática segura.

Almacena lista blanca, miniaturas personalizadas, Modo Lotes (/auto), preset
favorito, marca de agua por usuario, ajustes del panel /admin y estadísticas.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import aiosqlite

logger = logging.getLogger("hydrocompress.database")

SAFE_BACKUP_SETTING_KEYS: frozenset[str] = frozenset({
    "access_mode",
    "max_concurrent_jobs",
    "max_user_concurrent_jobs",
    "max_threads",
    "max_ram_gb",
    "max_disk_gb",
    "disk_reserve_gb",
    "max_extract_gb",
    "cpu_limit_mode",
    "ram_limit_mode",
    "disk_limit_mode",
    "large_file_uploader",
    "error_alerts",
    "futbol_domain",
    "futbol_tz",
    "futbol_tg_autorecord",
    "public_download_base_url",
    "dump_chat_id",
})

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


def is_safe_backup_setting_key(key: str) -> bool:
    """Devuelve True si una clave operativa no sensible puede incluirse en el espejo JSON."""
    clean = (key or "").strip()
    if not clean or is_sensitive_setting_key(clean):
        return False
    if clean in SAFE_BACKUP_SETTING_KEYS:
        return True
    if clean.startswith(("ls_capture_mode:", "user_max_jobs:", "user_pref_jobs:")):
        uid_part = clean.split(":", 1)[1]
        return uid_part.isdigit()
    return False


def _strip_url_creds_and_query(raw_url: str) -> str:
    raw = (raw_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        if not parsed.hostname:
            return ""
        scheme = (parsed.scheme or "https").lower()
        if scheme not in {"http", "https"}:
            return ""
        netloc = parsed.hostname
        if ":" in netloc:
            netloc = f"[{netloc}]"
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        path = (parsed.path or "").rstrip("/")
        return urlunparse((scheme, netloc, path, "", "", ""))
    except Exception:
        return ""


def _is_forbidden_mirror_path(path: Path) -> bool:
    try:
        parts = [p.lower() for p in path.resolve().parts]
    except OSError:
        parts = [p.lower() for p in path.parts]
    return any(p in {"public", "assets"} for p in parts)


def auto_mirror_paths(db_path: Path) -> list[Path]:
    """Rutas privadas del espejo JSON automático de ajustes y usuarios (nunca public/assets)."""
    if str(db_path) == ":memory:":
        return []
    candidates: list[Path] = []
    primary = db_path.parent / "settings_mirror.json"
    if not _is_forbidden_mirror_path(primary):
        candidates.append(primary)
    if db_path.parent.name.lower() == "data" and db_path.parent.parent != db_path.parent:
        parent_low = db_path.parent.parent.name.lower()
        if parent_low not in {"tmp", "var", "public", "assets", ""}:
            secondary = db_path.parent.parent / ".hydrocompress_settings_backup.json"
            if not _is_forbidden_mirror_path(secondary):
                candidates.append(secondary)
    return candidates


def _write_json_files_atomic(paths: list[Path], payload_text: str) -> None:
    for dst in paths:
        if _is_forbidden_mirror_path(dst):
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
            tmp.write_text(payload_text, encoding="utf-8")
            os.replace(tmp, dst)
        except OSError as exc:
            logger.warning("No se pudo escribir espejo JSON automático en %s: %s", dst, exc)


_TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "igshid",
    "si",
    "feature",
    "pp",
    "ref",
    "ref_src",
    "s",
    "t",
}


def make_canonical_item_key(
    url: str,
    media_id: str | None = None,
    extractor: str | None = None,
) -> str:
    """Genera una clave canónica persistente para evitar descargas o grabaciones duplicadas."""
    clean_id = (media_id or "").strip()
    clean_ext = (extractor or "").strip().lower().split(":", 1)[0]
    if clean_id and clean_ext and clean_ext not in {"generic", "http"}:
        return f"media:{clean_ext}:{clean_id}"

    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = (parsed.path or "/").rstrip("/") or "/"
    kept_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_QUERY_PARAMS
    ]
    kept_params.sort()
    query = urlencode(kept_params)
    normalized = urlunparse((scheme, netloc, path, "", query, ""))
    return f"url:{normalized}"


@dataclass(slots=True)
class UserRecord:
    user_id: int
    username: str
    added_by: int
    added_at: int
    custom_thumb_file_id: str | None
    send_as_document: bool
    auto_mode: bool = False
    default_options_json: str | None = None
    watermark_text: str = ""
    watermark_pos: str = "br"
    output_channel_id: int | None = None
    output_channel_title: str = ""
    futbol_rtmp_url: str = ""
    futbol_rtmp_key: str = ""


@dataclass(slots=True)
class StatsRecord:
    total_jobs: int
    total_link_deliveries: int
    total_input_bytes: int
    total_output_bytes: int
    total_saved_bytes: int


@dataclass(slots=True)
class JobMetricRecord:
    job_id: str
    filename: str
    codec: str
    resolution: str
    input_bytes: int
    output_bytes: int
    duration_sec: float
    elapsed_sec: float
    peak_ram_bytes: int
    avg_ram_bytes: int
    peak_cpu_pct: float
    avg_cpu_pct: float
    peak_disk_bytes: int
    created_at: int


@dataclass(slots=True)
class ResourceReport:
    total_measured: int
    max_ram_bytes: int
    avg_ram_bytes: int
    max_cpu_pct: float
    avg_cpu_pct: float
    max_disk_bytes: int
    avg_disk_bytes: int
    recent: list[JobMetricRecord]


@dataclass(slots=True)
class WatchedChannelRecord:
    id: int
    user_id: int
    chat_id: int
    channel_url: str
    channel_name: str
    post_action: str
    max_height: int | None
    enabled: bool
    last_live_id: str
    last_checked_at: int
    created_at: int
    watch_kind: str = "live"  # "live" | "series"
    last_episode_num: int = 0
    audio_lang: str = ""


@dataclass(slots=True)
class ProcessedHistoryRecord:
    item_key: str
    title: str
    source_url: str
    file_size: int
    action_kind: str
    created_at: int
    category: str = ""
    dest_kind: str = ""
    source_site: str = ""
    delivery_url: str = ""


@dataclass(slots=True)
class FutbolFavoriteRecord:
    id: int
    user_id: int
    chat_id: int
    keyword: str
    keyword_norm: str
    lead_minutes: int
    action: str  # "alert" | "dvr" | "live" | "livedvr"
    target_height: int | None
    enabled: bool
    last_event_key: str
    created_at: int


@dataclass(slots=True)
class FutbolScheduleRecord:
    schedule_id: str
    user_id: int
    chat_id: int
    event_key: str
    match_title: str
    sport: str
    time_str: str
    start_ts: int
    lead_minutes: int
    action: str  # "alert" | "dvr" | "live" | "livedvr"
    target_height: int | None
    channel_hint: str
    status: str  # "pending" | "reminded" | "running" | "done" | "failed" | "skipped_conflict" | "cancelled"
    last_error: str
    source: str  # "manual" | "favorite"
    created_at: int
    updated_at: int


@dataclass(slots=True)
class AgentIncidentRecord:
    incident_id: str
    fingerprint: str
    severity: str
    source: str
    module: str
    exception_type: str
    exit_code: int | None
    summary: str
    traceback_text: str
    context_json: str
    sent_status: str
    repeat_count: int
    created_at: int


@dataclass(slots=True)
class AgentDiagnosticRecord:
    diagnostic_id: str
    incident_id: str
    agent_name: str
    severity: str
    affected_module: str
    summary: str
    root_cause: str
    recommended_fix: str
    verification_steps: str
    confidence: float
    created_at: int


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT NOT NULL DEFAULT '',
    added_by INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER NOT NULL,
    custom_thumb_file_id TEXT,
    send_as_document INTEGER NOT NULL DEFAULT 0,
    auto_mode INTEGER NOT NULL DEFAULT 0,
    default_options_json TEXT,
    watermark_text TEXT NOT NULL DEFAULT '',
    watermark_pos TEXT NOT NULL DEFAULT 'br',
    output_channel_id INTEGER,
    output_channel_title TEXT NOT NULL DEFAULT '',
    futbol_rtmp_url TEXT NOT NULL DEFAULT '',
    futbol_rtmp_key TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stats (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    total_jobs INTEGER NOT NULL DEFAULT 0,
    total_link_deliveries INTEGER NOT NULL DEFAULT 0,
    total_input_bytes INTEGER NOT NULL DEFAULT 0,
    total_output_bytes INTEGER NOT NULL DEFAULT 0,
    total_saved_bytes INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS job_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    codec TEXT NOT NULL,
    resolution TEXT NOT NULL,
    input_bytes INTEGER NOT NULL,
    output_bytes INTEGER NOT NULL,
    duration_sec REAL NOT NULL,
    elapsed_sec REAL NOT NULL,
    peak_ram_bytes INTEGER NOT NULL,
    avg_ram_bytes INTEGER NOT NULL,
    peak_cpu_pct REAL NOT NULL,
    avg_cpu_pct REAL NOT NULL,
    peak_disk_bytes INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_job_metrics_created
    ON job_metrics(created_at DESC);

CREATE TABLE IF NOT EXISTS watched_channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    channel_url TEXT NOT NULL,
    channel_name TEXT NOT NULL DEFAULT '',
    post_action TEXT NOT NULL DEFAULT 'raw',
    max_height INTEGER,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_live_id TEXT NOT NULL DEFAULT '',
    last_checked_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    watch_kind TEXT NOT NULL DEFAULT 'live',
    last_episode_num INTEGER NOT NULL DEFAULT 0,
    audio_lang TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_watched_channels_user_url
    ON watched_channels(user_id, channel_url);

CREATE TABLE IF NOT EXISTS processed_history (
    item_key TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    action_kind TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    dest_kind TEXT NOT NULL DEFAULT '',
    source_site TEXT NOT NULL DEFAULT '',
    delivery_url TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_processed_history_created
    ON processed_history(created_at DESC);

CREATE TABLE IF NOT EXISTS queue_jobs (
    job_id TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_queue_jobs_status
    ON queue_jobs(status, created_at);

CREATE TABLE IF NOT EXISTS agent_incidents (
    incident_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'error',
    source TEXT NOT NULL DEFAULT 'bot',
    module TEXT NOT NULL DEFAULT '',
    exception_type TEXT NOT NULL DEFAULT '',
    exit_code INTEGER,
    summary TEXT NOT NULL DEFAULT '',
    traceback_text TEXT NOT NULL DEFAULT '',
    context_json TEXT NOT NULL DEFAULT '{}',
    sent_status TEXT NOT NULL DEFAULT 'local_only',
    repeat_count INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_incidents_created
    ON agent_incidents(created_at DESC);

CREATE TABLE IF NOT EXISTS agent_diagnostics (
    diagnostic_id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL DEFAULT '',
    agent_name TEXT NOT NULL DEFAULT 'external-agent',
    severity TEXT NOT NULL DEFAULT 'medium',
    affected_module TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    root_cause TEXT NOT NULL DEFAULT '',
    recommended_fix TEXT NOT NULL DEFAULT '',
    verification_steps TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.0,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_diagnostics_created
    ON agent_diagnostics(created_at DESC);

CREATE TABLE IF NOT EXISTS futbol_favorites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    keyword TEXT NOT NULL,
    keyword_norm TEXT NOT NULL,
    lead_minutes INTEGER NOT NULL DEFAULT 10,
    action TEXT NOT NULL DEFAULT 'alert',
    target_height INTEGER,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_event_key TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_futbol_fav_user_kw
    ON futbol_favorites(user_id, keyword_norm);

CREATE TABLE IF NOT EXISTS futbol_schedules (
    schedule_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    event_key TEXT NOT NULL,
    match_title TEXT NOT NULL,
    sport TEXT NOT NULL DEFAULT '',
    time_str TEXT NOT NULL DEFAULT '',
    start_ts INTEGER NOT NULL,
    lead_minutes INTEGER NOT NULL DEFAULT 10,
    action TEXT NOT NULL DEFAULT 'alert',
    target_height INTEGER,
    channel_hint TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    last_error TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_futbol_sched_user_ev
    ON futbol_schedules(user_id, event_key);

CREATE INDEX IF NOT EXISTS idx_futbol_sched_due
    ON futbol_schedules(status, start_ts);
"""

_SALVAGE_TABLES = (
    "settings",
    "users",
    "stats",
    "watched_channels",
    "processed_history",
    "queue_jobs",
    "futbol_favorites",
    "futbol_schedules",
    "job_metrics",
    "agent_incidents",
    "agent_diagnostics",
)


def _is_sqlite_corruption_error(exc: Exception) -> bool:
    if isinstance(exc, sqlite3.DatabaseError):
        return True
    low = str(exc).lower()
    return any(
        tok in low
        for tok in (
            "malformed",
            "not a database",
            "corrupt",
            "disk image",
            "file is encrypted",
            "quick_check failed",
        )
    )


def _sqlite_sidecars(db_path: Path) -> tuple[Path, Path, Path]:
    return (
        db_path.with_name(f"{db_path.name}-wal"),
        db_path.with_name(f"{db_path.name}-shm"),
        db_path.with_name(f"{db_path.name}-journal"),
    )


def _remove_sqlite_sidecars(db_path: Path) -> None:
    for sc in _sqlite_sidecars(db_path):
        with contextlib.suppress(OSError):
            sc.unlink(missing_ok=True)


def _prune_corrupt_archives(db_path: Path, keep: int = 2) -> None:
    try:
        candidates = sorted(
            db_path.parent.glob(f"{db_path.name}.corrupt.*"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in candidates[keep:]:
            with contextlib.suppress(OSError):
                old.unlink(missing_ok=True)
    except Exception as exc:
        logger.warning("No se pudieron rotar respaldos corruptos de %s: %s", db_path.name, exc)


def _check_sqlite_integrity(path: Path, *, quick: bool = False) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(path), timeout=3.0)
        pragma = "PRAGMA quick_check(1);" if quick else "PRAGMA integrity_check;"
        rows = conn.execute(pragma).fetchall()
        return len(rows) == 1 and str(rows[0][0]).strip().lower() == "ok"
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def _snapshot_sqlite_backup(db_path: Path) -> bool:
    if str(db_path) == ":memory:" or not db_path.is_file():
        return False
    bak_path = db_path.with_name(f"{db_path.name}.bak")
    tmp_bak = db_path.with_name(f"{db_path.name}.bak.tmp")
    src: sqlite3.Connection | None = None
    dst: sqlite3.Connection | None = None
    try:
        src = sqlite3.connect(str(db_path), timeout=5.0)
        chk = src.execute("PRAGMA quick_check(1);").fetchone()
        if not chk or str(chk[0]).strip().lower() != "ok":
            return False
        with contextlib.suppress(OSError):
            tmp_bak.unlink(missing_ok=True)
        dst = sqlite3.connect(str(tmp_bak), timeout=5.0)
        src.backup(dst)
        dst.commit()
        dst.close()
        dst = None
        src.close()
        src = None
        os.replace(tmp_bak, bak_path)
        return True
    except Exception as exc:
        logger.debug("No se pudo generar snapshot %s: %s", bak_path.name, exc)
        with contextlib.suppress(OSError):
            tmp_bak.unlink(missing_ok=True)
        return False
    finally:
        for conn in (dst, src):
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()


def _salvage_table_from_conn(
    src_conn: sqlite3.Connection,
    dst_conn: sqlite3.Connection,
    table_name: str,
) -> int:
    try:
        dst_cols = [str(r[1]) for r in dst_conn.execute(f"PRAGMA table_info({table_name});").fetchall()]
        src_cols = [str(r[1]) for r in src_conn.execute(f"PRAGMA table_info({table_name});").fetchall()]
    except sqlite3.Error:
        return 0
    common = [c for c in src_cols if c in dst_cols]
    if not common:
        return 0

    col_sql = ", ".join(common)
    ph_sql = ", ".join("?" for _ in common)
    insert_sql = f"INSERT OR REPLACE INTO {table_name} ({col_sql}) VALUES ({ph_sql});"
    saved = 0
    try:
        rows = src_conn.execute(f"SELECT {col_sql} FROM {table_name};").fetchall()
        for row in rows:
            try:
                dst_conn.execute(insert_sql, tuple(row))
                saved += 1
            except sqlite3.Error:
                pass
        return saved
    except sqlite3.Error:
        # Intento fila por fila usando rowid para saltar páginas dañadas
        last_rid = 0
        for _ in range(50_000):
            try:
                row = src_conn.execute(
                    f"SELECT rowid, {col_sql} FROM {table_name} WHERE rowid > ? ORDER BY rowid ASC LIMIT 1;",
                    (last_rid,),
                ).fetchone()
            except sqlite3.Error:
                break
            if not row:
                break
            last_rid = int(row[0])
            try:
                dst_conn.execute(insert_sql, tuple(row[1:]))
                saved += 1
            except sqlite3.Error:
                pass
        return saved


def _try_sqlite_cli_recover(corrupt_path: Path, scratch_db: Path) -> bool:
    cli = shutil.which("sqlite3")
    if not cli or not corrupt_path.is_file():
        return False
    try:
        proc = subprocess.run(
            [cli, str(corrupt_path), ".recover"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        sql_dump = (proc.stdout or "").strip()
        if not sql_dump:
            return False
        with contextlib.suppress(OSError):
            scratch_db.unlink(missing_ok=True)
        conn = sqlite3.connect(str(scratch_db), timeout=5.0)
        try:
            conn.executescript(sql_dump)
            conn.commit()
        finally:
            conn.close()
        return _check_sqlite_integrity(scratch_db, quick=True)
    except Exception:
        return False


def _recover_malformed_sqlite(db_path: Path) -> str:
    """Repara automáticamente una BD SQLite dañada preservando la mayor cantidad de datos posible."""
    ts = int(time.time())
    db_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_copy = db_path.with_name(f"{db_path.name}.corrupt.{ts}")
    bak_path = db_path.with_name(f"{db_path.name}.bak")
    repaired_tmp = db_path.with_name(f"{db_path.name}.repaired.{ts}")
    cli_scratch = db_path.with_name(f"{db_path.name}.cli.{ts}")

    if db_path.is_file():
        with contextlib.suppress(OSError):
            shutil.copy2(db_path, corrupt_copy)

    # Paso 1: probar descartando -wal/-shm/-journal si fueron la causa de la corrupción
    for sc in _sqlite_sidecars(db_path):
        if sc.is_file():
            with contextlib.suppress(OSError):
                shutil.move(str(sc), str(db_path.with_name(f"{sc.name}.corrupt.{ts}")))

    if _check_sqlite_integrity(db_path, quick=False):
        _prune_corrupt_archives(db_path)
        _snapshot_sqlite_backup(db_path)
        return "WAL/SHM corrupto descartado; base principal íntegra."

    # Paso 2: reconstruir base limpia desde snapshot .bak + rescate fila a fila del archivo dañado
    seeded_from_bak = False
    if _check_sqlite_integrity(bak_path, quick=True):
        with contextlib.suppress(OSError):
            shutil.copy2(bak_path, repaired_tmp)
            seeded_from_bak = True

    dst_conn: sqlite3.Connection | None = None
    src_conn: sqlite3.Connection | None = None
    cli_conn: sqlite3.Connection | None = None
    rescued_rows = 0
    cli_rows = 0
    try:
        dst_conn = sqlite3.connect(str(repaired_tmp), timeout=5.0)
        dst_conn.executescript(_SCHEMA_SQL)
        dst_conn.commit()

        # Si existe la herramienta sqlite3 CLI, intentar `.recover` primero sobre copia dañada
        if corrupt_copy.is_file() and _try_sqlite_cli_recover(corrupt_copy, cli_scratch):
            with contextlib.suppress(Exception):
                cli_conn = sqlite3.connect(str(cli_scratch), timeout=5.0)
                for tbl in _SALVAGE_TABLES:
                    cli_rows += _salvage_table_from_conn(cli_conn, dst_conn, tbl)
                dst_conn.commit()

        # Rescate directo desde el archivo corrupto en modo solo lectura / immutable
        if corrupt_copy.is_file():
            for open_arg, uri_flag in (
                (f"file:{corrupt_copy}?mode=ro&immutable=1", True),
                (str(corrupt_copy), False),
            ):
                try:
                    src_conn = sqlite3.connect(open_arg, uri=uri_flag, timeout=5.0)
                    for tbl in _SALVAGE_TABLES:
                        rescued_rows += _salvage_table_from_conn(src_conn, dst_conn, tbl)
                    dst_conn.commit()
                    break
                except sqlite3.Error:
                    if src_conn is not None:
                        with contextlib.suppress(Exception):
                            src_conn.close()
                        src_conn = None

        dst_conn.execute("PRAGMA journal_mode=DELETE;")
        dst_conn.commit()
    except Exception as exc:
        logger.warning("Reconstrucción parcial SQLite falló: %s", exc)
    finally:
        for conn in (src_conn, cli_conn, dst_conn):
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
        with contextlib.suppress(OSError):
            cli_scratch.unlink(missing_ok=True)

    _remove_sqlite_sidecars(db_path)
    if _check_sqlite_integrity(repaired_tmp, quick=False):
        os.replace(repaired_tmp, db_path)
        _prune_corrupt_archives(db_path)
        _snapshot_sqlite_backup(db_path)
        total_rescued = max(rescued_rows, cli_rows)
        if seeded_from_bak and total_rescued > 0:
            return f"BD reparada combinando respaldo .bak y {total_rescued} filas rescatadas."
        if seeded_from_bak:
            return "BD restaurada desde snapshot automático .bak."
        if total_rescued > 0:
            return f"BD reconstruida rescatando {total_rescued} filas intactas."
        return "BD dañada reemplazada por una base limpia (sin filas recuperables)."

    with contextlib.suppress(OSError):
        repaired_tmp.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        db_path.unlink(missing_ok=True)
    _prune_corrupt_archives(db_path)
    return "BD dañada archivada y reinicializada desde cero."


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self.last_recovery_note: str = ""
        self.auto_mirror_restored_note: str = ""
        self._suppress_auto_mirror: bool = False

    async def init(
        self,
        owner_id: int,
        default_access_mode: str,
        default_concurrent_jobs: int,
        default_max_threads: int,
        default_uploader: str,
    ) -> None:
        self.last_recovery_note = ""
        try:
            await self._open_and_initialize(
                owner_id=owner_id,
                default_access_mode=default_access_mode,
                default_concurrent_jobs=default_concurrent_jobs,
                default_max_threads=default_max_threads,
                default_uploader=default_uploader,
            )
        except Exception as exc:
            if not _is_sqlite_corruption_error(exc):
                raise
            logger.error("Corrupción SQLite detectada al iniciar (%s): %s. Auto-reparando...", self.db_path, exc)
            await self.close()
            note = await asyncio.to_thread(_recover_malformed_sqlite, Path(self.db_path))
            self.last_recovery_note = note
            logger.warning("Recuperación SQLite completada: %s", note)
            await self._open_and_initialize(
                owner_id=owner_id,
                default_access_mode=default_access_mode,
                default_concurrent_jobs=default_concurrent_jobs,
                default_max_threads=default_max_threads,
                default_uploader=default_uploader,
            )

    async def _open_and_initialize(
        self,
        *,
        owner_id: int,
        default_access_mode: str,
        default_concurrent_jobs: int,
        default_max_threads: int,
        default_uploader: str,
    ) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA wal_autocheckpoint=100;")
        await self._conn.execute("PRAGMA temp_store=MEMORY;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.execute("PRAGMA cache_size=-4000;")
        await self._conn.execute("PRAGMA mmap_size=0;")

        async with self._conn.execute("PRAGMA quick_check(1);") as cur:
            row = await cur.fetchone()
            if row and isinstance(row[0], str) and row[0].strip().lower() != "ok":
                raise sqlite3.DatabaseError(f"PRAGMA quick_check failed: {row[0]}")

        await self._conn.executescript(_SCHEMA_SQL)

        await self._migrate_users_table()
        await self._migrate_watched_channels_table()
        await self._migrate_processed_history_table()

        await self._conn.execute(
            """
            UPDATE job_metrics
            SET peak_cpu_pct = ROUND(MIN(MAX(avg_cpu_pct, 100.0), 1600.0), 1)
            WHERE peak_cpu_pct > 1600.0;
            """
        )
        await self._conn.execute(
            """
            UPDATE job_metrics
            SET avg_cpu_pct = 1600.0
            WHERE avg_cpu_pct > 1600.0;
            """
        )

        await self._conn.execute("INSERT OR IGNORE INTO stats (id) VALUES (1);")
        await self._conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, username, added_by, added_at)
            VALUES (?, 'owner', ?, ?);
            """,
            (owner_id, owner_id, int(time.time())),
        )

        settings_count = 0
        async with self._conn.execute("SELECT COUNT(*) AS cnt FROM settings;") as cur:
            row_cnt = await cur.fetchone()
            settings_count = int(row_cnt["cnt"]) if row_cnt else 0

        if str(self.db_path) != ":memory:":
            await self._restore_from_auto_mirror_if_fresh(db_was_fresh=(settings_count == 0))

        defaults = {
            "access_mode": default_access_mode,
            "max_concurrent_jobs": str(default_concurrent_jobs),
            "max_threads": str(default_max_threads),
            "large_file_uploader": default_uploader,
            "error_alerts": "1",
        }
        for key, value in defaults.items():
            await self._conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?);",
                (key, value),
            )
        await self._conn.commit()
        try:
            await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except Exception as exc:
            logger.warning("No se pudo ejecutar wal_checkpoint al iniciar BD: %s", exc)
        if str(self.db_path) != ":memory:":
            try:
                await asyncio.to_thread(_snapshot_sqlite_backup, Path(self.db_path))
            except Exception as exc:
                logger.warning("No se pudo crear snapshot .bak al iniciar BD: %s", exc)
            await self.save_auto_mirror()

    async def checkpoint(self, backup: bool = True) -> None:
        if self._conn is not None:
            try:
                await self._conn.commit()
            except Exception as exc:
                logger.warning("No se pudo confirmar transacción en checkpoint(): %s", exc)
            try:
                await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception as exc:
                logger.warning("No se pudo ejecutar wal_checkpoint en checkpoint(): %s", exc)
            if backup and str(self.db_path) != ":memory:":
                await self.save_auto_mirror()
        if backup and str(self.db_path) != ":memory:":
            try:
                await asyncio.to_thread(_snapshot_sqlite_backup, Path(self.db_path))
            except Exception as exc:
                logger.warning("No se pudo crear snapshot .bak en checkpoint(): %s", exc)

    async def _build_safe_auto_mirror_payload(self) -> dict[str, Any]:
        all_settings = await self.get_all_settings()
        safe_settings: dict[str, str] = {}
        omitted = 0
        for k, v in sorted(all_settings.items()):
            if is_sensitive_setting_key(k):
                omitted += 1
                continue
            if not is_safe_backup_setting_key(k):
                continue
            sval = str(v)
            if k in {"futbol_domain", "public_download_base_url"} and sval:
                sval = _strip_url_creds_and_query(sval)
            safe_settings[k] = sval

        users = await self.list_users()
        watched = await self.list_watched_channels()
        favs = await self.list_futbol_favorites()
        return {
            "schema_version": 1,
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "omitted_sensitive_keys_count": omitted,
            "settings": safe_settings,
            "users": [
                {
                    "user_id": int(u.user_id),
                    "username": str(u.username or ""),
                    "added_by": int(u.added_by),
                    "added_at": int(u.added_at),
                    "custom_thumb_file_id": str(u.custom_thumb_file_id or ""),
                    "send_as_document": bool(u.send_as_document),
                    "auto_mode": bool(u.auto_mode),
                    "default_options_json": str(u.default_options_json or ""),
                    "watermark_text": str(u.watermark_text or ""),
                    "watermark_pos": str(u.watermark_pos or "br"),
                    "output_channel_id": u.output_channel_id,
                    "output_channel_title": str(u.output_channel_title or ""),
                }
                for u in users
            ],
            "watched_channels": [
                {
                    "user_id": int(w.user_id),
                    "chat_id": int(w.chat_id),
                    "channel_url": _strip_url_creds_and_query(w.channel_url),
                    "channel_name": str(w.channel_name or ""),
                    "post_action": str(w.post_action or "raw"),
                    "max_height": w.max_height,
                    "enabled": bool(w.enabled),
                    "watch_kind": str(w.watch_kind or "live"),
                    "last_episode_num": int(w.last_episode_num or 0),
                    "audio_lang": str(w.audio_lang or ""),
                }
                for w in watched
                if _strip_url_creds_and_query(w.channel_url)
            ],
            "futbol_favorites": [
                {
                    "user_id": int(f.user_id),
                    "chat_id": int(f.chat_id),
                    "keyword": str(f.keyword or ""),
                    "keyword_norm": str(f.keyword_norm or ""),
                    "lead_minutes": int(f.lead_minutes),
                    "action": str(f.action or "alert"),
                    "target_height": f.target_height,
                    "enabled": bool(f.enabled),
                }
                for f in favs
            ],
        }

    async def save_auto_mirror(self) -> None:
        if self._suppress_auto_mirror or self._conn is None:
            return
        targets = auto_mirror_paths(Path(self.db_path))
        if not targets:
            return
        try:
            payload = await self._build_safe_auto_mirror_payload()
            txt = json.dumps(payload, ensure_ascii=False, indent=2)
            await asyncio.to_thread(_write_json_files_atomic, targets, txt)
        except Exception as exc:
            logger.warning("No se pudo actualizar espejo automático de ajustes: %s", exc)

    async def _restore_from_auto_mirror_if_fresh(self, *, db_was_fresh: bool = True) -> None:
        targets = [p for p in auto_mirror_paths(Path(self.db_path)) if p.is_file()]
        if not targets:
            return
        targets.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
        raw_obj: dict[str, Any] | None = None
        src_used: Path | None = None
        for cand in targets:
            try:
                if cand.stat().st_size > 5 * 1024 * 1024:
                    continue
                parsed = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and int(parsed.get("schema_version") or 0) == 1:
                    raw_obj = parsed
                    src_used = cand
                    break
            except Exception as exc:
                logger.warning("No se pudo leer espejo JSON %s: %s", cand, exc)

        if not raw_obj or src_used is None:
            return

        self._suppress_auto_mirror = True
        restored_settings = 0
        restored_users = 0
        restored_channels = 0
        try:
            raw_settings = raw_obj.get("settings")
            if isinstance(raw_settings, dict):
                for raw_k, raw_v in raw_settings.items():
                    key = str(raw_k or "").strip()
                    if not is_safe_backup_setting_key(key):
                        continue
                    sval = str(raw_v if raw_v is not None else "").strip()
                    if not sval:
                        continue
                    if key in {"futbol_domain", "public_download_base_url"}:
                        sval = _strip_url_creds_and_query(sval)
                        if not sval:
                            continue
                    cur = await self.conn.execute(
                        "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?);",
                        (key, sval),
                    )
                    if (cur.rowcount or 0) > 0:
                        restored_settings += 1

            raw_users = raw_obj.get("users")
            if isinstance(raw_users, list):
                for item in raw_users[:500]:
                    if not isinstance(item, dict):
                        continue
                    try:
                        uid = int(item.get("user_id") or 0)
                    except (TypeError, ValueError):
                        continue
                    if uid == 0:
                        continue
                    out_cid_raw = item.get("output_channel_id")
                    out_cid: int | None = None
                    if out_cid_raw is not None and str(out_cid_raw).strip() != "":
                        try:
                            out_cid = int(out_cid_raw)
                        except (TypeError, ValueError):
                            out_cid = None
                    def_opts_raw = str(item.get("default_options_json") or "").strip()
                    safe_def_opts = ""
                    if def_opts_raw:
                        try:
                            parsed_opts = json.loads(def_opts_raw)
                            if isinstance(parsed_opts, dict):
                                safe_opts_dict = {
                                    ok: ov
                                    for ok, ov in parsed_opts.items()
                                    if not is_sensitive_setting_key(str(ok))
                                }
                                safe_def_opts = json.dumps(safe_opts_dict, ensure_ascii=False)
                        except (TypeError, ValueError):
                            logger.warning("default_options_json inválido en espejo para usuario %s", uid)
                    thumb_fid = str(item.get("custom_thumb_file_id") or "").strip()[:256]
                    wm_text = str(item.get("watermark_text") or "").strip()[:64]
                    wm_pos = str(item.get("watermark_pos") or "br").strip()
                    if wm_pos not in {"tl", "tr", "bl", "br"}:
                        wm_pos = "br"
                    out_title = str(item.get("output_channel_title") or "").strip()[:120]
                    inserted = await self.insert_user_if_missing(
                        uid,
                        username=str(item.get("username") or ""),
                        added_by=int(item.get("added_by") or 0),
                        added_at=int(item.get("added_at") or 0),
                        custom_thumb_file_id=thumb_fid or None,
                        send_as_document=bool(item.get("send_as_document", False)),
                        auto_mode=bool(item.get("auto_mode", False)),
                        default_options_json=safe_def_opts or None,
                        watermark_text=wm_text,
                        watermark_pos=wm_pos,
                        output_channel_id=out_cid,
                        output_channel_title=out_title,
                    )
                    if inserted:
                        restored_users += 1
                    else:
                        # Fusión segura: no pisar valores recientes; solo rellenar campos vacíos/NULL
                        # (y si la BD estaba recién creada, recuperar también flags del dueño recién sembrado).
                        async with self.conn.execute(
                            """
                            SELECT custom_thumb_file_id, send_as_document, auto_mode,
                                   default_options_json, watermark_text, watermark_pos,
                                   output_channel_id, output_channel_title
                            FROM users WHERE user_id = ?;
                            """,
                            (uid,),
                        ) as cur_u:
                            row_u = await cur_u.fetchone()
                        if row_u is not None:
                            updates: list[str] = []
                            params: list[Any] = []
                            if safe_def_opts and not str(row_u["default_options_json"] or "").strip():
                                updates.append("default_options_json = ?")
                                params.append(safe_def_opts)
                            if thumb_fid and not str(row_u["custom_thumb_file_id"] or "").strip():
                                updates.append("custom_thumb_file_id = ?")
                                params.append(thumb_fid)
                            if wm_text and not str(row_u["watermark_text"] or "").strip():
                                updates.append("watermark_text = ?")
                                params.append(wm_text)
                                updates.append("watermark_pos = ?")
                                params.append(wm_pos)
                            elif db_was_fresh and wm_pos != "br" and str(row_u["watermark_pos"] or "br") == "br":
                                updates.append("watermark_pos = ?")
                                params.append(wm_pos)
                            if out_cid is not None and row_u["output_channel_id"] is None:
                                updates.append("output_channel_id = ?")
                                params.append(out_cid)
                                updates.append("output_channel_title = ?")
                                params.append(out_title)
                            if db_was_fresh:
                                if bool(item.get("send_as_document", False)) and not bool(row_u["send_as_document"]):
                                    updates.append("send_as_document = 1")
                                if bool(item.get("auto_mode", False)) and not bool(row_u["auto_mode"]):
                                    updates.append("auto_mode = 1")
                            if updates:
                                params.append(uid)
                                await self.conn.execute(
                                    f"UPDATE users SET {', '.join(updates)} WHERE user_id = ?;",
                                    tuple(params),
                                )
                                restored_users += 1

            raw_channels = raw_obj.get("watched_channels")
            if isinstance(raw_channels, list):
                existing_ch = await self.list_watched_channels()
                seen_ch = {
                    (int(w.user_id), _strip_url_creds_and_query(w.channel_url))
                    for w in existing_ch
                }
                for item in raw_channels[:500]:
                    if not isinstance(item, dict):
                        continue
                    try:
                        uid = int(item.get("user_id") or 0)
                        cid = int(item.get("chat_id") or uid)
                    except (TypeError, ValueError):
                        continue
                    safe_url = _strip_url_creds_and_query(str(item.get("channel_url") or ""))
                    if uid == 0 or not safe_url or (uid, safe_url) in seen_ch:
                        continue
                    max_h_raw = item.get("max_height")
                    max_h = int(max_h_raw) if isinstance(max_h_raw, int) and max_h_raw > 0 else None
                    rec = await self.add_watched_channel(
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
                        await self.toggle_watched_channel(rec.id)
                    seen_ch.add((uid, safe_url))
                    restored_channels += 1

            raw_favs = raw_obj.get("futbol_favorites")
            if isinstance(raw_favs, list):
                existing_favs = await self.list_futbol_favorites()
                seen_favs = {(int(f.user_id), str(f.keyword_norm or "").strip().lower()) for f in existing_favs}
                for item in raw_favs[:500]:
                    if not isinstance(item, dict):
                        continue
                    kw = str(item.get("keyword") or "").strip()[:60]
                    kw_norm = str(item.get("keyword_norm") or kw).strip().lower()[:60]
                    try:
                        uid = int(item.get("user_id") or 0)
                        cid = int(item.get("chat_id") or uid)
                    except (TypeError, ValueError):
                        continue
                    if uid == 0 or not kw or not kw_norm or (uid, kw_norm) in seen_favs:
                        continue
                    th_raw = item.get("target_height")
                    th = int(th_raw) if isinstance(th_raw, int) and th_raw > 0 else None
                    fav = await self.add_futbol_favorite(
                        user_id=uid,
                        chat_id=cid,
                        keyword=kw,
                        keyword_norm=kw_norm,
                        lead_minutes=int(item.get("lead_minutes") or 10),
                        action=str(item.get("action") or "alert"),
                        target_height=th,
                    )
                    if item.get("enabled") is False:
                        await self.toggle_futbol_favorite(fav.id, user_id=uid)
                    seen_favs.add((uid, kw_norm))

            await self._conn.commit()
            if restored_settings or restored_users or restored_channels:
                self.auto_mirror_restored_note = (
                    f"Ajustes restaurados automáticamente desde {src_used.name} "
                    f"({restored_settings} ajustes, {restored_users} usuarios, {restored_channels} canales)."
                )
                logger.info(self.auto_mirror_restored_note)
        except Exception as exc:
            logger.warning("Fallo restaurando espejo automático %s: %s", src_used, exc)
        finally:
            self._suppress_auto_mirror = False

    async def _migrate_users_table(self) -> None:
        async with self.conn.execute("PRAGMA table_info(users);") as cursor:
            existing = {str(r["name"]) for r in await cursor.fetchall()}

        migrations = {
            "auto_mode": "ALTER TABLE users ADD COLUMN auto_mode INTEGER NOT NULL DEFAULT 0;",
            "default_options_json": "ALTER TABLE users ADD COLUMN default_options_json TEXT;",
            "watermark_text": "ALTER TABLE users ADD COLUMN watermark_text TEXT NOT NULL DEFAULT '';",
            "watermark_pos": "ALTER TABLE users ADD COLUMN watermark_pos TEXT NOT NULL DEFAULT 'br';",
            "output_channel_id": "ALTER TABLE users ADD COLUMN output_channel_id INTEGER;",
            "output_channel_title": "ALTER TABLE users ADD COLUMN output_channel_title TEXT NOT NULL DEFAULT '';",
            "futbol_rtmp_url": "ALTER TABLE users ADD COLUMN futbol_rtmp_url TEXT NOT NULL DEFAULT '';",
            "futbol_rtmp_key": "ALTER TABLE users ADD COLUMN futbol_rtmp_key TEXT NOT NULL DEFAULT '';",
        }
        for col, sql in migrations.items():
            if col not in existing:
                await self._conn.execute(sql)

    async def _migrate_watched_channels_table(self) -> None:
        async with self.conn.execute("PRAGMA table_info(watched_channels);") as cursor:
            existing = {str(r["name"]) for r in await cursor.fetchall()}

        migrations = {
            "watch_kind": "ALTER TABLE watched_channels ADD COLUMN watch_kind TEXT NOT NULL DEFAULT 'live';",
            "last_episode_num": "ALTER TABLE watched_channels ADD COLUMN last_episode_num INTEGER NOT NULL DEFAULT 0;",
            "audio_lang": "ALTER TABLE watched_channels ADD COLUMN audio_lang TEXT NOT NULL DEFAULT '';",
        }
        for col, sql in migrations.items():
            if col not in existing:
                await self._conn.execute(sql)

    async def _migrate_processed_history_table(self) -> None:
        async with self.conn.execute("PRAGMA table_info(processed_history);") as cursor:
            existing = {str(r["name"]) for r in await cursor.fetchall()}

        migrations = {
            "category": "ALTER TABLE processed_history ADD COLUMN category TEXT NOT NULL DEFAULT '';",
            "dest_kind": "ALTER TABLE processed_history ADD COLUMN dest_kind TEXT NOT NULL DEFAULT '';",
            "source_site": "ALTER TABLE processed_history ADD COLUMN source_site TEXT NOT NULL DEFAULT '';",
            "delivery_url": "ALTER TABLE processed_history ADD COLUMN delivery_url TEXT NOT NULL DEFAULT '';",
        }
        for col, sql in migrations.items():
            if col not in existing:
                await self._conn.execute(sql)
        await self._conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_processed_history_category
                ON processed_history(category, created_at DESC);
            """
        )

    async def close(self) -> None:
        if self._conn is not None:
            if str(self.db_path) != ":memory:":
                await self.save_auto_mirror()
            try:
                await self._conn.commit()
            except Exception as exc:
                logger.warning("No se pudo confirmar transacción al cerrar BD: %s", exc)
            try:
                await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception as exc:
                logger.warning("No se pudo ejecutar wal_checkpoint al cerrar BD: %s", exc)
            try:
                await self._conn.close()
            except Exception as exc:
                logger.warning("No se pudo cerrar conexión SQLite limpiamente: %s", exc)
            self._conn = None
        if str(self.db_path) != ":memory:" and Path(self.db_path).is_file():
            try:
                await asyncio.to_thread(_snapshot_sqlite_backup, Path(self.db_path))
            except Exception as exc:
                logger.warning("No se pudo crear snapshot .bak al cerrar BD: %s", exc)

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("La base de datos SQLite no está inicializada.")
        return self._conn

    async def get_setting(self, key: str, default: str = "") -> str:
        async with self.conn.execute(
            "SELECT value FROM settings WHERE key = ?;", (key,)
        ) as cursor:
            row = await cursor.fetchone()
            return str(row["value"]) if row else default

    async def set_setting(self, key: str, value: Any) -> None:
        await self.conn.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value;
            """,
            (key, str(value)),
        )
        await self._conn.commit()
        if is_safe_backup_setting_key(key):
            await self.save_auto_mirror()

    async def get_all_settings(self) -> dict[str, str]:
        async with self.conn.execute("SELECT key, value FROM settings;") as cursor:
            rows = await cursor.fetchall()
            return {str(r["key"]): str(r["value"]) for r in rows}

    async def is_authorized(self, user_id: int, owner_id: int) -> bool:
        if user_id == owner_id:
            return True
        access_mode = await self.get_setting("access_mode", "private")
        if access_mode == "public":
            return True
        async with self.conn.execute(
            "SELECT 1 FROM users WHERE user_id = ?;", (user_id,)
        ) as cursor:
            return (await cursor.fetchone()) is not None

    async def add_user(
        self, user_id: int, added_by: int, username: str = ""
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO users (user_id, username, added_by, added_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = CASE WHEN excluded.username != '' THEN excluded.username ELSE users.username END;
            """,
            (user_id, username.lstrip("@"), added_by, int(time.time())),
        )
        await self._conn.commit()
        await self.save_auto_mirror()

    async def remove_user(self, user_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM users WHERE user_id = ?;", (user_id,)
        )
        await self._conn.commit()
        if cursor.rowcount > 0:
            await self.save_auto_mirror()
            return True
        return False

    async def list_users(self) -> list[UserRecord]:
        async with self.conn.execute(
            """
            SELECT user_id, username, added_by, added_at,
                   custom_thumb_file_id, send_as_document,
                   auto_mode, default_options_json, watermark_text, watermark_pos,
                   output_channel_id, output_channel_title,
                   futbol_rtmp_url, futbol_rtmp_key
            FROM users
            ORDER BY added_at ASC;
            """
        ) as cursor:
            rows = await cursor.fetchall()
            return [
                UserRecord(
                    user_id=int(r["user_id"]),
                    username=str(r["username"] or ""),
                    added_by=int(r["added_by"]),
                    added_at=int(r["added_at"]),
                    custom_thumb_file_id=r["custom_thumb_file_id"],
                    send_as_document=bool(r["send_as_document"]),
                    auto_mode=bool(r["auto_mode"]),
                    default_options_json=r["default_options_json"],
                    watermark_text=str(r["watermark_text"] or ""),
                    watermark_pos=str(r["watermark_pos"] or "br"),
                    output_channel_id=int(r["output_channel_id"]) if r["output_channel_id"] is not None else None,
                    output_channel_title=str(r["output_channel_title"] or ""),
                    futbol_rtmp_url=str(r["futbol_rtmp_url"] or ""),
                    futbol_rtmp_key=str(r["futbol_rtmp_key"] or ""),
                )
                for r in rows
            ]

    async def get_user(self, user_id: int) -> UserRecord | None:
        async with self.conn.execute(
            """
            SELECT user_id, username, added_by, added_at,
                   custom_thumb_file_id, send_as_document,
                   auto_mode, default_options_json, watermark_text, watermark_pos,
                   output_channel_id, output_channel_title,
                   futbol_rtmp_url, futbol_rtmp_key
            FROM users WHERE user_id = ?;
            """,
            (user_id,),
        ) as cursor:
            r = await cursor.fetchone()
            if not r:
                return None
            return UserRecord(
                user_id=int(r["user_id"]),
                username=str(r["username"] or ""),
                added_by=int(r["added_by"]),
                added_at=int(r["added_at"]),
                custom_thumb_file_id=r["custom_thumb_file_id"],
                send_as_document=bool(r["send_as_document"]),
                auto_mode=bool(r["auto_mode"]),
                default_options_json=r["default_options_json"],
                watermark_text=str(r["watermark_text"] or ""),
                watermark_pos=str(r["watermark_pos"] or "br"),
                output_channel_id=int(r["output_channel_id"]) if r["output_channel_id"] is not None else None,
                output_channel_title=str(r["output_channel_title"] or ""),
                futbol_rtmp_url=str(r["futbol_rtmp_url"] or ""),
                futbol_rtmp_key=str(r["futbol_rtmp_key"] or ""),
            )

    async def ensure_user_profile(self, user_id: int, username: str = "") -> None:
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, username, added_by, added_at)
            VALUES (?, ?, 0, ?);
            """,
            (user_id, username.lstrip("@"), int(time.time())),
        )
        if username:
            await self.conn.execute(
                "UPDATE users SET username = ? WHERE user_id = ?;",
                (username.lstrip("@"), user_id),
            )
        await self._conn.commit()

    async def set_custom_thumb(self, user_id: int, file_id: str | None) -> None:
        await self.ensure_user_profile(user_id)
        await self.conn.execute(
            "UPDATE users SET custom_thumb_file_id = ? WHERE user_id = ?;",
            (file_id, user_id),
        )
        await self._conn.commit()
        await self.save_auto_mirror()

    async def get_custom_thumb(self, user_id: int) -> str | None:
        async with self.conn.execute(
            "SELECT custom_thumb_file_id FROM users WHERE user_id = ?;", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return str(row["custom_thumb_file_id"]) if row and row["custom_thumb_file_id"] else None

    async def set_send_as_document(self, user_id: int, send_as_doc: bool) -> None:
        await self.ensure_user_profile(user_id)
        await self.conn.execute(
            "UPDATE users SET send_as_document = ? WHERE user_id = ?;",
            (1 if send_as_doc else 0, user_id),
        )
        await self._conn.commit()
        await self.save_auto_mirror()

    async def get_send_as_document(self, user_id: int) -> bool:
        async with self.conn.execute(
            "SELECT send_as_document FROM users WHERE user_id = ?;", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return bool(row["send_as_document"]) if row else False

    async def set_auto_mode(self, user_id: int, enabled: bool) -> None:
        await self.ensure_user_profile(user_id)
        await self.conn.execute(
            "UPDATE users SET auto_mode = ? WHERE user_id = ?;",
            (1 if enabled else 0, user_id),
        )
        await self._conn.commit()
        await self.save_auto_mirror()

    async def save_default_options(self, user_id: int, options_dict: dict[str, Any]) -> None:
        await self.ensure_user_profile(user_id)
        payload = json.dumps(options_dict, ensure_ascii=False)
        await self.conn.execute(
            "UPDATE users SET default_options_json = ? WHERE user_id = ?;",
            (payload, user_id),
        )
        await self._conn.commit()
        await self.save_auto_mirror()

    async def get_default_options(self, user_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT default_options_json FROM users WHERE user_id = ?;", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if not row or not row["default_options_json"]:
                return None
            try:
                data = json.loads(str(row["default_options_json"]))
                return data if isinstance(data, dict) else None
            except json.JSONDecodeError:
                return None

    async def set_watermark(
        self, user_id: int, text: str, pos: str | None = None
    ) -> None:
        await self.ensure_user_profile(user_id)
        if pos is not None and pos in {"tl", "tr", "bl", "br"}:
            await self.conn.execute(
                "UPDATE users SET watermark_text = ?, watermark_pos = ? WHERE user_id = ?;",
                (text.strip()[:48], pos, user_id),
            )
        else:
            await self.conn.execute(
                "UPDATE users SET watermark_text = ? WHERE user_id = ?;",
                (text.strip()[:48], user_id),
            )
        await self._conn.commit()
        await self.save_auto_mirror()

    async def set_output_channel(
        self,
        user_id: int,
        channel_id: int | None,
        channel_title: str = "",
    ) -> None:
        await self.ensure_user_profile(user_id)
        if channel_id is None or channel_id == 0:
            # 0 indica desactivación explícita (/canal off) para no volver al grupo predeterminado
            await self.conn.execute(
                "UPDATE users SET output_channel_id = 0, output_channel_title = '' WHERE user_id = ?;",
                (user_id,),
            )
        else:
            await self.conn.execute(
                "UPDATE users SET output_channel_id = ?, output_channel_title = ? WHERE user_id = ?;",
                (int(channel_id), channel_title.strip()[:80], user_id),
            )
        await self._conn.commit()
        await self.save_auto_mirror()

    async def get_output_channel(self, user_id: int) -> tuple[int | None, str]:
        async with self.conn.execute(
            "SELECT output_channel_id, output_channel_title FROM users WHERE user_id = ?;",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()
            if not row or row["output_channel_id"] is None or int(row["output_channel_id"]) == 0:
                return None, ""
            return int(row["output_channel_id"]), str(row["output_channel_title"] or "")

    async def get_effective_output_channel(
        self,
        user_id: int,
        default_channel_id: int = 0,
    ) -> tuple[int | None, str]:
        """Devuelve el canal del usuario, o el destino global si nunca ejecutó /canal."""
        async with self.conn.execute(
            "SELECT output_channel_id, output_channel_title FROM users WHERE user_id = ?;",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()
            if row and row["output_channel_id"] is not None:
                cid = int(row["output_channel_id"])
                if cid == 0:
                    return None, ""
                return cid, str(row["output_channel_title"] or "")
        if default_channel_id and int(default_channel_id) != 0:
            def_cid = int(default_channel_id)
            return def_cid, f"Grupo {def_cid}"
        return None, ""

    async def set_user_futbol_rtmp(self, user_id: int, rtmp_url: str, stream_key: str) -> None:
        await self.ensure_user_profile(user_id)
        await self.conn.execute(
            "UPDATE users SET futbol_rtmp_url = ?, futbol_rtmp_key = ? WHERE user_id = ?;",
            (rtmp_url.strip(), stream_key.strip(), user_id),
        )
        await self._conn.commit()

    async def clear_user_futbol_rtmp(self, user_id: int) -> None:
        await self.ensure_user_profile(user_id)
        await self.conn.execute(
            "UPDATE users SET futbol_rtmp_url = '', futbol_rtmp_key = '' WHERE user_id = ?;",
            (user_id,),
        )
        await self._conn.commit()

    async def get_user_futbol_rtmp(self, user_id: int) -> tuple[str, str]:
        async with self.conn.execute(
            "SELECT futbol_rtmp_url, futbol_rtmp_key FROM users WHERE user_id = ?;",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                return "", ""
            return str(row["futbol_rtmp_url"] or "").strip(), str(row["futbol_rtmp_key"] or "").strip()

    async def record_job_completion(
        self,
        input_bytes: int,
        output_bytes: int,
        delivered_via_link: bool = False,
    ) -> None:
        saved = max(0, input_bytes - output_bytes)
        await self.conn.execute(
            """
            UPDATE stats
            SET total_jobs = total_jobs + 1,
                total_link_deliveries = total_link_deliveries + ?,
                total_input_bytes = total_input_bytes + ?,
                total_output_bytes = total_output_bytes + ?,
                total_saved_bytes = total_saved_bytes + ?
            WHERE id = 1;
            """,
            (1 if delivered_via_link else 0, input_bytes, output_bytes, saved),
        )
        await self._conn.commit()

    async def get_stats(self) -> StatsRecord:
        async with self.conn.execute(
            """
            SELECT total_jobs, total_link_deliveries,
                   total_input_bytes, total_output_bytes, total_saved_bytes
            FROM stats WHERE id = 1;
            """
        ) as cursor:
            r = await cursor.fetchone()
            if not r:
                return StatsRecord(0, 0, 0, 0, 0)
            return StatsRecord(
                total_jobs=int(r["total_jobs"]),
                total_link_deliveries=int(r["total_link_deliveries"]),
                total_input_bytes=int(r["total_input_bytes"]),
                total_output_bytes=int(r["total_output_bytes"]),
                total_saved_bytes=int(r["total_saved_bytes"]),
            )

    async def record_job_metrics(
        self,
        job_id: str,
        filename: str,
        codec: str,
        resolution: str,
        input_bytes: int,
        output_bytes: int,
        duration_sec: float,
        elapsed_sec: float,
        peak_ram_bytes: int,
        avg_ram_bytes: int,
        peak_cpu_pct: float,
        avg_cpu_pct: float,
        peak_disk_bytes: int,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO job_metrics (
                job_id, filename, codec, resolution,
                input_bytes, output_bytes, duration_sec, elapsed_sec,
                peak_ram_bytes, avg_ram_bytes, peak_cpu_pct, avg_cpu_pct,
                peak_disk_bytes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                job_id,
                filename[:120],
                codec[:32],
                resolution[:24],
                int(input_bytes),
                int(output_bytes),
                float(duration_sec),
                float(elapsed_sec),
                int(peak_ram_bytes),
                int(avg_ram_bytes),
                float(peak_cpu_pct),
                float(avg_cpu_pct),
                int(peak_disk_bytes),
                int(time.time()),
            ),
        )
        await self.conn.execute(
            """
            DELETE FROM job_metrics
            WHERE id NOT IN (SELECT id FROM job_metrics ORDER BY id DESC LIMIT 200);
            """
        )
        await self._conn.commit()

    async def get_resource_report(self, limit: int = 6) -> ResourceReport:
        async with self.conn.execute(
            """
            SELECT
                COUNT(*) AS cnt,
                COALESCE(MAX(peak_ram_bytes), 0) AS max_ram,
                COALESCE(AVG(peak_ram_bytes), 0) AS avg_ram,
                COALESCE(MAX(peak_cpu_pct), 0) AS max_cpu,
                COALESCE(AVG(avg_cpu_pct), 0) AS avg_cpu,
                COALESCE(MAX(peak_disk_bytes), 0) AS max_disk,
                COALESCE(AVG(peak_disk_bytes), 0) AS avg_disk
            FROM job_metrics;
            """
        ) as cursor:
            agg = await cursor.fetchone()

        total_measured = int(agg["cnt"]) if agg else 0
        recent: list[JobMetricRecord] = []
        if total_measured > 0:
            async with self.conn.execute(
                """
                SELECT job_id, filename, codec, resolution,
                       input_bytes, output_bytes, duration_sec, elapsed_sec,
                       peak_ram_bytes, avg_ram_bytes, peak_cpu_pct, avg_cpu_pct,
                       peak_disk_bytes, created_at
                FROM job_metrics
                ORDER BY id DESC
                LIMIT ?;
                """,
                (max(1, min(20, limit)),),
            ) as cursor:
                rows = await cursor.fetchall()
                recent = [
                    JobMetricRecord(
                        job_id=str(r["job_id"]),
                        filename=str(r["filename"]),
                        codec=str(r["codec"]),
                        resolution=str(r["resolution"]),
                        input_bytes=int(r["input_bytes"]),
                        output_bytes=int(r["output_bytes"]),
                        duration_sec=float(r["duration_sec"]),
                        elapsed_sec=float(r["elapsed_sec"]),
                        peak_ram_bytes=int(r["peak_ram_bytes"]),
                        avg_ram_bytes=int(r["avg_ram_bytes"]),
                        peak_cpu_pct=float(r["peak_cpu_pct"]),
                        avg_cpu_pct=float(r["avg_cpu_pct"]),
                        peak_disk_bytes=int(r["peak_disk_bytes"]),
                        created_at=int(r["created_at"]),
                    )
                    for r in rows
                ]

        return ResourceReport(
            total_measured=total_measured,
            max_ram_bytes=int(agg["max_ram"]) if agg else 0,
            avg_ram_bytes=int(agg["avg_ram"]) if agg else 0,
            max_cpu_pct=float(agg["max_cpu"]) if agg else 0.0,
            avg_cpu_pct=float(agg["avg_cpu"]) if agg else 0.0,
            max_disk_bytes=int(agg["max_disk"]) if agg else 0,
            avg_disk_bytes=int(agg["avg_disk"]) if agg else 0,
            recent=recent,
        )

    async def clear_job_metrics(self) -> int:
        cursor = await self.conn.execute("DELETE FROM job_metrics;")
        await self.conn.commit()
        return cursor.rowcount

    @staticmethod
    def _row_to_channel(r: aiosqlite.Row) -> WatchedChannelRecord:
        keys = set(r.keys()) if hasattr(r, "keys") else set()
        return WatchedChannelRecord(
            id=int(r["id"]),
            user_id=int(r["user_id"]),
            chat_id=int(r["chat_id"]),
            channel_url=str(r["channel_url"]),
            channel_name=str(r["channel_name"] or ""),
            post_action=str(r["post_action"] or "raw"),
            max_height=int(r["max_height"]) if r["max_height"] is not None else None,
            enabled=bool(r["enabled"]),
            last_live_id=str(r["last_live_id"] or ""),
            last_checked_at=int(r["last_checked_at"] or 0),
            created_at=int(r["created_at"]),
            watch_kind=str(r["watch_kind"] or "live") if "watch_kind" in keys else "live",
            last_episode_num=int(r["last_episode_num"] or 0) if "last_episode_num" in keys else 0,
            audio_lang=str(r["audio_lang"] or "") if "audio_lang" in keys else "",
        )

    async def add_watched_channel(
        self,
        user_id: int,
        chat_id: int,
        channel_url: str,
        channel_name: str = "",
        post_action: str = "raw",
        max_height: int | None = None,
        *,
        watch_kind: str = "live",
        last_episode_num: int = 0,
        last_live_id: str = "",
        audio_lang: str = "",
    ) -> WatchedChannelRecord:
        clean_url = channel_url.strip()
        clean_action = "compress" if post_action == "compress" else "raw"
        clean_kind = "series" if watch_kind == "series" else "live"
        now = int(time.time())
        await self.conn.execute(
            """
            INSERT INTO watched_channels (
                user_id, chat_id, channel_url, channel_name,
                post_action, max_height, enabled, last_live_id, created_at,
                watch_kind, last_episode_num, audio_lang
            ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, channel_url) DO UPDATE SET
                chat_id = excluded.chat_id,
                channel_name = CASE WHEN excluded.channel_name != '' THEN excluded.channel_name ELSE watched_channels.channel_name END,
                post_action = excluded.post_action,
                max_height = excluded.max_height,
                watch_kind = excluded.watch_kind,
                last_live_id = CASE WHEN excluded.last_live_id != '' THEN excluded.last_live_id ELSE watched_channels.last_live_id END,
                last_episode_num = CASE WHEN excluded.last_episode_num > watched_channels.last_episode_num THEN excluded.last_episode_num ELSE watched_channels.last_episode_num END,
                audio_lang = CASE WHEN excluded.audio_lang != '' THEN excluded.audio_lang ELSE watched_channels.audio_lang END,
                enabled = 1;
            """,
            (
                user_id,
                chat_id,
                clean_url,
                channel_name.strip()[:80],
                clean_action,
                max_height,
                last_live_id.strip()[:120],
                now,
                clean_kind,
                max(0, int(last_episode_num)),
                audio_lang.strip()[:16],
            ),
        )
        await self._conn.commit()
        await self.save_auto_mirror()
        async with self.conn.execute(
            "SELECT * FROM watched_channels WHERE user_id = ? AND channel_url = ?;",
            (user_id, clean_url),
        ) as cursor:
            row = await cursor.fetchone()
            assert row is not None
            return self._row_to_channel(row)

    async def list_watched_channels(
        self,
        user_id: int | None = None,
        only_enabled: bool = False,
        watch_kind: str | None = None,
    ) -> list[WatchedChannelRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if only_enabled:
            clauses.append("enabled = 1")
        if watch_kind in {"live", "series"}:
            clauses.append("watch_kind = ?")
            params.append(watch_kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self.conn.execute(
            f"SELECT * FROM watched_channels {where} ORDER BY id ASC;",
            params,
        ) as cursor:
            rows = await cursor.fetchall()
            return [self._row_to_channel(r) for r in rows]

    async def get_watched_channel(self, channel_id: int) -> WatchedChannelRecord | None:
        async with self.conn.execute(
            "SELECT * FROM watched_channels WHERE id = ?;", (channel_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return self._row_to_channel(row) if row else None

    async def toggle_watched_channel(self, channel_id: int) -> bool | None:
        rec = await self.get_watched_channel(channel_id)
        if rec is None:
            return None
        new_val = not rec.enabled
        await self.conn.execute(
            "UPDATE watched_channels SET enabled = ? WHERE id = ?;",
            (1 if new_val else 0, channel_id),
        )
        await self._conn.commit()
        return new_val

    async def toggle_watched_channel_action(self, channel_id: int) -> str | None:
        rec = await self.get_watched_channel(channel_id)
        if rec is None:
            return None
        new_action = "compress" if rec.post_action != "compress" else "raw"
        await self.conn.execute(
            "UPDATE watched_channels SET post_action = ? WHERE id = ?;",
            (new_action, channel_id),
        )
        await self._conn.commit()
        return new_action

    async def set_watched_channel_height(self, channel_id: int, max_height: int | None) -> None:
        await self.conn.execute(
            "UPDATE watched_channels SET max_height = ? WHERE id = ?;",
            (max_height, channel_id),
        )
        await self._conn.commit()

    async def update_channel_check_state(
        self,
        channel_id: int,
        last_live_id: str | None = None,
        channel_name: str | None = None,
        last_episode_num: int | None = None,
    ) -> None:
        now = int(time.time())
        sets = ["last_checked_at = ?"]
        params: list[Any] = [now]
        if last_live_id is not None:
            sets.append("last_live_id = ?")
            params.append(last_live_id.strip()[:120])
        if channel_name:
            sets.append("channel_name = ?")
            params.append(channel_name.strip()[:80])
        if last_episode_num is not None:
            sets.append("last_episode_num = ?")
            params.append(max(0, int(last_episode_num)))
        params.append(channel_id)
        await self.conn.execute(
            f"UPDATE watched_channels SET {', '.join(sets)} WHERE id = ?;",
            params,
        )
        await self._conn.commit()

    async def delete_watched_channel(self, channel_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM watched_channels WHERE id = ?;", (channel_id,)
        )
        await self._conn.commit()
        return cursor.rowcount > 0

    @staticmethod
    def _row_to_processed(r: aiosqlite.Row) -> ProcessedHistoryRecord:
        keys = set(r.keys()) if hasattr(r, "keys") else set()
        return ProcessedHistoryRecord(
            item_key=str(r["item_key"]),
            title=str(r["title"] or ""),
            source_url=str(r["source_url"] or ""),
            file_size=int(r["file_size"] or 0),
            action_kind=str(r["action_kind"] or ""),
            created_at=int(r["created_at"] or 0),
            category=str(r["category"] or "") if "category" in keys else "",
            dest_kind=str(r["dest_kind"] or "") if "dest_kind" in keys else "",
            source_site=str(r["source_site"] or "") if "source_site" in keys else "",
            delivery_url=str(r["delivery_url"] or "") if "delivery_url" in keys else "",
        )

    async def is_item_processed(self, item_key: str) -> ProcessedHistoryRecord | None:
        clean = (item_key or "").strip()
        if not clean:
            return None
        async with self.conn.execute(
            "SELECT * FROM processed_history WHERE item_key = ?;",
            (clean,),
        ) as cursor:
            r = await cursor.fetchone()
            return self._row_to_processed(r) if r else None

    async def record_processed_item(
        self,
        item_key: str,
        title: str = "",
        source_url: str = "",
        file_size: int = 0,
        action_kind: str = "",
        *,
        category: str = "",
        dest_kind: str = "",
        source_site: str = "",
        delivery_url: str = "",
    ) -> None:
        clean = (item_key or "").strip()
        if not clean:
            return
        now = int(time.time())
        await self.conn.execute(
            """
            INSERT INTO processed_history (
                item_key, title, source_url, file_size, action_kind, created_at,
                category, dest_kind, source_site, delivery_url
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_key) DO UPDATE SET
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE processed_history.title END,
                source_url = CASE WHEN excluded.source_url != '' THEN excluded.source_url ELSE processed_history.source_url END,
                file_size = CASE WHEN excluded.file_size > 0 THEN excluded.file_size ELSE processed_history.file_size END,
                action_kind = CASE WHEN excluded.action_kind != '' THEN excluded.action_kind ELSE processed_history.action_kind END,
                category = CASE WHEN excluded.category != '' THEN excluded.category ELSE processed_history.category END,
                dest_kind = CASE WHEN excluded.dest_kind != '' THEN excluded.dest_kind ELSE processed_history.dest_kind END,
                source_site = CASE WHEN excluded.source_site != '' THEN excluded.source_site ELSE processed_history.source_site END,
                delivery_url = CASE WHEN excluded.delivery_url != '' THEN excluded.delivery_url ELSE processed_history.delivery_url END,
                created_at = excluded.created_at;
            """,
            (
                clean[:320],
                title.strip()[:140],
                source_url.strip()[:512],
                int(file_size),
                action_kind[:40],
                now,
                category.strip().lower()[:24],
                dest_kind.strip().lower()[:24],
                source_site.strip().lower()[:32],
                delivery_url.strip()[:512],
            ),
        )
        await self.conn.execute(
            """
            DELETE FROM processed_history
            WHERE item_key NOT IN (
                SELECT item_key FROM processed_history ORDER BY created_at DESC LIMIT 2000
            );
            """
        )
        await self._conn.commit()

    async def get_catalog_items(
        self,
        *,
        category: str = "all",
        query: str = "",
        limit: int = 8,
        offset: int = 0,
    ) -> tuple[list[ProcessedHistoryRecord], int]:
        clauses: list[str] = []
        params: list[Any] = []
        cat_clean = (category or "all").strip().lower()
        if cat_clean == "video":
            clauses.append("category IN ('movie', 'series')")
        elif cat_clean and cat_clean != "all":
            clauses.append("category = ?")
            params.append(cat_clean)
        q_clean = " ".join((query or "").split()).strip()
        if q_clean:
            clauses.append("(title LIKE ? OR source_site LIKE ? OR source_url LIKE ?)")
            like_q = f"%{q_clean}%"
            params.extend([like_q, like_q, like_q])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        async with self.conn.execute(
            f"SELECT COUNT(*) AS cnt FROM processed_history {where};",
            params,
        ) as c_cur:
            c_row = await c_cur.fetchone()
        total = int(c_row["cnt"]) if c_row else 0

        cap = max(1, min(50, int(limit)))
        off = max(0, int(offset))
        async with self.conn.execute(
            f"SELECT * FROM processed_history {where} ORDER BY created_at DESC LIMIT ? OFFSET ?;",
            [*params, cap, off],
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_processed(r) for r in rows], total

    async def get_category_stats(self) -> dict[str, tuple[int, int]]:
        async with self.conn.execute(
            """
            SELECT COALESCE(NULLIF(category, ''), 'file') AS cat,
                   COUNT(*) AS cnt,
                   COALESCE(SUM(file_size), 0) AS total_bytes
            FROM processed_history
            GROUP BY cat;
            """
        ) as cursor:
            rows = await cursor.fetchall()
        return {str(r["cat"]): (int(r["cnt"]), int(r["total_bytes"])) for r in rows}

    async def get_recent_history(self, limit: int = 8) -> list[ProcessedHistoryRecord]:
        cap = max(1, min(30, int(limit)))
        async with self.conn.execute(
            "SELECT * FROM processed_history ORDER BY created_at DESC LIMIT ?;",
            (cap,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_processed(r) for r in rows]

    async def clear_processed_history(self) -> int:
        cursor = await self.conn.execute("DELETE FROM processed_history;")
        await self._conn.commit()
        return cursor.rowcount

    async def query_processed_history(
        self,
        *,
        filter_kind: str = "all",
        query: str = "",
        limit: int = 6,
        offset: int = 0,
    ) -> tuple[list[ProcessedHistoryRecord], int, int]:
        clauses: list[str] = []
        params: list[Any] = []
        fk = (filter_kind or "all").strip().lower()
        if fk == "compress":
            clauses.append("LOWER(action_kind) = 'compress'")
        elif fk == "leech":
            clauses.append("LOWER(action_kind) = 'leech'")
        elif fk == "video":
            clauses.append("LOWER(category) IN ('movie', 'series', 'anime')")
        elif fk == "other":
            clauses.append(
                "(LOWER(action_kind) NOT IN ('compress', 'leech') "
                "AND LOWER(category) NOT IN ('movie', 'series', 'anime'))"
            )

        q_clean = " ".join((query or "").split()).strip()
        if q_clean:
            clauses.append("(title LIKE ? OR source_site LIKE ? OR source_url LIKE ?)")
            like_q = f"%{q_clean}%"
            params.extend([like_q, like_q, like_q])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self.conn.execute(
            f"SELECT COUNT(*) AS cnt, COALESCE(SUM(file_size), 0) AS total_bytes FROM processed_history {where};",
            params,
        ) as c_cur:
            c_row = await c_cur.fetchone()
        total_cnt = int(c_row["cnt"]) if c_row else 0
        total_bytes = int(c_row["total_bytes"]) if c_row else 0

        cap = max(1, min(30, int(limit)))
        off = max(0, int(offset))
        async with self.conn.execute(
            f"SELECT * FROM processed_history {where} ORDER BY created_at DESC LIMIT ? OFFSET ?;",
            [*params, cap, off],
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_processed(r) for r in rows], total_cnt, total_bytes

    async def count_old_processed_history(self, older_than_days: int = 30) -> int:
        days = max(1, int(older_than_days))
        cutoff = int(time.time()) - days * 86400
        async with self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM processed_history WHERE created_at < ?;",
            (cutoff,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["cnt"]) if row else 0

    async def prune_processed_history(self, older_than_days: int = 30) -> int:
        days = max(1, int(older_than_days))
        cutoff = int(time.time()) - days * 86400
        cursor = await self.conn.execute(
            "DELETE FROM processed_history WHERE created_at < ?;",
            (cutoff,),
        )
        await self._conn.commit()
        return int(cursor.rowcount or 0)

    async def insert_user_if_missing(
        self,
        user_id: int,
        *,
        username: str = "",
        added_by: int = 0,
        added_at: int = 0,
        custom_thumb_file_id: str | None = None,
        send_as_document: bool = False,
        auto_mode: bool = False,
        default_options_json: str | None = None,
        watermark_text: str = "",
        watermark_pos: str = "br",
        output_channel_id: int | None = None,
        output_channel_title: str = "",
    ) -> bool:
        """Inserta usuario solo si no existe (fusión no destructiva para /restore)."""
        ts = int(added_at) if int(added_at or 0) > 0 else int(time.time())
        clean_pos = watermark_pos if watermark_pos in {"tl", "tr", "bl", "br"} else "br"
        cur = await self.conn.execute(
            """
            INSERT OR IGNORE INTO users (
                user_id, username, added_by, added_at,
                custom_thumb_file_id, send_as_document, auto_mode,
                default_options_json, watermark_text, watermark_pos,
                output_channel_id, output_channel_title
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                int(user_id),
                str(username or "").lstrip("@")[:64],
                int(added_by or 0),
                ts,
                str(custom_thumb_file_id)[:256] if custom_thumb_file_id else None,
                1 if send_as_document else 0,
                1 if auto_mode else 0,
                str(default_options_json) if default_options_json else None,
                str(watermark_text or "")[:64],
                clean_pos,
                int(output_channel_id) if output_channel_id is not None else None,
                str(output_channel_title or "")[:120],
            ),
        )
        await self._conn.commit()
        return (cur.rowcount or 0) > 0

    async def upsert_queued_job(
        self,
        job_id: str,
        payload: dict[str, Any],
        *,
        status: str = "pending",
    ) -> None:
        now = int(time.time())
        raw_json = json.dumps(payload, ensure_ascii=False)
        await self.conn.execute(
            """
            INSERT INTO queue_jobs (job_id, payload_json, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                payload_json = excluded.payload_json,
                status = excluded.status,
                updated_at = excluded.updated_at;
            """,
            (job_id, raw_json, status, now, now),
        )
        await self._conn.commit()

    async def mark_queued_job_status(self, job_id: str, status: str) -> None:
        await self.conn.execute(
            "UPDATE queue_jobs SET status = ?, updated_at = ? WHERE job_id = ?;",
            (status, int(time.time()), job_id),
        )
        await self._conn.commit()

    async def delete_queued_job(self, job_id: str) -> None:
        await self.conn.execute("DELETE FROM queue_jobs WHERE job_id = ?;", (job_id,))
        await self._conn.commit()

    async def list_queued_jobs(self) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT job_id, payload_json, status, created_at FROM queue_jobs ORDER BY created_at ASC;"
        ) as cursor:
            rows = await cursor.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                data = json.loads(str(r["payload_json"]))
                if isinstance(data, dict):
                    data.setdefault("job_id", str(r["job_id"]))
                    data["_db_status"] = str(r["status"] or "pending")
                    out.append(data)
            except json.JSONDecodeError:
                continue
        return out

    async def clear_queued_jobs(self) -> int:
        cursor = await self.conn.execute("DELETE FROM queue_jobs;")
        await self._conn.commit()
        return cursor.rowcount

    async def record_agent_incident(self, incident: dict[str, Any]) -> None:
        inc_id = str(incident.get("incident_id") or "").strip()[:64]
        if not inc_id:
            return
        ctx = incident.get("context")
        ctx_json = ctx if isinstance(ctx, str) else json.dumps(ctx or {}, ensure_ascii=False)
        exit_raw = incident.get("exit_code")
        exit_val = int(exit_raw) if isinstance(exit_raw, int) else None
        created_at = int(incident.get("timestamp") or time.time())
        await self.conn.execute(
            """
            INSERT INTO agent_incidents (
                incident_id, fingerprint, severity, source, module,
                exception_type, exit_code, summary, traceback_text,
                context_json, sent_status, repeat_count, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(incident_id) DO UPDATE SET
                sent_status = excluded.sent_status,
                repeat_count = MAX(agent_incidents.repeat_count, excluded.repeat_count);
            """,
            (
                inc_id,
                str(incident.get("fingerprint") or "")[:32],
                str(incident.get("severity") or "error")[:20],
                str(incident.get("source") or "bot")[:40],
                str(incident.get("module") or "")[:120],
                str(incident.get("exception_type") or "")[:80],
                exit_val,
                str(incident.get("summary") or "")[:800],
                str(incident.get("traceback") or incident.get("traceback_text") or "")[:4000],
                ctx_json[:4000],
                str(incident.get("sent_status") or "local_only")[:32],
                max(1, int(incident.get("repeat_count") or 1)),
                created_at,
            ),
        )
        await self.conn.execute(
            """
            DELETE FROM agent_incidents
            WHERE incident_id NOT IN (
                SELECT incident_id FROM agent_incidents ORDER BY created_at DESC LIMIT 200
            );
            """
        )
        await self._conn.commit()

    async def list_agent_incidents(self, limit: int = 20) -> list[AgentIncidentRecord]:
        cap = max(1, min(100, int(limit)))
        async with self.conn.execute(
            """
            SELECT incident_id, fingerprint, severity, source, module,
                   exception_type, exit_code, summary, traceback_text,
                   context_json, sent_status, repeat_count, created_at
            FROM agent_incidents
            ORDER BY created_at DESC
            LIMIT ?;
            """,
            (cap,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            AgentIncidentRecord(
                incident_id=str(r["incident_id"]),
                fingerprint=str(r["fingerprint"] or ""),
                severity=str(r["severity"] or "error"),
                source=str(r["source"] or "bot"),
                module=str(r["module"] or ""),
                exception_type=str(r["exception_type"] or ""),
                exit_code=int(r["exit_code"]) if r["exit_code"] is not None else None,
                summary=str(r["summary"] or ""),
                traceback_text=str(r["traceback_text"] or ""),
                context_json=str(r["context_json"] or "{}"),
                sent_status=str(r["sent_status"] or "local_only"),
                repeat_count=int(r["repeat_count"] or 1),
                created_at=int(r["created_at"] or 0),
            )
            for r in rows
        ]

    async def get_agent_incident(self, incident_id: str) -> AgentIncidentRecord | None:
        clean = (incident_id or "").strip()[:64]
        if not clean:
            return None
        async with self.conn.execute(
            """
            SELECT incident_id, fingerprint, severity, source, module,
                   exception_type, exit_code, summary, traceback_text,
                   context_json, sent_status, repeat_count, created_at
            FROM agent_incidents
            WHERE incident_id = ?;
            """,
            (clean,),
        ) as cursor:
            r = await cursor.fetchone()
        if not r:
            return None
        return AgentIncidentRecord(
            incident_id=str(r["incident_id"]),
            fingerprint=str(r["fingerprint"] or ""),
            severity=str(r["severity"] or "error"),
            source=str(r["source"] or "bot"),
            module=str(r["module"] or ""),
            exception_type=str(r["exception_type"] or ""),
            exit_code=int(r["exit_code"]) if r["exit_code"] is not None else None,
            summary=str(r["summary"] or ""),
            traceback_text=str(r["traceback_text"] or ""),
            context_json=str(r["context_json"] or "{}"),
            sent_status=str(r["sent_status"] or "local_only"),
            repeat_count=int(r["repeat_count"] or 1),
            created_at=int(r["created_at"] or 0),
        )

    async def record_agent_diagnostic(self, diag: dict[str, Any]) -> None:
        diag_id = str(diag.get("diagnostic_id") or "").strip()[:64]
        if not diag_id:
            return
        created_at = int(diag.get("received_at") or diag.get("created_at") or time.time())
        await self.conn.execute(
            """
            INSERT INTO agent_diagnostics (
                diagnostic_id, incident_id, agent_name, severity,
                affected_module, summary, root_cause, recommended_fix,
                verification_steps, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(diagnostic_id) DO UPDATE SET
                root_cause = excluded.root_cause,
                recommended_fix = excluded.recommended_fix,
                verification_steps = excluded.verification_steps;
            """,
            (
                diag_id,
                str(diag.get("incident_id") or "")[:64],
                str(diag.get("agent_name") or "external-agent")[:64],
                str(diag.get("severity") or "medium")[:20],
                str(diag.get("affected_module") or "")[:128],
                str(diag.get("summary") or "")[:600],
                str(diag.get("root_cause") or "")[:1500],
                str(diag.get("recommended_fix") or "")[:2000],
                str(diag.get("verification_steps") or "")[:1200],
                float(diag.get("confidence") or 0.0),
                created_at,
            ),
        )
        await self.conn.execute(
            """
            DELETE FROM agent_diagnostics
            WHERE diagnostic_id NOT IN (
                SELECT diagnostic_id FROM agent_diagnostics ORDER BY created_at DESC LIMIT 200
            );
            """
        )
        await self._conn.commit()

    async def list_agent_diagnostics(
        self,
        limit: int = 20,
        incident_id: str = "",
    ) -> list[AgentDiagnosticRecord]:
        cap = max(1, min(100, int(limit)))
        clean_inc = (incident_id or "").strip()[:64]
        if clean_inc:
            query = (
                "SELECT diagnostic_id, incident_id, agent_name, severity, affected_module, "
                "summary, root_cause, recommended_fix, verification_steps, confidence, created_at "
                "FROM agent_diagnostics WHERE incident_id = ? ORDER BY created_at DESC LIMIT ?;"
            )
            params: tuple[Any, ...] = (clean_inc, cap)
        else:
            query = (
                "SELECT diagnostic_id, incident_id, agent_name, severity, affected_module, "
                "summary, root_cause, recommended_fix, verification_steps, confidence, created_at "
                "FROM agent_diagnostics ORDER BY created_at DESC LIMIT ?;"
            )
            params = (cap,)
        async with self.conn.execute(query, params) as cursor:
            rows = await cursor.fetchall()
        return [
            AgentDiagnosticRecord(
                diagnostic_id=str(r["diagnostic_id"]),
                incident_id=str(r["incident_id"] or ""),
                agent_name=str(r["agent_name"] or "external-agent"),
                severity=str(r["severity"] or "medium"),
                affected_module=str(r["affected_module"] or ""),
                summary=str(r["summary"] or ""),
                root_cause=str(r["root_cause"] or ""),
                recommended_fix=str(r["recommended_fix"] or ""),
                verification_steps=str(r["verification_steps"] or ""),
                confidence=float(r["confidence"] or 0.0),
                created_at=int(r["created_at"] or 0),
            )
            for r in rows
        ]

    # --- /futbol favorites & scheduler ---

    @staticmethod
    def _row_to_futbol_fav(r: aiosqlite.Row) -> FutbolFavoriteRecord:
        return FutbolFavoriteRecord(
            id=int(r["id"]),
            user_id=int(r["user_id"]),
            chat_id=int(r["chat_id"]),
            keyword=str(r["keyword"] or ""),
            keyword_norm=str(r["keyword_norm"] or ""),
            lead_minutes=max(1, int(r["lead_minutes"] or 10)),
            action=str(r["action"] or "alert"),
            target_height=int(r["target_height"]) if r["target_height"] is not None else None,
            enabled=bool(r["enabled"]),
            last_event_key=str(r["last_event_key"] or ""),
            created_at=int(r["created_at"] or 0),
        )

    @staticmethod
    def _row_to_futbol_sched(r: aiosqlite.Row) -> FutbolScheduleRecord:
        return FutbolScheduleRecord(
            schedule_id=str(r["schedule_id"]),
            user_id=int(r["user_id"]),
            chat_id=int(r["chat_id"]),
            event_key=str(r["event_key"] or ""),
            match_title=str(r["match_title"] or ""),
            sport=str(r["sport"] or ""),
            time_str=str(r["time_str"] or ""),
            start_ts=int(r["start_ts"] or 0),
            lead_minutes=max(1, int(r["lead_minutes"] or 10)),
            action=str(r["action"] or "alert"),
            target_height=int(r["target_height"]) if r["target_height"] is not None else None,
            channel_hint=str(r["channel_hint"] or ""),
            status=str(r["status"] or "pending"),
            last_error=str(r["last_error"] or ""),
            source=str(r["source"] or "manual"),
            created_at=int(r["created_at"] or 0),
            updated_at=int(r["updated_at"] or 0),
        )

    async def add_futbol_favorite(
        self,
        *,
        user_id: int,
        chat_id: int,
        keyword: str,
        keyword_norm: str,
        lead_minutes: int = 10,
        action: str = "alert",
        target_height: int | None = None,
    ) -> FutbolFavoriteRecord:
        clean_kw = (keyword or "").strip()[:60]
        clean_norm = (keyword_norm or "").strip()[:60]
        if not clean_kw or not clean_norm:
            raise ValueError("Palabra clave vacía.")
        safe_action = action if action in {"alert", "dvr", "live", "livedvr"} else "alert"
        safe_lead = max(1, min(120, int(lead_minutes or 10)))
        now = int(time.time())
        await self.conn.execute(
            """
            INSERT INTO futbol_favorites (
                user_id, chat_id, keyword, keyword_norm, lead_minutes,
                action, target_height, enabled, last_event_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, '', ?)
            ON CONFLICT(user_id, keyword_norm) DO UPDATE SET
                chat_id = excluded.chat_id,
                keyword = excluded.keyword,
                lead_minutes = excluded.lead_minutes,
                action = excluded.action,
                target_height = excluded.target_height,
                enabled = 1;
            """,
            (int(user_id), int(chat_id), clean_kw, clean_norm, safe_lead, safe_action, target_height, now),
        )
        await self.conn.commit()
        async with self.conn.execute(
            "SELECT * FROM futbol_favorites WHERE user_id = ? AND keyword_norm = ?;",
            (int(user_id), clean_norm),
        ) as cursor:
            row = await cursor.fetchone()
        assert row is not None
        return self._row_to_futbol_fav(row)

    async def list_futbol_favorites(
        self,
        *,
        user_id: int | None = None,
        enabled_only: bool = False,
    ) -> list[FutbolFavoriteRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(int(user_id))
        if enabled_only:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self.conn.execute(
            f"SELECT * FROM futbol_favorites {where} ORDER BY created_at DESC;",
            tuple(params),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_futbol_fav(r) for r in rows]

    async def get_futbol_favorite(self, fav_id: int) -> FutbolFavoriteRecord | None:
        async with self.conn.execute(
            "SELECT * FROM futbol_favorites WHERE id = ?;",
            (int(fav_id),),
        ) as cursor:
            r = await cursor.fetchone()
        return self._row_to_futbol_fav(r) if r else None

    async def update_futbol_favorite(
        self,
        fav_id: int,
        *,
        user_id: int | None = None,
        enabled: bool | None = None,
        lead_minutes: int | None = None,
        action: str | None = None,
        target_height: int | None = None,
        update_target_height: bool = False,
        last_event_key: str | None = None,
    ) -> bool:
        sets: list[str] = []
        params: list[Any] = []
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if enabled else 0)
        if lead_minutes is not None:
            sets.append("lead_minutes = ?")
            params.append(max(1, min(120, int(lead_minutes))))
        if action is not None and action in {"alert", "dvr", "live", "livedvr"}:
            sets.append("action = ?")
            params.append(action)
        if update_target_height:
            sets.append("target_height = ?")
            params.append(target_height)
        if last_event_key is not None:
            sets.append("last_event_key = ?")
            params.append(str(last_event_key)[:160])
        if not sets:
            return False
        where = "WHERE id = ?"
        params.append(int(fav_id))
        if user_id is not None:
            where += " AND user_id = ?"
            params.append(int(user_id))
        cur = await self.conn.execute(f"UPDATE futbol_favorites SET {', '.join(sets)} {where};", tuple(params))
        await self.conn.commit()
        return (cur.rowcount or 0) > 0

    async def delete_futbol_favorite(self, fav_id: int, *, user_id: int | None = None) -> bool:
        if user_id is not None:
            cur = await self.conn.execute(
                "DELETE FROM futbol_favorites WHERE id = ? AND user_id = ?;",
                (int(fav_id), int(user_id)),
            )
        else:
            cur = await self.conn.execute("DELETE FROM futbol_favorites WHERE id = ?;", (int(fav_id),))
        await self.conn.commit()
        return (cur.rowcount or 0) > 0

    async def upsert_futbol_schedule(
        self,
        *,
        schedule_id: str,
        user_id: int,
        chat_id: int,
        event_key: str,
        match_title: str,
        sport: str,
        time_str: str,
        start_ts: int,
        lead_minutes: int = 10,
        action: str = "alert",
        target_height: int | None = None,
        channel_hint: str = "",
        source: str = "manual",
    ) -> FutbolScheduleRecord:
        safe_action = action if action in {"alert", "dvr", "live", "livedvr"} else "alert"
        safe_lead = max(1, min(120, int(lead_minutes or 10)))
        safe_source = "favorite" if source == "favorite" else "manual"
        now = int(time.time())
        await self.conn.execute(
            """
            INSERT INTO futbol_schedules (
                schedule_id, user_id, chat_id, event_key, match_title, sport, time_str,
                start_ts, lead_minutes, action, target_height, channel_hint,
                status, last_error, source, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, ?, ?)
            ON CONFLICT(user_id, event_key) DO UPDATE SET
                chat_id = excluded.chat_id,
                match_title = excluded.match_title,
                sport = excluded.sport,
                time_str = excluded.time_str,
                start_ts = excluded.start_ts,
                lead_minutes = excluded.lead_minutes,
                action = excluded.action,
                target_height = excluded.target_height,
                channel_hint = excluded.channel_hint,
                status = CASE
                    WHEN excluded.source = 'manual' THEN 'pending'
                    ELSE futbol_schedules.status
                END,
                last_error = CASE
                    WHEN excluded.source = 'manual' THEN ''
                    ELSE futbol_schedules.last_error
                END,
                source = excluded.source,
                updated_at = excluded.updated_at;
            """,
            (
                str(schedule_id)[:32],
                int(user_id),
                int(chat_id),
                str(event_key)[:160],
                str(match_title)[:140],
                str(sport)[:48],
                str(time_str)[:24],
                int(start_ts),
                safe_lead,
                safe_action,
                target_height,
                str(channel_hint)[:64],
                safe_source,
                now,
                now,
            ),
        )
        await self.conn.commit()
        async with self.conn.execute(
            "SELECT * FROM futbol_schedules WHERE user_id = ? AND event_key = ?;",
            (int(user_id), str(event_key)[:160]),
        ) as cursor:
            row = await cursor.fetchone()
        assert row is not None
        return self._row_to_futbol_sched(row)

    async def get_futbol_schedule(self, schedule_id: str) -> FutbolScheduleRecord | None:
        async with self.conn.execute(
            "SELECT * FROM futbol_schedules WHERE schedule_id = ?;",
            (str(schedule_id)[:32],),
        ) as cursor:
            r = await cursor.fetchone()
        return self._row_to_futbol_sched(r) if r else None

    async def list_futbol_schedules(
        self,
        *,
        user_id: int | None = None,
        statuses: tuple[str, ...] | None = None,
        limit: int = 30,
    ) -> list[FutbolScheduleRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(int(user_id))
        if statuses:
            marks = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({marks})")
            params.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cap = max(1, min(200, int(limit)))
        params.append(cap)
        async with self.conn.execute(
            f"SELECT * FROM futbol_schedules {where} ORDER BY start_ts ASC LIMIT ?;",
            tuple(params),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_futbol_sched(r) for r in rows]

    async def update_futbol_schedule_status(
        self,
        schedule_id: str,
        status: str,
        *,
        last_error: str = "",
        action: str | None = None,
        start_ts: int | None = None,
    ) -> bool:
        sets = ["status = ?", "last_error = ?", "updated_at = ?"]
        params: list[Any] = [str(status)[:24], str(last_error)[:220], int(time.time())]
        if action is not None and action in {"alert", "dvr", "live", "livedvr"}:
            sets.append("action = ?")
            params.append(action)
        if start_ts is not None:
            sets.append("start_ts = ?")
            params.append(int(start_ts))
        params.append(str(schedule_id)[:32])
        cur = await self.conn.execute(
            f"UPDATE futbol_schedules SET {', '.join(sets)} WHERE schedule_id = ?;",
            tuple(params),
        )
        await self.conn.commit()
        return (cur.rowcount or 0) > 0

    async def delete_futbol_schedule(self, schedule_id: str, *, user_id: int | None = None) -> bool:
        if user_id is not None:
            cur = await self.conn.execute(
                "DELETE FROM futbol_schedules WHERE schedule_id = ? AND user_id = ?;",
                (str(schedule_id)[:32], int(user_id)),
            )
        else:
            cur = await self.conn.execute(
                "DELETE FROM futbol_schedules WHERE schedule_id = ?;",
                (str(schedule_id)[:32],),
            )
        await self.conn.commit()
        return (cur.rowcount or 0) > 0



