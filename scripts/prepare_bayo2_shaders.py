#!/usr/bin/env python3
# bayo2-ps5-recomp — Offline Maxwell -> GLSL -> SPIR-V shader prewarm & B2SPACK1 packer.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pre-compile Bayo2 Maxwell shaders from RomFS CPKs, PGDATs, and ExeFS into B2SPACK1."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path
from types import ModuleType
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
UPSTREAM_ROOT = PROJECT_ROOT / "third_party" / "upstream"
UPSTREAM_RUNTIME = UPSTREAM_ROOT / "runtime"
UPSTREAM_SCRIPTS = UPSTREAM_ROOT / "scripts"

PREWARM_SRC = SCRIPTS_DIR / "bayo2_shader_prewarm.c"
MX_TRANSLATE_SRC = UPSTREAM_RUNTIME / "mx_translate.c"
DEFAULT_VARIANTS_TSV = PROJECT_ROOT / "docs" / "bayo2_shader_variants.tsv"
DEFAULT_BUILD_DIR = PROJECT_ROOT / "build" / "shader-prewarm"
DEFAULT_OUT_DIR = PROJECT_ROOT / "build" / "shader-cache"

B2SPACK_MAGIC = b"B2SPACK1"
B2SPACK_HEADER_FMT = "<8sII"
B2SPACK_ENTRY_FMT = "<QIIQ"
B2SPACK_HEADER_SIZE = 16
B2SPACK_ENTRY_SIZE = 24
PACK_FILENAME = "shader-cache.pack"

SPIRV_MAGIC = 0x07230203
FNV1A_64_OFFSET = 0xCBF29CE484222325
FNV1A_64_PRIME = 0x100000001B3
VALID_STAGES = frozenset({0, 1, 5})
CPK_NAMES = tuple(f"data{i:03d}.cpk" for i in range(7))
SPV_NAME_RE = re.compile(r"^([0-9a-fA-F]{16})_(0|1|5)\.spv$")


def fnv1a_64(data: bytes | bytearray | str) -> int:
    """Compute 64-bit FNV-1a hash matching ps5/vk_glslang_ps5.c and bayo2_shader_prewarm.c."""
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    h = FNV1A_64_OFFSET
    for b in raw:
        h = ((h ^ b) * FNV1A_64_PRIME) & 0xFFFFFFFFFFFFFFFF
    return h


def validate_spirv_bytes(blob: bytes | bytearray) -> bool:
    """Validate SPIR-V magic, 4-byte alignment, instruction boundaries, and balanced OpFunction..OpFunctionEnd."""
    data = bytes(blob)
    if len(data) <= 20 or (len(data) & 3) != 0:
        return False
    magic, _, _, bound, schema = struct.unpack_from("<5I", data, 0)
    if magic != SPIRV_MAGIC or not (0 < bound < (1 << 22)) or schema != 0:
        return False

    offset = 20
    entry_points: set[int] = set()
    finished_functions: set[int] = set()
    current_function: int | None = None
    length = len(data)

    while offset < length:
        (word,) = struct.unpack_from("<I", data, offset)
        word_count = word >> 16
        if word_count == 0 or offset + 4 * word_count > length:
            return False
        opcode = word & 0xFFFF
        if opcode == 15:  # OpEntryPoint
            if word_count < 4:
                return False
            entry_points.add(struct.unpack_from("<I", data, offset + 8)[0])
        elif opcode == 54:  # OpFunction
            if word_count != 5 or current_function is not None:
                return False
            current_function = struct.unpack_from("<I", data, offset + 8)[0]
        elif opcode == 56:  # OpFunctionEnd
            if word_count != 1 or current_function is None:
                return False
            finished_functions.add(current_function)
            current_function = None
        offset += 4 * word_count

    return (
        current_function is None
        and bool(entry_points)
        and entry_points.issubset(finished_functions)
    )


def pack_b2spack1(
    entries: Iterable[tuple[int | bytes | bytearray | str, int, bytes | bytearray]],
    out_path: Path | str,
) -> tuple[int, int]:
    """Validate SPIR-V blobs, sort by (hash64, stage), and write B2SPACK1 pack atomically."""
    dedup: dict[tuple[int, int], bytes] = {}
    for key, stage, spv in entries:
        stg = int(stage)
        if stg not in VALID_STAGES:
            raise ValueError(f"Unsupported shader stage {stg}; expected 0, 1, or 5")
        spv_bytes = bytes(spv)
        if not validate_spirv_bytes(spv_bytes):
            raise ValueError(f"Invalid SPIR-V payload for stage {stg} ({len(spv_bytes)} bytes)")
        hash64 = key if isinstance(key, int) else fnv1a_64(key)
        hash64 &= 0xFFFFFFFFFFFFFFFF
        dedup[(hash64, stg)] = spv_bytes

    sorted_items = sorted(dedup.items(), key=lambda kv: kv[0])
    count = len(sorted_items)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    offset = B2SPACK_HEADER_SIZE + count * B2SPACK_ENTRY_SIZE
    index_chunks: list[bytes] = []
    for (hash64, stg), spv_bytes in sorted_items:
        index_chunks.append(struct.pack(B2SPACK_ENTRY_FMT, hash64, stg, len(spv_bytes), offset))
        offset += len(spv_bytes)

    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".b2spack-") as work:
        tmp = Path(work) / out.name
        with open(tmp, "wb") as fp:
            fp.write(struct.pack(B2SPACK_HEADER_FMT, B2SPACK_MAGIC, count, 0))
            if index_chunks:
                fp.write(b"".join(index_chunks))
            for _, spv_bytes in sorted_items:
                fp.write(spv_bytes)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, out)

    return count, offset


def lookup_b2spack1(pack_path: Path | str, stage: int, glsl_src: bytes | bytearray | str) -> bytes | None:
    """Perform O(log N) binary search lookup in a B2SPACK1 file by (FNV-1a 64-bit, stage)."""
    if stage not in VALID_STAGES:
        return None
    p = Path(pack_path)
    if not p.is_file():
        return None

    target = (fnv1a_64(glsl_src), int(stage))
    with open(p, "rb") as fp:
        file_size = os.fstat(fp.fileno()).st_size
        hdr = fp.read(B2SPACK_HEADER_SIZE)
        if len(hdr) != B2SPACK_HEADER_SIZE:
            return None
        magic, count, flags = struct.unpack(B2SPACK_HEADER_FMT, hdr)
        if magic != B2SPACK_MAGIC or flags != 0 or count == 0:
            return None
        data_start = B2SPACK_HEADER_SIZE + count * B2SPACK_ENTRY_SIZE
        if data_start > file_size:
            return None

        lo = 0
        hi = count
        while lo < hi:
            mid = lo + (hi - lo) // 2
            fp.seek(B2SPACK_HEADER_SIZE + mid * B2SPACK_ENTRY_SIZE)
            raw_entry = fp.read(B2SPACK_ENTRY_SIZE)
            if len(raw_entry) != B2SPACK_ENTRY_SIZE:
                return None
            h64, stg, spv_size, spv_offset = struct.unpack(B2SPACK_ENTRY_FMT, raw_entry)
            key = (h64, stg)
            if key < target:
                lo = mid + 1
            elif key > target:
                hi = mid
            else:
                if (
                    spv_size < 20
                    or (spv_size & 3) != 0
                    or spv_offset < data_start
                    or spv_offset + spv_size > file_size
                ):
                    return None
                fp.seek(spv_offset)
                blob = fp.read(spv_size)
                if len(blob) != spv_size or not validate_spirv_bytes(blob):
                    return None
                return blob
    return None


def _upstream_python_env(
    tools_dir: Path,
    base_env: dict[str, str] | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build subprocess env clearing PYTHONSAFEPATH and prepending tools_dir to PYTHONPATH."""
    env = dict(base_env if base_env is not None else os.environ)
    env.pop("PYTHONSAFEPATH", None)
    tools_str = str(tools_dir.resolve())
    existing = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    if tools_str not in existing:
        existing.insert(0, tools_str)
    env["PYTHONPATH"] = os.pathsep.join(existing)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def _load_module_readonly(name: str, path: Path) -> ModuleType:
    """Import a Python module by explicit path without writing __pycache__ under upstream."""
    if not path.is_file():
        raise FileNotFoundError(f"Missing vendored script: {path}")
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location(name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load module spec from {path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.dont_write_bytecode = prev


def import_upstream_archive_modules() -> tuple[ModuleType, ModuleType]:
    """Import vendored third_party/upstream/scripts/{cpk,pgdat}.py with PYTHONSAFEPATH safety."""
    cpk_mod = _load_module_readonly("_bayo2_upstream_cpk", UPSTREAM_SCRIPTS / "cpk.py")
    pgdat_mod = _load_module_readonly("_bayo2_upstream_pgdat", UPSTREAM_SCRIPTS / "pgdat.py")
    return cpk_mod, pgdat_mod


def load_variants_tsv(tsv_path: Path = DEFAULT_VARIANTS_TSV) -> dict[str, list[dict[str, Any]]]:
    """Load legal metadata-only docs/bayo2_shader_variants.tsv keyed by code_hash."""
    variants: dict[str, list[dict[str, Any]]] = {}
    if not tsv_path.is_file():
        return variants
    lines = tsv_path.read_text(encoding="utf-8").splitlines()
    for idx, line in enumerate(lines):
        if not line.strip() or line.startswith("#"):
            continue
        if idx == 0 and line == "code_hash\tstage\tdeps_json":
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        code_hash = parts[0].strip().lower()
        stage = int(parts[1].strip())
        deps = json.loads(parts[2])
        variants.setdefault(code_hash, []).append({"stage": stage, "deps": deps})
    return variants


def lz4_block_decompress(src: bytes, uncompressed_size: int) -> bytes:
    """Decompress a raw LZ4 block (used by Switch NSO0 .text/.rodata/.data segments)."""
    out = bytearray()
    pos = 0
    n = len(src)
    while pos < n:
        tok = src[pos]
        pos += 1
        lit_len = tok >> 4
        if lit_len == 15:
            while True:
                b = src[pos]
                pos += 1
                lit_len += b
                if b != 255:
                    break
        if pos + lit_len > n:
            raise ValueError("Truncated LZ4 literal run")
        out.extend(src[pos : pos + lit_len])
        pos += lit_len
        if pos >= n:
            break
        if pos + 2 > n:
            raise ValueError("Truncated LZ4 match offset")
        offset = src[pos] | (src[pos + 1] << 8)
        pos += 2
        if offset == 0 or offset > len(out):
            raise ValueError(f"Invalid LZ4 match offset {offset}")
        match_len = tok & 15
        if match_len == 15:
            while True:
                b = src[pos]
                pos += 1
                match_len += b
                if b != 255:
                    break
        match_len += 4
        for _ in range(match_len):
            out.append(out[-offset])
    if len(out) != uncompressed_size:
        raise ValueError(f"LZ4 size mismatch: got {len(out)}, expected {uncompressed_size}")
    return bytes(out)


def extract_nso0_segments(nso_path: Path) -> list[bytes]:
    """Read and decompress NSO0 (.text, .rodata, .data) segments from exefs/main."""
    raw = nso_path.read_bytes()
    if len(raw) < 0x100 or raw[:4] != b"NSO0":
        return []
    flags = struct.unpack_from("<I", raw, 0x0C)[0]
    segments: list[bytes] = []
    for seg_idx in range(3):
        file_off, _mem_off, dec_size = struct.unpack_from("<3I", raw, 0x10 + 16 * seg_idx)
        comp_size = struct.unpack_from("<I", raw, 0x60 + 4 * seg_idx)[0]
        if dec_size == 0 or file_off + comp_size > len(raw):
            continue
        chunk = raw[file_off : file_off + comp_size]
        if flags & (1 << seg_idx):
            segments.append(lz4_block_decompress(chunk, dec_size))
        else:
            segments.append(chunk[:dec_size])
    return segments


def find_bnsh_containers(blob: bytes) -> list[bytes]:
    """Scan a binary buffer for embedded BNSH containers with valid grsc header."""
    out: list[bytes] = []
    pos = 0
    n = len(blob)
    while True:
        idx = blob.find(b"BNSH", pos)
        if idx < 0 or idx + 0x40 > n:
            break
        if blob[idx + 0x0C : idx + 0x0E] == b"\xff\xfe":
            fsz = struct.unpack_from("<I", blob, idx + 0x1C)[0]
            blk_off = struct.unpack_from("<I", blob, idx + 0x14)[0] >> 16
            if (
                0x40 <= fsz <= n - idx
                and blk_off + 0x28 <= fsz
                and blob[idx + blk_off : idx + blk_off + 4] == b"grsc"
            ):
                out.append(blob[idx : idx + fsz])
                pos = idx + fsz
                continue
        pos = idx + 4
    return out


class _FileSliceReader:
    """Adapter providing read(offset, size) -> bytes for third_party/upstream/scripts/cpk.py."""

    def __init__(self, fp: Any) -> None:
        self._fp = fp

    def read(self, offset: int, size: int) -> bytes:
        self._fp.seek(offset)
        return self._fp.read(size)


def _extract_containers_from_blob(
    blob: bytes,
    pgdat_mod: ModuleType,
    seen_hashes: set[str],
    out_dir: Path,
    written: list[Path],
    depth: int = 0,
) -> None:
    if depth > 4 or len(blob) < 0x40:
        return
    if blob[:4] == b"DAT\x00":
        for _name, _ext, off, size in pgdat_mod.entries(blob):
            sub = blob[off : off + size]
            _extract_containers_from_blob(sub, pgdat_mod, seen_hashes, out_dir, written, depth + 1)
        return
    for bnsh in find_bnsh_containers(blob):
        digest = hashlib.sha256(bnsh).hexdigest()[:16]
        if digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        dst = out_dir / f"{digest}.bnsh"
        dst.write_bytes(bnsh)
        written.append(dst)


def scan_cpk_and_exefs(
    romfs_dir: Path,
    exefs_dir: Path | None,
    work_dir: Path,
) -> list[Path]:
    """Scan romfs/data000..006.cpk and exefs/main for BNSH Maxwell shader containers."""
    cpk_mod, pgdat_mod = import_upstream_archive_modules()
    work_dir.mkdir(parents=True, exist_ok=True)
    seen_hashes: set[str] = set()
    written: list[Path] = []

    for cpk_name in CPK_NAMES:
        cpk_path = romfs_dir / cpk_name
        if not cpk_path.is_file():
            continue
        with open(cpk_path, "rb") as fp:
            arc = cpk_mod.Cpk(_FileSliceReader(fp))
            entries = list(arc.files)
            if len(entries) > 16:
                filtered = [
                    e for e in entries
                    if any(
                        tok in str(e.get("path", "") if isinstance(e, dict) else getattr(e, "path", e)).lower()
                        for tok in ("shader", ".bnsh", ".shb", ".sharc")
                    )
                ]
                if filtered:
                    entries = filtered
                else:
                    continue
            for entry in entries:
                blob = arc.read(entry)
                _extract_containers_from_blob(blob, pgdat_mod, seen_hashes, work_dir, written)

    if exefs_dir is not None:
        main_nso = exefs_dir / "main"
        if main_nso.is_file():
            for seg in extract_nso0_segments(main_nso):
                _extract_containers_from_blob(seg, pgdat_mod, seen_hashes, work_dir, written)

    return written


def compile_prewarm_tool(
    out_dir: Path | None = None,
    compiler: str | None = None,
) -> Path:
    """Compile scripts/bayo2_shader_prewarm.c + mx_translate.c against host glslang/shaderc."""
    target_dir = (out_dir or DEFAULT_BUILD_DIR).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    bin_path = target_dir / "bayo2_shader_prewarm"

    if bin_path.is_file():
        newest_src = max(
            PREWARM_SRC.stat().st_mtime,
            MX_TRANSLATE_SRC.stat().st_mtime,
            (UPSTREAM_RUNTIME / "mx_translate.h").stat().st_mtime,
        )
        if bin_path.stat().st_mtime >= newest_src:
            return bin_path

    cc = compiler or shutil.which("clang") or shutil.which("gcc") or shutil.which("cc")
    if not cc:
        raise FileNotFoundError("No host C compiler (clang/gcc/cc) found to build bayo2_shader_prewarm")

    base_cmd = [
        cc,
        "-O2",
        "-std=c11",
        "-Wall",
        "-Wextra",
        "-I",
        str(UPSTREAM_RUNTIME),
        str(PREWARM_SRC),
        str(MX_TRANSLATE_SRC),
    ]

    candidates: list[tuple[str, list[str]]] = []
    if Path("/usr/include/glslang/Include/glslang_c_interface.h").is_file():
        candidates.append(
            (
                "glslang C API",
                base_cmd
                + [
                    "-lglslang",
                    "-lglslang-default-resource-limits",
                    "-lpthread",
                    "-o",
                    str(bin_path),
                ],
            )
        )
    if Path("/usr/include/shaderc/shaderc.h").is_file():
        candidates.append(
            (
                "libshaderc",
                base_cmd + ["-DBAYO2_USE_SHADERC", "-lshaderc_shared", "-lpthread", "-o", str(bin_path)],
            )
        )
    if shutil.which("glslangValidator"):
        candidates.append(
            (
                "glslangValidator CLI",
                base_cmd + ["-DBAYO2_USE_GLSLANG_CLI", "-lpthread", "-o", str(bin_path)],
            )
        )

    if not candidates:
        raise RuntimeError(
            "Host glslang C headers (/usr/include/glslang), libshaderc, or glslangValidator not found. "
            "Install 'glslang-tools' (Ubuntu/Debian) or 'glslang' (Arch/Fedora)."
        )

    errors: list[str] = []
    for label, cmd in candidates:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return bin_path
        errors.append(f"[{label}] CMD: {' '.join(cmd)}\nSTDERR:\n{res.stderr.strip()}")

    raise RuntimeError(
        "Failed to compile bayo2_shader_prewarm with all available host shader backends "
        "(install 'glslang-tools' for glslangValidator on Ubuntu/Debian):\n" + "\n\n".join(errors)
    )


def collect_spv_entries(spv_dir: Path) -> list[tuple[int, int, bytes]]:
    """Collect validated (hash64, stage, spv_bytes) tuples from <16hex>_<stage>.spv files."""
    entries: list[tuple[int, int, bytes]] = []
    if not spv_dir.is_dir():
        return entries
    for p in sorted(spv_dir.iterdir()):
        if not p.is_file():
            continue
        m = SPV_NAME_RE.fullmatch(p.name)
        if not m:
            continue
        hash64 = int(m.group(1), 16)
        stage = int(m.group(2))
        blob = p.read_bytes()
        if validate_spirv_bytes(blob):
            entries.append((hash64, stage, blob))
    return entries


def _mem_available_mib(meminfo_path: Path = Path("/proc/meminfo")) -> int | None:
    try:
        for line in meminfo_path.read_text(encoding="ascii", errors="ignore").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1]) // 1024
    except (OSError, ValueError):
        return None
    return None


def resolve_shader_jobs(
    requested: int = 8,
    *,
    env: dict[str, str] | None = None,
    meminfo_path: Path = Path("/proc/meminfo"),
) -> int:
    """Cap prewarm worker count by PS5_SHADER_WORKERS and live MemAvailable (~1.8 GiB/worker)."""
    env_map = env if env is not None else os.environ
    jobs = max(1, requested)
    avail_mib = _mem_available_mib(meminfo_path)
    if avail_mib is not None:
        jobs = min(jobs, max(1, avail_mib // 1843))
    raw_env = (env_map.get("PS5_SHADER_WORKERS") or "").strip()
    if raw_env:
        try:
            jobs = min(jobs, max(1, int(raw_env)))
        except ValueError:
            pass
    return max(1, jobs)


def prepare_bayo2_shaders(
    *,
    romfs_dir: Path,
    exefs_dir: Path | None = None,
    out_dir: Path = DEFAULT_OUT_DIR,
    variants_tsv: Path = DEFAULT_VARIANTS_TSV,
    jobs: int = 8,
    build_dir: Path | None = None,
) -> dict[str, Any]:
    """Full offline pipeline: CPKs + exefs/main + variants TSV -> SPIR-V -> B2SPACK1."""
    out_dir.mkdir(parents=True, exist_ok=True)
    spv_dir = out_dir / "spv"
    spv_dir.mkdir(parents=True, exist_ok=True)
    variants = load_variants_tsv(variants_tsv)
    resolved_build_dir = build_dir if build_dir is not None else (out_dir / ".prewarm-build")
    prewarm_bin = compile_prewarm_tool(resolved_build_dir)
    effective_jobs = resolve_shader_jobs(jobs)

    with tempfile.TemporaryDirectory(prefix="bayo2_bnsh_") as tmp_stage:
        stage_dir = Path(tmp_stage)
        extracted = scan_cpk_and_exefs(romfs_dir, exefs_dir, stage_dir)
        if extracted:
            cmd = [str(prewarm_bin), "--jobs", str(effective_jobs), str(stage_dir), "--out", str(spv_dir)]
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode == -9 and effective_jobs > 1:
                retry_cmd = [str(prewarm_bin), "--jobs", "1", str(stage_dir), "--out", str(spv_dir)]
                res = subprocess.run(retry_cmd, capture_output=True, text=True, check=False)
            if res.returncode != 0 and not any(spv_dir.glob("*.spv")):
                raise RuntimeError(f"bayo2_shader_prewarm failed:\n{res.stderr}\n{res.stdout}")

    entries = collect_spv_entries(spv_dir)
    if extracted and not entries:
        raise RuntimeError(
            f"Offline shader prewarm produced 0 valid SPIR-V binaries from {len(extracted)} extracted BNSH containers."
        )
    pack_path = out_dir / PACK_FILENAME
    count, total_bytes = pack_b2spack1(entries, pack_path) if entries else (0, 0)
    if extracted and count == 0:
        raise RuntimeError(
            f"shader-cache.pack is empty (0 packed shaders) despite {len(extracted)} extracted BNSH containers."
        )
    return {
        "extracted_containers": len(extracted),
        "variants_loaded": sum(len(v) for v in variants.values()),
        "packed_shaders": count,
        "pack_size_bytes": total_bytes,
        "pack_path": str(pack_path),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Offline Maxwell -> GLSL -> SPIR-V shader prewarm & B2SPACK1 packer."
    )
    ap.add_argument("--romfs", type=Path, default=None, help="Decrypted RomFS directory (data000..006.cpk)")
    ap.add_argument("--exefs", type=Path, default=None, help="Decrypted ExeFS directory (main)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="Output shader-cache directory")
    ap.add_argument(
        "--variants",
        type=Path,
        default=DEFAULT_VARIANTS_TSV,
        help="Metadata-only shader variants TSV",
    )
    ap.add_argument("--pack-only", type=Path, default=None, help="Pack existing <16hex>_<stage>.spv directory")
    ap.add_argument("--build-dir", type=Path, default=None, help="Writable directory for host prewarm tool")
    ap.add_argument("--jobs", type=int, default=8, help="Parallel prewarm worker threads")
    args = ap.parse_args(argv)

    if args.pack_only is not None:
        entries = collect_spv_entries(args.pack_only)
        pack_path = args.out if args.out.suffix == ".pack" else (args.out / PACK_FILENAME)
        count, size = pack_b2spack1(entries, pack_path)
        print(f"{pack_path}: {count} shaders, {size / 2**20:.2f} MiB (B2SPACK1)")
        return 0

    if args.romfs is None:
        ap.error("--romfs is required unless --pack-only is used")

    report = prepare_bayo2_shaders(
        romfs_dir=args.romfs,
        exefs_dir=args.exefs,
        out_dir=args.out,
        variants_tsv=args.variants,
        jobs=args.jobs,
        build_dir=args.build_dir,
    )
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
