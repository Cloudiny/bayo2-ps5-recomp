# ps5-switch-recomp-template — Self-contained Switch 2 .nup / .nx container unpacker.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python NUP (NUP\\x01) and NXAR (.nx) extractor requiring zero external repo scripts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from builder import nx_unpack, romfs_index

SUPER_SIZE = 0x80
TOC_HEADER_SIZE = 0x30
PACKAGE_SIZE = 0x40
DIR_SIZE = 0x18
FILE_SIZE = 0x50
TOC_MAGIC = 0x01434F54
NO_DIR = 0xFFFFFFFF
CODEC_RAW, CODEC_ZSTD = 0, 1
KINDS = {0: "base", 1: "update", 2: "addon"}
CHUNK = 4 << 20
ALIGN = 16
META_DISPLAY_VERSION, META_TITLE_NAME = 4, 5
AOC_BASE = 0x1000
AOC_MAX = 32


class NupError(Exception):
    pass


class Package:
    def __init__(self, index: int, rec) -> None:
        (
            self.title_id,
            self.root_dir,
            self.exefs_dir,
            self.romfs_dir,
            self.version,
            self.kind,
            self.flags,
            _,
            _,
            self.meta_offset,
            self.meta_size,
        ) = rec
        self.index = index
        self.title = ""
        self.display_version = ""

    @property
    def kind_name(self) -> str:
        return KINDS.get(self.kind, f"kind {self.kind}")


class Nup:
    """Parser for unencrypted NUP\\x01 Switch 2 package containers."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.f = open(self.path, "rb")
        try:
            self._open()
        except BaseException:
            self.f.close()
            raise

    def _open(self) -> None:
        size = os.fstat(self.f.fileno()).st_size
        sb = self.f.read(SUPER_SIZE)
        if len(sb) < SUPER_SIZE or sb[:4] != b"NUP\x01":
            raise NupError('not a NUP container (missing "NUP\\x01" magic)')
        (header_size, _version, self.toc_offset, self.toc_size, toc_sha, self.blob_offset, self.file_size, package_count, flags) = (
            struct.unpack_from("<HHQQ32sQQII", sb, 4)
        )
        if header_size < SUPER_SIZE or flags != 0:
            raise NupError("unsupported NUP superblock")
        if (
            self.file_size != size
            or self.toc_offset < SUPER_SIZE
            or self.blob_offset < self.toc_offset + self.toc_size
            or self.blob_offset % 16
            or self.blob_offset > self.file_size
        ):
            raise NupError("NUP superblock disagrees with file size")
        self.f.seek(self.toc_offset)
        toc = self.f.read(self.toc_size)
        if len(toc) != self.toc_size or hashlib.sha256(toc).digest() != toc_sha:
            raise NupError("NUP table of contents SHA-256 mismatch")
        self._parse_toc(toc, package_count)
        for pkg in self.packages:
            self._parse_meta(pkg)

    def close(self) -> None:
        self.f.close()

    def _parse_toc(self, toc: bytes, package_count: int) -> None:
        if len(toc) < TOC_HEADER_SIZE:
            raise NupError("NUP TOC too short")
        magic, count, dir_count, file_count, pool_off, pool_size, _ = struct.unpack_from("<IIQQQQQ", toc, 0)
        if magic != TOC_MAGIC or count == 0 or count != package_count:
            raise NupError("bad NUP TOC header")
        needed = TOC_HEADER_SIZE + count * PACKAGE_SIZE + dir_count * DIR_SIZE + file_count * FILE_SIZE
        if pool_off < needed or pool_off + pool_size > len(toc) or (pool_off - needed) % 4:
            raise NupError("bad NUP TOC layout")
        pool = toc[pool_off : pool_off + pool_size]

        def name_at(off: int, length: int) -> str:
            if off + length > pool_size:
                raise NupError("NUP name outside string pool")
            return pool[off : off + length].decode("utf-8")

        pos = TOC_HEADER_SIZE
        self.packages = []
        for i in range(count):
            title_id, root, exefs, romfs, version, kind, flags, r1, r2, meta_off, meta_size = struct.unpack_from(
                "<QIIIIBBHIQI", toc, pos
            )
            pos += PACKAGE_SIZE
            if kind > 2 or (flags & ~1) or root >= dir_count or (exefs != NO_DIR and exefs >= dir_count) or (romfs != NO_DIR and romfs >= dir_count):
                raise NupError(f"bad NUP package record {i}")
            if not (meta_size and meta_off and meta_off + meta_size <= self.file_size):
                meta_off = meta_size = 0
            self.packages.append(Package(i, (title_id, root, exefs, romfs, version, kind, flags, r1, r2, meta_off, meta_size)))

        self.dirs = []
        children_bytes = pool_off - needed
        for i in range(dir_count):
            name_off, name_len, first, n, _ = struct.unpack_from("<IIIIQ", toc, pos)
            pos += DIR_SIZE
            if first + n > children_bytes // 4:
                raise NupError(f"bad NUP directory record {i}")
            self.dirs.append((name_at(name_off, name_len), first, n))

        self.files = []
        for i in range(file_count):
            name_off, name_len, size, ext_off, ext_size, sha, codec, codec_flags, _, _ = struct.unpack_from(
                "<IIQQQ32sBBH12s", toc, pos
            )
            pos += FILE_SIZE
            if (
                codec > CODEC_ZSTD
                or codec_flags != 0
                or (size == 0 and (ext_off or ext_size))
                or (size != 0 and (ext_size == 0 or ext_off < self.blob_offset or ext_off % 16 or ext_off + ext_size > self.file_size))
            ):
                raise NupError(f"bad NUP file record {i}")
            self.files.append((name_at(name_off, name_len), size, ext_off, ext_size, sha, codec))

        self.children = list(struct.unpack_from(f"<{children_bytes // 4}I", toc, needed))
        if any(c >= dir_count + file_count for c in self.children):
            raise NupError("bad NUP child index")

    def _parse_meta(self, pkg: Package) -> None:
        if not pkg.meta_offset:
            return
        self.f.seek(pkg.meta_offset)
        block = self.f.read(pkg.meta_size)
        pos = 0
        while pos + 8 <= len(block):
            typ, _, size = struct.unpack_from("<HHI", block, pos)
            pos += 8
            if pos + size > len(block):
                raise NupError("bad NUP meta block")
            payload = block[pos : pos + size]
            pos += size
            if typ == META_TITLE_NAME:
                pkg.title = payload.decode("utf-8", "replace")
            elif typ == META_DISPLAY_VERSION:
                pkg.display_version = payload.decode("utf-8", "replace")

    def walk(self, dir_index: int, prefix=(), path=()):
        if dir_index in path:
            raise NupError("NUP directory cycle")
        path += (dir_index,)
        _, first, n = self.dirs[dir_index]
        for slot in range(first, first + n):
            child = self.children[slot]
            if child >= len(self.dirs):
                name = self.files[child - len(self.dirs)][0]
                yield prefix + (safe_name(name),), child - len(self.dirs)
            else:
                yield from self.walk(child, prefix + (safe_name(self.dirs[child][0]),), path)

    def package_files(self, pkg: Package, which: str):
        dir_index = pkg.exefs_dir if which == "exefs" else pkg.romfs_dir
        return [] if dir_index == NO_DIR else list(self.walk(dir_index))


def open_container(path: Path):
    with open(path, "rb") as fp:
        magic = fp.read(4)
    if magic == b"NXAR":
        return nx_unpack.Nx(path, sys.modules[__name__])
    return Nup(path)


def safe_name(name: str) -> str:
    if not name or name in (".", "..") or any(c in name for c in "/\\:\0"):
        raise NupError(f"unsafe container member name: {name!r}")
    return name


class Zstd:
    """Streaming zstd decompressor using Python 3.14 `compression.zstd`, `zstandard`, or `zstd` CLI."""

    def __init__(self) -> None:
        self.kind: str | None = None
        self._mod = None
        self.exe: str | None = None
        try:
            from compression import zstd as _z

            self._mod = _z
            self.kind = "compression.zstd"
        except ImportError:
            try:
                import zstandard as _z

                self._mod = _z
                self.kind = "zstandard"
            except ImportError:
                self.exe = shutil.which("zstd")
                if self.exe:
                    self.kind = "zstd program"

    def stream(self, src, nbytes: int):
        if self.kind is None:
            raise NupError(
                "zstd compressed member requires Python 3.14 (compression.zstd), zstandard package, or zstd CLI"
            )
        if self.kind == "zstd program":
            raw = src.read(nbytes)
            if len(raw) != nbytes:
                raise NupError("container truncated inside compressed extent")
            proc = subprocess.run([self.exe, "-d", "-c", "-q"], input=raw, capture_output=True)
            if proc.returncode:
                raise NupError("zstd failed: " + proc.stderr.decode(errors="replace").strip())
            yield proc.stdout
            return
        dec = self._mod.ZstdDecompressor() if self.kind == "compression.zstd" else self._mod.ZstdDecompressor().decompressobj()
        left = nbytes
        while left:
            chunk = src.read(min(CHUNK, left))
            if not chunk:
                raise NupError("container ends inside file extent")
            left -= len(chunk)
            out = dec.decompress(chunk)
            if out:
                yield out


def file_chunks(container, zstd: Zstd, idx: int, verify: bool):
    if hasattr(container, "file_chunks"):
        yield from container.file_chunks(zstd, idx, verify)
        return
    name, size, ext_off, ext_size, sha, codec = container.files[idx]
    h = hashlib.sha256()
    written = 0
    if size:
        container.f.seek(ext_off)
        if codec == CODEC_RAW:
            left = size
            while left:
                chunk = container.f.read(min(CHUNK, left))
                if not chunk:
                    raise NupError(f"{name}: container ends inside file")
                left -= len(chunk)
                h.update(chunk)
                written += len(chunk)
                yield chunk
        else:
            for chunk in zstd.stream(container.f, ext_size):
                h.update(chunk)
                written += len(chunk)
                yield chunk
    if written != size:
        raise NupError(f"{name}: expected {size} bytes, got {written}")
    if verify and h.digest() != sha:
        raise NupError(f"{name}: SHA-256 differs from container record")


def _hash_file(path: Path) -> bytes:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while chunk := fp.read(CHUNK):
            h.update(chunk)
    return h.digest()


def extract_file(container, zstd: Zstd, idx: int, dest: Path, verify: bool) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    written = 0
    try:
        with tempfile.NamedTemporaryFile(mode="wb", prefix=".nup-", suffix=".part", dir=dest.parent, delete=False) as out:
            tmp = Path(out.name)
            for chunk in file_chunks(container, zstd, idx, verify):
                out.write(chunk)
                written += len(chunk)
        os.replace(tmp, dest)
        return written
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def extract_tree(container, zstd: Zstd, pkg, which: str, out_dir: Path, verify: bool, entries=None):
    if entries is None:
        entries = container.package_files(pkg, which)
    total = sum(container.files[i][1] for _, i in entries)
    done = 0
    skipped = 0
    root = out_dir.resolve()
    for parts, idx in entries:
        dest = (out_dir.joinpath(*parts)).resolve()
        if root not in dest.parents:
            raise NupError(f"refusing path outside output root: {'/'.join(parts)}")
        size = container.files[idx][1]
        if dest.exists() and dest.stat().st_size == size and not (verify and size and _hash_file(dest) != container.files[idx][4]):
            skipped += 1
            done += size
            continue
        done += extract_file(container, zstd, idx, dest, verify)
    return len(entries), total, skipped


def merged_entries(container, packages, which: str):
    merged = {}
    for pkg in packages:
        for parts, idx in container.package_files(pkg, which):
            merged[parts] = idx
    folders = {parts[:i] for parts in merged for i in range(1, len(parts))}
    clash = sorted(folders & merged.keys())
    if clash:
        raise NupError(f"{'/'.join(clash[0])} is both file and folder")
    return sorted(merged.items(), key=lambda e: "/".join(e[0]).encode("utf-8"))


def install_plan(container, select: str = "latest"):
    base = next((p for p in container.packages if p.kind == 0), None)
    updates = [p for p in container.packages if p.kind == 1]
    update = max(updates, key=lambda p: p.version) if updates and select == "latest" else None
    if base is not None and base.exefs_dir != NO_DIR:
        exefs = update if update is not None and update.exefs_dir != NO_DIR else base
        romfs = [p for p in (base, update) if p is not None and p.romfs_dir != NO_DIR]
    elif update is not None and update.exefs_dir != NO_DIR:
        exefs, romfs = update, [update] if update.romfs_dir != NO_DIR else []
    else:
        raise NupError("no package with ExeFS found in container")
    return {"exefs": exefs, "romfs": romfs, "update": update}


def aoc_packs(container):
    program = next((p for p in container.packages if p.kind in (0, 1) and p.title_id), None)
    if program is None:
        return []
    first = (program.title_id & ~0xFFF) + AOC_BASE
    best = {}
    for pkg in container.packages:
        idx = pkg.title_id - first
        if pkg.kind == 2 and pkg.romfs_dir != NO_DIR and 0 <= idx < AOC_MAX:
            if idx not in best or pkg.version > best[idx].version:
                best[idx] = pkg
    return sorted(best.items())


def pack_romfs(container, zstd: Zstd, entries, out_dir: Path, verify: bool):
    entries = [(parts, idx) for parts, idx in entries if not parts[-1].startswith(".")]
    out_dir.mkdir(parents=True, exist_ok=True)
    image, index = out_dir / "romfs.bin", out_dir / "index.json"
    index.unlink(missing_ok=True)
    part = out_dir / "romfs.bin.part"
    sha = hashlib.sha256()
    files, off = [], 0
    try:
        with open(part, "wb") as dst:
            for parts, idx in entries:
                pad = -off % ALIGN
                if pad:
                    dst.write(b"\0" * pad)
                    sha.update(b"\0" * pad)
                    off += pad
                size = 0
                for chunk in file_chunks(container, zstd, idx, verify):
                    dst.write(chunk)
                    sha.update(chunk)
                    size += len(chunk)
                files.append({"path": "/".join(parts), "offset": off, "size": size})
                off += size
        os.replace(part, image)
    finally:
        part.unlink(missing_ok=True)
    manifest = {
        "status": "pass",
        "source": "packed from .nup/.nx container by builder/nup_unpack.py",
        "romfs_size": off,
        "romfs_sha256": sha.hexdigest(),
        "files": files,
    }
    index.write_text(json.dumps(manifest), encoding="utf-8")
    return len(files), off


def write_aoc(container, zstd: Zstd, out_dir: Path, verify: bool) -> int:
    written = 0
    for index, pkg in aoc_packs(container):
        folder = out_dir / f"aoc-{index}"
        try:
            pack_romfs(container, zstd, merged_entries(container, [pkg], "romfs"), folder, verify)
            (folder / "aoc-index.bin").write_bytes(
                romfs_index.build_index(json.loads((folder / "index.json").read_text(encoding="utf-8")))
            )
            written += 1
        except (NupError, OSError, ValueError):
            shutil.rmtree(folder, ignore_errors=True)
    return written


def unpack_container(
    archive: Path,
    out_dir: Path,
    *,
    select: str = "latest",
    pack: bool = False,
    aoc: bool = False,
    verify: bool = True,
) -> Path:
    """Self-contained extraction of a `.nup` or `.nx` container into `out_dir/{exefs,romfs}`."""
    container = open_container(archive)
    try:
        zstd = Zstd()
        plan = install_plan(container, select=select)
        for which in ("exefs", "romfs"):
            pkgs = [plan["exefs"]] if which == "exefs" else plan["romfs"]
            entries = merged_entries(container, pkgs, which)
            if which == "romfs" and pack:
                pack_romfs(container, zstd, entries, out_dir / "romfs", verify)
            else:
                extract_tree(container, zstd, None, which, out_dir / which, verify, entries)
        if aoc:
            write_aoc(container, zstd, out_dir / "aoc", verify)
        return out_dir
    finally:
        container.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Unpack Switch 2 .nup / .nx archive.")
    ap.add_argument("archive", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--select", choices=("latest", "base"), default="latest")
    ap.add_argument("--pack", action="store_true")
    ap.add_argument("--aoc", action="store_true")
    ap.add_argument("--no-verify", action="store_true")
    args = ap.parse_args(argv)
    unpack_container(
        args.archive,
        args.out,
        select=args.select,
        pack=args.pack,
        aoc=args.aoc,
        verify=not args.no_verify,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
