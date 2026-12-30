"""Auto-instalación rootless de binarios y dependencias pesadas fuera de /tmp.

Descarga e instala en ./bin/ o .local/ (sin permisos root y redirigiendo TMPDIR,
TEMP, TMP, PIP_CACHE_DIR, XDG_CACHE_HOME y PLAYWRIGHT_BROWSERS_PATH al disco del
contenedor para evitar errores 'No space left on device' en /tmp tmpfs):
  - ffmpeg y ffprobe estáticos Linux (BtbN / johnvansickle)
  - yt-dlp (CLI o módulo Python)
  - deno (runtime JS >=2.3.0 para retos EJS de YouTube)
  - 7zz (7-Zip estático Linux)
  - curl-cffi, libtorrent y playwright + chromium-headless-shell bajo demanda
"""

from __future__ import annotations

import gzip
import importlib.util
import logging
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

logger = logging.getLogger("hydrocompress.bootstrap")


def _disk_base_dir(bin_dir: Path | None = None) -> Path:
    if Path("/home/container").exists():
        return Path("/home/container")
    if bin_dir is not None:
        return bin_dir.resolve().parent
    return Path(__file__).resolve().parent.parent


def _pw_libs_dirs(base: Path) -> list[str]:
    """Descubre directorios con librerías compartidas .so extraídas en .pw_libs."""
    pw_libs = base / ".pw_libs"
    if not pw_libs.is_dir():
        return []
    dirs: list[str] = []
    seen: set[str] = set()
    preferred = (
        pw_libs / "usr" / "lib" / "x86_64-linux-gnu",
        pw_libs / "lib" / "x86_64-linux-gnu",
        pw_libs / "usr" / "lib" / "aarch64-linux-gnu",
        pw_libs / "lib" / "aarch64-linux-gnu",
        pw_libs / "usr" / "lib" / "x86_64-linux-gnu" / "nss",
        pw_libs / "usr" / "lib" / "aarch64-linux-gnu" / "nss",
        pw_libs / "usr" / "lib",
        pw_libs / "lib",
    )
    for cand in preferred:
        if cand.is_dir():
            s = str(cand.resolve())
            if s not in seen:
                seen.add(s)
                dirs.append(s)
    for so_file in pw_libs.rglob("*.so*"):
        if so_file.is_file() or so_file.is_symlink():
            p = str(so_file.parent.resolve())
            if p not in seen:
                seen.add(p)
                dirs.append(p)
                if len(dirs) >= 24:
                    break
    return dirs


def build_disk_safe_env(bin_dir: Path | None = None) -> dict[str, str]:
    """Construye variables de entorno con temporales y cachés fuera de /tmp (tmpfs)."""
    base = _disk_base_dir(bin_dir)
    tmp_dir = Path(os.environ.get("HYDRO_DISK_TMP") or (base / "tmp")).resolve()
    cache_dir = Path(os.environ.get("XDG_CACHE_HOME") or (base / ".cache")).resolve()
    pw_dir = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or (base / ".playwright")).resolve()
    pip_cache = cache_dir / "pip"
    xdg_config = cache_dir / "config"
    xdg_data = cache_dir / "data"
    npm_cache = cache_dir / "npm"

    # Si TMPDIR actual apunta a /tmp, forzar la ruta en disco real
    current_tmp = os.environ.get("TMPDIR", "").strip()
    if not current_tmp or current_tmp.startswith("/tmp") or current_tmp.startswith("/var/tmp"):
        selected_tmp = tmp_dir
    else:
        selected_tmp = Path(current_tmp).resolve()

    selected_tmp.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    pip_cache.mkdir(parents=True, exist_ok=True)
    xdg_config.mkdir(parents=True, exist_ok=True)
    xdg_data.mkdir(parents=True, exist_ok=True)
    npm_cache.mkdir(parents=True, exist_ok=True)
    pw_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["TMPDIR"] = str(selected_tmp)
    env["TEMP"] = str(selected_tmp)
    env["TMP"] = str(selected_tmp)
    env["XDG_CACHE_HOME"] = str(cache_dir)
    env["XDG_CONFIG_HOME"] = str(xdg_config)
    env["XDG_DATA_HOME"] = str(xdg_data)
    env["PIP_CACHE_DIR"] = str(pip_cache)
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(pw_dir)
    env["PLAYWRIGHT_SKIP_BROWSER_GC"] = "1"
    # Previene que Node.js (driver interno de Playwright) use /tmp
    env["npm_config_cache"] = str(npm_cache)
    # Evita bloqueos de Chromium/GLib intentando conectar a D-Bus de sesión en contenedores
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", "disabled:")

    lib_dirs = _pw_libs_dirs(base)
    if lib_dirs:
        existing_ld = [p for p in env.get("LD_LIBRARY_PATH", "").split(os.pathsep) if p]
        merged_ld = [*lib_dirs, *[p for p in existing_ld if p not in lib_dirs]]
        env["LD_LIBRARY_PATH"] = os.pathsep.join(merged_ld)
    return env


def _prepend_bin_to_path(bin_dir: Path) -> None:
    bin_str = str(bin_dir.resolve())
    current_path = os.environ.get("PATH", "")
    parts = [p for p in current_path.split(os.pathsep) if p]
    if bin_str not in parts:
        os.environ["PATH"] = os.pathsep.join([bin_str, *parts]) if parts else bin_str


def _make_executable(path: Path) -> None:
    if path.exists():
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _download_file(url: str, dest: Path, timeout: int = 180) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "HydroCompress/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out, length=256 * 1024)


def _detect_ffmpeg_pair(bin_dir: Path) -> tuple[str | None, str | None]:
    _prepend_bin_to_path(bin_dir)
    local_ff = bin_dir / "ffmpeg"
    local_fp = bin_dir / "ffprobe"
    ff = str(local_ff) if local_ff.is_file() else shutil.which("ffmpeg")
    fp = str(local_fp) if local_fp.is_file() else shutil.which("ffprobe")
    return ff, fp


def ensure_ffmpeg(bin_dir: Path) -> tuple[str | None, str | None]:
    """Garantiza ffmpeg y ffprobe en ./bin/ sin usar /tmp."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    ff, fp = _detect_ffmpeg_pair(bin_dir)
    if ff and fp:
        return ff, fp

    if sys.platform != "linux":
        logger.warning("Auto-descarga de FFmpeg solo disponible en Linux; instala ffmpeg manualmente.")
        return ff, fp

    arch = platform.machine().lower()
    if arch in {"x86_64", "amd64"}:
        urls = [
            "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
            "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz",
        ]
    elif arch in {"aarch64", "arm64"}:
        urls = [
            "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linuxarm64-gpl.tar.xz",
            "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-arm64-static.tar.xz",
        ]
    else:
        logger.warning("Arquitectura no soportada para descarga automática de FFmpeg: %s", arch)
        return ff, fp

    disk_tmp = Path(build_disk_safe_env(bin_dir)["TMPDIR"]) / "ffmpeg_dl"
    disk_tmp.mkdir(parents=True, exist_ok=True)
    archive_path = disk_tmp / "ffmpeg.tar.xz"

    try:
        for url in urls:
            try:
                logger.info("Descargando FFmpeg estático en disco (%s)...", url)
                _download_file(url, archive_path, timeout=240)
                with tarfile.open(archive_path, mode="r:xz") as tf:
                    for member in tf.getmembers():
                        if not member.isfile():
                            continue
                        base = Path(member.name).name
                        if base in {"ffmpeg", "ffprobe"}:
                            target = bin_dir / base
                            src = tf.extractfile(member)
                            if src is not None:
                                with src, target.open("wb") as dst:
                                    shutil.copyfileobj(src, dst)
                                _make_executable(target)
                ff, fp = _detect_ffmpeg_pair(bin_dir)
                if ff and fp:
                    logger.info("FFmpeg y FFprobe instalados correctamente en %s", bin_dir)
                    return ff, fp
            except Exception as exc:
                logger.warning("Fallo descargando FFmpeg desde %s: %s", url, exc)
    finally:
        shutil.rmtree(disk_tmp, ignore_errors=True)

    return _detect_ffmpeg_pair(bin_dir)


def _register_local_site_packages(base: Path) -> None:
    """Registra .local/lib/pythonX.Y/site-packages en sys.path e invalida caché de imports."""
    import importlib
    import site

    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    candidates = [
        base / ".local" / "lib" / py_ver / "site-packages",
        Path("/home/container/.local/lib") / py_ver / "site-packages",
    ]
    for cand in candidates:
        if cand.is_dir() and str(cand) not in sys.path:
            site.addsitedir(str(cand))
    importlib.invalidate_caches()


def _detect_ytdlp(bin_dir: Path) -> str | None:
    _prepend_bin_to_path(bin_dir)
    local_bin = bin_dir / "yt-dlp"
    if local_bin.is_file():
        return str(local_bin)
    found = shutil.which("yt-dlp")
    if found:
        return found
    if importlib.util.find_spec("yt_dlp") is not None:
        return f"{sys.executable} -m yt_dlp"
    return None


def ensure_ytdlp(bin_dir: Path) -> str | None:
    """Devuelve comando yt-dlp disponible o descarga el binario standalone en ./bin/."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    existing = _detect_ytdlp(bin_dir)
    if existing:
        return existing

    if sys.platform == "linux":
        arch = platform.machine().lower()
        asset = "yt-dlp_linux_aarch64" if arch in {"aarch64", "arm64"} else "yt-dlp_linux"
        url = f"https://github.com/yt-dlp/yt-dlp/releases/latest/download/{asset}"
        dest = bin_dir / "yt-dlp"
        try:
            _download_file(url, dest, timeout=120)
            _make_executable(dest)
            return str(dest)
        except Exception as exc:
            logger.warning("No se pudo descargar binario yt-dlp: %s", exc)

    env = build_disk_safe_env(bin_dir)
    base = _disk_base_dir(bin_dir)
    for extra in (["--prefix", str(base / ".local")], ["--user"], []):
        cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", *extra, "yt-dlp[default]"]
        try:
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
            if res.returncode == 0:
                _register_local_site_packages(base)
                return _detect_ytdlp(bin_dir)
        except Exception:
            logger.warning("Error instalando yt-dlp con pip", exc_info=True)
            continue
    return _detect_ytdlp(bin_dir)


_YTDLP_FLAG_CACHE: dict[tuple[str, float, str], bool] = {}
_JS_RUNTIME_VERSION_CACHE: dict[tuple[str, float], tuple[str, tuple[int, int, int] | None]] = {}
_DENO_MIN_VERSION = (2, 3, 0)
_NODE_MIN_VERSION = (20, 0, 0)
_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


def _parse_semver(text: str) -> tuple[int, int, int] | None:
    m = _SEMVER_RE.search(text or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def get_js_runtime_version(name: str, exe_path: str) -> tuple[str, tuple[int, int, int] | None]:
    """Obtiene la versión de un runtime JS (deno/node), cacheada por ruta y mtime."""
    raw = (exe_path or "").strip()
    if not raw:
        return "", None
    p = Path(raw)
    mtime = 0.0
    if p.is_file():
        try:
            mtime = p.stat().st_mtime
        except OSError as exc:
            logger.debug("No se pudo leer mtime de runtime JS %s: %s", p, exc)
    cache_key = (raw, mtime)
    cached = _JS_RUNTIME_VERSION_CACHE.get(cache_key)
    if cached is not None:
        return cached
    ver_str = ""
    ver_tuple: tuple[int, int, int] | None = None
    try:
        res = subprocess.run([raw, "--version"], capture_output=True, text=True, timeout=8)
        out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
        if res.returncode == 0 and out:
            first = out.splitlines()[0].strip()
            ver_tuple = _parse_semver(first)
            if ver_tuple is not None:
                ver_str = f"{ver_tuple[0]}.{ver_tuple[1]}.{ver_tuple[2]}"
            else:
                ver_str = first[:32]
    except Exception as exc:
        logger.debug("No se pudo consultar versión de %s (%s): %s", name, raw, exc)
    result = (ver_str, ver_tuple)
    _JS_RUNTIME_VERSION_CACHE[cache_key] = result
    return result


def is_js_runtime_supported(name: str, version_tuple: tuple[int, int, int] | None) -> bool:
    """Valida si el runtime JS cumple el mínimo requerido por yt-dlp EJS."""
    if version_tuple is None:
        return False
    low = (name or "").lower()
    if low == "deno":
        return version_tuple >= _DENO_MIN_VERSION
    if low == "node":
        return version_tuple >= _NODE_MIN_VERSION
    return False


def _iter_js_runtime_candidates(bin_dir: Path | None = None) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(name: str, path_str: str | None) -> None:
        if not path_str:
            return
        norm = str(Path(path_str))
        if norm not in seen:
            seen.add(norm)
            candidates.append((name, norm))

    if bin_dir is not None:
        _prepend_bin_to_path(bin_dir)
        local_deno = bin_dir / "deno"
        if local_deno.is_file() and os.access(local_deno, os.X_OK):
            _add("deno", str(local_deno))
    for name in ("deno", "node"):
        _add(name, shutil.which(name))
    try:
        user_deno = Path.home() / ".deno" / "bin" / "deno"
        if user_deno.is_file() and os.access(user_deno, os.X_OK):
            _add("deno", str(user_deno))
    except (OSError, RuntimeError) as exc:
        logger.debug("No se pudo comprobar ~/.deno/bin/deno: %s", exc)
    return candidates


def detect_js_runtime(bin_dir: Path | None = None) -> tuple[str, str] | None:
    """Detecta un runtime JavaScript (deno o node) para retos EJS de yt-dlp.

    Prioriza un runtime compatible con EJS (deno >= 2.3.0, node >= 20.0.0)
    sobre versiones antiguas (p. ej. Node 18 de Debian Bookworm).
    """
    candidates = _iter_js_runtime_candidates(bin_dir)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    for name, path_str in candidates:
        _, ver_tuple = get_js_runtime_version(name, path_str)
        if is_js_runtime_supported(name, ver_tuple):
            return name, path_str
    return candidates[0]


def ensure_deno(bin_dir: Path) -> tuple[str, str] | None:
    """Garantiza un binario Deno compatible (>=2.3.0) en ./bin/ (rootless, fuera de /tmp)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    _prepend_bin_to_path(bin_dir)

    for name, path_str in _iter_js_runtime_candidates(bin_dir):
        if name == "deno":
            ver_str, ver_tuple = get_js_runtime_version(name, path_str)
            if is_js_runtime_supported(name, ver_tuple):
                logger.info("Deno verificado para yt-dlp EJS: %s (v%s)", path_str, ver_str)
                return name, path_str
            if ver_str:
                logger.warning("Deno en %s es antiguo (v%s < 2.3.0); se descargará versión reciente en %s.", path_str, ver_str, bin_dir)

    if sys.platform != "linux":
        logger.warning("Auto-descarga de Deno solo disponible en Linux; instala Deno >=2.3.0 manualmente.")
        return detect_js_runtime(bin_dir)

    arch = platform.machine().lower()
    if arch in {"x86_64", "amd64"}:
        asset = "deno-x86_64-unknown-linux-gnu.zip"
    elif arch in {"aarch64", "arm64"}:
        asset = "deno-aarch64-unknown-linux-gnu.zip"
    else:
        logger.warning("Arquitectura no soportada para descarga automática de Deno: %s", arch)
        return detect_js_runtime(bin_dir)

    url = f"https://github.com/denoland/deno/releases/latest/download/{asset}"
    disk_tmp = Path(build_disk_safe_env(bin_dir)["TMPDIR"]) / "deno_dl"
    disk_tmp.mkdir(parents=True, exist_ok=True)
    zip_path = disk_tmp / asset
    tmp_bin = bin_dir / "deno.new"
    dest = bin_dir / "deno"

    try:
        logger.info("Descargando Deno oficial en disco (%s)...", url)
        _download_file(url, zip_path, timeout=180)
        with zipfile.ZipFile(zip_path) as zf:
            if "deno" not in zf.namelist():
                raise RuntimeError("El archivo descargado de Deno no contiene el binario 'deno'.")
            with zf.open("deno") as src, tmp_bin.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=256 * 1024)
        _make_executable(tmp_bin)
        ver_str, ver_tuple = get_js_runtime_version("deno", str(tmp_bin))
        if not is_js_runtime_supported("deno", ver_tuple):
            raise RuntimeError(f"Deno descargado no superó verificación de versión (obtenido={ver_str or 'desconocido'}).")
        tmp_bin.replace(dest)
        _JS_RUNTIME_VERSION_CACHE.clear()
        final_ver, _ = get_js_runtime_version("deno", str(dest))
        logger.info("Deno instalado y verificado correctamente: %s (v%s)", dest, final_ver)
        return "deno", str(dest)
    except Exception as exc:
        logger.warning("No se pudo instalar/verificar Deno rootless en %s: %s", bin_dir, exc)
        if tmp_bin.exists():
            try:
                tmp_bin.unlink()
            except OSError as unlink_exc:
                logger.debug("No se pudo limpiar %s: %s", tmp_bin, unlink_exc)
    finally:
        shutil.rmtree(disk_tmp, ignore_errors=True)

    return detect_js_runtime(bin_dir)


def ytdlp_remote_components_args(ytdlp: str) -> list[str]:
    """Devuelve ['--remote-components', 'ejs:github'] solo si el binario yt-dlp soporta la bandera."""
    cmd_str = (ytdlp or "").strip()
    if not cmd_str:
        return []
    parts = shlex.split(cmd_str)
    if not parts:
        return []
    mtime = 0.0
    exe_path = Path(parts[0])
    if exe_path.is_file():
        try:
            mtime = exe_path.stat().st_mtime
        except OSError as exc:
            logger.debug("No se pudo leer mtime de yt-dlp %s: %s", exe_path, exc)
    cache_key = (cmd_str, mtime, "--remote-components")
    supported = _YTDLP_FLAG_CACHE.get(cache_key)
    if supported is None:
        try:
            res = subprocess.run(
                [*parts, "--help"],
                capture_output=True,
                text=True,
                timeout=8,
            )
            help_txt = (res.stdout or "") + "\n" + (res.stderr or "")
            supported = "--remote-components" in help_txt
        except Exception as exc:
            logger.warning("No se pudo verificar soporte --remote-components en yt-dlp: %s", exc)
            supported = False
        _YTDLP_FLAG_CACHE[cache_key] = supported
    return ["--remote-components", "ejs:github"] if supported else []


def _has_bgutil_pot_plugin() -> bool:
    for mod in (
        "bgutil_ytdlp_pot_provider",
        "yt_dlp_plugins.extractor.getpot_bgutil",
        "yt_dlp_plugins.extractor.getpot_bgutil_http",
        "yt_dlp_plugins.extractor.getpot_bgutil_script",
    ):
        try:
            if importlib.util.find_spec(mod) is not None:
                return True
        except (ImportError, ValueError) as exc:
            logger.debug("No se pudo inspeccionar módulo PO Token %s: %s", mod, exc)
    return False


def detect_bgutil_pot_args() -> list[str]:
    """Devuelve argumentos opcionales de PO Token anónimo si bgutil está instalado/configurado."""
    args: list[str] = []
    pot_url = os.getenv("YTDLP_POT_SERVER_URL", "").strip()
    pot_script_home = os.getenv("YTDLP_POT_SCRIPT_HOME", "").strip()
    if pot_url:
        if pot_url.startswith(("http://", "https://")) and "?" not in pot_url:
            args.extend(["--extractor-args", f"youtubepot-bgutilhttp:base_url={pot_url.rstrip('/')}"])
        else:
            logger.warning("YTDLP_POT_SERVER_URL ignorada por esquema no permitido o query en URL.")
    elif pot_script_home and Path(pot_script_home).is_dir():
        args.extend(["--extractor-args", f"youtubepot-bgutilscript:server_home={pot_script_home}"])
    elif not _has_bgutil_pot_plugin():
        return []
    return args


def has_bgutil_pot_support() -> bool:
    """Indica si hay un proveedor PO Token bgutil instalado o configurado."""
    if os.getenv("YTDLP_POT_SERVER_URL", "").strip():
        return True
    pot_script_home = os.getenv("YTDLP_POT_SCRIPT_HOME", "").strip()
    if pot_script_home and Path(pot_script_home).is_dir():
        return True
    return _has_bgutil_pot_plugin()


_YTDLP_VERSION_CACHE: dict[tuple[str, float], str] = {}


def get_ytdlp_version(ytdlp: str) -> str:
    """Devuelve la versión real del binario/módulo yt-dlp (cacheada por ruta y mtime)."""
    cmd_str = (ytdlp or "").strip()
    if not cmd_str:
        return ""
    parts = shlex.split(cmd_str)
    if not parts:
        return ""
    mtime = 0.0
    exe_path = Path(parts[0])
    if exe_path.is_file():
        try:
            mtime = exe_path.stat().st_mtime
        except OSError as exc:
            logger.debug("No se pudo leer mtime de yt-dlp %s: %s", exe_path, exc)
    cache_key = (cmd_str, mtime)
    cached = _YTDLP_VERSION_CACHE.get(cache_key)
    if cached is not None:
        return cached
    version = ""
    try:
        res = subprocess.run([*parts, "--version"], capture_output=True, text=True, timeout=8)
        if res.returncode == 0:
            version = (res.stdout or "").strip().splitlines()[0][:32]
    except Exception as exc:
        logger.warning("No se pudo obtener versión de yt-dlp: %s", exc)
    _YTDLP_VERSION_CACHE[cache_key] = version
    return version


def build_ytdlp_youtube_args(
    ytdlp: str,
    *,
    include_remote_components: bool = True,
    bin_dir: Path | None = None,
) -> list[str]:
    """Construye los argumentos modernos compartidos de yt-dlp para YouTube/EJS."""
    args: list[str] = []
    js_rt = detect_js_runtime(bin_dir)
    if js_rt:
        args.extend(["--js-runtimes", f"{js_rt[0]}:{js_rt[1]}"])
    if include_remote_components:
        args.extend(ytdlp_remote_components_args(ytdlp))
    args.extend(detect_bgutil_pot_args())
    return args


def _is_pip_ytdlp_wrapper(path: Path) -> bool:
    """Detecta si un script yt-dlp en PATH/.local/bin es un wrapper de pip (no binario standalone)."""
    try:
        with path.open("rb") as fh:
            head = fh.read(160)
        return head.startswith(b"#!") and b"python" in head.lower()
    except OSError as exc:
        logger.debug("No se pudo inspeccionar cabecera de %s: %s", path, exc)
        return False


def _invalidate_ytdlp_caches() -> None:
    _YTDLP_FLAG_CACHE.clear()
    _YTDLP_VERSION_CACHE.clear()


def verify_ytdlp_runtime(bin_dir: Path) -> dict[str, object]:
    """Verifica el ejecutable exacto de yt-dlp, su versión, runtime JS y posibles copias sombreadas."""
    cmd = _detect_ytdlp(bin_dir)
    resolved_path = ""
    if cmd:
        parts = shlex.split(cmd)
        if len(parts) == 1:
            resolved_path = str(Path(parts[0]).resolve()) if Path(parts[0]).exists() else parts[0]
        elif "-m" in parts and "yt_dlp" in parts:
            spec = importlib.util.find_spec("yt_dlp")
            origin = getattr(spec, "origin", None) if spec is not None else None
            resolved_path = f"{parts[0]} -m yt_dlp ({origin or 'site-packages'})"
        else:
            resolved_path = cmd

    # Detectar otras copias de yt-dlp en PATH / ./bin / .local/bin para alertar si hay sombreado
    discovered: list[str] = []
    seen_norm: set[str] = set()
    base = _disk_base_dir(bin_dir)
    candidates = [
        bin_dir / "yt-dlp",
        base / ".local" / "bin" / "yt-dlp",
    ]
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if d:
            candidates.append(Path(d) / "yt-dlp")
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            rp = str(cand.resolve())
            if rp not in seen_norm:
                seen_norm.add(rp)
                discovered.append(rp)
    shadowed = [p for p in discovered if p != resolved_path]

    yt_ver = get_ytdlp_version(cmd) if cmd else ""
    ejs_ok = bool(ytdlp_remote_components_args(cmd)) if cmd else False
    js_rt = detect_js_runtime(bin_dir)
    js_name, js_path = js_rt if js_rt else ("", "")
    js_ver, js_tuple = get_js_runtime_version(js_name, js_path) if js_rt else ("", None)
    js_ok = is_js_runtime_supported(js_name, js_tuple) if js_rt else False

    return {
        "cmd": cmd or "",
        "resolved_path": resolved_path,
        "version": yt_ver,
        "ejs_ok": ejs_ok,
        "pot_ok": has_bgutil_pot_support(),
        "js_name": js_name,
        "js_path": js_path,
        "js_version": js_ver,
        "js_supported": js_ok,
        "shadowed_paths": shadowed,
    }


def _ytdlp_update_marker_path(bin_dir: Path, data_dir: Path | None = None) -> Path | None:
    target_dir = data_dir if data_dir is not None else (bin_dir.resolve().parent / "data")
    low_parts = {p.lower() for p in target_dir.parts}
    if "public" in low_parts or "assets" in low_parts:
        logger.warning("Ruta de marcador de actualización yt-dlp rechazada por estar en carpeta pública.")
        return None
    return target_dir / "ytdlp_update_state.json"


def maybe_update_ytdlp(
    bin_dir: Path,
    *,
    data_dir: Path | None = None,
    cooldown_sec: float = 86400.0,
    force: bool = False,
) -> tuple[bool, str]:
    """Actualiza yt-dlp una vez cada cooldown_sec segundos (por defecto 24 h) sin intervención manual."""
    import json
    import time

    existing = _detect_ytdlp(bin_dir)
    if not existing:
        return False, "yt-dlp no está instalado."

    marker = _ytdlp_update_marker_path(bin_dir, data_dir=data_dir)
    now = time.time()
    if not force and marker is not None and marker.is_file():
        try:
            state = json.loads(marker.read_text(encoding="utf-8", errors="replace"))
            last_ts = float(state.get("last_attempt_ts", 0.0) or 0.0)
            if cooldown_sec > 0 and (now - last_ts) < cooldown_sec:
                return False, "actualización reciente en cooldown"
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("No se pudo leer marcador de actualización yt-dlp %s: %s", marker, exc)

    def _save_marker(ok: bool, detail: str) -> None:
        if marker is None:
            return
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            tmp = marker.with_suffix(".tmp")
            payload = {"last_attempt_ts": now, "ok": bool(ok), "detail": detail[:200]}
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(marker)
        except OSError as exc:
            logger.warning("No se pudo guardar marcador de actualización yt-dlp %s: %s", marker, exc)

    env = build_disk_safe_env(bin_dir)
    local_bin = bin_dir / "yt-dlp"
    try:
        # Los binarios standalone reales se actualizan con '-U'; los wrappers
        # generados por pip deben actualizarse con 'pip install -U' para no
        # fallar ni dejar desalineado el paquete que realmente ejecuta el bot.
        existing_parts = shlex.split(existing)
        standalone_path = Path(existing_parts[0]) if len(existing_parts) == 1 else None
        is_pip_script = standalone_path is not None and standalone_path.is_file() and _is_pip_ytdlp_wrapper(standalone_path)
        if standalone_path is not None and standalone_path.is_file() and not is_pip_script:
            res = subprocess.run([str(standalone_path), "-U"], env=env, capture_output=True, text=True, timeout=180)
            out_msg = (res.stdout or res.stderr or "").strip()
            low_out = out_msg.lower()
            if res.returncode != 0 and ("installed yt-dlp with pip" in low_out or "wheel from pypi" in low_out):
                logger.info("yt-dlp en %s proviene de pip; se actualizará vía pip.", standalone_path)
            else:
                ok = res.returncode == 0
                detail = out_msg.splitlines()[-1][:180] if out_msg else ("actualizado" if ok else f"rc={res.returncode}")
                if ok:
                    _invalidate_ytdlp_caches()
                else:
                    logger.warning("Falló auto-actualización binaria de yt-dlp (%s): %s", standalone_path, detail)
                _save_marker(ok, detail)
                return ok, detail

        base = _disk_base_dir(bin_dir)
        for extra in (["--prefix", str(base / ".local")], ["--user"], []):
            cmd = [sys.executable, "-m", "pip", "install", "-U", "--no-cache-dir", "--quiet", *extra, "yt-dlp[default]"]
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
            if res.returncode == 0:
                _register_local_site_packages(base)
                local_bin_dir = base / ".local" / "bin"
                if local_bin_dir.is_dir():
                    _prepend_bin_to_path(local_bin_dir)
                _invalidate_ytdlp_caches()
                detail = "yt-dlp actualizado vía pip"
                _save_marker(True, detail)
                return True, detail
            last_err = (res.stderr or res.stdout or "").strip()[:180]
            logger.warning("Intento pip -U yt-dlp falló (%s): %s", " ".join(extra) or "default", last_err)
        _save_marker(False, "no se pudo actualizar vía pip")
        return False, "no se pudo actualizar vía pip"
    except Exception as exc:
        logger.warning("Error inesperado auto-actualizando yt-dlp: %s", exc)
        _save_marker(False, str(exc)[:180])
        return False, str(exc)[:180]


def has_curl_cffi() -> bool:
    return importlib.util.find_spec("curl_cffi") is not None


def ensure_curl_cffi(bin_dir: Path | None = None) -> bool:
    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    if has_curl_cffi():
        return True
    env = build_disk_safe_env(bin_dir)
    for extra in (["--prefix", str(base / ".local")], ["--user"], []):
        cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", *extra, "curl-cffi>=0.7.0"]
        try:
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=240)
            if res.returncode == 0:
                _register_local_site_packages(base)
                if has_curl_cffi():
                    return True
        except Exception:
            logger.warning("Error instalando curl-cffi con pip", exc_info=True)
            continue
    return has_curl_cffi()


def _detect_7zz(bin_dir: Path) -> str | None:
    _prepend_bin_to_path(bin_dir)
    for candidate in (bin_dir / "7zz", bin_dir / "7z"):
        if candidate.is_file():
            return str(candidate)
    for name in ("7zz", "7z", "7za"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _detect_rar(bin_dir: Path) -> str | None:
    """Detecta el binario oficial rar de RARLab (capaz de crear y extraer archivos .rar)."""
    _prepend_bin_to_path(bin_dir)
    candidate = bin_dir / "rar"
    if candidate.is_file():
        return str(candidate)
    return shutil.which("rar")


def _detect_unrar(bin_dir: Path) -> str | None:
    """Detecta unrar o rar de RARLab para extracción de archivos .rar/.rar5."""
    _prepend_bin_to_path(bin_dir)
    for candidate in (bin_dir / "unrar", bin_dir / "rar"):
        if candidate.is_file():
            return str(candidate)
    for name in ("unrar", "rar"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _resolve_rar_urls() -> list[str]:
    """Devuelve URLs oficiales de RARLab Linux x64 (rar + unrar) con versiones de respaldo."""
    versions = ("730", "720", "713", "712", "701", "624")
    return [f"https://www.rarlab.com/rar/rarlinux-x64-{ver}.tar.gz" for ver in versions]


def ensure_rar(bin_dir: Path) -> str | None:
    """Garantiza el binario oficial rar (y unrar) de RARLab en ./bin/ para crear archivos .rar en Linux x64."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    found = _detect_rar(bin_dir)
    if found:
        return found
    if sys.platform != "linux":
        return None

    arch = platform.machine().lower()
    if arch not in {"x86_64", "amd64"}:
        logger.warning(
            "RARLab no ofrece binario oficial rar CLI para arquitectura %s (solo Linux x86_64).",
            arch,
        )
        return None

    disk_tmp = Path(build_disk_safe_env(bin_dir)["TMPDIR"]) / "rar_dl"
    disk_tmp.mkdir(parents=True, exist_ok=True)
    archive_path = disk_tmp / "rarlinux.tar.gz"
    try:
        for url in _resolve_rar_urls():
            try:
                _download_file(url, archive_path, timeout=120)
                extracted_any = False
                with tarfile.open(archive_path, mode="r:gz") as tf:
                    for member in tf.getmembers():
                        if not member.isfile():
                            continue
                        bname = Path(member.name).name
                        if bname not in {"rar", "unrar"}:
                            continue
                        src = tf.extractfile(member)
                        if src is None:
                            continue
                        target = bin_dir / bname
                        with src, target.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        _make_executable(target)
                        extracted_any = True
                if extracted_any and (bin_dir / "rar").is_file():
                    logger.info("RARLab rar/unrar instalados correctamente en %s (desde %s)", bin_dir, url)
                    return str(bin_dir / "rar")
            except Exception as exc:
                logger.warning("Fallo descargando rar de RARLab desde %s: %s", url, exc)
    finally:
        shutil.rmtree(disk_tmp, ignore_errors=True)
    return _detect_rar(bin_dir)


def ensure_unrar(bin_dir: Path) -> str | None:
    """Garantiza unrar o rar en ./bin/ para extraer archivos .rar/.rar5."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    found = _detect_unrar(bin_dir)
    if found:
        return found
    ensure_rar(bin_dir)
    return _detect_unrar(bin_dir)


def _resolve_7zz_urls(arch_suffix: str) -> list[str]:
    """Genera URLs actualizadas de 7zz/7zzs estático desde el repositorio oficial ip7z/7zip y 7-zip.org."""
    urls: list[str] = []
    try:
        req = urllib.request.Request(
            "https://github.com/ip7z/7zip/releases/latest",
            headers={"User-Agent": "Mozilla/5.0"},
            method="HEAD",
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            final_url = resp.geturl() or ""
        m_tag = re.search(r"/tag/([^/?#]+)$", final_url)
        if m_tag:
            tag = m_tag.group(1)
            compact = tag.replace(".", "")
            urls.append(f"https://github.com/ip7z/7zip/releases/download/{tag}/7z{compact}-linux-{arch_suffix}.tar.xz")
            urls.append(f"https://www.7-zip.org/a/7z{compact}-linux-{arch_suffix}.tar.xz")
    except Exception as exc:
        logger.debug("No se pudo consultar último tag de 7-Zip en GitHub: %s", exc)

    for fallback_tag in ("26.06", "25.01", "24.09"):
        compact = fallback_tag.replace(".", "")
        for cand in (
            f"https://github.com/ip7z/7zip/releases/download/{fallback_tag}/7z{compact}-linux-{arch_suffix}.tar.xz",
            f"https://www.7-zip.org/a/7z{compact}-linux-{arch_suffix}.tar.xz",
        ):
            if cand not in urls:
                urls.append(cand)
    return urls


def ensure_7zz(bin_dir: Path) -> str | None:
    """Garantiza 7zz estático en ./bin/ para comprimir y descomprimir .7z, .zip, .rar y .tar sin root."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    found = _detect_7zz(bin_dir)
    if found:
        return found
    if sys.platform != "linux":
        return None

    arch = platform.machine().lower()
    if arch in {"x86_64", "amd64"}:
        arch_suffix = "x64"
    elif arch in {"aarch64", "arm64"}:
        arch_suffix = "arm64"
    elif arch in {"armv7l", "armhf", "arm"}:
        arch_suffix = "arm"
    else:
        return None

    urls = _resolve_7zz_urls(arch_suffix)
    disk_tmp = Path(build_disk_safe_env(bin_dir)["TMPDIR"]) / "7zz_dl"
    disk_tmp.mkdir(parents=True, exist_ok=True)
    archive_path = disk_tmp / "7zz.tar.xz"
    try:
        for url in urls:
            try:
                _download_file(url, archive_path, timeout=120)
                with tarfile.open(archive_path, mode="r:xz") as tf:
                    members_by_name = {
                        Path(m.name).name: m
                        for m in tf.getmembers()
                        if m.isfile() and Path(m.name).name in {"7zzs", "7zz"}
                    }
                    # Preferir 7zzs (totalmente estático) frente a 7zz dinámico
                    chosen = members_by_name.get("7zzs") or members_by_name.get("7zz")
                    if chosen is not None:
                        src = tf.extractfile(chosen)
                        if src is not None:
                            target = bin_dir / "7zz"
                            with src, target.open("wb") as dst:
                                shutil.copyfileobj(src, dst)
                            _make_executable(target)
                            logger.info("7zz (%s) instalado correctamente en %s", Path(chosen.name).name, target)
                            return str(target)
            except Exception as exc:
                logger.warning("Fallo descargando 7zz desde %s: %s", url, exc)
    finally:
        shutil.rmtree(disk_tmp, ignore_errors=True)
    return _detect_7zz(bin_dir)


def has_mega_crypto() -> bool:
    for mod_name in ("Cryptodome.Cipher.AES", "Crypto.Cipher.AES", "cryptography.hazmat.primitives.ciphers"):
        try:
            if importlib.util.find_spec(mod_name) is not None:
                return True
        except Exception:
            continue
    return False


def ensure_mega_crypto(bin_dir: Path | None = None) -> bool:
    """Garantiza pycryptodomex (o cryptography) fuera de /tmp para descifrar enlaces de Mega."""
    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    if has_mega_crypto():
        return True
    env = build_disk_safe_env(bin_dir)
    for pkg_spec in ("pycryptodomex>=3.20", "cryptography>=42.0"):
        for extra in (["--prefix", str(base / ".local")], ["--user"], []):
            cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", *extra, pkg_spec]
            try:
                res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=240)
                if res.returncode == 0:
                    _register_local_site_packages(base)
                    if has_mega_crypto():
                        logger.info("Soporte criptográfico para Mega (%s) listo.", pkg_spec)
                        return True
            except Exception:
                logger.warning("Error instalando %s con pip", pkg_spec, exc_info=True)
                continue
    return has_mega_crypto()


def has_shazamio() -> bool:
    return importlib.util.find_spec("shazamio") is not None


def ensure_shazamio(bin_dir: Path | None = None) -> bool:
    """Garantiza shazamio fuera de /tmp para reconocer canciones en videos de redes sociales."""
    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    if has_shazamio():
        return True
    env = build_disk_safe_env(bin_dir)
    for extra in (["--prefix", str(base / ".local")], ["--user"], []):
        cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", *extra, "shazamio"]
        try:
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=240)
            if res.returncode == 0:
                _register_local_site_packages(base)
                if has_shazamio():
                    logger.info("Reconocimiento de canciones (shazamio) listo.")
                    return True
        except Exception:
            logger.warning("Error instalando shazamio con pip", exc_info=True)
            continue
    return has_shazamio()


def has_tgcrypto() -> bool:
    return importlib.util.find_spec("tgcrypto") is not None


def ensure_tgcrypto(bin_dir: Path | None = None) -> bool:
    """Garantiza extensión C tgcrypto (o tgcrypto-c en Python >=3.12) para acelerar cifrado MTProto."""
    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    if has_tgcrypto():
        return True
    env = build_disk_safe_env(bin_dir)
    pkg_candidates = ("tgcrypto-c>=1.2.5", "tgcrypto>=1.2.5") if sys.version_info >= (3, 12) else ("tgcrypto>=1.2.5", "tgcrypto-c>=1.2.5")
    for pkg_spec in pkg_candidates:
        for extra in (["--prefix", str(base / ".local")], ["--user"], []):
            cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--quiet", *extra, pkg_spec]
            try:
                res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
                if res.returncode == 0:
                    _register_local_site_packages(base)
                    if has_tgcrypto():
                        logger.info("Extensión MTProto C (%s) instalada y activa.", pkg_spec)
                        return True
            except Exception:
                logger.debug("No se pudo instalar %s con pip", pkg_spec, exc_info=True)
                continue
    return has_tgcrypto()


def find_playwright_chromium_executable(bin_dir: Path | None = None) -> Path | None:
    """Localiza el ejecutable de Chromium o headless-shell en PLAYWRIGHT_BROWSERS_PATH."""
    env = build_disk_safe_env(bin_dir)
    pw_root = Path(env["PLAYWRIGHT_BROWSERS_PATH"])
    if not pw_root.exists():
        return None
    patterns = (
        "chromium_headless_shell-*/chrome-linux/headless_shell",
        "chromium_headless_shell-*/chrome-linux64/headless_shell",
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-headless-shell-linux-arm64/chrome-headless-shell",
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-linux64/chrome",
    )
    for pat in patterns:
        matches = sorted(pw_root.glob(pat), reverse=True)
        for cand in matches:
            if cand.is_file():
                return cand
    for binary_name in ("headless_shell", "chrome-headless-shell", "chrome"):
        for cand in sorted(pw_root.rglob(binary_name), reverse=True):
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand
    return None


def find_full_chromium_executable(bin_dir: Path | None = None) -> Path | None:
    """Localiza el binario completo de Chromium (no headless-shell) en PLAYWRIGHT_BROWSERS_PATH."""
    env = build_disk_safe_env(bin_dir)
    pw_root = Path(env["PLAYWRIGHT_BROWSERS_PATH"])
    if not pw_root.exists():
        return None
    patterns = (
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-linux64/chrome",
        "chromium-*/chrome-linux-arm64/chrome",
    )
    for pat in patterns:
        for cand in sorted(pw_root.glob(pat), reverse=True):
            if cand.is_file():
                return cand
    for cand in sorted(pw_root.rglob("chrome"), reverse=True):
        if "headless_shell" in str(cand).lower():
            continue
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def is_patchright_available(bin_dir: Path | None = None) -> bool:
    """Comprueba si patchright está importable en el entorno actual o .local."""
    _register_local_site_packages(_disk_base_dir(bin_dir))
    return importlib.util.find_spec("patchright") is not None


def verify_playwright_readiness(bin_dir: Path | None = None) -> tuple[bool, Path | None, Path, bool]:
    """Comprueba paquete playwright, ejecutable Chromium real y que no resida en /tmp."""
    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    env = build_disk_safe_env(bin_dir)
    pw_root = Path(env["PLAYWRIGHT_BROWSERS_PATH"]).resolve()
    pkg_ok = importlib.util.find_spec("playwright") is not None
    exe_path = find_playwright_chromium_executable(bin_dir)
    outside_tmp = not str(pw_root).startswith(("/tmp", "/var/tmp"))
    return pkg_ok, exe_path, pw_root, outside_tmp


def _run_streamed_cmd(
    cmd: list[str],
    env: dict[str, str],
    label: str,
    timeout: int = 420,
) -> tuple[int, str]:
    """Ejecuta un subproceso transmitiendo progreso en vivo a la consola Pelican."""
    import time

    tail_lines: list[str] = []
    last_pct_log = 0.0
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        bufsize=1,
    )
    deadline = time.monotonic() + timeout
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            tail_lines.append(line)
            if len(tail_lines) > 25:
                tail_lines.pop(0)
            now = time.monotonic()
            if now > deadline:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    logger.warning("[%s] Subproceso no terminó tras kill()", label)
                return 124, "\n".join(tail_lines[-8:])
            is_progress = "%" in line or "MiB" in line or "MB" in line
            if not is_progress or (now - last_pct_log) >= 2.5 or "100%" in line:
                if is_progress:
                    last_pct_log = now
                logger.info("[%s] %s", label, line[:180])

        rem_timeout = max(5, int(deadline - time.monotonic()))
        rc = proc.wait(timeout=rem_timeout)
        return rc, "\n".join(tail_lines[-10:])
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception as exc:
                logger.debug("Error cerrando stdout de subproceso %s: %s", label, exc)
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception as exc:
                logger.debug("Error limpiando subproceso %s: %s", label, exc)


_SO_TO_DEB_CANDIDATES: dict[str, tuple[str, ...]] = {
    "libnss3.so": ("libnss3",),
    "libnssutil3.so": ("libnss3",),
    "libsmime3.so": ("libnss3",),
    "libnspr4.so": ("libnspr4",),
    "libplc4.so": ("libnspr4",),
    "libplds4.so": ("libnspr4",),
    "libatk-1.0.so.0": ("libatk1.0-0",),
    "libatk-bridge-2.0.so.0": ("libatk-bridge2.0-0", "libatk-bridge2.0-0t64"),
    "libatspi.so.0": ("libatspi2.0-0", "libatspi2.0-0t64"),
    "libcups.so.2": ("libcups2", "libcups2t64"),
    "libdrm.so.2": ("libdrm2",),
    "libgbm.so.1": ("libgbm1",),
    "libxkbcommon.so.0": ("libxkbcommon0",),
    "libxcomposite.so.1": ("libxcomposite1",),
    "libxdamage.so.1": ("libxdamage1",),
    "libxfixes.so.3": ("libxfixes3",),
    "libxrandr.so.2": ("libxrandr2",),
    "libxshmfence.so.1": ("libxshmfence1",),
    "libasound.so.2": ("libasound2", "libasound2t64"),
    "libpango-1.0.so.0": ("libpango-1.0-0",),
    "libpangocairo-1.0.so.0": ("libpangocairo-1.0-0",),
    "libcairo.so.2": ("libcairo2",),
    "libdbus-1.so.3": ("libdbus-1-3",),
    "libexpat.so.1": ("libexpat1",),
    "libglib-2.0.so.0": ("libglib2.0-0", "libglib2.0-0t64"),
    "libgobject-2.0.so.0": ("libglib2.0-0", "libglib2.0-0t64"),
    "libgio-2.0.so.0": ("libglib2.0-0", "libglib2.0-0t64"),
    "libxcb.so.1": ("libxcb1",),
    "libx11.so.6": ("libx11-6",),
    "libxext.so.6": ("libxext6",),
    "libxi.so.6": ("libxi6",),
    "libxtst.so.6": ("libxtst6",),
    "libxrender.so.1": ("libxrender1",),
    "libfontconfig.so.1": ("libfontconfig1",),
    "libfreetype.so.6": ("libfreetype6",),
    "libwayland-server.so.0": ("libwayland-server0",),
    "libwayland-client.so.0": ("libwayland-client0",),
    "libgl.so.1": ("libgl1",),
    "libegl.so.1": ("libegl1",),
    "libpciaccess.so.0": ("libpciaccess0",),
    "libudev.so.1": ("libudev1",),
}

_SKIP_DEB_PACKAGES = {
    "libc6",
    "libc-bin",
    "libgcc-s1",
    "libstdc++6",
    "dpkg",
    "bash",
    "dash",
    "coreutils",
    "debconf",
    "perl",
    "perl-base",
    "systemd",
    "init-system-helpers",
    "ucf",
    "adduser",
    "passwd",
    "tzdata",
    "ca-certificates",
    "sensible-utils",
    "base-files",
}


def find_missing_shared_libs(exe_path: Path, env: dict[str, str] | None = None) -> list[str]:
    """Ejecuta `ldd` sobre Chromium y devuelve la lista de librerías .so faltantes."""
    if sys.platform != "linux" or not exe_path.is_file():
        return []
    ldd_bin = shutil.which("ldd")
    if not ldd_bin:
        return []
    try:
        res = subprocess.run(
            [ldd_bin, str(exe_path)],
            env=env or os.environ.copy(),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
        )
    except Exception as exc:
        logger.warning("No se pudo ejecutar ldd sobre %s: %s", exe_path.name, exc)
        return []
    missing: list[str] = []
    for line in (res.stdout or "").splitlines():
        if "=> not found" in line:
            lib_name = line.strip().split("=>", 1)[0].strip()
            if lib_name and lib_name not in missing:
                missing.append(lib_name)
    return missing


def _detect_linux_distro_arch() -> tuple[str, str, str]:
    distro_id = "debian"
    codename = "bookworm"
    os_rel = Path("/etc/os-release")
    if os_rel.is_file():
        data: dict[str, str] = {}
        for ln in os_rel.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in ln:
                k, v = ln.split("=", 1)
                data[k.strip()] = v.strip().strip('"').lower()
        distro_id = data.get("ID") or distro_id
        codename = data.get("VERSION_CODENAME") or codename
    mach = platform.machine().lower()
    deb_arch = "arm64" if mach in {"aarch64", "arm64"} else "amd64"
    return distro_id, codename, deb_arch


def _extract_deb_to_dir(deb_path: Path, dest_dir: Path, bin_dir: Path | None = None) -> bool:
    dpkg_deb = shutil.which("dpkg-deb")
    if dpkg_deb:
        res = subprocess.run([dpkg_deb, "-x", str(deb_path), str(dest_dir)], capture_output=True, timeout=60)
        if res.returncode == 0:
            return True

    # Respaldo rootless con ar / 7zz si dpkg-deb no estuviera disponible
    seven_z = ensure_7zz(bin_dir or (dest_dir.parent / "telegram-bot" / "bin"))
    if seven_z:
        tmp_ex = deb_path.parent / f"ex_{deb_path.stem}"
        tmp_ex.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run([seven_z, "x", "-y", f"-o{tmp_ex}", str(deb_path)], capture_output=True, timeout=60)
            for inner in tmp_ex.glob("data.tar*"):
                if inner.suffix == ".tar" or str(inner).endswith((".tar.gz", ".tar.xz", ".tar.bz2")):
                    with tarfile.open(inner, mode="r:*") as tf:
                        dest_root = dest_dir.resolve()
                        safe_members = []
                        for member in tf.getmembers():
                            target_path = (dest_root / member.name).resolve()
                            if not target_path.is_relative_to(dest_root):
                                raise ValueError(f"Entrada TAR insegura bloqueada: {member.name}")
                            if member.issym() or member.islnk():
                                link_raw = member.linkname or ""
                                if link_raw.startswith("/"):
                                    link_target = (dest_root / link_raw.lstrip("/")).resolve()
                                else:
                                    link_target = (target_path.parent / link_raw).resolve()
                                if not link_target.is_relative_to(dest_root):
                                    raise ValueError(f"Enlace TAR inseguro bloqueado: {member.name}")
                            safe_members.append(member)
                        tf.extractall(dest_dir, members=safe_members)
                    return True
                subprocess.run([seven_z, "x", "-y", f"-o{dest_dir}", str(inner)], capture_output=True, timeout=60)
                return True
        finally:
            shutil.rmtree(tmp_ex, ignore_errors=True)
    return False


def _ensure_chromium_shared_libs(exe_path: Path, bin_dir: Path | None = None) -> tuple[bool, str]:
    """Verifica con `ldd` e instala sin root los .deb/.so faltantes para Chromium en .pw_libs."""
    env = build_disk_safe_env(bin_dir)
    missing = find_missing_shared_libs(exe_path, env)
    if not missing:
        return True, "Librerías compartidas de Chromium listas"

    logger.info(
        "Detectadas %d librería(s) faltante(s) para Chromium (%s); instalando sin root en .pw_libs...",
        len(missing),
        ", ".join(missing[:8]),
    )
    base = _disk_base_dir(bin_dir)
    pw_libs = base / ".pw_libs"
    pw_libs.mkdir(parents=True, exist_ok=True)
    disk_tmp = Path(env["TMPDIR"]) / "pw_deb_tmp"
    disk_tmp.mkdir(parents=True, exist_ok=True)

    distro_id, codename, deb_arch = _detect_linux_distro_arch()
    if distro_id == "ubuntu":
        mirror_base = "http://archive.ubuntu.com/ubuntu"
        index_urls = [
            f"{mirror_base}/dists/{codename}/main/binary-{deb_arch}/Packages.gz",
            f"{mirror_base}/dists/{codename}/universe/binary-{deb_arch}/Packages.gz",
        ]
    else:
        mirror_base = "https://deb.debian.org/debian"
        index_urls = [f"{mirror_base}/dists/{codename}/main/binary-{deb_arch}/Packages.gz"]

    pkg_index: dict[str, tuple[str, str]] = {}
    try:
        for idx_url in index_urls:
            try:
                gz_path = disk_tmp / f"Packages_{len(pkg_index)}.gz"
                _download_file(idx_url, gz_path, timeout=90)
                with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as gz:
                    cur_pkg = ""
                    cur_file = ""
                    cur_deps = ""
                    for line in gz:
                        if line == "\n":
                            if cur_pkg and cur_file and cur_pkg not in pkg_index:
                                pkg_index[cur_pkg] = (cur_file, cur_deps)
                            cur_pkg = cur_file = cur_deps = ""
                        elif line.startswith("Package:"):
                            cur_pkg = line.split(":", 1)[1].strip()
                        elif line.startswith("Filename:"):
                            cur_file = line.split(":", 1)[1].strip()
                        elif line.startswith("Depends:"):
                            cur_deps = line.split(":", 1)[1].strip()
                    if cur_pkg and cur_file and cur_pkg not in pkg_index:
                        pkg_index[cur_pkg] = (cur_file, cur_deps)
            except Exception as exc:
                logger.warning("No se pudo descargar índice de paquetes %s: %s", idx_url, exc)

        if not pkg_index:
            return False, f"No se pudo obtener índice de dependencias para {distro_id}/{codename}/{deb_arch}"

        seeds: list[str] = [
            "libnss3", "libnspr4", "libatk1.0-0", "libatk-bridge2.0-0", "libcups2",
            "libdrm2", "libxkbcommon0", "libxcomposite1", "libxdamage1", "libxfixes3",
            "libxrandr2", "libgbm1", "libasound2", "libasound2t64", "libpango-1.0-0",
            "libpangocairo-1.0-0", "libcairo2", "libdbus-1-3", "libexpat1", "libglib2.0-0",
            "libxcb1", "libx11-6", "libxext6", "libxi6", "libxtst6", "libxshmfence1",
            "libfontconfig1", "libfreetype6", "libatspi2.0-0", "libwayland-server0",
        ]
        for lib in missing:
            low = lib.lower()
            if low in _SO_TO_DEB_CANDIDATES:
                seeds.extend(_SO_TO_DEB_CANDIDATES[low])
            else:
                stem = re.sub(r"\.so(?:\.\d+)*$", "", low)
                num_m = re.search(r"\.so\.(\d+)$", low)
                if num_m:
                    seeds.append(f"{stem}{num_m.group(1)}")
                    seeds.append(f"{stem}-{num_m.group(1)}")
                seeds.append(stem)

        queue: list[str] = []
        visited: set[str] = set()
        for s in seeds:
            if s in pkg_index and s not in visited and s not in _SKIP_DEB_PACKAGES:
                visited.add(s)
                queue.append(s)

        to_install: list[str] = []
        while queue and len(to_install) < 85:
            pkg = queue.pop(0)
            to_install.append(pkg)
            _, deps_raw = pkg_index[pkg]
            for alt_group in deps_raw.split(","):
                picked = None
                for opt in alt_group.split("|"):
                    dep_name = opt.strip().split(" ", 1)[0].split(":", 1)[0].strip()
                    if dep_name in _SKIP_DEB_PACKAGES:
                        picked = None
                        break
                    if dep_name in pkg_index:
                        picked = dep_name
                        break
                if picked and picked not in visited:
                    visited.add(picked)
                    queue.append(picked)

        logger.info("Extrayendo %d paquetes .deb de dependencias Chromium en %s...", len(to_install), pw_libs)
        for pkg in to_install:
            rel_deb, _ = pkg_index[pkg]
            deb_file = disk_tmp / f"{pkg}.deb"
            try:
                _download_file(f"{mirror_base}/{rel_deb.lstrip('/')}", deb_file, timeout=60)
                _extract_deb_to_dir(deb_file, pw_libs, bin_dir=bin_dir)
            except Exception as exc:
                logger.debug("Omitiendo paquete %s: %s", pkg, exc)
            finally:
                deb_file.unlink(missing_ok=True)
    finally:
        shutil.rmtree(disk_tmp, ignore_errors=True)

    refreshed_env = build_disk_safe_env(bin_dir)
    if refreshed_env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = refreshed_env["LD_LIBRARY_PATH"]
    remaining = find_missing_shared_libs(exe_path, refreshed_env)
    if remaining:
        return False, f"Aún faltan librerías tras instalar .pw_libs: {', '.join(remaining[:10])}"
    return True, f"Librerías Chromium instaladas sin root en {pw_libs}"


def _coerce_proc_text(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _build_chromium_smoke_attempts(exe_path: Path, profile_base: Path) -> list[tuple[str, list[str]]]:
    """Construye intentos de arranque seguros en contenedor distinguiendo Chromium completo vs headless-shell."""
    exe_str = str(exe_path)
    low_str = exe_str.lower()
    is_shell = "headless_shell" in low_str or "headless-shell" in exe_path.name.lower()

    common_args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--disable-crash-reporter",
        "--disable-breakpad",
        "--disable-background-networking",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if is_shell:
        p1 = profile_base / "p1"
        p2 = profile_base / "p2"
        p1.mkdir(parents=True, exist_ok=True)
        p2.mkdir(parents=True, exist_ok=True)
        return [
            (
                "headless-shell",
                [exe_str, "--headless", *common_args, f"--user-data-dir={p1}", "--dump-dom", "about:blank"],
            ),
            (
                "headless-shell+no-zygote",
                [exe_str, "--headless", *common_args, "--no-zygote", f"--user-data-dir={p2}", "--dump-dom", "about:blank"],
            ),
        ]

    # Chromium completo (ej. Patchright chromium-1248): --headless=new sin --no-zygote evita bloqueos de arranque
    p1 = profile_base / "full_p1"
    p2 = profile_base / "full_p2"
    p1.mkdir(parents=True, exist_ok=True)
    p2.mkdir(parents=True, exist_ok=True)
    return [
        (
            "headless=new",
            [
                exe_str,
                "--headless=new",
                *common_args,
                "--disable-features=Vulkan,Translate,BackForwardCache",
                f"--user-data-dir={p1}",
                "--dump-dom",
                "about:blank",
            ],
        ),
        (
            "headless=new+single-process",
            [
                exe_str,
                "--headless=new",
                *common_args,
                "--single-process",
                "--no-zygote",
                "--disable-features=Vulkan,Translate,BackForwardCache",
                f"--user-data-dir={p2}",
                "--dump-dom",
                "about:blank",
            ],
        ),
    ]


def _smoke_test_chromium(exe_path: Path, env: dict[str, str], *, timeout_sec: int = 22) -> tuple[bool, str]:
    """Comprueba que el binario Chromium realmente arranca en el contenedor con captura clara de timeouts."""
    run_env = dict(env or {})
    run_env.setdefault("DBUS_SESSION_BUS_ADDRESS", "disabled:")
    tmp_parent = run_env.get("TMPDIR") or None
    last_err = "sin detalle"

    with tempfile.TemporaryDirectory(dir=tmp_parent, prefix="chr_smoke_") as tmp_dir:
        attempts = _build_chromium_smoke_attempts(exe_path, Path(tmp_dir))
        for label, cmd in attempts:
            try:
                res = subprocess.run(
                    cmd,
                    env=run_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=timeout_sec,
                )
                if res.returncode == 0 or "<html>" in (res.stdout or "").lower():
                    return True, f"Chromium smoke-test OK ({label})"
                err_lines = [
                    ln.strip()
                    for ln in f"{res.stderr or ''}\n{res.stdout or ''}".splitlines()
                    if ln.strip()
                ]
                tail = " | ".join(err_lines[-3:])[:200]
                last_err = f"{label} rc={res.returncode}: {tail or 'sin salida'}"
            except subprocess.TimeoutExpired as exc:
                raw_tail = (
                    _coerce_proc_text(getattr(exc, "stderr", None))
                    + "\n"
                    + _coerce_proc_text(getattr(exc, "stdout", None))
                )
                err_lines = [ln.strip() for ln in raw_tail.splitlines() if ln.strip()]
                tail = " | ".join(err_lines[-3:])[:160]
                last_err = f"Timeout tras {timeout_sec}s ({label}): {tail or 'proceso colgado sin stderr'}"
            except Exception as exc:
                last_err = f"{label}: {type(exc).__name__}: {str(exc)[:180]}"

    return False, last_err[:240]


def ensure_playwright_chromium(bin_dir: Path | None = None) -> tuple[bool, str]:
    """Instala playwright + chromium-headless-shell usando solo disco persistente (nunca /tmp)."""
    import tempfile

    env = build_disk_safe_env(bin_dir)
    for key in (
        "TMPDIR",
        "TEMP",
        "TMP",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "PIP_CACHE_DIR",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PLAYWRIGHT_SKIP_BROWSER_GC",
        "npm_config_cache",
    ):
        os.environ[key] = env[key]
    if env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH"]
    tempfile.tempdir = env["TMPDIR"]

    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    disk_tmp = Path(env["TMPDIR"])

    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    local_site = str(base / ".local" / "lib" / py_ver / "site-packages")
    if env.get("PYTHONPATH"):
        if local_site not in env["PYTHONPATH"]:
            env["PYTHONPATH"] = f"{local_site}{os.pathsep}{env['PYTHONPATH']}"
    else:
        env["PYTHONPATH"] = local_site

    if importlib.util.find_spec("playwright") is None:
        installed_pkg = False
        last_pip_err = ""
        logger.info("Instalando paquete Python 'playwright' fuera de /tmp (TMPDIR=%s)...", env["TMPDIR"])
        for extra in (["--prefix", str(base / ".local")], ["--user"], []):
            cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--progress-bar", "off", *extra, "playwright>=1.48.0"]
            try:
                rc, tail = _run_streamed_cmd(cmd, env=env, label="pip-playwright", timeout=300)
                if rc == 0:
                    _register_local_site_packages(base)
                    installed_pkg = importlib.util.find_spec("playwright") is not None
                    if installed_pkg:
                        break
                last_pip_err = tail[-220:]
            except Exception as exc:
                last_pip_err = str(exc)
        if not installed_pkg and importlib.util.find_spec("playwright") is None:
            return False, f"No se pudo instalar 'playwright' (TMPDIR={env['TMPDIR']}): {last_pip_err}"

    existing = find_playwright_chromium_executable(bin_dir)
    if existing is None:
        # Limpia restos previos de descargas fallidas antes de bajar Chromium
        for stale in disk_tmp.glob("playwright*"):
            shutil.rmtree(stale, ignore_errors=True)
        for stale in disk_tmp.glob("pw_*"):
            shutil.rmtree(stale, ignore_errors=True)

        install_attempts = [
            [sys.executable, "-m", "playwright", "install", "chromium", "--only-shell"],
            [sys.executable, "-m", "playwright", "install", "chromium"],
        ]

        last_err = ""
        try:
            for cmd in install_attempts:
                try:
                    logger.info(
                        "Instalando navegador Playwright fuera de /tmp (TMPDIR=%s, PLAYWRIGHT_BROWSERS_PATH=%s)...",
                        env["TMPDIR"],
                        env["PLAYWRIGHT_BROWSERS_PATH"],
                    )
                    rc, tail = _run_streamed_cmd(cmd, env=env, label="playwright-chromium", timeout=420)
                    if rc == 0:
                        existing = find_playwright_chromium_executable(bin_dir)
                        if existing is not None:
                            break
                    last_err = tail[-300:]
                except Exception as exc:
                    last_err = str(exc)
        finally:
            for stale in disk_tmp.glob("playwright*"):
                shutil.rmtree(stale, ignore_errors=True)
            for stale in disk_tmp.glob("pw_*"):
                shutil.rmtree(stale, ignore_errors=True)
            for stale_zip in disk_tmp.glob("*.zip"):
                stale_zip.unlink(missing_ok=True)

        if existing is None:
            return False, f"Fallo instalando Chromium: {last_err or 'error desconocido'}"

    libs_ok, libs_msg = _ensure_chromium_shared_libs(existing, bin_dir=bin_dir)
    refreshed_env = build_disk_safe_env(bin_dir)
    if not libs_ok:
        return False, f"Chromium en {existing}, pero faltan librerías del sistema: {libs_msg}"

    smoke_ok, smoke_msg = _smoke_test_chromium(existing, refreshed_env)
    if not smoke_ok:
        return False, f"Chromium en {existing} falló al arrancar: {smoke_msg}"

    return True, f"Chromium listo en {existing} ({libs_msg})"


def ensure_patchright_full_chromium(bin_dir: Path | None = None) -> tuple[bool, str]:
    """Instala patchright + Chromium completo fuera de /tmp para evadir Cloudflare Turnstile."""
    import tempfile

    env = build_disk_safe_env(bin_dir)
    for key in (
        "TMPDIR",
        "TEMP",
        "TMP",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "PIP_CACHE_DIR",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PLAYWRIGHT_SKIP_BROWSER_GC",
        "npm_config_cache",
    ):
        os.environ[key] = env[key]
    if env.get("LD_LIBRARY_PATH"):
        os.environ["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH"]
    tempfile.tempdir = env["TMPDIR"]

    base = _disk_base_dir(bin_dir)
    _register_local_site_packages(base)
    disk_tmp = Path(env["TMPDIR"])

    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    local_site = str(base / ".local" / "lib" / py_ver / "site-packages")
    if env.get("PYTHONPATH"):
        if local_site not in env["PYTHONPATH"]:
            env["PYTHONPATH"] = f"{local_site}{os.pathsep}{env['PYTHONPATH']}"
    else:
        env["PYTHONPATH"] = local_site

    if importlib.util.find_spec("patchright") is None:
        installed_pkg = False
        last_pip_err = ""
        logger.info("Instalando 'patchright' fuera de /tmp (TMPDIR=%s)...", env["TMPDIR"])
        for extra in (["--prefix", str(base / ".local")], ["--user"], []):
            cmd = [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-cache-dir",
                "--progress-bar",
                "off",
                *extra,
                "patchright>=1.50.0",
            ]
            try:
                rc, tail = _run_streamed_cmd(cmd, env=env, label="pip-patchright", timeout=300)
                if rc == 0:
                    _register_local_site_packages(base)
                    installed_pkg = importlib.util.find_spec("patchright") is not None
                    if installed_pkg:
                        break
                last_pip_err = tail[-220:]
            except Exception as exc:
                last_pip_err = str(exc)
        if not installed_pkg and importlib.util.find_spec("patchright") is None:
            return False, f"No se pudo instalar 'patchright' (TMPDIR={env['TMPDIR']}): {last_pip_err}"

    full_exe = find_full_chromium_executable(bin_dir)
    if full_exe is None:
        for stale in disk_tmp.glob("playwright*"):
            shutil.rmtree(stale, ignore_errors=True)
        for stale in disk_tmp.glob("patchright*"):
            shutil.rmtree(stale, ignore_errors=True)

        install_cmds = [
            [sys.executable, "-m", "patchright", "install", "chromium"],
            [sys.executable, "-m", "playwright", "install", "chromium"],
        ]
        last_err = ""
        try:
            for cmd in install_cmds:
                try:
                    logger.info(
                        "Instalando Chromium completo fuera de /tmp (PLAYWRIGHT_BROWSERS_PATH=%s)...",
                        env["PLAYWRIGHT_BROWSERS_PATH"],
                    )
                    rc, tail = _run_streamed_cmd(cmd, env=env, label="patchright-chromium", timeout=480)
                    if rc == 0:
                        full_exe = find_full_chromium_executable(bin_dir)
                        if full_exe is not None:
                            break
                    last_err = tail[-300:]
                except Exception as exc:
                    last_err = str(exc)
        finally:
            for stale in disk_tmp.glob("playwright*"):
                shutil.rmtree(stale, ignore_errors=True)
            for stale in disk_tmp.glob("patchright*"):
                shutil.rmtree(stale, ignore_errors=True)
            for stale_zip in disk_tmp.glob("*.zip"):
                stale_zip.unlink(missing_ok=True)

        if full_exe is None:
            return False, f"Fallo instalando Chromium completo: {last_err or 'error desconocido'}"

    libs_ok, libs_msg = _ensure_chromium_shared_libs(full_exe, bin_dir=bin_dir)
    refreshed_env = build_disk_safe_env(bin_dir)
    if not libs_ok:
        return False, f"Chromium completo en {full_exe}, pero faltan librerías: {libs_msg}"

    smoke_ok, smoke_msg = _smoke_test_chromium(full_exe, refreshed_env)
    if not smoke_ok:
        return False, f"Chromium completo en {full_exe} falló al arrancar: {smoke_msg}"

    return True, f"Patchright + Chromium completo listos en {full_exe} ({libs_msg})"
