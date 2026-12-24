"""Pruebas para core.low_disk_extract (detección multiparte, fórmulas de disco y PTY unrar x -vp)."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_regression import _ensure_external_stubs  # noqa: E402

_ensure_external_stubs()
if importlib.util.find_spec("aiosqlite") is None:
    _aiosql_stub = types.ModuleType("aiosqlite")
    _aiosql_stub.Connection = object  # type: ignore[attr-defined]
    _aiosql_stub.Row = object  # type: ignore[attr-defined]
    sys.modules["aiosqlite"] = _aiosql_stub

from core import low_disk_extract as lde  # noqa: E402

GIB = 1024**3
MIB = 1024**2


def _make_fake_unrar(path: Path, mode: str) -> Path:
    script = f"""#!/usr/bin/env python3.11
import os, sys, time

args = sys.argv[1:]
arc_path = args[-2]
dest_dir = args[-1]
os.makedirs(dest_dir, exist_ok=True)
base_dir = os.path.dirname(arc_path)
base_name = os.path.basename(arc_path)
stem = base_name.split(".part")[0]
mode = {mode!r}

if mode == "wrong_password":
    sys.stdout.write("Extracting from " + arc_path + "\\n")
    sys.stdout.flush()
    time.sleep(0.05)
    sys.stdout.write("CRC failed in the encrypted file payload.bin. Wrong password ?\\n")
    sys.stdout.flush()
    sys.exit(11)

if mode == "slow_hang":
    sys.stdout.write("Extracting  payload.bin   15%\\r")
    sys.stdout.flush()
    time.sleep(10)
    sys.exit(0)

out_file = os.path.join(dest_dir, "payload.bin")
with open(out_file, "wb") as out:
    for idx in range(1, 6):
        part_name = f"{{stem}}.part{{idx}}.rar"
        part_path = os.path.join(base_dir, part_name)
        if idx > 1:
            sys.stdout.write(f"Insert disk with {{part_path}} [C]ontinue, [Q]uit\\n")
            sys.stdout.flush()
            resp = sys.stdin.readline().strip().lower()
            if resp not in ("c", ""):
                sys.exit(255)
            prev_path = os.path.join(base_dir, f"{{stem}}.part{{idx - 1}}.rar")
            if os.path.exists(prev_path):
                sys.stdout.write(f"PREV_STILL_EXISTS:{{idx - 1}}\\n")
                sys.stdout.flush()
                sys.exit(99)
        if not os.path.exists(part_path):
            sys.stdout.write(f"Cannot find volume {{part_path}}\\n")
            sys.stdout.flush()
            sys.exit(10)
        with open(part_path, "rb") as pf:
            out.write(pf.read())
        pct = idx * 20
        sys.stdout.write(f"Extracting  payload.bin   {{pct}}%\\n")
        sys.stdout.flush()
        time.sleep(0.05)
sys.stdout.write("All OK\\n")
sys.stdout.flush()
sys.exit(0)
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class TestLowDiskExtract(unittest.TestCase):
    def test_discover_multipart_volumes_and_missing_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for i in (1, 2, 4):
                (root / f"Juego.part{i}.rar").write_bytes(b"Rar!" + b"0" * 100)
            kind, first, parts, missing = lde.discover_multipart_volumes(root / "Juego.part2.rar")
            self.assertEqual(kind, "rar_part")
            self.assertEqual(first.name, "Juego.part1.rar")
            self.assertEqual([p.name for p in parts], ["Juego.part1.rar", "Juego.part2.rar", "Juego.part4.rar"])
            self.assertEqual(missing, ["Juego.part3.rar"])

            # .rar + .r00/.r02 (missing .r01)
            (root / "Pelicula.rar").write_bytes(b"Rar!")
            (root / "Pelicula.r00").write_bytes(b"00")
            (root / "Pelicula.r02").write_bytes(b"02")
            kind_r, first_r, parts_r, miss_r = lde.discover_multipart_volumes(root / "Pelicula.r00")
            self.assertEqual(kind_r, "rar_old")
            self.assertEqual(first_r.name, "Pelicula.rar")
            self.assertEqual([p.name for p in parts_r], ["Pelicula.rar", "Pelicula.r00", "Pelicula.r02"])
            self.assertEqual(miss_r, ["Pelicula.r01"])

            # .7z.001 / .003 (missing .002)
            (root / "Datos.7z.001").write_bytes(b"7z")
            (root / "Datos.7z.003").write_bytes(b"03")
            kind_7z, _, _, miss_7z = lde.discover_multipart_volumes(root / "Datos.7z.001")
            self.assertEqual(kind_7z, "7z_split")
            self.assertEqual(miss_7z, ["Datos.7z.002"])

            # .zip + .z01
            (root / "Pack.zip").write_bytes(b"PK")
            (root / "Pack.z01").write_bytes(b"z1")
            kind_z, first_z, parts_z, miss_z = lde.discover_multipart_volumes(root / "Pack.zip")
            self.assertEqual(kind_z, "zip_split")
            self.assertEqual(first_z.name, "Pack.zip")
            self.assertEqual(miss_z, [])
            self.assertEqual(len(parts_z), 2)

    def test_parse_listings_no_double_count_and_encrypted_headers(self) -> None:
        unrar_out = """
Archive: Juego.part1.rar
Details: RAR 5, volume 1

        Name: juego.iso
        Type: File
        Size: 524288000
       Flags: split after encrypted

Archive: Juego.part2.rar
Details: RAR 5, volume 2

        Name: juego.iso
        Type: File
        Size: 524288000
       Flags: split before split after encrypted

        Name: leeme.txt
        Type: File
        Size: 1024
"""
        total, known, req_pw, hdr_enc = lde.parse_unrar_lt_output(unrar_out)
        self.assertTrue(known)
        self.assertEqual(total, 524288000 + 1024)
        self.assertTrue(req_pw)
        self.assertFalse(hdr_enc)

        enc_hdr_out = "Archive: Secret.part1.rar\nEnter password (will not be echoed) for Secret.part1.rar:"
        _, known_e, req_e, hdr_e = lde.parse_unrar_lt_output(enc_hdr_out)
        self.assertFalse(known_e)
        self.assertTrue(req_e)
        self.assertTrue(hdr_e)

        seven_out = """
----------
Path = folder
Size = 0
Folder = +

Path = video.mkv
Size = 1048576
Folder = -
Encrypted = +
"""
        total_7, known_7, req_7, hdr_7 = lde.parse_7zz_l_slt_output(seven_out)
        self.assertTrue(known_7)
        self.assertEqual(total_7, 1048576)
        self.assertTrue(req_7)
        self.assertFalse(hdr_7)

    def test_plan_extraction_space_formulas(self) -> None:
        base_parts = [Path(f"g.part{i}.rar") for i in range(1, 6)]
        rar_info = lde.MultipartArchiveInfo(
            archive_path=base_parts[0],
            format_kind="rar_part",
            is_multipart=True,
            is_rar_volume=True,
            parts=base_parts,
            total_parts_bytes=500 * MIB,
            max_part_bytes=100 * MIB,
            uncompressed_bytes=10 * GIB,
            size_known=True,
        )
        # Normal: libre >= 10 GiB + 5 GiB = 15 GiB
        self.assertEqual(lde.plan_extraction_space(rar_info, 15 * GIB).mode, "normal")

        # Poco disco RAR: necesita (10 GiB - 500 MiB) + 100 MiB + 5 GiB = 14 GiB + 624 MiB
        low_req = (10 * GIB - 500 * MIB) + 100 * MIB + 5 * GIB
        plan_ld = lde.plan_extraction_space(rar_info, low_req)
        self.assertEqual(plan_ld.mode, "low_disk_rar")
        self.assertEqual(plan_ld.required_bytes, low_req)

        # Insuficiente RAR
        plan_ins = lde.plan_extraction_space(rar_info, low_req - 200 * MIB)
        self.assertEqual(plan_ins.mode, "insufficient")
        self.assertEqual(plan_ins.shortfall_bytes, 200 * MIB)

        # 7z/zip/.001 nunca entran a low_disk_rar
        for non_rar in ("7z_split", "zip_split", "split_001"):
            with self.subTest(kind=non_rar):
                info_nr = lde.MultipartArchiveInfo(
                    archive_path=Path("x.001"),
                    format_kind=non_rar,  # type: ignore[arg-type]
                    is_multipart=True,
                    is_rar_volume=False,
                    parts=[Path("x.001"), Path("x.002")],
                    total_parts_bytes=500 * MIB,
                    max_part_bytes=250 * MIB,
                    uncompressed_bytes=10 * GIB,
                    size_known=True,
                )
                p_nr = lde.plan_extraction_space(info_nr, 14 * GIB)
                self.assertEqual(p_nr.mode, "insufficient")
                self.assertEqual(p_nr.shortfall_bytes, 1 * GIB)

    def test_pty_progressive_delete_in_order_and_last_only_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_unrar = _make_fake_unrar(bin_dir / "unrar", "ok")

            parts: list[Path] = []
            expected = bytearray()
            for i in range(1, 6):
                p = root / f"Movie.part{i}.rar"
                data = f"VOL{i}".encode("ascii") * 4096
                p.write_bytes(data)
                parts.append(p)
                expected.extend(data)

            info = lde.MultipartArchiveInfo(
                archive_path=parts[0],
                format_kind="rar_part",
                is_multipart=True,
                is_rar_volume=True,
                parts=parts,
                total_parts_bytes=len(expected),
                max_part_bytes=len(expected) // 5,
                uncompressed_bytes=len(expected),
                size_known=True,
            )
            progress_events: list[lde.LowDiskExtractProgress] = []

            async def _on_prog(ev: lde.LowDiskExtractProgress) -> None:
                progress_events.append(ev)

            dest = root / "out"
            res = asyncio.run(
                lde.extract_rar_volumes_low_disk(
                    info,
                    dest,
                    bin_dir,
                    on_progress=_on_prog,
                    unrar_exe=str(fake_unrar),
                    emergency_min_free_bytes=1,
                )
            )
            self.assertEqual(res.deleted_parts, [f"Movie.part{i}.rar" for i in range(1, 6)])
            self.assertEqual(res.remaining_parts, [])
            self.assertEqual((dest / "payload.bin").read_bytes(), bytes(expected))
            self.assertTrue(any(e.percent == 100 for e in progress_events))

    def test_wrong_password_preserves_all_parts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_unrar = _make_fake_unrar(bin_dir / "unrar", "wrong_password")
            parts = [root / f"Secret.part{i}.rar" for i in range(1, 6)]
            for p in parts:
                p.write_bytes(b"Rar!" + b"x" * 1024)
            info = lde.MultipartArchiveInfo(
                archive_path=parts[0],
                format_kind="rar_part",
                is_multipart=True,
                is_rar_volume=True,
                parts=parts,
                total_parts_bytes=sum(p.stat().st_size for p in parts),
                max_part_bytes=parts[0].stat().st_size,
                uncompressed_bytes=10240,
                size_known=True,
                requires_password=True,
            )
            with self.assertRaises(lde.LowDiskExtractError) as ctx:
                asyncio.run(
                    lde.extract_rar_volumes_low_disk(
                        info,
                        root / "out",
                        bin_dir,
                        password="mala",
                        unrar_exe=str(fake_unrar),
                        emergency_min_free_bytes=1,
                    )
                )
            self.assertEqual(ctx.exception.error_kind, "password")
            self.assertEqual(ctx.exception.deleted_parts, [])
            self.assertEqual(len(ctx.exception.remaining_parts), 5)
            self.assertTrue(all(p.exists() for p in parts))

    def test_emergency_disk_floor_and_cancel_stop_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_unrar = _make_fake_unrar(bin_dir / "unrar", "slow_hang")
            parts = [root / f"Big.part{i}.rar" for i in range(1, 6)]
            for p in parts:
                p.write_bytes(b"Rar!" + b"z" * 1024)
            info = lde.MultipartArchiveInfo(
                archive_path=parts[0],
                format_kind="rar_part",
                is_multipart=True,
                is_rar_volume=True,
                parts=parts,
                total_parts_bytes=5140,
                max_part_bytes=1028,
                uncompressed_bytes=10240,
                size_known=True,
            )
            # Simular que el disco libre cae por debajo de 2 GiB tras arrancar
            FakeUsage = types.SimpleNamespace
            calls = {"n": 0}

            def _fake_disk_usage(_path: Path) -> object:
                calls["n"] += 1
                free_val = 10 * GIB if calls["n"] == 1 else (1 * GIB)
                return FakeUsage(total=20 * GIB, used=20 * GIB - free_val, free=free_val)

            with mock.patch.object(lde.shutil, "disk_usage", side_effect=_fake_disk_usage):
                with self.assertRaises(lde.LowDiskExtractError) as ctx_disk:
                    asyncio.run(
                        lde.extract_rar_volumes_low_disk(
                            info,
                            root / "out_disk",
                            bin_dir,
                            unrar_exe=str(fake_unrar),
                            emergency_min_free_bytes=2 * GIB,
                        )
                    )
            self.assertEqual(ctx_disk.exception.error_kind, "low_disk")
            self.assertTrue(all(p.exists() for p in parts))

            # Cancelación por el usuario
            ev = asyncio.Event()

            async def _run_cancel() -> None:
                task = asyncio.create_task(
                    lde.extract_rar_volumes_low_disk(
                        info,
                        root / "out_cancel",
                        bin_dir,
                        cancel_event=ev,
                        unrar_exe=str(fake_unrar),
                        emergency_min_free_bytes=1,
                    )
                )
                await asyncio.sleep(0.2)
                ev.set()
                await task

            with self.assertRaises(lde.LowDiskExtractError) as ctx_cancel:
                asyncio.run(_run_cancel())
            self.assertEqual(ctx_cancel.exception.error_kind, "cancelled")
            self.assertTrue(all(p.exists() for p in parts))

    def test_real_500mb_5part_rar_low_disk(self) -> None:
        rar_bin = shutil.which("rar") or (str(BOT_ROOT / "bin" / "rar") if (BOT_ROOT / "bin" / "rar").is_file() else None)
        unrar_bin = shutil.which("unrar") or (str(BOT_ROOT / "bin" / "unrar") if (BOT_ROOT / "bin" / "unrar").is_file() else None)
        if not rar_bin or not unrar_bin:
            self.skipTest("Se requieren binarios reales 'rar' y 'unrar' para la prueba de 500 MB en 5 partes.")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "test_500mb.bin"
            hasher = hashlib.sha256()
            chunk = b"H" * MIB
            with src.open("wb") as fh:
                for i in range(500):
                    block = bytes([i % 251]) * 16 + chunk[16:]
                    fh.write(block)
                    hasher.update(block)
            orig_sha = hasher.hexdigest()

            arc_base = root / "test_500mb.rar"
            subprocess.run([rar_bin, "a", "-v100m", "-m0", "-ep", str(arc_base), str(src)], check=True)
            src.unlink()

            part1 = root / "test_500mb.part1.rar"
            info = asyncio.run(lde.inspect_multipart_archive(part1, BOT_ROOT / "bin"))
            self.assertEqual(len(info.parts), 5)
            self.assertEqual(info.missing_parts, [])
            self.assertTrue(info.size_known)

            res = asyncio.run(
                lde.extract_rar_volumes_low_disk(
                    info,
                    root / "out",
                    BOT_ROOT / "bin",
                    unrar_exe=unrar_bin,
                )
            )
            self.assertEqual(len(res.deleted_parts), 5)
            self.assertEqual(res.remaining_parts, [])
            out_file = root / "out" / "test_500mb.bin"
            out_hasher = hashlib.sha256()
            with out_file.open("rb") as fh:
                for blk in iter(lambda: fh.read(MIB), b""):
                    out_hasher.update(blk)
            self.assertEqual(out_hasher.hexdigest(), orig_sha)


if __name__ == "__main__":
    unittest.main()
