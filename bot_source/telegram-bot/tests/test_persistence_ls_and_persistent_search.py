"""Pruebas reales para persistencia de ajustes, explorador /ls mejorado y ventanas de búsqueda persistentes."""

from __future__ import annotations

import ast
import asyncio
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))


def _ensure_hydrogram_types_stub() -> None:
    """Proporciona únicamente stubs mínimos de tipos de Hydrogram si no está instalado."""
    if "hydrogram.types" in sys.modules:
        return
    try:
        importlib.import_module("hydrogram.types")
        return
    except ImportError:
        pass

    hydro_mod = types.ModuleType("hydrogram")
    hydro_mod.__path__ = []  # type: ignore[attr-defined]
    types_mod = types.ModuleType("hydrogram.types")
    enums_mod = types.ModuleType("hydrogram.enums")

    class _ParseMode:
        MARKDOWN = "markdown"
        HTML = "html"

    class _Btn:
        def __init__(self, text: str, callback_data: str | None = None, url: str | None = None, **kwargs: object) -> None:
            self.text = text
            self.callback_data = callback_data
            self.url = url

    class _Markup:
        def __init__(self, inline_keyboard: list[list[_Btn]]) -> None:
            self.inline_keyboard = inline_keyboard

    class _Placeholder:
        pass

    enums_mod.ParseMode = _ParseMode  # type: ignore[attr-defined]
    types_mod.InlineKeyboardButton = _Btn  # type: ignore[attr-defined]
    types_mod.InlineKeyboardMarkup = _Markup  # type: ignore[attr-defined]
    types_mod.Message = _Placeholder  # type: ignore[attr-defined]
    types_mod.CallbackQuery = _Placeholder  # type: ignore[attr-defined]

    errors_mod = types.ModuleType("hydrogram.errors")

    class _BadRequest(Exception):
        pass

    class _FloodWait(Exception):
        pass

    class _MessageNotModified(Exception):
        pass

    errors_mod.BadRequest = _BadRequest  # type: ignore[attr-defined]
    errors_mod.FloodWait = _FloodWait  # type: ignore[attr-defined]
    errors_mod.MessageNotModified = _MessageNotModified  # type: ignore[attr-defined]

    hydro_mod.types = types_mod  # type: ignore[attr-defined]
    hydro_mod.enums = enums_mod  # type: ignore[attr-defined]
    hydro_mod.errors = errors_mod  # type: ignore[attr-defined]
    sys.modules["hydrogram"] = hydro_mod
    sys.modules["hydrogram.types"] = types_mod
    sys.modules["hydrogram.enums"] = enums_mod
    sys.modules["hydrogram.errors"] = errors_mod


def _ensure_aiosqlite_stub_if_missing() -> bool:
    """Devuelve True si aiosqlite real está instalado; False si se usó adaptador mínimo sobre sqlite3."""
    try:
        importlib.import_module("aiosqlite")
        return True
    except ImportError:
        pass

    mod = types.ModuleType("aiosqlite")
    mod.Row = sqlite3.Row  # type: ignore[attr-defined]

    class _CursorCtx:
        def __init__(self, cur: sqlite3.Cursor) -> None:
            self._cur = cur

        async def __aenter__(self) -> "_CursorCtx":
            return self

        async def __aexit__(self, *_args: object) -> None:
            self._cur.close()

        @property
        def rowcount(self) -> int:
            return self._cur.rowcount

        async def fetchone(self) -> sqlite3.Row | None:
            return self._cur.fetchone()

        async def fetchall(self) -> list[sqlite3.Row]:
            return self._cur.fetchall()

        def __await__(self):
            async def _ret() -> "_CursorCtx":
                return self
            return _ret().__await__()

    class _Conn:
        def __init__(self, raw: sqlite3.Connection) -> None:
            self._raw = raw

        @property
        def row_factory(self) -> object:
            return self._raw.row_factory

        @row_factory.setter
        def row_factory(self, val: object) -> None:
            self._raw.row_factory = val

        def execute(self, sql: str, params: tuple[object, ...] = ()) -> _CursorCtx:
            return _CursorCtx(self._raw.execute(sql, params))

        async def executescript(self, sql: str) -> None:
            self._raw.executescript(sql)

        async def commit(self) -> None:
            self._raw.commit()

        async def close(self) -> None:
            self._raw.close()

    async def _connect(path: str, **_kwargs: object) -> _Conn:
        raw = sqlite3.connect(path)
        return _Conn(raw)

    mod.Connection = _Conn  # type: ignore[attr-defined]
    mod.connect = _connect  # type: ignore[attr-defined]
    sys.modules["aiosqlite"] = mod
    return False


HAS_REAL_AIOSQLITE = _ensure_aiosqlite_stub_if_missing()
_ensure_hydrogram_types_stub()

from core.archive_tools import (  # noqa: E402
    create_workspace_folder,
    delete_workspace_entries,
    filter_workspace_entries,
    is_workspace_pinned,
    list_workspace_dir,
    list_workspace_dirs_recursive,
    load_workspace_ttl,
    move_workspace_entry,
    pin_workspace_path,
    register_workspace_ttl,
    rename_workspace_entry,
)
from core.database import (  # noqa: E402
    Database,
    auto_mirror_paths,
    is_safe_backup_setting_key,
)
from core.git_updater import _sync_source_tree_with_files  # noqa: E402
from core.ui_helpers import (  # noqa: E402
    build_ls_batch_delete_confirm_keyboard,
    build_ls_item_keyboard,
    build_ls_keyboard,
    build_ls_move_keyboard,
    format_disk_usage_bar,
)


class TestPersistenceAndMirror(unittest.TestCase):
    def test_safe_backup_key_rules(self) -> None:
        self.assertTrue(is_safe_backup_setting_key("access_mode"))
        self.assertTrue(is_safe_backup_setting_key("ls_capture_mode:123456"))
        self.assertFalse(is_safe_backup_setting_key("ls_capture_mode:abc"))
        self.assertFalse(is_safe_backup_setting_key("user_session_string"))
        self.assertFalse(is_safe_backup_setting_key("web_proxy_pool"))
        self.assertFalse(is_safe_backup_setting_key("futbol_rtmp_key"))
        self.assertFalse(is_safe_backup_setting_key("api_token"))

    def test_prefs_persist_and_merge_after_fresh_or_partial_reset(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                app_dir = Path(tmp) / "bot_app"
                data_dir = app_dir / "data"
                data_dir.mkdir(parents=True, exist_ok=True)
                db_path = data_dir / "hydrocompress.db"
                owner_id = 999001

                db1 = Database(db_path)
                await db1.init(
                    owner_id=owner_id,
                    default_access_mode="public",
                    default_concurrent_jobs=2,
                    default_max_threads=4,
                    default_uploader="bot",
                )
                await db1.set_setting("ls_capture_mode:999001", "1")
                await db1.set_setting("user_session_string", "SECRET_SESSION_DO_NOT_MIRROR")
                await db1.set_setting("web_proxy_pool", "http://user:pass@proxy.local:8080")
                await db1.set_auto_mode(owner_id, True)
                await db1.set_send_as_document(owner_id, True)
                await db1.set_watermark(owner_id, "@MiCanal", pos="tr")
                await db1.set_custom_thumb(owner_id, "THUMB_FILE_ID_123")
                await db1.save_default_options(owner_id, {"preset": "balanced", "crf": 24, "prefer_vp9": True})
                await db1.set_output_channel(owner_id, -100123456789, "Mi Canal")
                await db1.add_watched_channel(
                    user_id=owner_id,
                    chat_id=owner_id,
                    channel_url="https://example.com/serie",
                    channel_name="Serie Demo",
                )
                await db1.close()

                # Verificar que el espejo contiene prefs y NO contiene secretos
                mirror_list = auto_mirror_paths(db_path)
                self.assertTrue(len(mirror_list) >= 1)
                mirror_txt = mirror_list[0].read_text(encoding="utf-8")
                self.assertNotIn("SECRET_SESSION_DO_NOT_MIRROR", mirror_txt)
                self.assertNotIn("proxy.local", mirror_txt)
                mirror_data = json.loads(mirror_txt)
                self.assertEqual(mirror_data["settings"].get("ls_capture_mode:999001"), "1")
                owner_m = next(u for u in mirror_data["users"] if u["user_id"] == owner_id)
                self.assertEqual(owner_m["custom_thumb_file_id"], "THUMB_FILE_ID_123")
                self.assertIn("balanced", owner_m["default_options_json"])
                self.assertTrue(owner_m["auto_mode"])
                self.assertTrue(owner_m["send_as_document"])
                self.assertEqual(owner_m["watermark_text"], "@MiCanal")

                # Caso 1: BD completamente perdida/nueva tras /update o reinicio
                for suf in ("", "-wal", "-shm", ".bak"):
                    p = Path(f"{db_path}{suf}")
                    if p.exists():
                        p.unlink()

                db2 = Database(db_path)
                await db2.init(
                    owner_id=owner_id,
                    default_access_mode="public",
                    default_concurrent_jobs=2,
                    default_max_threads=4,
                    default_uploader="bot",
                )
                self.assertEqual(await db2.get_setting("ls_capture_mode:999001", "0"), "1")
                u2 = await db2.get_user(owner_id)
                self.assertIsNotNone(u2)
                assert u2 is not None
                self.assertTrue(u2.auto_mode)
                self.assertTrue(u2.send_as_document)
                self.assertEqual(u2.watermark_text, "@MiCanal")
                self.assertEqual(u2.watermark_pos, "tr")
                self.assertEqual(u2.custom_thumb_file_id, "THUMB_FILE_ID_123")
                self.assertEqual((await db2.get_default_options(owner_id) or {}).get("crf"), 24)
                self.assertEqual(await db2.get_output_channel(owner_id), (-100123456789, "Mi Canal"))
                ch2 = await db2.list_watched_channels(user_id=owner_id)
                self.assertEqual(len(ch2), 1)

                # Caso 2: BD existente con pérdida parcial (settings_count > 0, pero falta ls_capture_mode y default_options)
                await db2.conn.execute("DELETE FROM settings WHERE key = 'ls_capture_mode:999001';")
                await db2.conn.execute("UPDATE users SET default_options_json = NULL, custom_thumb_file_id = NULL WHERE user_id = ?;", (owner_id,))
                await db2.conn.commit()
                # Restaurar espejo intacto para simular pérdida solo de SQLite
                mirror_list[0].write_text(mirror_txt, encoding="utf-8")
                if len(mirror_list) > 1:
                    mirror_list[1].write_text(mirror_txt, encoding="utf-8")
                # Cerrar conexión sin sobrescribir espejo
                db2._suppress_auto_mirror = True
                await db2.close()

                db3 = Database(db_path)
                await db3.init(
                    owner_id=owner_id,
                    default_access_mode="public",
                    default_concurrent_jobs=2,
                    default_max_threads=4,
                    default_uploader="bot",
                )
                self.assertEqual(await db3.get_setting("ls_capture_mode:999001", "0"), "1")
                self.assertEqual((await db3.get_default_options(owner_id) or {}).get("preset"), "balanced")
                self.assertEqual(await db3.get_custom_thumb(owner_id), "THUMB_FILE_ID_123")
                # Sin duplicar canales vigilados en fusión aditiva
                ch3 = await db3.list_watched_channels(user_id=owner_id)
                self.assertEqual(len(ch3), 1)
                await db3.close()

        asyncio.run(_run())

    def test_git_updater_preserves_wal_shm_bak_and_mirrors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            dst = Path(tmp) / "dst"
            src.mkdir()
            dst.mkdir()

            protected = [
                "hydrocompress.db",
                "hydrocompress.db-wal",
                "hydrocompress.db-shm",
                "hydrocompress.db.bak",
                "settings_mirror.json",
                ".hydrocompress_settings_backup.json",
            ]
            for fn in protected:
                (src / fn).write_text("CORRUPT_FROM_REPO", encoding="utf-8")
                (dst / fn).write_text("USER_LOCAL_DATA", encoding="utf-8")

            (src / "sample.py").write_text("X = 2\n", encoding="utf-8")
            (dst / "sample.py").write_text("X = 1\n", encoding="utf-8")

            count, changed = _sync_source_tree_with_files(src, dst)
            self.assertEqual(count, 1)
            self.assertEqual(changed, ["sample.py"])
            for fn in protected:
                self.assertEqual((dst / fn).read_text(encoding="utf-8"), "USER_LOCAL_DATA")


class TestLsExplorerUpgrades(unittest.TestCase):
    def test_filter_sort_search_and_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            data = Path(tmp) / "data"
            ws.mkdir()
            data.mkdir()

            (ws / "CarpetaA").mkdir()
            vid_small = ws / "beta_clip.mp4"
            vid_big = ws / "alpha_movie.mkv"
            arc = ws / "pack.zip"
            doc = ws / "notas.txt"

            vid_small.write_bytes(b"v" * 200)
            vid_big.write_bytes(b"v" * 1200)
            arc.write_bytes(b"z" * 500)
            doc.write_bytes(b"t" * 50)

            now = time.time()
            os.utime(ws / "CarpetaA", (now - 1000, now - 1000))
            os.utime(vid_small, (now - 10, now - 10))
            os.utime(vid_big, (now - 300, now - 300))
            os.utime(arc, (now - 100, now - 100))
            os.utime(doc, (now - 500, now - 500))

            entries = list_workspace_dir(ws, "", data_dir=data)
            self.assertTrue(all(e.mtime > 0 for e in entries))

            self.assertEqual([e.name for e in filter_workspace_entries(entries, "dir")], ["CarpetaA"])
            self.assertEqual([e.name for e in filter_workspace_entries(entries, "other")], ["notas.txt"])
            self.assertEqual(
                [e.name for e in filter_workspace_entries(entries, "video", search_query="ALPHA")],
                ["alpha_movie.mkv"],
            )
            by_size = filter_workspace_entries(entries, "all", sort_by="size")
            self.assertEqual(by_size[0].name, "alpha_movie.mkv")
            by_date = filter_workspace_entries(entries, "all", sort_by="date")
            self.assertEqual(by_date[0].name, "beta_clip.mp4")

    def test_mkdir_move_meta_migration_and_batch_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            data = Path(tmp) / "data"
            ws.mkdir()
            data.mkdir()

            f1 = ws / "video1.mp4"
            f2 = ws / "doc1.txt"
            f1.write_bytes(b"1" * 1024)
            f2.write_bytes(b"2" * 512)
            register_workspace_ttl(ws, data, f1, ttl_hours=24.0)
            pin_workspace_path(ws, data, "video1.mp4")

            with self.assertRaises(ValueError):
                create_workspace_folder(ws, "", "../escape")

            sub_rel, sub_dir = create_workspace_folder(ws, "", "Series 2026")
            self.assertTrue(sub_dir.is_dir())
            self.assertEqual(sub_rel, "Series 2026")

            dirs = list_workspace_dirs_recursive(ws, exclude_rels={sub_rel})
            self.assertEqual(dirs, [""])

            new_rel, new_p = move_workspace_entry(ws, data, "video1.mp4", sub_rel)
            self.assertTrue(new_p.is_file())
            self.assertTrue(is_workspace_pinned(data, new_rel))
            self.assertIn(new_rel, load_workspace_ttl(data))

            ren_rel, ren_p = rename_workspace_entry(ws, data, new_rel, "video_renombrado")
            self.assertTrue(ren_p.is_file())
            self.assertEqual(ren_p.name, "video_renombrado.mp4")
            self.assertTrue(is_workspace_pinned(data, ren_rel))
            self.assertIn(ren_rel, load_workspace_ttl(data))

            with self.assertRaises(ValueError):
                move_workspace_entry(ws, data, sub_rel, sub_rel)

            deleted, freed, failed = delete_workspace_entries(ws, data, [ren_rel, "doc1.txt"])
            self.assertEqual(deleted, 2)
            self.assertEqual(freed, 1536)
            self.assertEqual(failed, [])
            self.assertFalse(ren_p.exists())
            self.assertFalse(f2.exists())

    def test_ls_keyboards_and_disk_bar(self) -> None:
        bar = format_disk_usage_bar(50, 100, width=10)
        self.assertEqual(bar, "[█████░░░░░] 50%")

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "demo.mkv").write_bytes(b"x" * 10)
            (ws / "arc.zip").write_bytes(b"z" * 10)
            entries = list_workspace_dir(ws, "")
            vid_idx = next(i for i, e in enumerate(entries) if e.is_video)
            vid = entries[vid_idx]
            kb = build_ls_keyboard(
                entries,
                "",
                select_mode=False,
                active_filter="video",
                sort_by="size",
                search_query="demo",
            )
            flat_cbs = [b.callback_data for r in kb.inline_keyboard for b in r]
            self.assertIn("ls:clrsearch", flat_cbs)
            self.assertIn("ls:flt:video", flat_cbs)
            self.assertIn("ls:sort", flat_cbs)
            self.assertIn("ls:mkdir", flat_cbs)
            self.assertIn(f"ls:remux:{vid_idx}", flat_cbs)

            kb_sel = build_ls_keyboard(entries, "", select_mode=True, selected_rels={"demo.mkv"})
            flat_sel = [b.callback_data for r in kb_sel.inline_keyboard for b in r]
            self.assertIn("ls:bsend", flat_sel)
            self.assertIn("ls:bmv", flat_sel)
            self.assertIn("ls:bdel", flat_sel)

            kb_item = build_ls_item_keyboard(0, vid)
            flat_item = [b.callback_data for r in kb_item.inline_keyboard for b in r]
            self.assertIn("ls:remux:0", flat_item)
            self.assertIn("ls:mediainfo:0", flat_item)
            self.assertIn("ls:ss:0", flat_item)
            self.assertIn("ls:ren:0", flat_item)
            self.assertIn("ls:mv:0", flat_item)
            self.assertIn("ls:pin:0", flat_item)

            kb_mv = build_ls_move_keyboard(["", "Peliculas"])
            self.assertEqual(kb_mv.inline_keyboard[0][0].callback_data, "ls:mvgo:0")
            self.assertEqual(kb_mv.inline_keyboard[-1][0].callback_data, "ls:mvnew")

            kb_del = build_ls_batch_delete_confirm_keyboard(3)
            self.assertEqual(kb_del.inline_keyboard[0][0].callback_data, "ls:bdelok")


class TestPersistentSearchAndEstrenosWindows(unittest.TestCase):
    def _get_func_node(self, file_path: Path, func_name: str) -> ast.AsyncFunctionDef | ast.FunctionDef:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == func_name:
                return node
        self.fail(f"No se encontró función {func_name} en {file_path}")

    def test_user_handlers_search_and_catalog_picks_stay_open(self) -> None:
        uh = BOT_ROOT / "handlers" / "user_handlers.py"
        targets = [
            "cb_compucali_search",
            "cb_unified_search",
            "cb_animeyt_search",
            "cb_apk_actions",
            "_handle_catalog_callback",
            "cb_youtube_search",
        ]
        src_lines = uh.read_text(encoding="utf-8").splitlines()
        for fn_name in targets:
            node = self._get_func_node(uh, fn_name)
            seg = "\n".join(src_lines[node.lineno - 1 : node.end_lineno])
            # Solo validar la rama de selección ("pick")
            self.assertIn('"pick"', seg, f"{fn_name} debe tener rama pick")
            pick_part = seg.split('"pick"', 1)[1]
            self.assertNotIn(
                "wait_msg=query.message",
                pick_part,
                f"{fn_name} no debe sobrescribir query.message al abrir un resultado",
            )
            for forbidden_pop in (
                "pending_searches.pop(",
                "pending_unified_searches.pop(",
                "pending_anime_searches.pop(",
                "pending_catalogs.pop(",
                "pending_youtube_searches.pop(",
            ):
                self.assertNotIn(
                    forbidden_pop,
                    pick_part,
                    f"{fn_name} no debe eliminar la sesión de búsqueda al elegir un resultado",
                )

    def test_manga_books_pcgames_picks_stay_open(self) -> None:
        for rel, fn_name, bad_expr in [
            ("handlers/manga_handlers.py", "cb_manga_actions", "wait_msg=query.message"),
            ("handlers/books_handlers.py", "cb_books_actions", "edit_msg=query.message"),
            ("handlers/pcgames_handlers.py", "cb_pcgames_actions", "edit_msg=query.message"),
        ]:
            fp = BOT_ROOT / rel
            src_lines = fp.read_text(encoding="utf-8").splitlines()
            node = self._get_func_node(fp, fn_name)
            seg = "\n".join(src_lines[node.lineno - 1 : node.end_lineno])
            sel_part = seg.split('action == "sel"', 1)[1].split("return", 1)[0]
            self.assertNotIn(bad_expr, sel_part, f"{rel}:{fn_name} no debe reemplazar query.message en action=='sel'")


if __name__ == "__main__":
    unittest.main()
