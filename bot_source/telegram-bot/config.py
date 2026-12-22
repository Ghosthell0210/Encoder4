"""Configuración central del bot de compresión de videos para Telegram.

Calibrado por defecto para panel.plugged.host (Egg Python Generic Pelican/Pterodactyl):
  - Auto-detección de CPU y RAM desde cgroups del contenedor (por defecto 500% CPU / 5 hilos y 4 GiB RAM)
  - 30 GiB Disco asignado (con reserva de seguridad de 2 GiB)
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

_THIS_DIR = Path(__file__).resolve().parent
for _candidate_env in (Path.cwd() / ".env", _THIS_DIR.parent / ".env", _THIS_DIR / ".env"):
    if _candidate_env.exists():
        load_dotenv(_candidate_env, override=False)
load_dotenv(override=False)

TELEGRAM_MAX_UPLOAD_BYTES: int = 1990 * 1024 * 1024
TELEGRAM_PREMIUM_MAX_UPLOAD_BYTES: int = 3980 * 1024 * 1024


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw or raw.lower() == "auto":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw or raw.lower() == "auto":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on", "si", "sí"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def normalize_public_base_url(raw: str) -> str:
    """Valida y normaliza la URL pública HTTP/HTTPS para enlaces directos del servidor."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("La URL pública no debe contener espacios ni saltos de línea.")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("La URL debe empezar por http:// o https:// e incluir dominio o IP.")
    return f"{parsed.scheme.lower()}://{parsed.netloc}{parsed.path.rstrip('/')}".rstrip("/")


def normalize_webapp_url(raw: str) -> str:
    """Valida y normaliza WEBAPP_URL exigiendo HTTPS estricto y sin credenciales ni espacios."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("WEBAPP_URL no debe contener espacios ni saltos de línea.")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("WEBAPP_URL debe usar https:// e incluir un dominio válido.")
    if parsed.username or parsed.password:
        raise ValueError("WEBAPP_URL no debe contener credenciales.")
    if parsed.query or parsed.fragment:
        raise ValueError("WEBAPP_URL no debe contener query string (?...) ni fragmento (#...).")
    netloc = parsed.hostname
    if ":" in netloc:
        netloc = f"[{netloc}]"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    path = (parsed.path or "").rstrip("/")
    return f"https://{netloc}{path}"


_DUCKDNS_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.duckdns\.org$")


def normalize_duckdns_domain(raw: str) -> str:
    """Valida y normaliza un subdominio DuckDNS (<subdominio>.duckdns.org)."""
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("WEBAPP_DUCKDNS_DOMAIN no debe contener espacios ni saltos de línea.")
    if "://" in cleaned:
        parsed = urlparse(cleaned)
        if parsed.username or parsed.password:
            raise ValueError("WEBAPP_DUCKDNS_DOMAIN no debe contener credenciales.")
        cleaned = (parsed.hostname or "").strip().lower()
    else:
        cleaned = cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if ":" in cleaned:
            cleaned = cleaned.split(":", 1)[0]
    cleaned = cleaned.rstrip(".")
    if not cleaned:
        return ""
    if "." not in cleaned:
        cleaned = f"{cleaned}.duckdns.org"
    if not _DUCKDNS_DOMAIN_RE.fullmatch(cleaned):
        raise ValueError(
            "WEBAPP_DUCKDNS_DOMAIN debe tener el formato <subdominio>.duckdns.org "
            "(solo letras minúsculas, números y guiones)."
        )
    return cleaned


def resolve_direct_link_port() -> tuple[int, str]:
    """Resuelve el puerto HTTP del servidor priorizando env explícito y SERVER_PORT de Pelican."""
    for env_key in ("DIRECT_LINK_PORT", "SERVER_PORT", "PORT"):
        raw = os.getenv(env_key, "").strip()
        if not raw or raw.lower() == "auto":
            continue
        try:
            port_val = int(raw)
        except ValueError:
            continue
        if 1 <= port_val <= 65535:
            return port_val, env_key
    return 8080, "default"


def _read_text_safe(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _detect_cgroup_cpu_threads() -> int | None:
    """Detecta la cuota real de vCPUs del contenedor Docker/Pelican (cgroup v2 y v1)."""
    detected: int | None = None

    cpu_max = _read_text_safe("/sys/fs/cgroup/cpu.max")
    if cpu_max:
        parts = cpu_max.split()
        if len(parts) >= 2 and parts[0] != "max":
            try:
                quota = int(parts[0])
                period = int(parts[1])
                if quota > 0 and period > 0:
                    detected = max(1, int(round(quota / period)))
            except ValueError:
                pass

    if detected is None:
        for base in ("/sys/fs/cgroup/cpu", "/sys/fs/cgroup/cpu,cpuacct"):
            q_txt = _read_text_safe(f"{base}/cpu.cfs_quota_us")
            p_txt = _read_text_safe(f"{base}/cpu.cfs_period_us")
            if q_txt and p_txt:
                try:
                    quota = int(q_txt)
                    period = int(p_txt)
                    if quota > 0 and period > 0:
                        detected = max(1, int(round(quota / period)))
                        break
                except ValueError:
                    pass

    if detected is None:
        try:
            if hasattr(os, "sched_getaffinity"):
                aff = len(os.sched_getaffinity(0))
                if aff > 0:
                    detected = aff
        except OSError:
            pass

    if detected is None:
        host_fallback = os.cpu_count()
        if host_fallback and host_fallback > 0:
            detected = host_fallback

    if detected is None:
        return None

    host_cpus = os.cpu_count()
    if host_cpus and host_cpus > 0:
        detected = min(detected, host_cpus)
    return max(1, min(32, detected))


def _detect_cgroup_ram_gb() -> float | None:
    """Detecta el límite real de RAM (GiB) del contenedor Docker/Pelican (cgroup v2, v1 o SERVER_MEMORY)."""
    max_sane_bytes = 1 << 45

    for path in (
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
    ):
        raw = _read_text_safe(path)
        if not raw or raw == "max":
            continue
        try:
            limit_bytes = int(raw)
        except ValueError:
            continue
        if 128 * 1024 * 1024 <= limit_bytes < max_sane_bytes:
            return round(limit_bytes / (1024**3), 2)

    srv_mem = os.getenv("SERVER_MEMORY", "").strip()
    if srv_mem:
        try:
            mib = float(srv_mem)
            if mib >= 128:
                return round(mib / 1024.0, 2)
        except ValueError:
            pass

    return None


def _dir_bytes_simple(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _detect_disk_gb(work_dir: Path, links_dir: Path) -> float | None:
    """Detecta el espacio real disponible en disco (GiB) para el presupuesto del bot."""
    try:
        usage = shutil.disk_usage(work_dir)
    except OSError:
        return None
    if usage.total <= 0:
        return None
    used_by_bot = _dir_bytes_simple(work_dir) + _dir_bytes_simple(links_dir)
    avail_bytes = int(usage.free) + used_by_bot
    if avail_bytes < 2 * (1024**3):
        return None
    return round(avail_bytes / (1024**3), 1)


def _interactive_setup_env(base_dir: Path) -> None:
    """Si faltan credenciales y hay consola interactiva (Pelican/Pterodactyl), las pide y guarda .env."""
    env_path = Path.cwd() / ".env" if Path.cwd().exists() else base_dir / ".env"
    print("\n═══ Configuración inicial de HydroCompress Bot ═══")
    print("Faltan credenciales de Telegram. Introdúcelas ahora para crear .env automáticamente:\n")
    api_id = input("1) API_ID (de https://my.telegram.org): ").strip()
    api_hash = input("2) API_HASH (de https://my.telegram.org): ").strip()
    bot_token = input("3) BOT_TOKEN (de @BotFather): ").strip()
    owner_id = input("4) OWNER_ID (tu ID numérico de @userinfobot): ").strip()

    content = "\n".join(
        [
            f"API_ID={api_id}",
            f"API_HASH={api_hash}",
            f"BOT_TOKEN={bot_token}",
            f"OWNER_ID={owner_id}",
            "AUTO_DETECT_RESOURCES=true",
            "MAX_CPU_THREADS=5",
            "MAX_RAM_GB=4",
            "MAX_DISK_GB=auto",
            "DISK_RESERVE_GB=2.0",
            "MAX_CONCURRENT_JOBS=3",
            "MAX_USER_CONCURRENT_JOBS=1",
            "ACCESS_MODE=private",
            "LARGE_FILE_UPLOADER=split",
            "PROGRESS_INTERVAL_SEC=3.5",
            "",
        ]
    )
    env_path.write_text(content, encoding="utf-8")
    load_dotenv(env_path, override=True)
    print(f"\n✅ Archivo .env guardado en {env_path}\n")


@dataclass(slots=True)
class BotConfig:
    api_id: int
    api_hash: str
    bot_token: str
    owner_id: int

    user_session_string: str = ""
    dump_chat_id: int = 0
    default_output_channel_id: int = -1005877575309

    max_cpu_threads: int = 5
    max_ram_gb: float = 4.0
    max_disk_gb: float = 30.0
    disk_reserve_gb: float = 2.0
    max_extract_gb: float = 20.0
    max_concurrent_jobs: int = 3
    max_user_concurrent_jobs: int = 1
    fast_transfer_workers: int = 10
    fast_transfer_sockets: int = 4
    cpu_auto_detected: bool = False
    ram_auto_detected: bool = False
    disk_auto_detected: bool = False
    detected_cpu_threads: int = 0
    detected_ram_gb: float = 0.0
    detected_disk_gb: float = 0.0
    cpu_limit_mode: str = "auto"
    ram_limit_mode: str = "auto"
    disk_limit_mode: str = "auto"

    default_access_mode: str = "private"

    large_file_uploader: str = "split"
    gofile_token: str = ""
    eltoque_api_token: str = ""
    public_download_base_url: str = ""
    direct_link_host: str = "0.0.0.0"
    direct_link_port: int = 8080
    direct_link_port_source: str = "default"
    direct_link_enabled: bool = True
    direct_link_ttl_hours: int = 6

    base_dir: Path = Path(__file__).resolve().parent
    bin_dir: Path = Path("./bin")
    data_dir: Path = Path("./data")
    workspace_dir: Path = Path("./data/workspace")
    work_dir: Path = Path("./temp_work")
    links_dir: Path = Path("./temp_links")
    db_path: Path = Path("./data/bot.db")

    progress_interval_sec: float = 3.5
    live_monitor_interval_sec: int = 180
    web_proxy_pool: str = ""
    domain_min_delay_sec: float = 2.5
    domain_max_backoff_sec: float = 45.0

    agent_enabled: bool = False
    agent_webhook_url: str = ""
    agent_auth_secret: str = ""
    agent_timeout_sec: float = 5.0
    agent_dedup_window_sec: int = 300
    agent_log_max_mb: float = 2.0
    agent_api_enabled: bool = False

    webapp_enabled: bool = False
    webapp_url: str = ""
    webapp_initdata_max_age: int = 3600
    webapp_dist_dir: str = ""
    webapp_menu_button_text: str = "HydroCompress"
    webapp_host: str = "127.0.0.1"
    webapp_port: int = 0
    webapp_cloudflared_enabled: bool = False
    webapp_cloudflared_token: str = ""
    webapp_cloudflared_bin: str = ""
    webapp_cloudflared_protocol: str = "http2"
    webapp_tls_enabled: bool = False
    webapp_duckdns_domain: str = ""
    webapp_duckdns_token: str = ""
    webapp_acme_email: str = ""
    webapp_acme_staging: bool = False
    webapp_lego_bin: str = ""
    webapp_public_ip: str = ""
    webapp_cert_path: str = ""
    webapp_key_path: str = ""

    @classmethod
    def from_env(cls) -> BotConfig:
        base_dir = Path(__file__).resolve().parent
        bin_dir = (base_dir / "bin").resolve()
        data_dir = Path(_env_str("DATA_DIR", str(base_dir / "data"))).resolve()
        workspace_dir = Path(_env_str("WORKSPACE_DIR", str(data_dir / "workspace"))).resolve()
        work_dir = Path(_env_str("WORK_DIR", str(base_dir / "temp_work"))).resolve()
        links_dir = Path(_env_str("LINKS_DIR", str(base_dir / "temp_links"))).resolve()
        db_path = data_dir / "bot.db"

        bin_dir.mkdir(parents=True, exist_ok=True)
        data_dir.mkdir(parents=True, exist_ok=True)
        workspace_dir.mkdir(parents=True, exist_ok=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        links_dir.mkdir(parents=True, exist_ok=True)

        api_id = _env_int("API_ID", 0)
        api_hash = _env_str("API_HASH")
        bot_token = _env_str("BOT_TOKEN")
        owner_id = _env_int("OWNER_ID", 0)

        if (api_id <= 0 or not api_hash or not bot_token or owner_id <= 0) and not sys.stdin.closed:
            try:
                _interactive_setup_env(base_dir)
                api_id = _env_int("API_ID", 0)
                api_hash = _env_str("API_HASH")
                bot_token = _env_str("BOT_TOKEN")
                owner_id = _env_int("OWNER_ID", 0)
            except EOFError:
                pass

        missing = []
        if api_id <= 0:
            missing.append("API_ID")
        if not api_hash:
            missing.append("API_HASH")
        if not bot_token:
            missing.append("BOT_TOKEN")
        if owner_id <= 0:
            missing.append("OWNER_ID")

        if missing:
            raise RuntimeError(
                f"Faltan variables de entorno obligatorias: {', '.join(missing)}. "
                "Crea el archivo .env en el Administrador de Archivos de panel.plugged.host."
            )

        uploader = _env_str("LARGE_FILE_UPLOADER", "split").lower()
        if uploader not in {"split", "direct_http", "gofile", "buzzheavier"}:
            uploader = "split"

        access_mode = _env_str("ACCESS_MODE", "private").lower()
        if access_mode not in {"private", "public"}:
            access_mode = "private"

        auto_detect = _env_bool("AUTO_DETECT_RESOURCES", True)
        detected_threads = _detect_cgroup_cpu_threads() if auto_detect else None
        detected_ram = _detect_cgroup_ram_gb() if auto_detect else None

        if detected_threads is not None:
            max_threads = detected_threads
            cpu_auto = True
        else:
            max_threads = max(1, min(32, _env_int("MAX_CPU_THREADS", 6)))
            cpu_auto = False

        if detected_ram is not None:
            max_ram_gb = max(0.5, detected_ram)
            ram_auto = True
        else:
            max_ram_gb = max(0.5, _env_float("MAX_RAM_GB", 4.0))
            ram_auto = False

        raw_disk_env = os.getenv("MAX_DISK_GB", "").strip().lower()
        explicit_disk = bool(raw_disk_env) and raw_disk_env not in {"auto", "30", "30.0"}
        detected_disk = _detect_disk_gb(work_dir, links_dir) if (auto_detect and not explicit_disk) else None
        if detected_disk is not None:
            max_disk_gb = max(5.0, detected_disk)
            disk_auto = True
        else:
            max_disk_gb = max(5.0, _env_float("MAX_DISK_GB", 30.0))
            disk_auto = False

        max_concurrent = max(1, min(12, _env_int("MAX_CONCURRENT_JOBS", 3)))
        max_user_concurrent = max(1, min(12, _env_int("MAX_USER_CONCURRENT_JOBS", 1)))

        try:
            public_base_url = normalize_public_base_url(_env_str("PUBLIC_DOWNLOAD_BASE_URL"))
        except ValueError:
            public_base_url = ""
        dl_port, dl_port_source = resolve_direct_link_port()
        dl_enabled = _env_bool("DIRECT_LINK_ENABLED", True)
        webapp_enabled = _env_bool("WEBAPP_ENABLED", False)
        raw_webapp_url = _env_str("WEBAPP_URL")
        try:
            webapp_url = normalize_webapp_url(raw_webapp_url)
        except ValueError:
            webapp_url = ""
        webapp_initdata_max_age = max(60, min(86400, _env_int("WEBAPP_INITDATA_MAX_AGE", 3600)))
        webapp_dist_dir = _env_str("WEBAPP_DIST_DIR")
        webapp_menu_button_text = (_env_str("WEBAPP_MENU_BUTTON_TEXT", "HydroCompress") or "HydroCompress")[:32]
        webapp_host = _env_str("WEBAPP_HOST", "127.0.0.1") or "127.0.0.1"
        raw_webapp_port = _env_str("WEBAPP_PORT")
        webapp_port = 0
        if raw_webapp_port and raw_webapp_port.lower() not in {"0", "off", "none", "auto"}:
            try:
                parsed_wp = int(raw_webapp_port)
                if 1 <= parsed_wp <= 65535:
                    webapp_port = parsed_wp
            except ValueError:
                webapp_port = 0
        webapp_cloudflared_enabled = _env_bool("WEBAPP_CLOUDFLARED_ENABLED", False)
        webapp_cloudflared_token = _env_str("WEBAPP_CLOUDFLARED_TOKEN")
        webapp_cloudflared_bin = _env_str("WEBAPP_CLOUDFLARED_BIN")
        raw_cf_proto = _env_str("WEBAPP_CLOUDFLARED_PROTOCOL", "http2").lower()
        webapp_cloudflared_protocol = raw_cf_proto if raw_cf_proto in {"http2", "quic", "auto"} else "http2"
        webapp_tls_enabled = _env_bool("WEBAPP_TLS_ENABLED", False)
        try:
            webapp_duckdns_domain = normalize_duckdns_domain(_env_str("WEBAPP_DUCKDNS_DOMAIN"))
        except ValueError:
            webapp_duckdns_domain = ""
        webapp_duckdns_token = _env_str("WEBAPP_DUCKDNS_TOKEN")
        webapp_acme_email = _env_str("WEBAPP_ACME_EMAIL")
        webapp_acme_staging = _env_bool("WEBAPP_ACME_STAGING", False)
        webapp_lego_bin = _env_str("WEBAPP_LEGO_BIN")
        webapp_public_ip = _env_str("WEBAPP_PUBLIC_IP")
        webapp_cert_path = _env_str("WEBAPP_CERT_PATH")
        webapp_key_path = _env_str("WEBAPP_KEY_PATH")

        return cls(
            api_id=api_id,
            api_hash=api_hash,
            bot_token=bot_token,
            owner_id=owner_id,
            user_session_string=_env_str("USER_SESSION_STRING"),
            dump_chat_id=_env_int("DUMP_CHAT_ID", 0),
            default_output_channel_id=_env_int("DEFAULT_OUTPUT_CHANNEL_ID", -1005877575309),
            max_cpu_threads=max_threads,
            max_ram_gb=max_ram_gb,
            max_disk_gb=max_disk_gb,
            disk_reserve_gb=max(0.25, _env_float("DISK_RESERVE_GB", 2.0)),
            max_extract_gb=max(1.0, _env_float("MAX_EXTRACT_GB", 20.0)),
            max_concurrent_jobs=max_concurrent,
            max_user_concurrent_jobs=max_user_concurrent,
            fast_transfer_workers=max(2, min(16, _env_int("FAST_TRANSFER_WORKERS", 10))),
            fast_transfer_sockets=max(1, min(5, _env_int("FAST_TRANSFER_SOCKETS", 4))),
            cpu_auto_detected=cpu_auto,
            ram_auto_detected=ram_auto,
            disk_auto_detected=disk_auto,
            detected_cpu_threads=detected_threads or max_threads,
            detected_ram_gb=round(detected_ram if detected_ram is not None else max_ram_gb, 2),
            detected_disk_gb=round(detected_disk if detected_disk is not None else max_disk_gb, 1),
            cpu_limit_mode="auto" if cpu_auto else "manual",
            ram_limit_mode="auto" if ram_auto else "manual",
            disk_limit_mode="auto" if disk_auto else "manual",
            default_access_mode=access_mode,
            large_file_uploader=uploader,
            gofile_token=_env_str("GOFILE_TOKEN"),
            eltoque_api_token=_env_str("ELTOQUE_API_TOKEN"),
            public_download_base_url=public_base_url,
            direct_link_host=_env_str("DIRECT_LINK_HOST", "0.0.0.0"),
            direct_link_port=dl_port,
            direct_link_port_source=dl_port_source,
            direct_link_enabled=dl_enabled,
            direct_link_ttl_hours=max(1, _env_int("DIRECT_LINK_TTL_HOURS", 6)),
            base_dir=base_dir,
            bin_dir=bin_dir,
            data_dir=data_dir,
            workspace_dir=workspace_dir,
            work_dir=work_dir,
            links_dir=links_dir,
            db_path=db_path,
            progress_interval_sec=max(2.0, _env_float("PROGRESS_INTERVAL_SEC", 3.5)),
            live_monitor_interval_sec=max(45, _env_int("LIVE_MONITOR_INTERVAL_SEC", 180)),
            web_proxy_pool=_env_str("WEB_PROXY_POOL") or _env_str("WEB_PROXY"),
            domain_min_delay_sec=max(0.0, min(30.0, _env_float("DOMAIN_MIN_DELAY_SEC", 2.5))),
            domain_max_backoff_sec=max(5.0, min(300.0, _env_float("DOMAIN_MAX_BACKOFF_SEC", 45.0))),
            agent_enabled=_env_bool("AGENT_ENABLED", False),
            agent_webhook_url=_env_str("AGENT_WEBHOOK_URL"),
            agent_auth_secret=_env_str("AGENT_AUTH_SECRET"),
            agent_timeout_sec=max(1.0, min(20.0, _env_float("AGENT_TIMEOUT_SEC", 5.0))),
            agent_dedup_window_sec=max(10, _env_int("AGENT_DEDUP_WINDOW_SEC", 300)),
            agent_log_max_mb=max(0.25, min(20.0, _env_float("AGENT_LOG_MAX_MB", 2.0))),
            agent_api_enabled=_env_bool("AGENT_API_ENABLED", False),
            webapp_enabled=webapp_enabled,
            webapp_url=webapp_url,
            webapp_initdata_max_age=webapp_initdata_max_age,
            webapp_dist_dir=webapp_dist_dir,
            webapp_menu_button_text=webapp_menu_button_text,
            webapp_host=webapp_host,
            webapp_port=webapp_port,
            webapp_cloudflared_enabled=webapp_cloudflared_enabled,
            webapp_cloudflared_token=webapp_cloudflared_token,
            webapp_cloudflared_bin=webapp_cloudflared_bin,
            webapp_cloudflared_protocol=webapp_cloudflared_protocol,
            webapp_tls_enabled=webapp_tls_enabled,
            webapp_duckdns_domain=webapp_duckdns_domain,
            webapp_duckdns_token=webapp_duckdns_token,
            webapp_acme_email=webapp_acme_email,
            webapp_acme_staging=webapp_acme_staging,
            webapp_lego_bin=webapp_lego_bin,
            webapp_public_ip=webapp_public_ip,
            webapp_cert_path=webapp_cert_path,
            webapp_key_path=webapp_key_path,
        )


def apply_runtime_settings_to_config(config: BotConfig, settings: dict[str, str]) -> None:
    """Sincroniza en vivo los ajustes y límites exactos guardados en SQLite sobre BotConfig."""
    if not settings:
        return

    cpu_mode = str(settings.get("cpu_limit_mode", config.cpu_limit_mode or "auto")).strip().lower()
    if cpu_mode in {"auto", "manual"}:
        config.cpu_limit_mode = cpu_mode
        config.cpu_auto_detected = cpu_mode == "auto"

    ram_mode = str(settings.get("ram_limit_mode", config.ram_limit_mode or "auto")).strip().lower()
    if ram_mode in {"auto", "manual"}:
        config.ram_limit_mode = ram_mode
        config.ram_auto_detected = ram_mode == "auto"

    disk_mode = str(settings.get("disk_limit_mode", config.disk_limit_mode or "auto")).strip().lower()
    if disk_mode in {"auto", "manual"}:
        config.disk_limit_mode = disk_mode
        config.disk_auto_detected = disk_mode == "auto"

    raw_threads = str(settings.get("max_threads", "") or "").strip()
    if raw_threads:
        try:
            config.max_cpu_threads = max(1, min(32, int(raw_threads)))
        except ValueError:
            pass

    raw_jobs = str(settings.get("max_concurrent_jobs", "") or "").strip()
    if raw_jobs:
        try:
            config.max_concurrent_jobs = max(1, min(12, int(raw_jobs)))
        except ValueError:
            pass

    raw_user_jobs = str(settings.get("max_user_concurrent_jobs", "") or "").strip()
    if raw_user_jobs:
        try:
            config.max_user_concurrent_jobs = max(1, min(12, int(raw_user_jobs)))
        except ValueError:
            pass

    raw_ram = str(settings.get("max_ram_gb", "") or "").strip()
    if raw_ram:
        try:
            config.max_ram_gb = round(max(0.5, min(512.0, float(raw_ram))), 2)
        except ValueError:
            pass

    raw_disk = str(settings.get("max_disk_gb", "") or "").strip()
    if raw_disk:
        try:
            config.max_disk_gb = round(max(5.0, min(100000.0, float(raw_disk))), 1)
        except ValueError:
            pass

    raw_reserve = str(settings.get("disk_reserve_gb", "") or "").strip()
    if raw_reserve:
        try:
            config.disk_reserve_gb = round(max(0.25, min(500.0, float(raw_reserve))), 2)
        except ValueError:
            pass

    raw_extract = str(settings.get("max_extract_gb", "") or "").strip()
    if raw_extract:
        try:
            config.max_extract_gb = round(max(1.0, min(1000.0, float(raw_extract))), 1)
        except ValueError:
            pass

    raw_uploader = str(settings.get("large_file_uploader", "") or "").strip().lower()
    if raw_uploader in {"split", "direct_http", "gofile", "buzzheavier"}:
        config.large_file_uploader = raw_uploader

    raw_access = str(settings.get("access_mode", "") or "").strip().lower()
    if raw_access in {"private", "public"}:
        config.default_access_mode = raw_access

    raw_dump = str(settings.get("dump_chat_id", "") or "").strip()
    if raw_dump:
        try:
            config.dump_chat_id = int(raw_dump)
        except ValueError:
            pass

    raw_eltoque = str(settings.get("eltoque_api_token", "") or "").strip()
    if raw_eltoque:
        config.eltoque_api_token = raw_eltoque
