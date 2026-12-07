#!/usr/bin/env python3
# ps5-switch-recomp-template — Self-contained NVN1 / NVN2 RomFS & ExeFS shader census.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Scan Switch 1 (Maxwell) & Switch 2 (Ampere) RomFS/ExeFS shaders using internal builder.romfs_index."""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import struct
import sys
import time
import zlib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder import romfs_index  # noqa: E402

try:
    import compression.zstd as _zstd

    def zstd_decompress(raw: bytes) -> bytes:
        return _zstd.decompress(raw)
except ImportError:
    import zstandard as _zstd  # type: ignore[import-not-found]

    def zstd_decompress(raw: bytes) -> bytes:
        return _zstd.ZstdDecompressor().decompress(raw, max_output_size=1 << 30)

ZSTD = b"\x28\xb5\x2f\xfd"
CONTROL_MAGIC = bytes.fromhex("34127698c9000000")
BNSH = b"BNSH" + bytes(4)
STAGE_IDS = {"vs": 0, "tcs": 1, "tes": 2, "gs": 3, "ps": 4, "cs": 5, "auto": 0xFFFFFFFF}
MAX_FILE = 600 << 20
SHADER_DIRS = ("Effect/", "Shader/", "Lib/", "Layout/", "UI/", "Pack/")
KTGL_S2G_KID = 0x7BCD279F


def _decompress_ktgl_idrk(raw: bytes) -> bytes:
    """Decompress a single KTGL IDRK0000 entry (uncompressed or 16 KiB chunked zlib)."""
    if len(raw) < 0x38 or raw[:8] != b"IDRK0000":
        return b""
    entry_sz, comp_sz, uncomp_sz, _, _, _, flags = struct.unpack_from("<QQQIIII", raw, 8)
    hdr_len = entry_sz - comp_sz
    if hdr_len < 0x38 or hdr_len > len(raw):
        return b""
    if (flags & 0x00400000) == 0:
        return raw[hdr_len : hdr_len + uncomp_sz]
    out = bytearray()
    q = hdr_len
    end = min(len(raw), entry_sz)
    while q + 10 <= end and len(out) < uncomp_sz:
        clen = struct.unpack_from("<H", raw, q)[0]
        if clen == 0 or q + 10 + clen > end:
            break
        out.extend(zlib.decompress(raw[q + 10 : q + 10 + clen]))
        q += 10 + clen
    return bytes(out)


def scan_raw_nvn2_stages(data: bytes):
    """Yield (stage, control, code) for every contiguous NVN2 control+code pair in *data*."""
    at = 0
    while (at := data.find(CONTROL_MAGIC, at)) >= 0:
        if at + 0x48 > len(data):
            break
        ctl_size, code_len = stage_sizes(data[at : at + 0x48])
        code_at = at + ctl_size
        if ctl_size < 0x48 or ctl_size > 0x1000 or not code_len or code_at + code_len > len(data):
            at += 8
            continue
        control = data[at : at + ctl_size]
        code = data[code_at : code_at + code_len]
        stage = stage_of_code(code) or "auto"
        yield stage, control, code
        at = code_at + code_len


def ktgl_s2g_stages(data: bytes):
    """Yield (stage, control, code) for every NVN2 shader inside a KTGL `_S2G7000` bundle."""
    if len(data) < 0x40 or data[:4] != b"_S2G":
        return
    yield from scan_raw_nvn2_stages(data)


def scan_ktgl_romfs(
    stream,
    index: dict,
    found: dict[bytes, tuple[str, bytes, bytes, str]],
    errors: collections.Counter[str],
) -> int:
    """Scan KTGL `b6e28c40/root.rdb` + `.fdata` `_S2G7000` bundles inside a packed RomFS."""
    by_path = {str(r["path"]): (int(r["offset"]), int(r["size"])) for r in index.get("files", [])}
    rdb_info = by_path.get("b6e28c40/root.rdb")
    rdx_info = by_path.get("b6e28c40/root.rdx")
    if not rdb_info or not rdx_info:
        return 0

    stream.seek(rdb_info[0])
    rdb = stream.read(rdb_info[1])
    stream.seek(rdx_info[0])
    rdx = stream.read(rdx_info[1])
    idx_to_hash = {
        struct.unpack_from("<H", rdx, k)[0]: struct.unpack_from("<I", rdx, k + 4)[0]
        for k in range(0, len(rdx) - 7, 8)
    }

    bundles = 0
    pos = 0x20
    while pos + 0x38 <= len(rdb):
        if rdb[pos : pos + 8] != b"IDRK0000":
            nxt = rdb.find(b"IDRK0000", pos)
            if nxt < 0:
                break
            pos = nxt
        entry_sz, ext_sz, _uncomp_sz, _hdr_extra = struct.unpack_from("<QQQI", rdb, pos + 8)
        fid, kid, _flags = struct.unpack_from("<III", rdb, pos + 0x24)
        if kid == KTGL_S2G_KID and ext_sz == 13:
            loc_off = pos + entry_sz - ext_sz
            if rdb[loc_off] == 0x01 and rdb[loc_off + 1] == 0x04:
                f_off, f_sz, rdx_idx = struct.unpack_from("<IIH", rdb, loc_off + 2)
                fhash = idx_to_hash.get(rdx_idx)
                fdata_rel = f"b6e28c40/0x{fhash:08x}.fdata" if fhash is not None else ""
                fdata_info = by_path.get(fdata_rel)
                if fdata_info and f_off + f_sz <= fdata_info[1]:
                    try:
                        stream.seek(fdata_info[0] + f_off)
                        raw = stream.read(f_sz)
                        bundle = _decompress_ktgl_idrk(raw)
                        for stage, control, code in ktgl_s2g_stages(bundle):
                            found.setdefault(
                                hashlib.md5(control + code).digest(),
                                (stage, control, code, f"{fdata_rel}#0x{fid:08x}"),
                            )
                        bundles += 1
                    except Exception as exc:  # noqa: BLE001
                        errors[type(exc).__name__] += 1
        pos += (entry_sz + 3) & ~3
    return bundles


def checked(data: bytes, offset: int, size: int) -> bytes:
    if offset < 0 or size < 0 or offset + size > len(data):
        raise ValueError("structure outside buffer")
    return data[offset : offset + size]


def nso_image(path: Path) -> bytes:
    """Decompress .text, .rodata, and .data segments of a Switch NSO0 binary."""
    raw = path.read_bytes()
    if raw[:4] != b"NSO0":
        raise ValueError(f"{path} is not an NSO0 module")
    try:
        import lz4.block  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("lz4 package is required to decompress NSO0 executable segments") from exc
    flags = struct.unpack_from("<I", raw, 0xC)[0]
    parts: list[bytes] = []
    for i in range(3):
        file_off, _, dec_size = struct.unpack_from("<III", raw, 0x10 + i * 0x10)
        comp_size = struct.unpack_from("<I", raw, 0x60 + i * 4)[0]
        seg = raw[file_off : file_off + comp_size]
        parts.append(lz4.block.decompress(seg, uncompressed_size=dec_size) if flags & (1 << i) else seg)
    return b"".join(parts)


def sarc(data: bytes) -> dict[str, bytes]:
    if data[:4] != b"SARC":
        raise ValueError("expected SARC")
    endian = "<" if data[6:8] == bytes([0xFF, 0xFE]) else ">"
    header, size, start = struct.unpack_from(endian + "HxxII", data, 4)
    if size != len(data) or header < 20 or checked(data, header, 4) != b"SFAT":
        raise ValueError("invalid SARC header")
    count = struct.unpack_from(endian + "H", data, header + 6)[0]
    names = header + 12 + count * 16
    if checked(data, names, 4) != b"SFNT":
        raise ValueError("invalid SARC string table")
    names += 8
    result: dict[str, bytes] = {}
    for i in range(count):
        _, attribute, lo, hi = struct.unpack_from(endian + "4I", checked(data, header + 12 + i * 16, 16))
        off = names + (attribute & 0xFFFFFF) * 4
        if attribute >> 24 != 1 or not names <= off < start or hi < lo:
            raise ValueError("invalid SARC member")
        name = data[off : data.index(0, off, start)].decode("utf-8", "replace")
        result.setdefault(name, checked(data, start + lo, hi - lo))
    return result


def fnv1a(blob: bytes) -> int:
    h = 0xCBF29CE484222325
    for b in blob:
        h = ((h ^ b) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


def stage_sizes(control: bytes) -> tuple[int, int]:
    ctl_size, = struct.unpack_from("<I", control, 0x30)
    length, = struct.unpack_from("<I", control, 0x38)
    c1_end, = struct.unpack_from("<I", control, 0x44)
    ctl_size = ctl_size or 0xD8
    if c1_end > length and c1_end - length <= 0x10000:
        length = c1_end
    return ctl_size, length


def stage_of_code(code: bytes) -> str | None:
    if len(code) < 4:
        return None
    w0, = struct.unpack_from("<I", code, 0)
    if (w0 & 31) in (1, 2):
        if ((w0 >> 5) & 31) != 4:
            return None
        return {1: "vs", 5: "ps"}.get((w0 >> 10) & 15)
    return "cs"


def bnsh_stages(data: bytes):
    if data[:4] != b"BNSH" or checked(data, 12, 2) != b"\xff\xfe":
        return
    size, = struct.unpack_from("<I", data, 28)
    data = checked(data, 0, size)
    count, variations = struct.unpack_from("<IQ", data, 124)
    checked(data, variations, count * 64)
    for i in range(count):
        program, = struct.unpack_from("<Q", data, variations + i * 64 + 16)
        checked(data, program, 56)
        for stage, relative in (("vs", 8), ("ps", 40), ("cs", 48)):
            offset, = struct.unpack_from("<Q", data, program + relative)
            if not offset:
                continue
            control_off, code_off, code_size, control_size = struct.unpack_from("<QQII", checked(data, offset + 8, 24))
            control = checked(data, control_off, control_size)
            if control[:8] != CONTROL_MAGIC:
                continue
            ctl_size, length = stage_sizes(control)
            code = checked(data, code_off, code_size)
            if ctl_size > len(control) or not length or length > len(code):
                continue
            yield stage, control[:ctl_size], code[:length]


def sharcb_stages(data: bytes):
    if data[:4] != b"BAHS" or len(data) < 32:
        return
    start, pool_size, pool = struct.unpack_from("<3I", data, 20)
    if not 32 <= start <= pool or pool + pool_size > len(data):
        return
    controls: set[int] = set()
    at = start
    while (at := data.find(CONTROL_MAGIC, at, pool)) >= 0:
        controls.add(at)
        at += 4
    seen: set[int] = set()
    for record in range(start, pool - 16, 4):
        code_off, size, offset = struct.unpack_from("<QIi", data, record)
        control_at = record + offset
        if control_at not in controls or control_at in seen or not 0x40 <= size <= 0x200:
            continue
        control = data[control_at : control_at + size]
        if len(control) < 0x48:
            continue
        ctl_size, length = stage_sizes(control)
        if ctl_size > len(control) or not length or pool + code_off + length > pool + pool_size:
            continue
        code = data[pool + code_off : pool + code_off + length]
        stage = stage_of_code(code)
        if stage:
            seen.add(control_at)
            yield stage, control[:ctl_size], code


def ndsr_stages(data: bytes):
    if data[:4] != b"NDSR":
        return
    controls: set[int] = set()
    at = 0
    while (at := data.find(CONTROL_MAGIC, at)) >= 0:
        controls.add(at)
        at += 4
    if not controls:
        return
    seen: set[int] = set()
    for entry in range(12, min(controls) - 12, 4):
        control_at, _, code_at = struct.unpack_from("<III", data, entry)
        if control_at not in controls or control_at in seen or control_at + 0x48 > len(data):
            continue
        control = data[control_at : control_at + 0xD8]
        ctl_size, length = stage_sizes(control)
        if ctl_size > len(control) or not length or code_at + length > len(data):
            continue
        code = data[code_at : code_at + length]
        stage = stage_of_code(code)
        if stage:
            seen.add(control_at)
            yield stage, control[:ctl_size], code


def walk(data: bytes, name: str, found: dict, errors: collections.Counter) -> None:
    if data[:4] == ZSTD:
        data = zstd_decompress(data)
    if data[:4] == b"SARC":
        for member, raw in sarc(data).items():
            walk(raw, f"{name}/{member}", found, errors)
        return
    if data[:4] in (b"BAHS", b"NDSR"):
        it = sharcb_stages(data) if data[:4] == b"BAHS" else ndsr_stages(data)
        for stage, control, code in it:
            found.setdefault(hashlib.md5(control + code).digest(), (stage, control, code, name))
        return
    pos = 0
    while (pos := data.find(BNSH, pos)) >= 0:
        size, = struct.unpack_from("<I", checked(data, pos + 28, 4))
        try:
            for stage, control, code in bnsh_stages(checked(data, pos, size)):
                found.setdefault(hashlib.md5(control + code).digest(), (stage, control, code, name))
        except (ValueError, struct.error) as exc:
            errors[str(exc)] += 1
        pos += max(size, 8)


def scan_romfs_to_seed(
    romfs: Path,
    out: Path,
    *,
    scan_all: bool = False,
    write_index: bool = False,
) -> Path:
    """Scan packed/indexed *romfs* and write `seed-nvn2.bin` into *out*."""
    index = json.loads((romfs / "index.json").read_text(encoding="utf-8"))
    if index.get("status") != "pass":
        raise RuntimeError(f"RomFS index failed integrity check: {romfs / 'index.json'}")
    found: dict[bytes, tuple[str, bytes, bytes, str]] = {}
    errors: collections.Counter[str] = collections.Counter()
    t0 = time.time()
    with romfs_index.open_image(romfs, index) as stream:
        ktgl_bundles = scan_ktgl_romfs(stream, index, found, errors)
        if ktgl_bundles:
            print(f"[census] KTGL: scanned {ktgl_bundles} _S2G shader bundles ({len(found)} unique stages)")
        for row in index["files"]:
            if int(row["size"]) > MAX_FILE or not (scan_all or str(row["path"]).startswith(SHADER_DIRS)):
                continue
            stream.seek(int(row["offset"]))
            raw = stream.read(int(row["size"]))
            if raw[:4] not in (ZSTD, b"SARC", b"FSHA", b"BNSH", b"BAHS", b"NDSR") and BNSH not in raw:
                continue
            try:
                walk(raw, str(row["path"]), found, errors)
            except Exception as exc:  # noqa: BLE001
                errors[type(exc).__name__] += 1
    out.mkdir(parents=True, exist_ok=True)
    pad = lambda b: b + bytes(-len(b) % 4)
    blob = bytearray(b"DKBN2SD1" + struct.pack("<I", len(found)))
    for key in sorted(found):
        stage, control, code, _ = found[key]
        blob += struct.pack("<III", STAGE_IDS[stage], len(control), len(code)) + pad(control) + pad(code)
    seed_path = out / "seed-nvn2.bin"
    seed_path.write_bytes(bytes(blob))
    if write_index:
        names = {format(fnv1a(v[1] + v[2]), "016x"): [v[0], v[3]] for v in found.values()}
        (out / "index.json").write_text(json.dumps(names, indent=0), encoding="utf-8")
    by_stage = collections.Counter(v[0] for v in found.values())
    print(f"[census] {len(found)} stages {dict(by_stage)} in {time.time() - t0:.1f}s -> {seed_path}")
    return seed_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Scan RomFS for NVN shaders and emit seed-nvn2.bin.")
    ap.add_argument("--romfs", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--index", action="store_true")
    args = ap.parse_args(argv)
    scan_romfs_to_seed(args.romfs.resolve(), args.out.resolve(), scan_all=args.all, write_index=args.index)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
