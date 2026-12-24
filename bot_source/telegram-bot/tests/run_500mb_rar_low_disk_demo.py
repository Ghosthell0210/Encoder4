"""Prueba real manual: genera un RAR de 500 MB en 5 partes y lo extrae con poco disco.

Uso en el servidor (con `rar` y `unrar` instalados o en ./bin/):
    python3.11 tests/run_500mb_rar_low_disk_demo.py
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

BOT_ROOT = Path(__file__).resolve().parents[1]
if str(BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(BOT_ROOT))

from core.low_disk_extract import (  # noqa: E402
    LowDiskExtractProgress,
    extract_rar_volumes_low_disk,
    inspect_multipart_archive,
    plan_extraction_space,
)


def _find_tool(name: str) -> str | None:
    local = BOT_ROOT / "bin" / name
    if local.is_file():
        return str(local)
    return shutil.which(name)


async def main() -> int:
    rar_bin = _find_tool("rar")
    unrar_bin = _find_tool("unrar")
    if not rar_bin or not unrar_bin:
        print("Faltan binarios 'rar' y/o 'unrar'. Instálalos o colócalos en bot_source/telegram-bot/bin/.")
        return 2

    with tempfile.TemporaryDirectory(prefix="hydro_rar500_") as td:
        root = Path(td)
        src = root / "demo_500mb.bin"
        mib = 1024 * 1024
        orig_sha = hashlib.sha256()
        print("1/4 Generando archivo fuente de 500 MB...")
        with src.open("wb") as fh:
            for i in range(500):
                blk = (bytes([i % 251]) * 16) + (b"X" * (mib - 16))
                fh.write(blk)
                orig_sha.update(blk)

        print("2/4 Creando RAR de 500 MB en 5 partes de 100 MB (sin compresión)...")
        arc_base = root / "demo_500mb.rar"
        subprocess.run([rar_bin, "a", "-v100m", "-m0", "-ep", str(arc_base), str(src)], check=True)
        src.unlink()

        part1 = root / "demo_500mb.part1.rar"
        info = await inspect_multipart_archive(part1, BOT_ROOT / "bin")
        free_bytes = shutil.disk_usage(root).free
        plan = plan_extraction_space(info, free_bytes)
        print(f"3/4 Plan: mode={plan.mode} | partes={len(info.parts)} | faltantes={info.missing_parts}")
        print(f"    {plan.message}")

        async def _progress(p: LowDiskExtractProgress) -> None:
            print(
                f"    [{p.percent:3d}%] parte {p.current_part_index}/{p.total_parts} ({p.current_part_name}) "
                f"| borradas={len(p.deleted_parts)} | extraido={p.extracted_bytes / mib:.1f} MiB "
                f"| libre={p.free_bytes / (1024**3):.2f} GiB"
            )

        print("4/4 Extrayendo con unrar x -vp (borrado progresivo por volumen)...")
        res = await extract_rar_volumes_low_disk(
            info,
            root / "extracted",
            BOT_ROOT / "bin",
            on_progress=_progress,
            unrar_exe=unrar_bin,
        )

        out_file = root / "extracted" / "demo_500mb.bin"
        out_sha = hashlib.sha256()
        with out_file.open("rb") as fh:
            for blk in iter(lambda: fh.read(mib), b""):
                out_sha.update(blk)

        ok = out_sha.hexdigest() == orig_sha.hexdigest() and not res.remaining_parts and len(res.deleted_parts) == 5
        print(f"Resultado: {'OK' if ok else 'FALLO'} | borradas={res.deleted_parts} | restantes={res.remaining_parts}")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
