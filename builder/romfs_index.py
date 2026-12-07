# ps5-switch-recomp-template — Self-contained Switch RomFS index & packed image reader/builder.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Self-contained RomFS indexer (`romfs-index.bin` + `romfs_config.h`) with zero external tool imports.

Adapted from MacNativeGames / upstream Switch recompilation RomFS layout (MIT / GPL-3.0-or-later).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
import time
from pathlib import Path
from typing import Any

GENERATED_MARKER = "GENERATED_BY_PS5_ROMFS_INDEX"
MAGIC = b"TOTKRFS1"
HEADER = struct.Struct("<8sQQ")
ROW = struct.Struct("<QQII")


def build_index(manifest: dict[str, Any]) -> bytes:
    """Build packed binary index bytes from an `index.json` manifest dict."""
    files = sorted(manifest["files"], key=lambda e: e["path"].encode("utf-8"))
    size = int(manifest["romfs_size"])
    strings = bytearray()
    rows = bytearray()
    previous: bytes | None = None
    for item in files:
        path = str(item["path"])
        name = path.encode("utf-8")
        if not name or name.startswith(b"/") or b"\\" in name or b"\0" in name:
            raise ValueError(f"romfs_index: malformed path in index.json (entry {len(rows) // ROW.size})")
        if name == previous:
            raise ValueError("romfs_index: duplicate path in index.json")
        previous = name
        offset = int(item["offset"])
        entry_size = int(item["size"])
        if offset < 0 or entry_size < 0 or offset + entry_size > size:
            raise ValueError(f"romfs_index: entry {len(rows) // ROW.size} lies outside image")
        rows += ROW.pack(offset, entry_size, len(strings), len(name) + 1)
        strings += name + b"\0"
    return HEADER.pack(MAGIC, len(files), HEADER.size + len(rows)) + bytes(rows) + bytes(strings)


class LooseImage:
    """Seek/read adapter serving loose RomFS trees through the packed `romfs.bin` stream API."""

    def __init__(self, manifest: dict[str, Any]) -> None:
        self.root = Path(manifest["loose"])
        self.at = {int(e["offset"]): e for e in manifest["files"] if int(e["size"]) > 0}
        self.pos = 0

    def seek(self, offset: int) -> None:
        self.pos = offset

    def read(self, n: int) -> bytes:
        if not n:
            return b""
        entry = self.at[self.pos]
        with open(self.root / entry["path"], "rb") as fp:
            return fp.read(min(n, int(entry["size"])))

    def __enter__(self) -> LooseImage:
        return self

    def __exit__(self, *_: object) -> bool:
        return False


def open_image(romfs: Path, manifest: dict[str, Any]):
    """Open `romfs.bin` or an equivalent loose-tree reader matching `manifest`."""
    return LooseImage(manifest) if manifest.get("loose") else (Path(romfs) / "romfs.bin").open("rb")


def write_if_changed(path: Path, data: bytes) -> None:
    if path.exists() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def write(romfs: Path, out: Path) -> tuple[int, int, float]:
    """Write `romfs-index.bin` and `romfs_config.h` into *out*."""
    t0 = time.monotonic()
    romfs = Path(romfs)
    out = Path(out)
    manifest = json.loads((romfs / "index.json").read_text(encoding="utf-8"))
    if manifest.get("status") != "pass":
        raise RuntimeError(f"romfs_index: {romfs / 'index.json'} does not record a verified extraction")
    image = romfs / "romfs.bin"
    if manifest.get("loose"):
        if not Path(manifest["loose"]).is_dir():
            raise FileNotFoundError(
                f"romfs_index: loose RomFS folder {manifest['loose']} referenced by index.json is missing"
            )
    elif not image.is_file() or image.stat().st_size != int(manifest["romfs_size"]):
        raise RuntimeError(f"romfs_index: {image} is missing or its size differs from index.json")
    index = build_index(manifest)
    count = len(manifest["files"])
    write_if_changed(out / "romfs-index.bin", index)
    config = (
        f"// RomFS image and index identity, written by builder/romfs_index.py; do not edit. {GENERATED_MARKER}\n"
        "#pragma once\n"
        f"#define ROMFS_IMAGE_SIZE {int(manifest['romfs_size'])}ull\n"
        f"#define ROMFS_IMAGE_SHA256 \"{str(manifest['romfs_sha256']).lower()}\"\n"
        f"#define ROMFS_INDEX_SHA256 \"{hashlib.sha256(index).hexdigest()}\"\n"
        f"#define ROMFS_FILE_COUNT {count}ull\n"
    )
    write_if_changed(out / "romfs_config.h", config.encode("utf-8"))
    return count, len(index), time.monotonic() - t0


def write_placeholder(out: Path) -> None:
    """Emit placeholder `romfs_config.h` when no RomFS is present at runtime build time."""
    out = Path(out)
    (out / "romfs-index.bin").unlink(missing_ok=True)
    config = (
        f"// No RomFS found by builder/romfs_index.py; do not edit. {GENERATED_MARKER}\n"
        "#pragma once\n"
        "#define ROMFS_MISSING 1\n"
        "#define ROMFS_IMAGE_SIZE 0ull\n"
        "#define ROMFS_IMAGE_SHA256 \"\"\n"
        "#define ROMFS_INDEX_SHA256 \"\"\n"
        "#define ROMFS_FILE_COUNT 0ull\n"
    )
    write_if_changed(out / "romfs_config.h", config.encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build binary RomFS index and romfs_config.h.")
    ap.add_argument("--romfs", type=Path, required=True, help="Directory with romfs.bin and index.json")
    ap.add_argument("--out", type=Path, required=True, help="Output build directory")
    args = ap.parse_args(argv)
    count, size, dt = write(args.romfs.resolve(), args.out.resolve())
    print(f"romfs index: {count} files, {size:,} bytes, {dt:.1f} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
