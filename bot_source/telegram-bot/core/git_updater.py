"""Actualizador seguro desde GitHub para Pelican / Pterodactyl."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

logger = logging.getLogger("hydrocompress.git_updater")

_SYNC_SKIP_DIRS = {
    ".git",
    "__pycache__",
    "data",
    "temp_work",
    "temp_links",
    "tmp",
    "bin",
    ".cache",
    ".playwright",
    ".local",
    "node_modules",
}

_CHANGELOG_SHA_RE = re.compile(r"`([0-9a-f]{7,40})`")
_CHANGELOG_FILES_RE = re.compile(r"(\d+)\s*archivo")
_TAG_NOVELTY_RE = re.compile(r"^(?:✨\s*)?(?:\*\*)?(?:Añadido|Nuevo):?(?:\*\*)?\s*", re.IGNORECASE)
_TAG_REMOVAL_RE = re.compile(r"^(?:🗑️\s*)?(?:\*\*)?(?:Quitado|Eliminado|Retirado):?(?:\*\*)?\s*", re.IGNORECASE)
_TAG_FIX_RE = re.compile(r"^(?:🔧\s*)?(?:\*\*)?(?:Corregido|Arreglado|Reparado|Solucionado):?(?:\*\*)?\s*", re.IGNORECASE)
_TAG_IMPROVEMENT_RE = re.compile(
    r"^(?:[♻️⚡📌📝💬]\s*)?(?:\*\*)?(?:Mejorado|Optimizado|Actualizado|Nota):?(?:\*\*)?\s*",
    re.IGNORECASE,
)


def _build_remote_url(repo_url: str, username: str, token: str) -> str:
    clean = repo_url.strip()
    if not clean.endswith(".git") and "github.com" in clean:
        clean = clean.rstrip("/") + ".git"
    if not token:
        return clean
    parsed = urlparse(clean)
    user = quote(username.strip() or "git", safe="")
    tok = quote(token.strip(), safe="")
    netloc = f"{user}:{tok}@{parsed.hostname}"
    if parsed.port:
        netloc += f":{parsed.port}"
    return urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))


async def _run_git(cwd: Path, *args: str) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-c",
        "safe.directory=*",
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    return (
        proc.returncode or 0,
        out.decode("utf-8", errors="replace").strip(),
        err.decode("utf-8", errors="replace").strip(),
    )


async def _detect_remote_default_branch(repo_dir: Path) -> str:
    """Consulta `git ls-remote --symref origin HEAD` para conocer la rama principal real en GitHub."""
    code, out, _ = await _run_git(repo_dir, "ls-remote", "--symref", "origin", "HEAD")
    if code != 0 or not out:
        return ""
    for line in out.splitlines():
        m = re.match(r"ref:\s+refs/heads/(\S+)\s+HEAD$", line.strip())
        if m:
            return m.group(1).strip()
    return ""


def _find_bot_source_root(repo_root: Path, app_dir: Path) -> Path:
    """Localiza la carpeta del repositorio que contiene bot.py, core/ y handlers/."""
    candidates = [
        repo_root / "bot_source" / "telegram-bot",
        repo_root / "telegram-bot",
        repo_root,
    ]
    for cand in candidates:
        if (cand / "bot.py").is_file() and (cand / "core").is_dir() and (cand / "handlers").is_dir():
            return cand.resolve()
    for found in repo_root.rglob("bot.py"):
        if any(part in _SYNC_SKIP_DIRS for part in found.parts):
            continue
        parent = found.parent
        if (parent / "core").is_dir() and (parent / "handlers").is_dir():
            return parent.resolve()
    return app_dir.resolve()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_SYNC_PRUNE_SUBDIRS = ("core", "handlers", "sites")


def _sync_source_tree_with_files(src_root: Path, app_dir: Path) -> tuple[int, list[str]]:
    """Sincroniza código fuente desde src_root hacia app_dir preservando .env y devuelve (conteo, rutas)."""
    src_resolved = src_root.resolve()
    app_resolved = app_dir.resolve()
    updated_files = 0
    changed_paths: list[str] = []

    if src_resolved != app_resolved:
        for root, dirs, files in os.walk(src_resolved):
            dirs[:] = [d for d in dirs if d not in _SYNC_SKIP_DIRS]
            rel_dir = Path(root).relative_to(src_resolved)
            dest_dir = app_resolved / rel_dir
            dest_dir.mkdir(parents=True, exist_ok=True)
            for fn in files:
                low_fn = fn.lower()
                if (
                    fn == ".env"
                    or low_fn in {"settings_mirror.json", ".hydrocompress_settings_backup.json"}
                    or low_fn.endswith((
                        ".pyc",
                        ".pyo",
                        ".db",
                        ".db-wal",
                        ".db-shm",
                        ".db.bak",
                        ".bak",
                        ".session",
                        ".session-journal",
                        ".session-wal",
                        ".session-shm",
                    ))
                ):
                    continue
                src_file = Path(root) / fn
                dst_file = dest_dir / fn
                if dst_file.is_file() and _file_sha256(src_file) == _file_sha256(dst_file):
                    continue
                shutil.copy2(src_file, dst_file)
                updated_files += 1
                changed_paths.append((rel_dir / fn).as_posix().lstrip("./"))

        # Eliminar módulos .py obsoletos que ya no existen en el repo (ej. core/torrent_downloader.py)
        for sub in _SYNC_PRUNE_SUBDIRS:
            src_sub = src_resolved / sub
            dst_sub = app_resolved / sub
            if not src_sub.is_dir() or not dst_sub.is_dir():
                continue
            for root, dirs, files in os.walk(dst_sub):
                dirs[:] = [d for d in dirs if d not in _SYNC_SKIP_DIRS]
                rel_dir = Path(root).relative_to(app_resolved)
                for fn in files:
                    if not fn.endswith(".py"):
                        continue
                    rel_path = rel_dir / fn
                    if not (src_resolved / rel_path).is_file():
                        stale_file = app_resolved / rel_path
                        try:
                            stale_file.unlink()
                            updated_files += 1
                            changed_paths.append(rel_path.as_posix().lstrip("./"))
                        except OSError as exc:
                            logger.warning("No se pudo eliminar módulo obsoleto %s: %s", stale_file, exc)

        # Podar assets compilados obsoletos dentro de webapp_dist/ o dist/ (ej. hashes JS/CSS antiguos)
        for dist_dirname in ("webapp_dist", "dist"):
            src_dist = src_resolved / dist_dirname
            dst_dist = app_resolved / dist_dirname
            if src_dist.is_dir() and dst_dist.is_dir():
                for root, dirs, files in os.walk(dst_dist, topdown=False):
                    rel_dir = Path(root).relative_to(app_resolved)
                    for fn in files:
                        rel_path = rel_dir / fn
                        if not (src_resolved / rel_path).is_file():
                            stale_asset = app_resolved / rel_path
                            try:
                                stale_asset.unlink()
                                updated_files += 1
                                changed_paths.append(rel_path.as_posix().lstrip("./"))
                            except OSError as exc:
                                logger.warning("No se pudo eliminar asset obsoleto de %s (%s): %s", dist_dirname, stale_asset, exc)
                    for dname in dirs:
                        dpath = Path(root) / dname
                        try:
                            if dpath.is_dir() and not any(dpath.iterdir()):
                                dpath.rmdir()
                        except OSError as exc:
                            logger.debug("No se pudo limpiar carpeta vacía de %s (%s): %s", dist_dirname, dpath, exc)

    # También sincronizar los lanzadores raíz (bot.py, login_account.py, requirements.txt) si src_root tiene un padre con ellos
    parent_src = src_resolved.parent
    parent_app = app_resolved.parent
    if parent_src != parent_app and parent_app.is_dir():
        for root_fn in ("bot.py", "login_account.py", "requirements.txt"):
            s_fn = parent_src / root_fn
            d_fn = parent_app / root_fn
            if s_fn.is_file():
                if not d_fn.is_file() or _file_sha256(s_fn) != _file_sha256(d_fn):
                    shutil.copy2(s_fn, d_fn)
                    updated_files += 1
                    changed_paths.append(root_fn)

    return updated_files, changed_paths


def _sync_source_tree_to_app_dir(src_root: Path, app_dir: Path) -> int:
    """Sincroniza código fuente desde src_root hacia app_dir preservando .env y datos del usuario."""
    updated_files, _ = _sync_source_tree_with_files(src_root, app_dir)
    return updated_files


def _clear_pycache(app_dir: Path) -> None:
    for root, dirs, _ in os.walk(app_dir):
        if "__pycache__" in dirs:
            shutil.rmtree(Path(root) / "__pycache__", ignore_errors=True)
            dirs.remove("__pycache__")


async def _sync_requirements(repo_root: Path) -> bool:
    req_file = repo_root / "requirements.txt"
    if not req_file.is_file():
        return True

    from core.ffmpeg_bootstrap import build_disk_safe_env

    env = build_disk_safe_env(repo_root / "bin")
    attempts = [
        [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--upgrade", "--quiet", "--prefix", ".local", "-r", str(req_file)],
        [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--upgrade", "--quiet", "-r", str(req_file)],
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--upgrade",
            "--quiet",
            "--break-system-packages",
            "-r",
            str(req_file),
        ],
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--upgrade",
            "--quiet",
            "--user",
            "-r",
            str(req_file),
        ],
    ]
    for cmd in attempts:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(repo_root),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await proc.communicate()
            if proc.returncode == 0:
                logger.info("Dependencias Python sincronizadas tras actualizar.")
                return True
            logger.debug("pip install falló (%s): %s", proc.returncode, err.decode("utf-8", errors="replace")[:200])
        except Exception as exc:
            logger.debug("Error ejecutando pip install: %s", exc)
    logger.warning("No se pudo ejecutar pip install -r requirements.txt automáticamente tras actualizar.")
    return False


_FILE_SPECIFIC_HINTS: tuple[tuple[str, str], ...] = (
    ("core/apk_stores.py", "📱 Tiendas APK (Uptodown y APKPure): buscador, fichas y versiones"),
    ("core/compucalitv.py", "🎬 CompucaliTV: extracción de enlaces, calidad y fichas"),
    ("core/animeyt.py", "🌸 AnimeYT: episodios, idiomas y buscador"),
    ("core/animeflv.py", "🍥 AnimeFLV: catálogo de episodios y servidores"),
    ("core/gamezfull.py", "🎮 Gamezfull: buscador, fichas y enlaces de juegos PC"),
    ("core/gofile_browser.py", "🌐 Respaldo Chromium para GoFile, MegaUp, Vikingfile y Transfer.it"),
    ("core/host_extractors.py", "🔗 Extractores de servidores de descarga"),
    ("core/uploader.py", "⬇️⬆️ Motor de descargas, subidas y enlaces directos"),
    ("core/queue_manager.py", "⚙️ Cola de trabajos, entregas a /canal y miniaturas"),
    ("core/archive_tools.py", "📁 Gestor /ls y nombres limpios de archivos"),
    ("core/ui_helpers.py", "🖼️ Tarjetas, fichas y botones interactivos"),
    ("handlers/pcgames_handlers.py", "🎮 Comando /pcgames y selector de descargas de juegos PC"),
    ("handlers/user_handlers.py", "💬 Comandos y flujos interactivos del bot"),
    ("handlers/admin_handlers.py", "🛠️ Panel admin y herramientas del propietario"),
    ("core/fast_transfer.py", "⚡ Transferencia MTProto multi-socket y cancelación limpia"),
    ("core/ffmpeg_engine.py", "🎞️ Motor de compresión FFmpeg"),
    ("core/series_extractor.py", "📺 Catálogo de temporadas y capítulos en series"),
    ("core/unified_search.py", "🔎 Buscador unificado (/buscar)"),
    ("core/donghua_search.py", "🐉 Buscador en las 3 webs de Donghua"),
    ("core/live_monitor.py", "🔔 Monitor de directos y estrenos"),
    ("core/web_sniffer.py", "🕸️ Sniffer web Chromium para streams"),
    ("core/git_updater.py", "🔄 Actualizador desde GitHub y avisos del canal"),
    ("core/self_healer.py", "🩺 Auto-reparación al reiniciar"),
    ("core/net_guard.py", "🛡️ Protección de red y DNS"),
    ("core/database.py", "🗄️ Base de datos y configuración"),
    ("bot.py", "🚀 Arranque y configuración inicial"),
)

_NOISE_COMMIT_RE = re.compile(
    r"^(?:merge\s+(?:pull request|branch|remote-tracking)|update(?:\s+files?)?|sync|wip|minor|fix|changes|cambios|actualizacion|actualización)[.!:\s-]*$",
    re.IGNORECASE,
)

_ADDED_PREFIX_RE = re.compile(
    r"^(?:feat(?:\([^)]*\))?:|add:|added:|(?:añad[eo](?:do)?|agreg[ao](?:do)?|nuev[oa]|implement[ao](?:do)?|habilit[ao](?:do)?)(?::|\b))\s*",
    re.IGNORECASE,
)
_ADDED_STRIP_RE = re.compile(
    r"^(?:feat(?:\([^)]*\))?:|add:|added:|añadido:|agregado:)\s*",
    re.IGNORECASE,
)
_REMOVED_PREFIX_RE = re.compile(
    r"^(?:rem(?:ove|oved)?(?:\([^)]*\))?:|del(?:ete|eted)?:|drop(?:ped)?:|clean(?:ed|up)?:|(?:quit[ao](?:do)?|elimin[ao](?:do)?|retir[ao](?:do)?|depur[ao](?:do)?)(?::|\b))\s*",
    re.IGNORECASE,
)
_REMOVED_STRIP_RE = re.compile(
    r"^(?:rem(?:ove|oved)?(?:\([^)]*\))?:|del(?:ete|eted)?:|drop(?:ped)?:|clean(?:ed|up)?:|quitado:|eliminado:|retirado:)\s*",
    re.IGNORECASE,
)
_FIXED_PREFIX_RE = re.compile(
    r"^(?:fix(?:\([^)]*\))?:|bugfix:|hotfix:|(?:corrig[eo]|corregido|arregl[ao](?:do)?|repar[ao](?:do)?|solucion[ao](?:do)?|resuelv[eo]|resuelto)(?::|\b))\s*",
    re.IGNORECASE,
)
_FIXED_STRIP_RE = re.compile(
    r"^(?:fix(?:\([^)]*\))?:|bugfix:|hotfix:|corregido:|arreglado:|reparado:|resuelto:)\s*",
    re.IGNORECASE,
)
_IMPROVED_PREFIX_RE = re.compile(
    r"^(?:perf(?:\([^)]*\))?:|refactor(?:\([^)]*\))?:|chore(?:\([^)]*\))?:|style(?:\([^)]*\))?:|update(?:\([^)]*\))?:|(?:mejor[ao](?:do)?|optimiz[ao](?:do)?|actualiz[ao](?:do)?)(?::|\b))\s*",
    re.IGNORECASE,
)
_IMPROVED_STRIP_RE = re.compile(
    r"^(?:perf(?:\([^)]*\))?:|refactor(?:\([^)]*\))?:|chore(?:\([^)]*\))?:|style(?:\([^)]*\))?:|update(?:\([^)]*\))?:|mejorado:|optimizado:|actualizado:)\s*",
    re.IGNORECASE,
)

_DIFF_FEATURE_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("search_apk_stores", "fetch_apk_app_details"),
        "✨ **Añadido:** Comando `/apk` para buscar y descargar APK/XAPK desde Uptodown y APKPure con ficha y versiones anteriores",
    ),
    (
        ("build_channel_download_keyboard", "format_channel_release_card"),
        "🗑️ **Quitado:** Se eliminaron textos privados de `/ls`, retención de 48h y botones de borrado del canal público (solo quedan en tu chat)",
    ),
    (
        ("clean_apk_version", "build_apk_filename"),
        "🔧 **Corregido:** Nombres y versiones de APK limpios sin títulos repetidos ni guiones bajos dobles (`__`)",
    ),
    (
        ("pending_prog_tasks", "_acquire_sessions"),
        "🔧 **Corregido:** Cancelación MTProto limpia sin errores en bucle y uso de múltiples sockets en DC",
    ),
    (
        ("POSTER_CARD_VF", "expected_len"),
        "🔧 **Corregido:** Descarga completa de iconos y carátulas evitando imágenes cortadas o franjas verdes",
    ),
    (
        ("upload_to_buzzheavier", "on_progress"),
        "✨ **Añadido:** Progreso en vivo al subir >2GB a Buzzheavier y GoFile",
    ),
    (
        ("save_to_server", "register_workspace_ttl"),
        "✨ **Añadido:** Guardado en servidor (/ls) con auto-borrado a las 48h",
    ),
    (
        ("format_compucali_ficha_caption", "safe_send_photo_card"),
        "✨ **Añadido:** Ficha con póster, idioma y sinopsis al elegir título",
    ),
    (
        ("download_gofile_via_browser", "download_via_browser_click", "BrowserDownloadRequiredError"),
        "🔧 **Corregido:** Respaldo automático con Chromium ante bloqueos en GoFile, MegaUp y Transfer.it",
    ),
    (
        ("_curl_cffi_hls_download",),
        "🔧 **Corregido:** Descarga HLS alternativa ante errores 403 en embeds",
    ),
    (
        ("_extract_ccv_archive_video", "www.compucalitv.com"),
        "✨ **Añadido:** Extracción automática de .rar/.zip/.7z desde CompucaliTV",
    ),
    (
        ("parse_compucalitv_catalog_route", "cmd_estrenos", "cmd_ranking"),
        "✨ **Añadido:** Soporte de /estrenos, /ranking y URLs de CompucaliTV",
    ),
    (
        ("search_donghuas",),
        "✨ **Añadido:** Buscador ampliado a las 3 webs de Donghua (SeriesDonghua, DonghuaLife y Xiansear)",
    ),
    (
        ("DirectLinkStore", "cmd_seturl"),
        "✨ **Añadido:** Enlaces HTTP directos instantáneos en /ls (streaming + 🗑️ Borrar ahora) y /seturl",
    ),
    (
        ("_stream_with_browser_cookies", "_try_multirange_aiohttp"),
        "🔧 **Corregido:** Descargas de GoFile en flujo único para evitar error 429 y HTML bloqueado",
    ),
    (
        ("list_compucalitv_server_candidates", "build_server_select_keyboard", "build_secondary_server_retry_keyboard"),
        "🔧 **Corregido / Añadido:** CompucaliTV mantiene calidad exacta, permite elegir servidor y probar respaldos al fallar",
    ),
)


def _extract_diff_highlights(diff_added_text: str) -> list[str]:
    txt = diff_added_text or ""
    if not txt.strip():
        return []
    highlights: list[str] = []
    added_cmds: list[str] = []
    for m in re.finditer(r"filters\.command\(\s*(?:\[([^\]]+)\]|[\"']([^\"']+)[\"'])\s*\)", txt):
        raw_grp = m.group(1) or m.group(2) or ""
        for cmd_m in re.finditer(r"[\"']([a-zA-Z0-9_]{2,20})[\"']", raw_grp):
            c_name = f"/{cmd_m.group(1)}"
            if c_name not in added_cmds:
                added_cmds.append(c_name)
    if added_cmds:
        highlights.append(f"✨ **Añadido:** Comandos actualizados ({', '.join(added_cmds[:8])})")

    for tokens, desc in _DIFF_FEATURE_RULES:
        if all(tok in txt for tok in tokens):
            highlights.append(desc)
    return highlights


def _describe_changed_files(changed_files: list[str]) -> list[str]:
    descriptions: list[str] = []
    seen: set[str] = set()
    norm_files = [f.replace("\\", "/").strip().lstrip("./") for f in changed_files if f and f.strip()]
    non_test = [f for f in norm_files if not f.startswith("tests/") and "/tests/" not in f]
    target_files = non_test or norm_files
    for nf in target_files:
        low = nf.lower()
        matched_label = ""
        for suffix, desc in _FILE_SPECIFIC_HINTS:
            if low == suffix or low.endswith(f"/{suffix}"):
                matched_label = desc
                break
        if not matched_label and "/sites/" in f"/{low}" and low.endswith(".py"):
            site_name = Path(nf).stem.capitalize()
            matched_label = f"🌐 Extractor de sitio: {site_name}"
        if matched_label and matched_label not in seen:
            seen.add(matched_label)
            descriptions.append(matched_label)
    return descriptions


def _format_commit_bullet(subj: str) -> str:
    clean_s = " ".join(subj.lstrip("-•* ").split()).strip()
    if not clean_s:
        return ""
    if _REMOVED_PREFIX_RE.match(clean_s):
        body = _REMOVED_STRIP_RE.sub("", clean_s, count=1).strip()
        if body != clean_s and body:
            return f"🗑️ **Quitado:** {body[:125]}"
        return f"🗑️ {clean_s[:125]}"
    if _FIXED_PREFIX_RE.match(clean_s):
        body = _FIXED_STRIP_RE.sub("", clean_s, count=1).strip()
        if body != clean_s and body:
            return f"🔧 **Corregido:** {body[:125]}"
        return f"🔧 {clean_s[:125]}"
    if _ADDED_PREFIX_RE.match(clean_s):
        body = _ADDED_STRIP_RE.sub("", clean_s, count=1).strip()
        if body != clean_s and body:
            return f"✨ **Añadido:** {body[:125]}"
        return f"✨ {clean_s[:125]}"
    if _IMPROVED_PREFIX_RE.match(clean_s):
        body = _IMPROVED_STRIP_RE.sub("", clean_s, count=1).strip()
        if body != clean_s and body:
            return f"♻️ **Mejorado:** {body[:125]}"
        return f"♻️ {clean_s[:125]}"
    return f"📝 {clean_s[:125]}"


def summarize_update_changes(
    commit_subjects: list[str] | None = None,
    changed_files: list[str] | None = None,
    custom_note: str = "",
    *,
    commit_bodies: list[str] | None = None,
    diff_added_text: str = "",
    commit_sha: str = "",
) -> str:
    """Construye un resumen breve y claro en español con lo que se añadió, quitó o corrigió."""
    lines: list[str] = []
    seen_lines: set[str] = set()

    def _add_bullet(text: str) -> None:
        clean = " ".join(text.strip().split())
        if not clean:
            return
        bullet = clean if clean.startswith("•") else f"• {clean}"
        key = re.sub(r"[^a-z0-9áéíóúüñ]+", " ", bullet.lower()).strip()
        if key and key not in seen_lines:
            seen_lines.add(key)
            lines.append(bullet)

    clean_custom = " ".join((custom_note or "").strip().split())
    if clean_custom:
        _add_bullet(f"📌 {clean_custom[:200]}")

    subjects = [
        " ".join(s.strip().split())
        for s in (commit_subjects or [])
        if s and s.strip()
    ]
    meaningful_commits = [
        s.lstrip("-•* ").strip()
        for s in subjects
        if s.lstrip("-•* ").strip() and not _NOISE_COMMIT_RE.match(s.lstrip("-•* ").strip())
    ]
    for subj in meaningful_commits[:4]:
        _add_bullet(_format_commit_bullet(subj))

    diff_hls = _extract_diff_highlights(diff_added_text)
    for hl in diff_hls[:5]:
        _add_bullet(hl)
        if len(lines) >= 6:
            break

    # Solo usar cuerpo de commit si no tuvimos ni commits claros ni cambios detectados en el diff
    if not meaningful_commits and not diff_hls:
        for body in (commit_bodies or [])[:2]:
            for raw_ln in str(body or "").splitlines():
                clean_ln = " ".join(raw_ln.lstrip("-•* ").split()).strip()
                if (
                    10 <= len(clean_ln) <= 130
                    and not _NOISE_COMMIT_RE.match(clean_ln)
                    and not clean_ln.lower().startswith(("signed-off-by:", "co-authored-by:"))
                ):
                    _add_bullet(_format_commit_bullet(clean_ln))
                if len(lines) >= 4:
                    break
            if len(lines) >= 4:
                break

    # Si aún no hay resumen específico (ej. actualización vía ZIP o commit genérico), indicar áreas tocadas
    if not meaningful_commits and not diff_hls and len(lines) < 2:
        for fd in _describe_changed_files(changed_files or [])[:3]:
            _add_bullet(fd)

    files_clean = sorted({f.replace("\\", "/").strip().lstrip("./") for f in (changed_files or []) if f and f.strip()})
    if files_clean or commit_sha:
        sha_part = f" `{commit_sha[:7]}` ·" if commit_sha else ""
        count_part = f" {len(files_clean)} archivo(s)" if files_clean else ""
        _add_bullet(f"📌 Versión{sha_part}{count_part}".strip())

    # Sin evidencia de cambios concretos, no fabricar un anuncio de mantenimiento.
    if not lines:
        return ""

    return "\n".join(lines[:7])


_VERSION_META_LINE_RE = re.compile(
    r"^(?:📌\s*)?(?:\*\*)?versi[oó]n(?:\*\*)?\s*(?:`[0-9a-f]{7,40}`|\S+)?\s*(?:·\s*\d+\s*archivo\(s\).*)?$",
    re.IGNORECASE,
)
_PY_PARENS_RE = re.compile(r"\s*\([^)]*\.py[^)]*\)", re.IGNORECASE)
_ENGLISH_COMMIT_WORDS = frozenset({
    "the", "and", "for", "with", "from", "into", "when", "that", "this", "fix", "fixes", "fixed",
    "add", "adds", "added", "update", "updates", "updated", "improve", "improves", "improved",
    "remove", "removes", "removed", "refactor", "refactored", "cleanup", "clean", "bump", "merge",
    "support", "handle", "handling", "parsing", "caching", "extraction", "file", "files", "host",
    "hosts", "error", "errors", "issue", "issues", "bug", "bugs", "retry", "retries", "timeout",
    "helper", "helpers", "logic", "code", "minor", "misc", "tweaks", "patch", "patches",
})
_SPANISH_HINT_CHARS_RE = re.compile(r"[áéíóúüñ¿¡]", re.IGNORECASE)
_SPANISH_COMMON_WORDS = frozenset({
    "el", "la", "los", "las", "de", "del", "en", "para", "con", "por", "sin", "una", "uno", "unos",
    "unas", "que", "como", "más", "sobre", "desde", "hasta", "nuevo", "nueva", "nuevos", "nuevas",
    "soporte", "mejora", "mejoras", "mejorado", "error", "errores", "corregido", "corrección",
    "arreglado", "solucionado", "añadido", "quitado", "eliminado", "descarga", "descargas",
    "subida", "subidas", "archivo", "archivos", "bot", "canal", "canales", "servidor", "servidores",
    "juegos", "películas", "series", "capítulos", "botón", "botones", "buscador", "comandos",
    "enlace", "enlaces", "video", "videos", "audio", "música", "letra", "letras", "compresión",
})


def _is_metadata_version_line(clean: str) -> bool:
    txt = clean.lstrip("•-* ").strip()
    if not txt:
        return False
    low = txt.lower()
    if _VERSION_META_LINE_RE.match(txt):
        return True
    if "versión" in low and "archivo(s)" in low:
        return True
    if low.startswith("version ") and "archivo" in low:
        return True
    return False


def _strip_filename_parens(text: str) -> str:
    cleaned = _PY_PARENS_RE.sub("", text).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ·-,;")
    return cleaned


def _is_raw_english_commit(text: str) -> bool:
    clean = _strip_filename_parens(text).strip()
    if not clean:
        return True
    if _SPANISH_HINT_CHARS_RE.search(clean):
        return False
    words = re.findall(r"[a-zA-Z]{2,}", clean.lower())
    if len(words) < 3:
        return False
    en_hits = sum(1 for w in words if w in _ENGLISH_COMMIT_WORDS)
    es_hits = sum(1 for w in words if w in _SPANISH_COMMON_WORDS)
    return en_hits >= 2 and es_hits == 0 and (en_hits / len(words)) >= 0.35


def _strip_bullet_tag(line: str, pattern: re.Pattern[str]) -> str:
    txt = line.lstrip("•-* ").strip()
    txt = pattern.sub("", txt, count=1).strip()
    return txt


def load_bundled_release_notes(app_dir: Path | None = None) -> dict[str, Any] | None:
    """Carga las notas de versión en español empaquetadas en release_notes.json."""
    candidates: list[Path] = []
    if app_dir is not None:
        candidates.append(Path(app_dir) / "release_notes.json")
    else:
        candidates.append(Path(__file__).resolve().parent.parent / "release_notes.json")

    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("No se pudo leer %s: %s", path, exc)
            continue
        if not isinstance(raw, dict):
            continue
        latest = raw.get("latest") if isinstance(raw.get("latest"), dict) else raw
        if not isinstance(latest, dict):
            continue
        release_id = str(latest.get("release_id") or latest.get("version") or "").strip()
        if not release_id:
            continue
        return {
            "release_id": release_id,
            "date": str(latest.get("date") or "").strip(),
            "title": str(latest.get("title") or "").strip(),
            "novedades": [str(x).strip() for x in (latest.get("novedades") or []) if str(x).strip()],
            "mejoras": [str(x).strip() for x in (latest.get("mejoras") or []) if str(x).strip()],
            "correcciones": [str(x).strip() for x in (latest.get("correcciones") or []) if str(x).strip()],
            "eliminaciones": [str(x).strip() for x in (latest.get("eliminaciones") or []) if str(x).strip()],
        }
    return None


def format_bundled_release_announcement(note: dict[str, Any]) -> str:
    """Formatea un anuncio a partir de notas de versión que describen cambios concretos."""
    novelties = [str(x).strip() for x in (note.get("novedades") or []) if str(x).strip()]
    improvements = [str(x).strip() for x in (note.get("mejoras") or []) if str(x).strip()]
    fixes = [str(x).strip() for x in (note.get("correcciones") or []) if str(x).strip()]
    removals = [str(x).strip() for x in (note.get("eliminaciones") or []) if str(x).strip()]

    # No fabricar anuncios genéricos cuando release_notes.json no describe cambios.
    if not novelties and not improvements and not fixes and not removals:
        return ""

    release_id = str(note.get("release_id") or note.get("version") or note.get("commit_sha") or "sin etiqueta").strip()[:32]

    blocks = ["🚀 Actualización del bot", "━━━━━━━━━━━━━━━━━━━━"]
    if novelties:
        blocks.append("✨ Novedades")
        for item in novelties[:6]:
            blocks.append(f"• {item}")
        blocks.append("")
    if improvements:
        blocks.append("⚡ Mejoras")
        for item in improvements[:6]:
            blocks.append(f"• {item}")
        blocks.append("")
    if fixes:
        blocks.append("🛠 Correcciones")
        for item in fixes[:6]:
            blocks.append(f"• {item}")
        blocks.append("")
    if removals:
        blocks.append("🗑 Eliminaciones")
        for item in removals[:4]:
            blocks.append(f"• {item}")
        blocks.append("")

    while blocks and blocks[-1] == "":
        blocks.pop()

    blocks.append("━━━━━━━━━━━━━━━━━━━━")
    blocks.append(f'📦 Versión: "{release_id}"')
    blocks.append("")
    blocks.append("🟢 Bot actualizado y operativo.")
    return "\n".join(blocks)[:3950]


def choose_update_channel_summary(
    pending_summary: str = "",
    external_summary: str = "",
    bundled_note: dict[str, Any] | None = None,
    *,
    use_bundled_note: bool = False,
) -> str:
    """Prioriza los cambios detectados en esta actualización sobre notas de versión antiguas."""
    pending = str(pending_summary or "").strip()
    if pending:
        return pending
    external = str(external_summary or "").strip()
    if external:
        return external
    if use_bundled_note and bundled_note:
        return format_bundled_release_announcement(bundled_note)
    return ""


def format_update_channel_announcement(summary_text: str) -> str:
    """Genera un changelog profesional, claro y orientado al usuario siguiendo la plantilla requerida."""
    raw_full = (summary_text or "").strip()
    if raw_full.startswith("🚀 Actualización del bot"):
        return raw_full[:3950]

    raw_lines = [ln.strip() for ln in raw_full.splitlines() if ln.strip()]
    if not raw_lines:
        return ""

    novelties: list[str] = []
    improvements: list[str] = []
    fixes: list[str] = []
    removals: list[str] = []

    detected_sha = ""
    detected_files_count = 0

    for ln in raw_lines:
        clean = ln.lstrip("•-* ").strip()
        if not clean:
            continue
        low = clean.lower()

        if "versión" in low or "commit" in low or "`" in clean:
            m_sha = _CHANGELOG_SHA_RE.search(clean)
            if m_sha and not detected_sha:
                detected_sha = m_sha.group(1)[:7]
        if "archivo" in low:
            m_fc = _CHANGELOG_FILES_RE.search(low)
            if m_fc and detected_files_count == 0:
                detected_files_count = int(m_fc.group(1))
        # No mostrar nunca la línea técnica de versión/archivos dentro de "Mejoras".
        if _is_metadata_version_line(clean):
            continue
        if clean.startswith("✨") or "añadido:" in low or "nuevo:" in low or "soporte" in low:
            text = _strip_bullet_tag(clean, _TAG_NOVELTY_RE)
            text = _strip_filename_parens(text)
            if text and not _is_raw_english_commit(text) and text not in novelties:
                novelties.append(text)
        elif clean.startswith("🗑️") or "quitado:" in low or "eliminado:" in low or "retirado:" in low:
            text = _strip_bullet_tag(clean, _TAG_REMOVAL_RE)
            text = _strip_filename_parens(text)
            if text and not _is_raw_english_commit(text) and text not in removals:
                removals.append(text)
        elif clean.startswith("🔧") or "corregido:" in low or "arreglado:" in low or "reparado:" in low or "solucionado:" in low:
            text = _strip_bullet_tag(clean, _TAG_FIX_RE)
            text = _strip_filename_parens(text)
            if text and not _is_raw_english_commit(text) and text not in fixes:
                fixes.append(text)
        elif clean.startswith(("♻️", "⚡", "📌", "📝", "💬")) or "mejorado:" in low or "optimizado:" in low or "actualizado:" in low:
            text = _strip_bullet_tag(clean, _TAG_IMPROVEMENT_RE)
            text = _strip_filename_parens(text)
            if text and not _is_raw_english_commit(text) and text not in improvements:
                improvements.append(text)
        else:
            text = _strip_filename_parens(clean)
            if text and not clean.startswith("📌") and len(text) > 5 and not _is_raw_english_commit(text):
                if text not in improvements:
                    improvements.append(text)

    if not novelties and not improvements and not fixes and not removals:
        return ""

    blocks = ["🚀 Actualización del bot", "━━━━━━━━━━━━━━━━━━━━"]

    if novelties:
        blocks.append("✨ Novedades")
        for item in novelties[:4]:
            blocks.append(f"• {item}")
        blocks.append("")

    if improvements:
        blocks.append("⚡ Mejoras")
        for item in improvements[:4]:
            blocks.append(f"• {item}")
        blocks.append("")

    if fixes:
        blocks.append("🛠 Correcciones")
        for item in fixes[:4]:
            blocks.append(f"• {item}")
        blocks.append("")

    if removals:
        blocks.append("🗑 Eliminaciones")
        for item in removals[:3]:
            blocks.append(f"• {item}")
        blocks.append("")

    while blocks and blocks[-1] == "":
        blocks.pop()

    blocks.append("━━━━━━━━━━━━━━━━━━━━")
    sha_str = f'"{detected_sha[:7]}"' if detected_sha else '"ZIP"'
    blocks.append(f"📦 Versión: {sha_str}")
    if detected_files_count > 0:
        blocks.append(f"📁 Cambios: {detected_files_count} archivos modificados.")

    blocks.append("")
    blocks.append("🟢 Bot actualizado y operativo.")

    return "\n".join(blocks)[:3950]


async def get_current_git_sha(repo_root: Path, app_dir: Path | None = None) -> str:
    """Devuelve el SHA actual del repositorio git asociado si existe."""
    if not shutil.which("git"):
        return ""
    target = (app_dir or repo_root).resolve()
    for cand in (target, repo_root.resolve(), target.parent, target.parent.parent):
        if (cand / ".git").exists():
            code, sha, _ = await _run_git(cand, "rev-parse", "HEAD")
            if code == 0 and sha:
                return sha.strip()
    return ""


async def _collect_git_diff_added(repo_dir: Path, before_sha: str, after_sha: str) -> str:
    """Extrae líneas añadidas relevantes del diff git para identificar mejoras concretas."""
    if not after_sha:
        return ""
    if before_sha and before_sha != after_sha:
        c_ok, _, _ = await _run_git(repo_dir, "cat-file", "-t", before_sha)
        if c_ok == 0:
            code, diff_out, _ = await _run_git(
                repo_dir, "diff", "-U0", "--no-color", before_sha, after_sha, "--", "*.py", ":!*/tests/*", ":!tests/*"
            )
            if code == 0 and diff_out:
                added = [ln[1:] for ln in diff_out.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
                return "\n".join(added)[:20_000]
    code_show, show_out, _ = await _run_git(
        repo_dir, "show", "--pretty=", "-U0", "--no-color", after_sha, "--", "*.py", ":!*/tests/*", ":!tests/*"
    )
    if code_show == 0 and show_out:
        added = [ln[1:] for ln in show_out.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        return "\n".join(added)[:20_000]
    return ""


async def build_git_range_summary(base_dir: Path, before_sha: str = "", after_sha: str = "HEAD") -> str:
    """Genera resumen específico leyendo commits, cuerpo, diff y archivos tocados entre revisiones git."""
    if not shutil.which("git"):
        return summarize_update_changes()
    repo_dir: Path | None = None
    for cand in (base_dir.resolve(), base_dir.resolve().parent, base_dir.resolve().parent.parent):
        if (cand / ".git").exists():
            repo_dir = cand
            break
    if repo_dir is None:
        return summarize_update_changes()

    subjects: list[str] = []
    bodies: list[str] = []
    files: list[str] = []
    if before_sha and before_sha != after_sha:
        c1, out_s, _ = await _run_git(repo_dir, "log", "--no-merges", "--pretty=%s", "-n", "8", f"{before_sha}..{after_sha}")
        if c1 == 0 and out_s:
            subjects = [ln.strip() for ln in out_s.splitlines() if ln.strip()]
        cb, out_b, _ = await _run_git(repo_dir, "log", "--no-merges", "--pretty=%b", "-n", "4", f"{before_sha}..{after_sha}")
        if cb == 0 and out_b:
            bodies = [out_b]
        c2, out_f, _ = await _run_git(repo_dir, "diff", "--name-only", before_sha, after_sha)
        if c2 == 0 and out_f:
            files = [ln.strip() for ln in out_f.splitlines() if ln.strip()]

    if not subjects:
        c_last, out_last, _ = await _run_git(repo_dir, "log", "-1", "--pretty=%s")
        if c_last == 0 and out_last:
            subjects = [out_last.strip()]
    if not bodies:
        c_lb, out_lb, _ = await _run_git(repo_dir, "log", "-1", "--pretty=%b")
        if c_lb == 0 and out_lb:
            bodies = [out_lb.strip()]
    if not files:
        c_df, out_df, _ = await _run_git(repo_dir, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")
        if c_df == 0 and out_df:
            files = [ln.strip() for ln in out_df.splitlines() if ln.strip()]

    diff_added = await _collect_git_diff_added(repo_dir, before_sha, after_sha)
    return summarize_update_changes(
        commit_subjects=subjects,
        changed_files=files,
        commit_bodies=bodies,
        diff_added_text=diff_added,
        commit_sha=after_sha if after_sha != "HEAD" else "",
    )


async def pull_from_github_detailed(
    repo_root: Path,
    app_dir: Path | None = None,
    custom_note: str = "",
) -> tuple[bool, str, bool, str]:
    """Sincroniza código con GitHub/ZIP y devuelve (exito, mensaje, hubo_cambios, resumen_canal)."""
    target_app = (app_dir or repo_root).resolve()
    repo_url = (
        os.getenv("GIT_ADDRESS", "").strip()
        or os.getenv("GIT_REPO", "").strip()
        or os.getenv("GITHUB_REPO", "").strip()
    )
    explicit_branch = os.getenv("BRANCH", "").strip() or os.getenv("GIT_BRANCH", "").strip()
    branch = explicit_branch or "main"
    username = os.getenv("USERNAME", "").strip()
    token = os.getenv("ACCESS_TOKEN", "").strip()

    git_bin = shutil.which("git")
    resolved_repo = repo_root.resolve()
    git_fail_reason = ""

    if git_bin:
        for cand in (target_app, resolved_repo, target_app.parent, resolved_repo.parent, target_app.parent.parent):
            if (cand / ".git").exists():
                resolved_repo = cand
                break

        git_dir = resolved_repo / ".git"
        if not git_dir.exists() and repo_url:
            remote_url = _build_remote_url(repo_url, username, token)
            await _run_git(resolved_repo, "init")
            await _run_git(resolved_repo, "remote", "remove", "origin")
            await _run_git(resolved_repo, "remote", "add", "origin", remote_url)
        elif repo_url and git_dir.exists():
            remote_url = _build_remote_url(repo_url, username, token)
            await _run_git(resolved_repo, "remote", "set-url", "origin", remote_url)

        _, before_sha, _ = await _run_git(resolved_repo, "rev-parse", "HEAD")

        remote_default = ""
        if not explicit_branch:
            remote_default = await _detect_remote_default_branch(resolved_repo)

        raw_branches = [explicit_branch, remote_default, "main", "master"]
        branches_to_try: list[str] = []
        for b in raw_branches:
            if b and b not in branches_to_try:
                branches_to_try.append(b)

        fetched_ok = False
        used_branch = branches_to_try[0] if branches_to_try else branch
        last_fetch_err = ""
        for b in branches_to_try:
            code, _, err_txt = await _run_git(resolved_repo, "fetch", "--depth", "1", "origin", b)
            if code == 0:
                fetched_ok = True
                used_branch = b
                break
            if err_txt:
                last_fetch_err = err_txt

        if fetched_ok:
            _, fetch_sha, _ = await _run_git(resolved_repo, "rev-parse", "FETCH_HEAD")
            code, _, co_err = await _run_git(resolved_repo, "checkout", "-B", used_branch, "FETCH_HEAD")
            if code != 0:
                code_rst, _, rst_err = await _run_git(resolved_repo, "reset", "--hard", "FETCH_HEAD")
                if code_rst != 0:
                    git_fail_reason = rst_err or co_err or "No se pudo aplicar FETCH_HEAD."

            _, after_sha, _ = await _run_git(resolved_repo, "rev-parse", "HEAD")
            if not git_fail_reason and fetch_sha and after_sha != fetch_sha:
                git_fail_reason = (
                    f"HEAD quedó en {after_sha[:7] or '?'} en lugar de {fetch_sha[:7]}."
                )

            if not git_fail_reason:
                _, commit_msg, _ = await _run_git(resolved_repo, "log", "-1", "--pretty=%h %s")
                _, commit_subj, _ = await _run_git(resolved_repo, "log", "-1", "--pretty=%s")
                _, commit_body, _ = await _run_git(resolved_repo, "log", "-1", "--pretty=%b")

                commit_subjects: list[str] = []
                commit_bodies: list[str] = []
                git_changed_files: list[str] = []
                if before_sha and after_sha and before_sha != after_sha:
                    c_log, out_log, _ = await _run_git(
                        resolved_repo, "log", "--no-merges", "--pretty=%s", "-n", "8", f"{before_sha}..{after_sha}"
                    )
                    if c_log == 0 and out_log:
                        commit_subjects = [ln.strip() for ln in out_log.splitlines() if ln.strip()]
                    c_bod, out_bod, _ = await _run_git(
                        resolved_repo, "log", "--no-merges", "--pretty=%b", "-n", "4", f"{before_sha}..{after_sha}"
                    )
                    if c_bod == 0 and out_bod:
                        commit_bodies = [out_bod]
                    c_diff, out_diff, _ = await _run_git(resolved_repo, "diff", "--name-only", before_sha, after_sha)
                    if c_diff == 0 and out_diff:
                        git_changed_files = [ln.strip() for ln in out_diff.splitlines() if ln.strip()]
                if not commit_subjects and commit_subj:
                    commit_subjects = [commit_subj.strip()]
                if not commit_bodies and commit_body:
                    commit_bodies = [commit_body.strip()]

                src_root = _find_bot_source_root(resolved_repo, target_app)
                copied_count, synced_files = _sync_source_tree_with_files(src_root, target_app)
                _clear_pycache(target_app)

                changed = bool((after_sha and after_sha != before_sha) or copied_count > 0)
                if changed:
                    await _sync_requirements(target_app)
                    diff_added = await _collect_git_diff_added(resolved_repo, before_sha, after_sha)
                    summary = summarize_update_changes(
                        commit_subjects=commit_subjects,
                        changed_files=[*git_changed_files, *synced_files],
                        custom_note=custom_note,
                        commit_bodies=commit_bodies,
                        diff_added_text=diff_added,
                        commit_sha=after_sha or "",
                    )
                    extra = f" ({copied_count} archivos sincronizados)" if copied_count > 0 else ""
                    return True, f"Actualizado en `{used_branch}` a `{commit_msg}`{extra}.", True, summary
                return True, f"Ya estabas en la última versión (`{used_branch}` · `{commit_msg}`).", False, ""
        elif last_fetch_err:
            git_fail_reason = last_fetch_err

    # Fallback: Descargar ZIP oficial de GitHub (simulando actualización manual por ZIP) si git no está disponible o falló
    if repo_url and "github.com" in repo_url.lower():
        clean_repo = repo_url.rstrip("/").removesuffix(".git")
        zip_branch = explicit_branch or locals().get("used_branch") or locals().get("remote_default") or branch
        zip_url = f"{clean_repo}/archive/refs/heads/{zip_branch}.zip"
        tmp_dir = target_app / "temp_git_zip"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        zip_path = tmp_dir / "source.zip"
        try:
            import aiohttp
            hdrs = {"User-Agent": "Mozilla/5.0"}
            if token:
                hdrs["Authorization"] = f"token {token}"
            async with aiohttp.ClientSession() as sess:
                async with sess.get(zip_url, headers=hdrs) as resp:
                    if resp.status == 404 and zip_branch != "master":
                        zip_url = f"{clean_repo}/archive/refs/heads/master.zip"
                        async with sess.get(zip_url, headers=hdrs) as resp2:
                            if resp2.status < 400:
                                zip_path.write_bytes(await resp2.read())
                            else:
                                return False, f"No se pudo descargar el ZIP de GitHub (HTTP {resp2.status}).", False, ""
                    elif resp.status < 400:
                        zip_path.write_bytes(await resp.read())
                    else:
                        return False, f"No se pudo descargar el ZIP de GitHub (HTTP {resp.status}).", False, ""

            import zipfile
            ext_dir = tmp_dir / "extracted"
            ext_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zip_path, "r") as zf:
                ext_root = ext_dir.resolve()
                for member in zf.infolist():
                    target_path = (ext_root / member.filename).resolve()
                    if not target_path.is_relative_to(ext_root):
                        raise ValueError(f"Entrada ZIP insegura bloqueada: {member.filename}")
                zf.extractall(ext_dir)

            sub_roots = list(ext_dir.iterdir())
            extracted_root = sub_roots[0] if len(sub_roots) == 1 and sub_roots[0].is_dir() else ext_dir
            src_root = _find_bot_source_root(extracted_root, target_app)
            copied_count, synced_files = _sync_source_tree_with_files(src_root, target_app)
            _clear_pycache(target_app)
            await asyncio.to_thread(shutil.rmtree, tmp_dir, True)

            if copied_count > 0:
                await _sync_requirements(target_app)
                summary = summarize_update_changes(
                    changed_files=synced_files,
                    custom_note=custom_note,
                )
                return True, f"Actualizado correctamente vía ZIP de GitHub ({copied_count} archivos sincronizados).", True, summary
            return True, "Ya estabas en la última versión.", False, ""
        except Exception as exc:
            await asyncio.to_thread(shutil.rmtree, tmp_dir, True)
            return False, f"Error actualizando vía ZIP de GitHub: {str(exc)[:160]}", False, ""

    detail_err = f" ({git_fail_reason[:120]})" if git_fail_reason else ""
    return (
        False,
        f"No se pudo actualizar desde GitHub{detail_err}. Verifica GIT_ADDRESS/BRANCH o permisos del repositorio.",
        False,
        "",
    )


async def pull_from_github(repo_root: Path, app_dir: Path | None = None) -> tuple[bool, str, bool]:
    """Sincroniza el código con GitHub o ZIP de release y actualiza app_dir. Devuelve (exito, mensaje_limpio, hubo_cambios)."""
    ok, msg, changed, _summary = await pull_from_github_detailed(repo_root, app_dir=app_dir)
    return ok, msg, changed


def restart_process() -> None:
    """Reinicia el proceso actual (bajo supervisor con código 42 o vía os.execv directo)."""
    if os.getenv("HYDROCOMPRESS_SUPERVISED", "").strip() == "1":
        raise SystemExit(42)
    os.execv(sys.executable, [sys.executable, *sys.argv])
