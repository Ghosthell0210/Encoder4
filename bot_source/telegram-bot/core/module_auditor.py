"""Auditor de módulos y plugins para HydroCompress Bot."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import psutil

logger = logging.getLogger("hydrocompress.module_auditor")

from config import BotConfig
from core.archive_tools import resolve_workspace_path
from core.database import Database
from core.ffmpeg_bootstrap import (
    _detect_7zz,
    _detect_ytdlp,
    build_disk_safe_env,
    find_missing_shared_libs,
    has_curl_cffi,
    has_mega_crypto,
    has_tgcrypto,
    verify_playwright_readiness,
    verify_ytdlp_runtime,
)
from core.ffmpeg_engine import is_encoder_available
from core.host_extractors import get_host_health_snapshot, identify_file_host
from core.series_extractor import SeriesEpisode, parse_series_season_episode
from core.ui_helpers import DIVIDER, safe_code
from core.web_sniffer import (
    detect_chapters_from_candidates,
    parse_episode_range,
    parse_hls_master_text,
)

if TYPE_CHECKING:
    from hydrogram import Client
    from core.live_monitor import LiveChannelMonitor
    from core.queue_manager import QueueManager
    from core.self_healer import SelfHealingSupervisor
    from core.uploader import DirectLinkStore
    from core.user_session import UserSessionManager

CheckStatus = Literal["ok", "warn", "fail"]


@dataclass(slots=True)
class ModuleCheckResult:
    name: str
    category: str
    status: CheckStatus
    detail: str
    latency_ms: float = 0.0


@dataclass(slots=True)
class AuditReport:
    checked_at: float
    trigger: str
    results: list[ModuleCheckResult] = field(default_factory=list)
    total_ms: float = 0.0

    @property
    def ok_count(self) -> int:
        return sum(1 for r in self.results if r.status == "ok")

    @property
    def warn_count(self) -> int:
        return sum(1 for r in self.results if r.status == "warn")

    @property
    def fail_count(self) -> int:
        return sum(1 for r in self.results if r.status == "fail")

    @property
    def overall_ok(self) -> bool:
        return self.fail_count == 0

    @property
    def has_issues(self) -> bool:
        return self.fail_count > 0 or self.warn_count > 0


def discover_bot_python_files(base_dir: Path) -> list[Path]:
    """Descubre todos los archivos .py propios del bot (raíz, core/, handlers/)."""
    files: list[Path] = []
    for root_name in ("bot.py", "config.py", "supervisor.py", "login_account.py"):
        candidate = base_dir / root_name
        if candidate.is_file():
            files.append(candidate)
    for sub in ("core", "handlers", "sites"):
        sub_dir = base_dir / sub
        if sub_dir.is_dir():
            for item in sorted(sub_dir.rglob("*.py")):
                if item.is_file():
                    files.append(item)
    return files


def compile_check_bot_files(base_dir: Path) -> tuple[bool, list[str]]:
    """Compila en memoria todos los archivos Python del bot sin dejar basura."""
    errors: list[str] = []
    for py_path in discover_bot_python_files(base_dir):
        try:
            source = py_path.read_text(encoding="utf-8")
            compile(source, str(py_path), "exec")
        except SyntaxError as exc:
            rel = py_path.relative_to(base_dir)
            errors.append(f"{rel}:{exc.lineno}: {exc.msg}")
        except Exception as exc:
            rel = py_path.relative_to(base_dir)
            errors.append(f"{rel}: {exc}")
    return len(errors) == 0, errors


_PRE_RESTART_INNER_TIMEOUT_SEC = 35.0
_PRE_RESTART_OUTER_MARGIN_SEC = 20.0
_PRE_RESTART_OUTER_TIMEOUT_SEC = _PRE_RESTART_INNER_TIMEOUT_SEC + _PRE_RESTART_OUTER_MARGIN_SEC
_PRE_RESTART_KILL_GRACE_SEC = 2.0


def _collect_descendant_pids(root_pid: int) -> list[int]:
    """Obtiene PIDs descendientes en Linux vía /proc sin depender de psutil."""
    descendants: list[int] = []
    seen: set[int] = {root_pid}
    stack: list[int] = [root_pid]
    while stack:
        pid = stack.pop()
        task_dir = Path(f"/proc/{pid}/task")
        if not task_dir.is_dir():
            continue
        try:
            entries = list(task_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            children_file = entry / "children"
            try:
                raw = children_file.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            for tok in raw.split():
                try:
                    cpid = int(tok)
                except ValueError:
                    continue
                if cpid not in seen:
                    seen.add(cpid)
                    descendants.append(cpid)
                    stack.append(cpid)
    return descendants


def _is_process_group_alive(pgid: int) -> bool:
    """Indica si algún proceso del grupo PGID sigue vivo en POSIX."""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_pid_running(pid: int) -> bool:
    """Comprueba si un PID sigue en ejecución (descarta zombies 'Z' en Linux)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            raw = stat_path.read_text(encoding="utf-8")
            rparen = raw.rfind(")")
            if rparen != -1 and raw[rparen + 2 : rparen + 3] == "Z":
                return False
        except OSError:
            return False
    return True


def _collect_env_tagged_pids(tree_tag: str, *, exclude_pid: int | None = None) -> list[int]:
    """Descubre procesos vivos en Linux que heredaron HYDRO_SUBPROC_TREE_ID incluso si el líder ya salió."""
    if not tree_tag or os.name != "posix":
        return []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    needle = f"HYDRO_SUBPROC_TREE_ID={tree_tag}".encode("utf-8")
    self_pid = os.getpid()
    found: list[int] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []
    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == self_pid or (exclude_pid is not None and pid == exclude_pid):
            continue
        try:
            raw_env = (entry / "environ").read_bytes()
        except OSError:
            continue
        if needle not in raw_env.split(b"\x00"):
            continue
        if _is_pid_running(pid):
            found.append(pid)
    return found


async def _terminate_process_tree(
    proc: asyncio.subprocess.Process,
    *,
    grace_sec: float = _PRE_RESTART_KILL_GRACE_SEC,
    use_process_group: bool = True,
    known_pgid: int | None = None,
    known_descendants: set[int] | None = None,
    tree_tag: str = "",
) -> None:
    """Termina el subproceso y su grupo o descendencia aunque el proceso líder ya haya terminado."""
    grace = max(0.2, float(grace_sec))
    target_pgid: int | None = None
    if use_process_group and os.name == "posix":
        target_pgid = known_pgid if known_pgid is not None else proc.pid

    descendant_set: set[int] = set(known_descendants or ())

    def _refresh_descendants() -> None:
        if use_process_group or os.name != "posix":
            return
        if proc.returncode is None:
            descendant_set.update(_collect_descendant_pids(proc.pid))
        if tree_tag:
            descendant_set.update(_collect_env_tagged_pids(tree_tag, exclude_pid=proc.pid))

    _refresh_descendants()

    if proc.returncode is not None:
        if target_pgid is None and not descendant_set:
            return
        if target_pgid is not None and not _is_process_group_alive(target_pgid):
            return
        if target_pgid is None and not any(_is_pid_running(dpid) for dpid in descendant_set):
            return

    def _signal_targets(sig: int) -> bool:
        """Envía la señal al grupo (PGID conocido) o a descendientes + líder; devuelve True si hubo blancos."""
        signaled_group = False
        if target_pgid is not None and os.name == "posix":
            try:
                os.killpg(target_pgid, sig)
                return True
            except ProcessLookupError:
                signaled_group = False
            except (PermissionError, OSError) as exc:
                logger.warning("No se pudo enviar señal %s al grupo de procesos (pgid=%s): %s", sig, target_pgid, exc)
                if proc.returncode is not None:
                    return False

        if os.name == "posix":
            _refresh_descendants()
            for dpid in reversed(sorted(descendant_set)):
                try:
                    os.kill(dpid, sig)
                    signaled_group = True
                except ProcessLookupError:
                    continue
                except OSError as exc:
                    logger.warning("No se pudo enviar señal %s al descendiente pid=%s: %s", sig, dpid, exc)

        if proc.returncode is None:
            try:
                if sig == signal.SIGTERM:
                    proc.terminate()
                else:
                    proc.kill()
                signaled_group = True
            except ProcessLookupError:
                pass
            except OSError as exc:
                logger.warning("No se pudo enviar señal %s al proceso pid=%s: %s", sig, proc.pid, exc)
        return signaled_group

    async def _wait_targets_exit(wait_timeout: float) -> bool:
        deadline = time.monotonic() + max(0.1, float(wait_timeout))
        while True:
            if target_pgid is not None and os.name == "posix":
                alive = (proc.returncode is None) or _is_process_group_alive(target_pgid)
            elif not use_process_group and os.name == "posix":
                _refresh_descendants()
                alive = (proc.returncode is None) or any(_is_pid_running(dpid) for dpid in descendant_set)
            else:
                alive = proc.returncode is None
            if not alive:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)

    _signal_targets(signal.SIGTERM)
    if await _wait_targets_exit(grace):
        return

    _refresh_descendants()
    _signal_targets(signal.SIGKILL)
    if not await _wait_targets_exit(3.0):
        logger.warning(
            "Subproceso/grupo de validación (pid=%s, pgid=%s) no terminó tras SIGKILL.",
            proc.pid,
            target_pgid,
        )


def _format_import_progress_lines(stdout_lines: list[str], *, timed_out: bool, timeout_sec: float) -> list[str]:
    """Resume el progreso y latencias de imports usando marcadores __HYDRO_IMPORT_*__ (salida acotada)."""
    last_started = ""
    last_done = ""
    last_done_ms = 0.0
    completed: list[tuple[float, str]] = []
    for raw in stdout_lines:
        ln = raw.strip()
        if ln.startswith("__HYDRO_IMPORT_START__:"):
            last_started = ln.split(":", 1)[1].strip()
        elif ln.startswith("__HYDRO_IMPORT_DONE__:"):
            parts = ln.split(":", 2)
            if len(parts) == 3:
                mod_name = parts[1].strip()
                try:
                    ms = float(parts[2].strip())
                except ValueError:
                    ms = 0.0
                last_done = mod_name
                last_done_ms = ms
                completed.append((ms, mod_name))

    summary: list[str] = []
    if timed_out:
        summary.append(f"Timeout en validación de imports ({timeout_sec:.0f}s).")
    if last_started and last_started != last_done:
        summary.append(f"Último módulo iniciado sin finalizar: {last_started}")
    if last_done:
        summary.append(f"Último módulo completado: {last_done} ({last_done_ms:.0f} ms)")
    if completed:
        slowest = sorted(completed, key=lambda item: item[0], reverse=True)[:3]
        slow_txt = ", ".join(f"{name} ({ms:.0f}ms)" for ms, name in slowest)
        summary.append(f"Imports más lentos: {slow_txt}")
    return summary


async def _run_subprocess_with_live_output(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout_sec: float,
    drain_timeout_sec: float = 2.0,
    max_lines: int = 200,
    kill_grace_sec: float = _PRE_RESTART_KILL_GRACE_SEC,
    use_process_group: bool = True,
) -> tuple[bool, int | None, list[str], list[str]]:
    """Ejecuta un subproceso aislado capturando stdout/stderr incrementalmente y limpiando su árbol al vencer timeout."""
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    started_new_session = bool(use_process_group and os.name == "posix")
    tree_tag = ""
    if started_new_session:
        kwargs["start_new_session"] = True
        if env is not None:
            kwargs["env"] = env
    else:
        if env is not None:
            kwargs["env"] = env
        if os.name == "posix":
            tree_tag = f"{os.getpid()}-{uuid.uuid4().hex}"
            eff_env = dict(os.environ if env is None else env)
            eff_env["HYDRO_SUBPROC_TREE_ID"] = tree_tag
            kwargs["env"] = eff_env

    proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
    known_pgid: int | None = proc.pid if started_new_session else None
    tracked_descendants: set[int] = set()
    stdout_buf: deque[str] = deque(maxlen=max_lines)
    stderr_buf: deque[str] = deque(maxlen=max_lines)

    async def _drain(stream: asyncio.StreamReader | None, buf: deque[str]) -> None:
        if stream is None:
            return
        while True:
            raw = await stream.readline()
            if not raw:
                break
            buf.append(raw.decode("utf-8", errors="replace").rstrip("\r\n"))

    drain_out = asyncio.create_task(_drain(proc.stdout, stdout_buf))
    drain_err = asyncio.create_task(_drain(proc.stderr, stderr_buf))
    timed_out = False
    try:
        # En Python 3.11 asyncio, proc.wait() también espera el EOF de stdout/stderr.
        # Sondear proc.returncode permite distinguir cuándo el líder ya salió dejando pipes abiertos.
        exec_deadline = time.monotonic() + max(0.2, float(timeout_sec))
        while proc.returncode is None:
            if not use_process_group and os.name == "posix":
                for dpid in _collect_descendant_pids(proc.pid):
                    tracked_descendants.add(dpid)
            if time.monotonic() >= exec_deadline:
                break
            await asyncio.sleep(0.05)

        if proc.returncode is None:
            timed_out = True
            logger.warning(
                "Subproceso de validación (pid=%s) excedió %.1fs; terminando árbol de procesos.",
                proc.pid,
                timeout_sec,
            )
            await _terminate_process_tree(
                proc,
                grace_sec=kill_grace_sec,
                use_process_group=use_process_group,
                known_pgid=known_pgid,
                known_descendants=tracked_descendants,
                tree_tag=tree_tag,
            )
        else:
            drain_limit = max(0.2, float(drain_timeout_sec))
            try:
                await asyncio.wait_for(asyncio.gather(drain_out, drain_err), timeout=drain_limit)
            except TimeoutError:
                timed_out = True
                logger.warning(
                    "Subproceso de validación (pid=%s, rc=%s) terminó pero stdout/stderr siguieron abiertos tras %.1fs; terminando descendientes.",
                    proc.pid,
                    proc.returncode,
                    drain_limit,
                )
                stderr_buf.append(
                    f"Timeout cerrando pipes stdout/stderr tras {drain_limit:.1f}s (posible descendiente vivo tras finalizar el proceso líder)."
                )
                await _terminate_process_tree(
                    proc,
                    grace_sec=kill_grace_sec,
                    use_process_group=use_process_group,
                    known_pgid=known_pgid,
                    known_descendants=tracked_descendants,
                    tree_tag=tree_tag,
                )
    except asyncio.CancelledError:
        await _terminate_process_tree(
            proc,
            grace_sec=kill_grace_sec,
            use_process_group=use_process_group,
            known_pgid=known_pgid,
            known_descendants=tracked_descendants,
            tree_tag=tree_tag,
        )
        raise
    except Exception as exc:
        logger.warning("Error ejecutando subproceso de validación (pid=%s): %s", proc.pid, exc)
        await _terminate_process_tree(
            proc,
            grace_sec=kill_grace_sec,
            use_process_group=use_process_group,
            known_pgid=known_pgid,
            known_descendants=tracked_descendants,
            tree_tag=tree_tag,
        )
        raise
    finally:
        for task in (drain_out, drain_err):
            if not task.done():
                task.cancel()
        await asyncio.gather(drain_out, drain_err, return_exceptions=True)
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except TimeoutError:
            logger.warning("Cierre final del transporte de subproceso (pid=%s) excedió 1.0s.", proc.pid)

    return timed_out, proc.returncode, list(stdout_buf), list(stderr_buf)


async def pre_restart_validate(
    base_dir: Path,
    *,
    probe_timeout_sec: float = _PRE_RESTART_INNER_TIMEOUT_SEC,
    dispatch_timeout_sec: float | None = None,
) -> tuple[bool, list[str]]:
    """Valida sintaxis e importación limpia en subproceso antes de reiniciar tras /update.

    Usa dos niveles coordinados cuando HYDRO_PRE_RESTART_DISK_RUN != 1:
    1) Despacho exterior: importa la copia actualizada en disco de core/module_auditor.py
       (no la lista de módulos cacheada en RAM antes de git pull).
    2) Probe interior: importa los módulos en un segundo subproceso aislado emitiendo marcadores
       de inicio/fin y duración por módulo.
    Ambos niveles corren en su propia sesión/grupo de procesos y limpian el árbol entero ante
    TimeoutError, CancelledError o errores inesperados.
    """
    base_path = Path(base_dir).resolve()
    ok_syntax, syntax_errors = await asyncio.to_thread(compile_check_bot_files, base_path)
    if not ok_syntax:
        return False, syntax_errors

    inner_timeout = max(0.5, float(probe_timeout_sec))
    env_inner = os.environ.get("HYDRO_PRE_RESTART_PROBE_TIMEOUT", "").strip()
    if env_inner:
        try:
            inner_timeout = max(0.5, float(env_inner))
        except ValueError:
            logger.warning("HYDRO_PRE_RESTART_PROBE_TIMEOUT inválido (%r); usando %.1fs.", env_inner, inner_timeout)
    outer_timeout = (
        max(inner_timeout + 1.0, float(dispatch_timeout_sec))
        if dispatch_timeout_sec is not None
        else max(inner_timeout + _PRE_RESTART_OUTER_MARGIN_SEC, _PRE_RESTART_OUTER_TIMEOUT_SEC)
    )

    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    local_site = str(base_path / ".local" / "lib" / py_ver / "site-packages")
    site_preamble = (
        "import importlib, logging, sys, site\n"
        f"sys.path.insert(0, {str(base_path)!r})\n"
        f"sys.path.insert(0, {local_site!r})\n"
        "try:\n"
        "  us = site.getusersitepackages()\n"
        "  if us and us not in sys.path:\n"
        "    sys.path.insert(0, us)\n"
        "except Exception as exc:\n"
        "  logging.getLogger('hydrocompress.module_auditor').warning('usersitepackages no disponible: %s', exc)\n"
    )

    disk_auditor = base_path / "core" / "module_auditor.py"
    if os.environ.get("HYDRO_PRE_RESTART_DISK_RUN") != "1" and disk_auditor.is_file():
        dispatch_script = (
            "import asyncio, json\n"
            "from pathlib import Path\n"
            f"{site_preamble}"
            "ma = importlib.import_module('core.module_auditor')\n"
            f"ok, errs = asyncio.run(ma.pre_restart_validate(Path({str(base_path)!r})))\n"
            "print('__HYDRO_PRE_RESTART_RESULT__:' + json.dumps({'ok': bool(ok), 'errs': list(errs)}))\n"
            "sys.exit(0 if ok else 1)\n"
        )
        child_env = dict(os.environ)
        child_env["HYDRO_PRE_RESTART_DISK_RUN"] = "1"
        child_env["HYDRO_PRE_RESTART_IN_GROUP"] = "1"
        child_env["HYDRO_PRE_RESTART_PROBE_TIMEOUT"] = f"{inner_timeout:.3f}"
        timed_out, rc, out_lines, err_lines = await _run_subprocess_with_live_output(
            [sys.executable, "-c", dispatch_script],
            cwd=base_path,
            env=child_env,
            timeout_sec=outer_timeout,
            use_process_group=True,
        )
        if timed_out:
            diag = _format_import_progress_lines(out_lines, timed_out=True, timeout_sec=outer_timeout)
            if not diag:
                diag = [f"Timeout en validación previa al reinicio ({outer_timeout:.0f}s)."]
            tail_err = [ln.strip() for ln in err_lines if ln.strip()][-3:]
            return False, (diag + tail_err)[:8]

        for ln in reversed(out_lines):
            if ln.startswith("__HYDRO_PRE_RESTART_RESULT__:"):
                try:
                    payload = json.loads(ln.split(":", 1)[1])
                    return bool(payload.get("ok")), [str(x) for x in (payload.get("errs") or [])]
                except Exception as exc:
                    logger.warning("Error parseando resultado JSON de pre_restart_validate en disco: %s", exc)
                    break
        if rc == 0:
            return True, []
        visible_out = [ln for ln in out_lines if not ln.startswith("__HYDRO_IMPORT_")]
        combined_lines = [ln.strip() for ln in (visible_out + err_lines) if ln.strip()]
        return False, (combined_lines[-8:] if combined_lines else ["Error desconocido validando módulos actualizados."])

    probe_script = (
        f"{site_preamble}"
        "import time\n"
        "modules = [\n"
        "  'config', 'core.database', 'core.ffmpeg_bootstrap', 'core.ffmpeg_engine',\n"
        "  'core.media_probe', 'core.media_tools', 'core.remux_planner', 'core.archive_tools', 'core.low_disk_extract',\n"
        "  'core.host_extractors', 'core.web_sniffer',\n"
        "  'core.unified_search', 'core.http_utils', 'core.link_checker', 'core.animeflv', 'core.mega_mkv', 'core.gamezfull', 'core.dodi_repacks', 'core.juegosdepcfull', 'core.books_search', 'core.submanhwa', 'core.lacartoons', 'core.youtube_fallback', 'sites.registry', 'sites.compucalitv', 'sites.mega_mkv', 'sites.animeyt', 'sites.animeflv', 'sites.gamezfull_site', 'sites.dodi_site', 'sites.juegosdepcfull_site', 'sites.lacartoons_site',\n"
        "  'core.incident_reporter', 'core.uploader', 'core.queue_manager', 'core.live_monitor',\n"
        "  'core.ui_helpers', 'core.user_session', 'core.module_auditor',\n"
        "  'core.self_healer', 'handlers.pcgames_handlers', 'handlers.books_handlers', 'handlers.manga_handlers', 'handlers.user_handlers', 'handlers.admin_handlers',\n"
        "  'supervisor', 'bot'\n"
        "]\n"
        "errs = []\n"
        "for m in modules:\n"
        "  t0 = time.monotonic()\n"
        "  print(f'__HYDRO_IMPORT_START__:{m}', flush=True)\n"
        "  try:\n"
        "    importlib.import_module(m)\n"
        "  except Exception as e:\n"
        "    errs.append(f'{m}: {type(e).__name__}: {e}')\n"
        "  finally:\n"
        "    dt_ms = (time.monotonic() - t0) * 1000.0\n"
        "    print(f'__HYDRO_IMPORT_DONE__:{m}:{dt_ms:.0f}', flush=True)\n"
        "if errs:\n"
        "  print('\\n'.join(errs), flush=True)\n"
        "  sys.exit(1)\n"
    )
    inner_new_group = os.environ.get("HYDRO_PRE_RESTART_IN_GROUP") != "1"
    timed_out, rc, out_lines, err_lines = await _run_subprocess_with_live_output(
        [sys.executable, "-c", probe_script],
        cwd=base_path,
        timeout_sec=inner_timeout,
        use_process_group=inner_new_group,
    )
    if timed_out:
        diag = _format_import_progress_lines(out_lines, timed_out=True, timeout_sec=inner_timeout)
        tail_err = [ln.strip() for ln in err_lines if ln.strip()][-3:]
        return False, (diag + tail_err)[:8]
    if rc == 0:
        return True, []

    visible_out = [ln for ln in out_lines if not ln.startswith("__HYDRO_IMPORT_")]
    combined_lines = [ln.strip() for ln in (visible_out + err_lines) if ln.strip()]
    return False, (combined_lines[-8:] if combined_lines else ["Error desconocido validando módulos actualizados."])


def collect_antiflood_snapshot(config: BotConfig, queue_mgr: Any | None = None) -> dict[str, Any]:
    """Lee límites efectivos de red/velocidad y descriptores locales del proceso sin enviar tráfico."""
    tcp_count = 0
    udp_count = 0
    thread_count = 0
    try:
        proc = psutil.Process()
        thread_count = int(proc.num_threads())
        conns = proc.net_connections(kind="inet") if hasattr(proc, "net_connections") else proc.connections(kind="inet")
        for c in conns:
            sock_type = getattr(c, "type", None)
            name = getattr(sock_type, "name", "")
            if "DGRAM" in name or sock_type == 2:
                udp_count += 1
            else:
                tcp_count += 1
    except Exception as conn_exc:
        logger.warning("Inspección de conexiones de red falló en auditor: %s", conn_exc)

    return {
        "max_concurrent_jobs": int(getattr(queue_mgr, "concurrency_limit", getattr(config, "max_concurrent_jobs", 1))),
        "mtproto_sockets": int(getattr(config, "fast_transfer_sockets", 4)),
        "mtproto_workers": int(getattr(config, "fast_transfer_workers", 10)),
        "tgcrypto_active": bool(has_tgcrypto()),
        "http_workers": 6,
        "ytdlp_fragments": 8,
        "torrents_disabled": True,
        "tcp_connections": tcp_count,
        "udp_connections": udp_count,
        "threads": thread_count,
    }


def collect_dependency_doctor(config: BotConfig) -> dict[str, Any]:
    """Diagnostica dependencias, binarios y rutas en disco fuera de /tmp para Pterodactyl."""
    tmpdir = os.environ.get("TMPDIR", "") or tempfile.gettempdir()
    tmp_outside_ram = not str(tmpdir).startswith(("/tmp", "/var/tmp"))
    disk_writable = False
    try:
        config.work_dir.mkdir(parents=True, exist_ok=True)
        probe = config.work_dir / ".doctor_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        disk_writable = True
    except OSError:
        disk_writable = False

    pkg_ok, exe_path, pw_root, pw_outside_tmp = verify_playwright_readiness(config.bin_dir)
    missing_so = (
        find_missing_shared_libs(exe_path, build_disk_safe_env(config.bin_dir))
        if exe_path is not None
        else []
    )
    ff = str(config.bin_dir / "ffmpeg") if (config.bin_dir / "ffmpeg").is_file() else shutil.which("ffmpeg")
    fp = str(config.bin_dir / "ffprobe") if (config.bin_dir / "ffprobe").is_file() else shutil.which("ffprobe")
    webapp_preflight: dict[str, Any] = {}
    try:
        from core.webapp_tls import inspect_webapp_env_preflight

        webapp_preflight = inspect_webapp_env_preflight(config)
    except Exception as exc:
        logger.warning("Preflight Mini App no disponible en doctor: %s", exc)
    yt_cookies_info: dict[str, Any] = {}
    try:
        from core.youtube_fallback import inspect_youtube_cookies_file, resolve_youtube_cookies_path

        yt_ck_path = resolve_youtube_cookies_path(config.data_dir)
        raw_ck = inspect_youtube_cookies_file(yt_ck_path)
        yt_cookies_info = {
            "exists": bool(raw_ck.get("exists")),
            "valid": bool(raw_ck.get("valid")),
            "is_expired": bool(raw_ck.get("is_expired")),
            "expiring_soon": bool(raw_ck.get("expiring_soon")),
            "earliest_expiry_ts": int(raw_ck.get("earliest_expiry_ts") or 0),
            "path_safe": bool(raw_ck.get("path_safe", True)),
        }
    except Exception as exc:
        logger.warning("Estado de cookies YouTube no disponible en doctor: %s", exc)
    return {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "tmpdir": str(tmpdir),
        "tmp_outside_ram": tmp_outside_ram,
        "disk_writable": disk_writable,
        "ffmpeg": bool(ff and fp),
        "ytdlp": bool(_detect_ytdlp(config.bin_dir)),
        "sevenzip": bool(_detect_7zz(config.bin_dir)),
        "tgcrypto": has_tgcrypto(),
        "curl_cffi": has_curl_cffi(),
        "mega_crypto": has_mega_crypto(),
        "playwright_pkg": pkg_ok,
        "chromium_exe": str(exe_path) if exe_path else "",
        "pw_root": str(pw_root),
        "pw_outside_tmp": pw_outside_tmp,
        "missing_so": missing_so,
        "webapp_preflight": webapp_preflight,
        "yt_cookies": yt_cookies_info,
    }


def format_antiflood_report(snap: dict[str, Any]) -> str:
    tg_lbl = "ACTIVO (C-ext rápida)" if snap.get("tgcrypto_active") else "INACTIVO (AES Python lento)"
    conc = int(snap.get("max_concurrent_jobs") or 1)
    conc_mode = "estricto secuencial" if conc <= 1 else "paralelo multiusuario"
    return (
        "[ANTIFLOOD & VELOCIDAD]\n"
        f"  Trabajos simultáneos : {conc} ({conc_mode})\n"
        f"  MTProto Telegram     : máx {snap['mtproto_sockets']} sockets / {snap['mtproto_workers']} en vuelo · TgCrypto={tg_lbl}\n"
        f"  Web HTTP / yt-dlp    : {snap['http_workers']} rangos / {snap['ytdlp_fragments']} fragmentos\n"
        "  Torrents P2P         : DESACTIVADOS\n"
        f"  Proceso actual (PID) : TCP={snap['tcp_connections']} · UDP={snap['udp_connections']} · Hilos={snap['threads']}"
    )


def format_doctor_report(doc: dict[str, Any]) -> str:
    def _yn(v: bool) -> str:
        return "OK" if v else "FALTA"

    missing_so = doc.get("missing_so") or []
    so_lbl = "OK" if not missing_so else f"Faltan {len(missing_so)} ({', '.join(missing_so[:5])})"
    lines = [
        "[DOCTOR PTERODACTYL]",
        f"  Python / Disco       : v{doc['python']} · escritura={'OK' if doc['disk_writable'] else 'ERROR'}",
        f"  TMPDIR fuera /tmp    : {'OK' if doc['tmp_outside_ram'] else 'AVISO'} ({doc['tmpdir']})",
        f"  Binarios multimedia  : FFmpeg={_yn(doc['ffmpeg'])} · yt-dlp={_yn(doc['ytdlp'])} · 7zz={_yn(doc['sevenzip'])}",
        f"  Paquetes clave       : TgCrypto={_yn(doc['tgcrypto'])} · curl-cffi={_yn(doc['curl_cffi'])} · MegaAES={_yn(doc['mega_crypto'])}",
        f"  Playwright/Chromium  : pkg={_yn(doc['playwright_pkg'])} · exe={'OK' if doc['chromium_exe'] else 'FALTA'} · libs={so_lbl}",
    ]
    wp = doc.get("webapp_preflight") or {}
    if wp:
        mode = str(wp.get("mode") or "disabled")
        dist_lbl = "OK" if wp.get("dist_ready") else "FALTA"
        port_lbl = str(wp.get("webapp_port") or "no_def")
        issues = wp.get("issues") or []
        issue_txt = f" | Avisos: {'; '.join(issues[:2])}" if issues else " | OK"
        lines.append(f"  Mini App / TLS       : modo={mode} · puerto={port_lbl} · dist={dist_lbl}{issue_txt}")
    ytc = doc.get("yt_cookies") or {}
    if ytc:
        if not ytc.get("path_safe", True):
            yt_lbl = "BLOQUEADA (ruta pública)"
        elif not ytc.get("exists"):
            yt_lbl = "no configuradas (usa /setytcookies si YT pide sesión)"
        elif ytc.get("is_expired"):
            yt_lbl = "EXPIRADAS (renovar con /setytcookies)"
        elif not ytc.get("valid"):
            yt_lbl = "INVÁLIDAS (revisar con /ytcookies status)"
        else:
            exp_ts = int(ytc.get("earliest_expiry_ts") or 0)
            if exp_ts > 0:
                days_left = max(0, int((exp_ts - time.time()) // 86400))
                tag = "expiran pronto" if ytc.get("expiring_soon") else "activas"
                yt_lbl = f"{tag} (expira ~{days_left}d)"
            else:
                yt_lbl = "activas"
        lines.append(f"  YouTube Cookies      : {yt_lbl}")
    return "\n".join(lines)


class ModuleAuditor:
    """Ejecuta comprobaciones funcionales de todos los plugins y subsistemas del bot."""

    def __init__(
        self,
        client: Client,
        config: BotConfig,
        db: Database,
        queue_mgr: QueueManager,
        direct_store: DirectLinkStore,
        user_session: UserSessionManager,
        live_monitor: LiveChannelMonitor | None = None,
        self_healer: SelfHealingSupervisor | None = None,
    ) -> None:
        self.client = client
        self.config = config
        self.db = db
        self.queue_mgr = queue_mgr
        self.direct_store = direct_store
        self.user_session = user_session
        self.live_monitor = live_monitor
        self.self_healer = self_healer
        self.latest_report: AuditReport | None = None

    async def _run_check(
        self,
        name: str,
        category: str,
        fn: Any,
    ) -> ModuleCheckResult:
        t0 = time.perf_counter()
        try:
            res = fn()
            if asyncio.iscoroutine(res):
                res = await res
            status, detail = res
            ms = (time.perf_counter() - t0) * 1000.0
            return ModuleCheckResult(
                name=name,
                category=category,
                status=status,
                detail=str(detail),
                latency_ms=ms,
            )
        except Exception as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            return ModuleCheckResult(
                name=name,
                category=category,
                status="fail",
                detail=f"{type(exc).__name__}: {str(exc)[:140]}",
                latency_ms=ms,
            )

    async def run_full_audit(self, trigger: str = "manual") -> AuditReport:
        t_start = time.perf_counter()
        checks: list[ModuleCheckResult] = []

        async def chk_syntax() -> tuple[CheckStatus, str]:
            files = await asyncio.to_thread(discover_bot_python_files, self.config.base_dir)
            ok, errs = await asyncio.to_thread(compile_check_bot_files, self.config.base_dir)
            if ok:
                return "ok", f"{len(files)} archivos compilados sin errores"
            return "fail", "; ".join(errs[:3])

        async def chk_database() -> tuple[CheckStatus, str]:
            conn = self.db._conn
            if conn is None:
                return "fail", "Conexión SQLite cerrada"
            async with conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ) as cur:
                tables = {row[0] for row in await cur.fetchall()}
            required = {
                "users",
                "settings",
                "stats",
                "watched_channels",
                "processed_history",
                "queue_jobs",
                "agent_incidents",
                "agent_diagnostics",
            }
            missing = sorted(required - tables)
            if missing:
                return "fail", f"Faltan tablas: {', '.join(missing)}"
            return "ok", f"SQLite OK ({len(tables)} tablas activas)"

        async def chk_ffmpeg() -> tuple[CheckStatus, str]:
            ff = str(self.config.bin_dir / "ffmpeg") if (self.config.bin_dir / "ffmpeg").is_file() else shutil.which("ffmpeg")
            fp = str(self.config.bin_dir / "ffprobe") if (self.config.bin_dir / "ffprobe").is_file() else shutil.which("ffprobe")
            if not ff or not fp:
                return "fail", "ffmpeg o ffprobe no encontrados"
            has_265 = await is_encoder_available("libx265")
            has_264 = await is_encoder_available("libx264")
            if not (has_265 or has_264):
                return "fail", "Sin codificadores libx264/libx265"
            has_av1 = await is_encoder_available("libsvtav1")
            codecs = [c for c, ok in (("H.265", has_265), ("H.264", has_264), ("AV1", has_av1)) if ok]
            return "ok", f"Operativo ({', '.join(codecs)})"

        async def chk_hosts() -> tuple[CheckStatus, str]:
            samples = {
                "https://gofile.io/d/test": "gofile",
                "https://pixeldrain.com/u/test": "pixeldrain",
                "https://www.mediafire.com/file/abc/x.mp4": "mediafire",
                "https://drive.google.com/file/d/abc/view": "gdrive",
            }
            for url, expected in samples.items():
                got = identify_file_host(url)
                if got != expected:
                    return "fail", f"Router host falló en {expected}: devolvió {got}"
            health = get_host_health_snapshot()
            cooling = [
                f"{h} ({int(v['cooldown_remaining_sec'])}s)"
                for h, v in health.items()
                if float(v.get("cooldown_remaining_sec", 0.0)) > 0
            ]
            if cooling:
                return "warn", f"Hosts en enfriamiento temporal: {', '.join(cooling)}"
            return "ok", "GoFile, Pixeldrain, MediaFire, Drive y mirrors OK"

        async def chk_downloaders() -> tuple[CheckStatus, str]:
            yt = await asyncio.to_thread(_detect_ytdlp, self.config.bin_dir)
            curl_ok = await asyncio.to_thread(has_curl_cffi)
            if not yt:
                return "fail", "yt-dlp no disponible"
            rt = await asyncio.to_thread(verify_ytdlp_runtime, self.config.bin_dir)
            shadowed = rt.get("shadowed_paths") or []
            js_name = str(rt.get("js_name") or "no")
            js_ver = str(rt.get("js_version") or "?")
            js_ok = bool(rt.get("js_supported"))
            extras = [
                f"ver={rt.get('version') or '?'}",
                f"exe={Path(str(rt.get('cmd') or yt).split()[0]).name}",
                f"js={js_name}:{js_ver}{'' if js_ok else '!'}",
                f"ejs={'OK' if rt.get('ejs_ok') else 'no'}",
                f"pot={'OK' if rt.get('pot_ok') else 'no'}",
                f"curl-cffi={'OK' if curl_ok else 'no'}",
                "torrents=desactivados",
            ]
            if shadowed:
                return "warn", f"yt-dlp sombreado ({', '.join(extras)}; extra={len(shadowed)})"  # type: ignore[arg-type]
            if not js_ok:
                return "warn", f"yt-dlp sin JS EJS>=mínimo ({', '.join(extras)})"
            return "ok", f"yt-dlp activo ({', '.join(extras)})"

        async def chk_archives() -> tuple[CheckStatus, str]:
            exe = await asyncio.to_thread(_detect_7zz, self.config.bin_dir)
            if not self.config.workspace_dir.exists():
                return "fail", "Directorio /ls no accesible"
            resolve_workspace_path(self.config.workspace_dir, "")
            if not exe:
                return "warn", "Solo ZIP nativo (falta 7zz/unrar para RAR/7z)"
            return "ok", f"Extractor activo ({Path(exe).name})"

        async def chk_sniffer() -> tuple[CheckStatus, str]:
            master = (
                "#EXTM3U\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n"
                "720/index.m3u8\n"
            )
            vars_ok = parse_hls_master_text(master, "https://cdn.example.com/master.m3u8")
            caps = detect_chapters_from_candidates(
                "https://site.example/serie-cap-1",
                "Cap 1",
                [
                    ("https://site.example/serie-cap-1", "Cap 1"),
                    ("https://site.example/serie-cap-2", "Cap 2"),
                ],
            )
            rng = parse_episode_range("1-2", caps)
            s_slug, s_num, e_num, s_title = parse_series_season_episode(
                "https://old.donghualife.com/episode/alquimia-suprema-2-episodio-x1"
            )
            fmt_sample = SeriesEpisode(s_title, s_num, e_num or 1, f"E{(e_num or 1):02d}", s_title, "").formatted_filename()
            if len(vars_ok) != 1 or len(caps) != 2 or len(rng) != 2 or s_num != 2 or e_num != 1 or "T02E01" not in fmt_sample:
                return "fail", "Fallo en parser HLS, capítulos o extractor de series"
            pkg_ok, exe_path, _, outside_tmp = verify_playwright_readiness(self.config.bin_dir)
            if not pkg_ok:
                return "warn", "Parsers OK · Playwright no instalado (captura JS limitada)"
            if exe_path is None:
                return "warn", "Parsers y Playwright OK · falta descargar Chromium"
            if not outside_tmp:
                return "warn", f"Chromium detectado en ruta temporal ({exe_path.name})"
            return "ok", f"Playwright + Chromium ({exe_path.name}) OK fuera de /tmp"

        async def chk_queue() -> tuple[CheckStatus, str]:
            if not self.queue_mgr._running:
                return "fail", "Cola detenida (_running=False)"
            alive_workers = sum(1 for t in self.queue_mgr._workers if not t.done())
            maint_alive = self.queue_mgr._maint_task is not None and not self.queue_mgr._maint_task.done()
            if alive_workers < len(self.queue_mgr._workers) or not maint_alive:
                return "fail", f"Workers vivos: {alive_workers}/{len(self.queue_mgr._workers)}, maint={maint_alive}"
            return "ok", f"{alive_workers} workers activos · concurrencia {self.queue_mgr.concurrency_limit}"

        async def chk_live_monitor() -> tuple[CheckStatus, str]:
            if self.live_monitor is None:
                return "fail", "LiveChannelMonitor no inicializado"
            if not self.live_monitor._running or self.live_monitor._task is None or self.live_monitor._task.done():
                return "fail", "Tarea de sondeo /canales caída"
            channels = await self.db.list_watched_channels(only_enabled=True)
            return "ok", f"Activo ({len(channels)} canales vigilados)"

        async def chk_delivery() -> tuple[CheckStatus, str]:
            if self.direct_store.enabled and not self.direct_store.is_healthy():
                return "fail", "Servidor HTTP de enlaces directos caído"
            http_lbl = "HTTP activo" if self.direct_store.enabled else "GoFile/Buzzheavier"
            sess_lbl = "Cuenta Premium 4GB" if (self.user_session.is_connected and self.user_session.is_premium) else (
                "Cuenta conectada" if self.user_session.is_connected else "Solo bot (2GB)"
            )
            return "ok", f"{http_lbl} · {sess_lbl}"

        async def chk_healer_and_handlers() -> tuple[CheckStatus, str]:
            dispatcher = getattr(self.client, "dispatcher", None)
            groups = getattr(dispatcher, "groups", {}) if dispatcher is not None else {}
            total_handlers = sum(len(v) for v in groups.values()) if isinstance(groups, dict) else 0
            if dispatcher is not None and total_handlers == 0:
                return "fail", "Sin handlers registrados en el cliente Hydrogram"
            if self.self_healer is not None and (
                not self.self_healer._running
                or self.self_healer._task is None
                or self.self_healer._task.done()
            ):
                return "fail", "Supervisor de auto-reparación detenido"
            return "ok", f"{total_handlers or 'OK'} handlers activos · Auto-reparación vigilando"

        async def chk_network_and_speed() -> tuple[CheckStatus, str]:
            snap = await asyncio.to_thread(collect_antiflood_snapshot, self.config, self.queue_mgr)
            base_txt = (
                f"1 trabajo · {snap['mtproto_sockets']} sockets/{snap['mtproto_workers']} partes · "
                f"P2P=OFF · TCP={snap['tcp_connections']}/UDP={snap['udp_connections']}"
            )
            if not snap["tgcrypto_active"]:
                return "warn", f"TgCrypto inactivo (subida limitada) · {base_txt}"
            return "ok", f"TgCrypto OK · {base_txt}"

        specs = [
            ("Sintaxis e Imports", "Núcleo", chk_syntax),
            ("SQLite y Tablas", "Núcleo", chk_database),
            ("FFmpeg / Codecs", "Multimedia", chk_ffmpeg),
            ("Extractores de Hosts", "Descargas", chk_hosts),
            ("yt-dlp y HTTP", "Descargas", chk_downloaders),
            ("Explorador /ls & 7zz", "Archivos", chk_archives),
            ("Sniffer Web & Caps", "Streaming", chk_sniffer),
            ("Cola FIFO Workers", "Servicios", chk_queue),
            ("Monitor /canales", "Servicios", chk_live_monitor),
            ("Entrega >2GB & Cuenta", "Servicios", chk_delivery),
            ("Red Rápida & Escudo", "Sistema", chk_network_and_speed),
            ("Handlers & Supervisor", "Sistema", chk_healer_and_handlers),
        ]

        for name, cat, fn in specs:
            checks.append(await self._run_check(name, cat, fn))

        total_ms = (time.perf_counter() - t_start) * 1000.0
        report = AuditReport(
            checked_at=time.time(),
            trigger=trigger,
            results=checks,
            total_ms=total_ms,
        )
        self.latest_report = report
        return report


def format_audit_report(report: AuditReport, max_len: int = 3800) -> str:
    trigger_labels = {
        "manual": "Auditoría Manual (/audit)",
        "startup": "Auditoría de Arranque",
        "post_update": "Auditoría Post-Actualización (/update)",
        "post_crash": "Auditoría Post-Recuperación",
    }
    title = trigger_labels.get(report.trigger, "Auditoría de Módulos")
    badge = "✅ **Todo Operativo**" if report.overall_ok and report.warn_count == 0 else (
        "⚠️ **Operativo con Avisos**" if report.overall_ok else "❌ **Se Detectaron Fallos**"
    )

    lines = [
        f"🧪 **{title}**",
        f"`{DIVIDER}`",
        f"{badge} · `{report.ok_count} OK` · `{report.warn_count} avisos` · `{report.fail_count} fallos` *({report.total_ms:.0f} ms)*",
        "",
    ]

    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    for idx, item in enumerate(report.results):
        branch = "└" if idx == len(report.results) - 1 else "├"
        icon = icons.get(item.status, "•")
        lines.append(
            f"{branch} {icon} **{safe_code(item.name, 48)}** *({item.latency_ms:.0f} ms)*\n"
            f"   `{safe_code(item.detail, 140)}`"
        )

    out = "\n".join(lines)
    if len(out) > max_len:
        out = out[: max_len - 4] + "\n..."
    return out
