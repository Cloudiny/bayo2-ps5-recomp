#!/usr/bin/env python3
# ps5-switch-recomp-template — Self-contained shader cache packer (TKSPACK1 / NXSPACK1).
# SPDX-License-Identifier: GPL-3.0-or-later
"""Fold loose translated shader cache files into a single binary shader-cache.pack."""

from __future__ import annotations

import argparse
import os
import re
import struct
import sys
import tempfile
from pathlib import Path

MAGIC = b"TKSPACK1"
PACK = "shader-cache.pack"
KINDS = {".spv": 1, ".res.json": 2, ".use": 3, ".in": 4}
NAME_RE = re.compile(r"([0-9a-f]{64})(\.spv|\.res\.json|\.use|\.in)")
USE_SIZE = 20


def is_valid_spirv(data: bytes) -> bool:
    """Validate SPIR-V header, instruction word boundaries, and completed entry-point functions."""
    if len(data) <= 20 or (len(data) & 3) != 0:
        return False
    magic, _, _, bound, schema = struct.unpack_from("<5I", data)
    if magic != 0x07230203 or not 0 < bound < (1 << 22) or schema != 0:
        return False
    offset = 20
    entry_points: set[int] = set()
    finished_functions: set[int] = set()
    current_function: int | None = None
    while offset < len(data):
        (word,) = struct.unpack_from("<I", data, offset)
        count = word >> 16
        if not count or offset + 4 * count > len(data):
            return False
        opcode = word & 0xFFFF
        if opcode == 15:  # OpEntryPoint
            if count < 4:
                return False
            entry_points.add(struct.unpack_from("<I", data, offset + 8)[0])
        elif opcode == 54:  # OpFunction
            if count != 5 or current_function is not None:
                return False
            current_function = struct.unpack_from("<I", data, offset + 8)[0]
        elif opcode == 56:  # OpFunctionEnd
            if count != 1 or current_function is None:
                return False
            finished_functions.add(current_function)
            current_function = None
        offset += 4 * count
    return current_function is None and bool(entry_points) and entry_points.issubset(finished_functions)


def loose_files(cache: Path) -> dict[tuple[int, bytes], Path]:
    """Return ``{(kind, key_bytes): path}`` for loose shader cache files."""
    found: dict[tuple[int, bytes], Path] = {}
    for folder, kinds in ((cache, (1, 2, 3)), (cache / "in", (4,))):
        if not folder.is_dir():
            continue
        with os.scandir(folder) as it:
            for entry in it:
                match = NAME_RE.fullmatch(entry.name)
                if not match or not entry.is_file():
                    continue
                kind = KINDS[match.group(2)]
                if kind in kinds:
                    found[(kind, bytes.fromhex(match.group(1)))] = Path(entry.path)
    return found


def read_pack(path: Path) -> dict[tuple[int, bytes], tuple[int, int]]:
    """Read existing pack directory ``{(kind, name): (offset, size)}``."""
    try:
        fp = open(path, "rb")
    except FileNotFoundError:
        return {}
    with fp:
        size = os.fstat(fp.fileno()).st_size
        head = fp.read(16)
        if len(head) != 16 or head[:8] != MAGIC:
            return {}
        count = struct.unpack_from("<I", head, 8)[0]
        raw = fp.read(48 * count)
        if len(raw) != 48 * count:
            return {}
        out: dict[tuple[int, bytes], tuple[int, int]] = {}
        for i in range(count):
            name, kind, length, offset = struct.unpack_from("<32sIIQ", raw, 48 * i)
            if offset + length <= size:
                out[(kind, name)] = (offset, length)
        return out


def _valid(kind: int, data: bytes) -> bool:
    if kind == 1:
        return is_valid_spirv(data)
    return len(data) == USE_SIZE if kind == 3 else len(data) > 0


def pack(cache: Path | str, keep: bool = False) -> tuple[int, int, int, int]:
    """Pack loose cache files inside *cache* into `shader-cache.pack`."""
    cache = Path(cache)
    out = cache / PACK
    packed = read_pack(out)
    loose = loose_files(cache)
    if not loose:
        return len(packed), 0, 0, out.stat().st_size if out.is_file() else 0
    keys = sorted(set(packed) | set(loose))
    index: list[bytes] = []
    written: list[Path] = []
    skipped = 0
    offset = 16 + 48 * len(keys)
    old = open(out, "rb") if packed else None
    try:
        with tempfile.TemporaryDirectory(dir=out.parent, prefix=".pack-") as work:
            tmp = Path(work) / PACK
            with open(tmp, "wb") as dst:
                dst.write(bytes(offset))
                for key in keys:
                    data: bytes | None = None
                    if key in loose:
                        try:
                            data = loose[key].read_bytes()
                        except OSError:
                            data = None
                        if data is not None and _valid(key[0], data):
                            written.append(loose[key])
                        else:
                            data = None
                    if data is None and key in packed and old is not None:
                        old.seek(packed[key][0])
                        data = old.read(packed[key][1])
                    if data is None or not _valid(key[0], data):
                        skipped += 1
                        continue
                    dst.write(data)
                    index.append(struct.pack("<32sIIQ", key[1], key[0], len(data), offset))
                    offset += len(data)
                dst.seek(0)
                dst.write(MAGIC + struct.pack("<II", len(index), 0) + b"".join(index))
                dst.flush()
                os.fsync(dst.fileno())
            os.replace(tmp, out)
    finally:
        if old is not None:
            old.close()
    if not keep:
        for p in written:
            p.unlink(missing_ok=True)
        try:
            (cache / "in").rmdir()
        except OSError:
            pass
    return len(index), len(written), skipped, offset


def pack_eows(spv_dir: Path | str, out_pack: Path | str | None = None) -> tuple[int, int]:
    """Pack loose 64-bit-hash `<16-hex>.spv` files into a sorted EOWS v1 binary pack."""
    src_dir = Path(spv_dir)
    out = Path(out_pack) if out_pack is not None else (src_dir / PACK)
    entries: list[tuple[int, bytes]] = []
    for p in src_dir.iterdir():
        if p.suffix != ".spv" or len(p.stem) != 16:
            continue
        try:
            h = int(p.stem, 16)
        except ValueError:
            continue
        data = p.read_bytes()
        if not is_valid_spirv(data):
            continue
        entries.append((h, data))
    entries.sort(key=lambda e: e[0])
    if not entries:
        return 0, 0
    out.parent.mkdir(parents=True, exist_ok=True)
    offset = 16 + len(entries) * 24
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".pack-") as work:
        tmp = Path(work) / out.name
        with open(tmp, "wb") as dst:
            dst.write(struct.pack("<4sIII", b"EOWS", 1, len(entries), 0))
            for h, data in entries:
                dst.write(struct.pack("<QQII", h, offset, len(data), 0))
                offset += len(data)
            for _, data in entries:
                dst.write(data)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp, out)
    return len(entries), offset


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fold loose shader cache files into shader-cache.pack.")
    ap.add_argument("cache", type=Path, help="Shader cache directory")
    ap.add_argument("--keep", action="store_true", help="Keep loose files after packing")
    ap.add_argument(
        "--format",
        choices=("tkspack", "eows"),
        default="tkspack",
        help="Pack format: tkspack (64-hex SHA256 SwitchRecomp) or eows (16-hex FNV-1a GLSL->SPIR-V)",
    )
    ap.add_argument("--out", type=Path, default=None, help="Optional output pack path (eows format)")
    args = ap.parse_args(argv)
    if not args.cache.is_dir():
        print(f"ERROR: {args.cache} is not a directory", file=sys.stderr)
        return 1
    if args.format == "eows":
        n, size = pack_eows(args.cache, args.out)
        dst = args.out or (args.cache / PACK)
        print(f"{dst}: {n} SPIR-V entries, {size / 2**20:.1f} MiB (EOWS v1)")
        return 0
    n, new, skipped, size = pack(args.cache, keep=args.keep)
    print(f"{args.cache / PACK}: {n} entries, {size / 2**20:.1f} MiB ({new} folded, {skipped} skipped)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
