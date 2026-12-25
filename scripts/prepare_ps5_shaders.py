#!/usr/bin/env python3
# ps5-switch-recomp-template — Self-contained PS5 shader cache preparation & TKSPACK1 packing.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline PS5 shader preparation using internal shader_census, pack_shader_cache, and romfs_index."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (PROJECT_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from builder import (  # noqa: E402
    ENV_PREFIX,
    PORT_CONFIG,
    TITLE_ID,
    UPSTREAM_REPO_NAME,
    XLATE_BIN_NAME,
    env_get,
    romfs_index,
)
import pack_shader_cache  # noqa: E402
import shader_census  # noqa: E402


def _resolve_upstream_root() -> Path:
    env_upstream = env_get("UPSTREAM_SRC")
    if env_upstream:
        return Path(env_upstream).expanduser().resolve()
    vendored = PROJECT_ROOT / "third_party" / "upstream"
    if (vendored / "tools").is_dir():
        return vendored
    return PROJECT_ROOT.parent / UPSTREAM_REPO_NAME


UPSTREAM_ROOT = _resolve_upstream_root()
UPSTREAM_TOOLS = UPSTREAM_ROOT / "tools"
DEFAULT_CAPS_PATH = PROJECT_ROOT / "docs" / "ps5_vk_caps.json"
DEFAULT_XLATE_DIR = PROJECT_ROOT / "build" / "xlate"
DEFAULT_SHADER_CACHE_DIR = PROJECT_ROOT / "build" / "shader-cache"
XLATE_EXE_NAME = f"{XLATE_BIN_NAME}.exe" if os.name == "nt" else XLATE_BIN_NAME
HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
SHADER_ENV_PREFIX = str(PORT_CONFIG.get("shader_env_prefix") or ENV_PREFIX)


def _upstream_python_env(
    tools_dir: Path,
    base_env: dict[str, str] | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build subprocess env so external upstream tools import siblings even under PYTHONSAFEPATH=1."""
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


def _is_power_of_two(value: int) -> bool:
    return value > 0 and (value & (value - 1)) == 0


def load_ps5_caps(caps_path: Path = DEFAULT_CAPS_PATH) -> dict[str, Any]:
    """Load and validate docs/ps5_vk_caps.json."""
    if not caps_path.is_file():
        raise FileNotFoundError(f"Missing PS5 Vulkan caps JSON: {caps_path}")
    data = json.loads(caps_path.read_text(encoding="utf-8"))
    vk_caps = data.get("vk_caps")
    if not isinstance(vk_caps, dict):
        raise ValueError(f"Missing 'vk_caps' object in {caps_path}")
    for key in ("float64", "sbuf_align", "subgroup", "gather_bits"):
        if key not in vk_caps:
            raise ValueError(f"Missing vk_caps.{key} in {caps_path}")
    f64 = int(vk_caps["float64"])
    if f64 not in (0, 1):
        raise ValueError(f"vk_caps.float64 must be 0 or 1, got {f64}")
    sbuf_align = int(vk_caps["sbuf_align"])
    if sbuf_align != 0 and not _is_power_of_two(sbuf_align):
        raise ValueError(f"vk_caps.sbuf_align must be 0 or power of two, got {sbuf_align}")
    subgroup = vk_caps["subgroup"]
    if not isinstance(subgroup, list) or len(subgroup) != 4:
        raise ValueError(f"vk_caps.subgroup must be [vs, fs, cs, gs], got {subgroup!r}")
    for stage_name, sg in zip(("vs", "fs", "cs", "gs"), subgroup):
        if not isinstance(sg, int) or not _is_power_of_two(sg):
            raise ValueError(f"vk_caps.subgroup[{stage_name}] must be power of two, got {sg!r}")
    if int(vk_caps["gather_bits"]) < 0:
        raise ValueError("vk_caps.gather_bits must be >= 0")
    return data


def base_xlate_identity(*, defined_float_minmax: bool = False) -> str:
    """Resolve base translator SHA-256 identity from bundled .id or upstream build_xlate."""
    id_file = DEFAULT_XLATE_DIR / f"{XLATE_BIN_NAME}.id"
    if id_file.is_file():
        raw = id_file.read_text(encoding="ascii").strip().lower()
        if HEX64_RE.fullmatch(raw):
            return raw
    if (UPSTREAM_TOOLS / "build_xlate.py").is_file():
        tools_str = str(UPSTREAM_TOOLS.resolve())
        if tools_str not in sys.path:
            sys.path.insert(0, tools_str)
        prev = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            build_xlate = __import__("build_xlate")
            return build_xlate.identity(defined_float_minmax=defined_float_minmax)
        finally:
            sys.dont_write_bytecode = prev
    return hashlib.sha256(f"{XLATE_BIN_NAME}:{TITLE_ID}".encode("utf-8")).hexdigest()


def compute_ps5_xlate_id(
    caps: dict[str, Any],
    base_xlate_id: str | None = None,
    *,
    defined_float_minmax: bool = False,
) -> str:
    """Compute effective 64-char SHA-256 shader cache identity locked to PS5 vk_caps."""
    vk_caps = caps["vk_caps"] if "vk_caps" in caps else caps
    float64 = int(vk_caps["float64"])
    sbuf_align = int(vk_caps["sbuf_align"])
    vs_sg, fs_sg, cs_sg, gs_sg = (int(x) for x in vk_caps["subgroup"])
    gather_bits = int(vk_caps["gather_bits"])
    if not _is_power_of_two(gs_sg):
        raise ValueError(f"Invalid geometry subgroup size: {gs_sg}")

    raw_base = (
        base_xlate_id.strip()
        if base_xlate_id is not None
        else base_xlate_identity(defined_float_minmax=defined_float_minmax)
    )
    cur = bytes.fromhex(raw_base) if HEX64_RE.fullmatch(raw_base) else hashlib.sha256(raw_base.encode("utf-8")).digest()

    is_default_host = bool(float64) and sbuf_align == 0 and vs_sg == 32 and fs_sg == 32 and cs_sg == 32 and gather_bits == 0
    if not is_default_host:
        tag = f"TKHO f64={float64} sbuf={sbuf_align} sg={vs_sg},{fs_sg},{cs_sg}"
        if gather_bits:
            tag += f" gather={gather_bits}"
        cur = hashlib.sha256(cur + tag.encode("ascii")).digest()
    if gs_sg != 32:
        cur = hashlib.sha256(cur + b"TKHG" + struct.pack("<I", gs_sg)).digest()
    return cur.hex()


def ps5_host_caps_env(caps: dict[str, Any]) -> dict[str, str]:
    """Return environment overrides aligning shader translation to PS5 caps."""
    vk_caps = caps["vk_caps"] if "vk_caps" in caps else caps
    float64 = int(vk_caps["float64"])
    sbuf_align = int(vk_caps["sbuf_align"])
    vs_sg, fs_sg, cs_sg, _ = (int(x) for x in vk_caps["subgroup"])
    gather_bits = int(vk_caps["gather_bits"])
    p = SHADER_ENV_PREFIX
    return {
        f"{p}_VK_NO_FLOAT64": "0" if float64 else "1",
        f"{p}_VK_SSBO_ALIGN": str(sbuf_align),
        f"{p}_VK_SUBGROUP_PIN": "1" if (fs_sg == 32 or cs_sg == 32) else "0",
        f"{p}_VK_SUBGROUP": str(min(vs_sg, fs_sg, cs_sg)),
        f"{p}_GATHER_BIAS": str(gather_bits),
        f"{p}_GPL": "0",
        f"{p}_FEEDBACK": "restart",
        f"{p}_ASTC_BC": "1",
        f"{p}_ASTC_BC1": "1",
    }


def detect_dotnet() -> dict[str, Any]:
    dotnet = shutil.which("dotnet")
    if not dotnet:
        return {"available": False, "path": None, "sdks": []}
    res = subprocess.run([dotnet, "--list-sdks"], capture_output=True, text=True, check=False)
    sdks = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    return {"available": res.returncode == 0 and bool(sdks), "path": dotnet, "sdks": sdks}


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while chunk := fp.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def resolve_xlate_binary(xlate_dir: Path | None = None) -> Path:
    base_dir = (xlate_dir if xlate_dir is not None else DEFAULT_XLATE_DIR).resolve()
    primary = base_dir / XLATE_EXE_NAME
    if primary.is_file():
        return primary
    legacy = base_dir / ("totk_xlate.exe" if os.name == "nt" else "totk_xlate")
    if legacy.is_file():
        return legacy
    return primary


def _write_id_and_manifest_files(
    target_dir: Path,
    caps: dict[str, Any],
    base_id: str,
    effective_id: str,
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    target_dir.mkdir(parents=True, exist_ok=True)
    id_path = target_dir / f"{XLATE_BIN_NAME}.id"
    id_path.write_text(base_id + "\n", encoding="ascii")
    manifest: dict[str, Any] = {
        "title_id": str(caps.get("title_id", TITLE_ID)),
        "gpu": str(caps.get("gpu", "PlayStation 5 GPU (RADV NAVI21)")),
        "vk_caps": caps["vk_caps"],
        "host_env": ps5_host_caps_env(caps),
        "base_xlate_id": base_id,
        "effective_ps5_xlate_id": effective_id,
        "xlate_id_file": str(id_path),
        "ps5_shader_prep_version": 4,
    }
    if extra_fields:
        manifest.update(extra_fields)
    (target_dir / "ps5_shader_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def pack_ps5_shader_cache(
    cache_dir: Path,
    out_dir: Path | None = None,
    keep: bool = False,
    caps: dict[str, Any] | None = None,
    base_xlate_id: str | None = None,
    *,
    defined_float_minmax: bool = False,
) -> dict[str, Any]:
    """Fold loose shader cache files into TKSPACK1 shader-cache.pack using internal pack_shader_cache."""
    resolved_cache = cache_dir.resolve()
    if not resolved_cache.is_dir():
        raise FileNotFoundError(f"Shader cache directory does not exist: {resolved_cache}")
    resolved_caps = caps if caps is not None else load_ps5_caps(DEFAULT_CAPS_PATH)
    base_id = base_xlate_id.strip().lower() if base_xlate_id else base_xlate_identity(defined_float_minmax=defined_float_minmax)
    effective_id = compute_ps5_xlate_id(resolved_caps, base_xlate_id=base_id, defined_float_minmax=defined_float_minmax)

    packed_count, folded_new, skipped_count, pack_size = pack_shader_cache.pack(resolved_cache, keep=keep)
    src_pack = resolved_cache / pack_shader_cache.PACK
    target_dir = out_dir.resolve() if out_dir is not None else resolved_cache
    target_dir.mkdir(parents=True, exist_ok=True)
    dst_pack = target_dir / pack_shader_cache.PACK
    if src_pack.is_file() and dst_pack != src_pack:
        shutil.copy2(src_pack, dst_pack)
    pack_sha = _file_sha256(dst_pack) if dst_pack.is_file() else ""
    return _write_id_and_manifest_files(
        target_dir=target_dir,
        caps=resolved_caps,
        base_id=base_id,
        effective_id=effective_id,
        extra_fields={
            "pack_file": str(dst_pack),
            "packed_count": packed_count,
            "folded_new": folded_new,
            "skipped_count": skipped_count,
            "pack_size_bytes": pack_size,
            "pack_sha256": pack_sha,
        },
    )


def run_build_xlate(out_dir: Path | None = None, *, defined_float_minmax: bool = False) -> int:
    dotnet_info = detect_dotnet()
    if not dotnet_info["available"]:
        print("ERROR: dotnet SDK not found on PATH; cannot run upstream build_xlate.py", file=sys.stderr)
        return 1
    target_out = (out_dir if out_dir is not None else DEFAULT_XLATE_DIR).resolve()
    target_out.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-B", str(UPSTREAM_TOOLS / "build_xlate.py")]
    if defined_float_minmax:
        cmd.append("--defined-float-minmax")
    cmd.extend(["--out", str(target_out)])
    res = subprocess.run(cmd, cwd=UPSTREAM_ROOT, env=_upstream_python_env(UPSTREAM_TOOLS), check=False)
    return res.returncode


def run_prepare_shaders(
    build_dir: Path,
    caps: dict[str, Any],
    romfs: Path | None = None,
    exefs: Path | None = None,
    no_run: bool = False,
) -> int:
    env = _upstream_python_env(UPSTREAM_TOOLS, extra=ps5_host_caps_env(caps))
    cmd = [sys.executable, "-B", str(UPSTREAM_TOOLS / "prepare_shaders.py"), str(build_dir.resolve())]
    if romfs is not None:
        cmd.extend(["--romfs", str(romfs.resolve())])
    if exefs is not None:
        cmd.extend(["--exefs", str(exefs.resolve())])
    if no_run:
        cmd.append("--no-run")
    res = subprocess.run(cmd, cwd=UPSTREAM_ROOT, env=env, check=False)
    return res.returncode


def _augment_seed_nvn2_with_exefs(
    *,
    seed_bin: Path,
    romfs_dir: Path,
    exefs_dir: Path | None,
    log_cb: Callable[[str], None],
) -> int:
    """Append embedded ExeFS NSO0 + BAHS/NDSR shaders into seed-nvn2.bin without external tools."""
    import collections

    extra: dict[tuple[str, bytes], tuple[str, bytes, bytes, str]] = {}
    errs: collections.Counter[str] = collections.Counter()

    if exefs_dir is not None and exefs_dir.is_dir():
        for mod_name in ("main", "sdk"):
            mod_path = exefs_dir / mod_name
            if not mod_path.is_file():
                continue
            try:
                blob = shader_census.nso_image(mod_path)
                found: dict[bytes, tuple[str, bytes, bytes, str]] = {}
                shader_census.walk(blob, f"exefs/{mod_name}", found, errs)
                for st_name, ctl, code in shader_census.scan_raw_nvn2_stages(blob):
                    found.setdefault(
                        hashlib.md5(ctl + code).digest(),
                        (st_name, ctl, code, f"exefs/{mod_name}"),
                    )
                for digest, (st_name, ctl, code, origin) in found.items():
                    extra.setdefault((st_name, digest), (st_name, ctl, code, origin))
            except Exception as exc:
                log_cb(f"[shaders] note: skipping exefs/{mod_name} scan ({exc})")

    if not extra or not seed_bin.is_file():
        return 0
    existing = bytearray(seed_bin.read_bytes())
    if len(existing) < 12 or existing[:8] != b"DKBN2SD1":
        return 0
    old_count = struct.unpack_from("<I", existing, 8)[0]
    pad4 = lambda b: b + bytes(-len(b) % 4)
    added = 0
    for key in sorted(extra):
        st_name, ctl, code, _ = extra[key]
        st_id = shader_census.STAGE_IDS.get(st_name)
        if st_id is None:
            continue
        existing += struct.pack("<III", st_id, len(ctl), len(code)) + pad4(ctl) + pad4(code)
        added += 1
    if added:
        struct.pack_into("<I", existing, 8, old_count + added)
        seed_bin.write_bytes(bytes(existing))
        log_cb(f"[shaders] Augmented seed-nvn2.bin with +{added} ExeFS shader stages.")
    return added


def _ensure_ps5_shader_prep(xlate_dir: Path, log_cb: Callable[[str], None]) -> Path | None:
    """Resolve bundled ps5_shader_prep or build on demand with clang/clang++ or gcc/g++."""
    src_c = PROJECT_ROOT / "scripts" / "ps5_shader_prep.c"
    for cand_dir in (xlate_dir, DEFAULT_XLATE_DIR):
        cand_bin = cand_dir / "ps5_shader_prep"
        if cand_bin.is_file() and os.access(cand_bin, os.X_OK):
            if not src_c.is_file() or cand_bin.stat().st_mtime >= src_c.stat().st_mtime:
                return cand_bin
    prep_bin = xlate_dir / "ps5_shader_prep"
    if not src_c.is_file():
        return None
    clang = shutil.which("clang") or shutil.which("gcc")
    clangxx = shutil.which("clang++") or shutil.which("g++")
    if not clang or not clangxx:
        log_cb("[shaders] error: neither clang/clang++ nor gcc/g++ found; cannot auto-build ps5_shader_prep.")
        return None
    rt_dir = UPSTREAM_ROOT / "runtime"
    if not (rt_dir / "gfx_shader.c").is_file() or not (rt_dir / "nvn2_lower.cpp").is_file():
        return None
    xlate_dir.mkdir(parents=True, exist_ok=True)
    log_cb(f"[shaders] Building host ps5_shader_prep into {prep_bin}...")
    c_units = [
        ("ps5_shader_prep.o", src_c),
        ("gfx_shader.o", rt_dir / "gfx_shader.c"),
        ("cfg.o", rt_dir / "cfg.c"),
        ("sha256.o", rt_dir / "sha256.c"),
        ("linux.o", rt_dir / "platform" / "linux.c"),
    ]
    objs: list[Path] = []
    for obj_name, src_path in c_units:
        obj_path = xlate_dir / obj_name
        if not obj_path.is_file() or obj_path.stat().st_mtime < src_path.stat().st_mtime:
            res = subprocess.run(
                [clang, "-O2", f"-I{rt_dir}", f"-I{rt_dir / 'platform'}", "-c", str(src_path), "-o", str(obj_path)],
                check=False,
            )
            if res.returncode != 0:
                log_cb(f"[shaders] warning: failed compiling {src_path.name} (rc={res.returncode})")
                return None
        objs.append(obj_path)
    lower_src = rt_dir / "nvn2_lower.cpp"
    lower_obj = xlate_dir / "nvn2_lower.o"
    if not lower_obj.is_file() or lower_obj.stat().st_mtime < lower_src.stat().st_mtime:
        res = subprocess.run(
            [
                clangxx,
                "-O2",
                "-std=c++20",
                f"-I{rt_dir}",
                f"-I{rt_dir / 'platform'}",
                f"-I{rt_dir / 'third_party' / 'eglantine'}",
                "-c",
                str(lower_src),
                "-o",
                str(lower_obj),
            ],
            check=False,
        )
        if res.returncode != 0:
            log_cb(f"[shaders] warning: failed compiling nvn2_lower.cpp (rc={res.returncode})")
            return None
    objs.append(lower_obj)
    res = subprocess.run(
        [clangxx, "-O2", *[str(o) for o in objs], "-lpthread", "-lm", "-ldl", "-o", str(prep_bin)],
        check=False,
    )
    if res.returncode != 0 or not prep_bin.is_file():
        log_cb(f"[shaders] warning: failed linking ps5_shader_prep (rc={res.returncode})")
        return None
    return prep_bin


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


def _resolve_shader_worker_counts(
    cpu: int,
    *,
    env: dict[str, str] | None = None,
    meminfo_path: Path = Path("/proc/meminfo"),
) -> tuple[int, int]:
    """Return memory-safe (t_count, p_count) bounded by PS5_SHADER_WORKERS and MemAvailable."""
    env_map = env if env is not None else os.environ
    t_count = min(16, max(4, cpu))
    p_count = min(8, max(2, cpu // 2))

    avail_mib = _mem_available_mib(meminfo_path)
    if avail_mib is not None:
        mem_cap = max(1, avail_mib // 1843)  # ~1.8 GiB per worker
        p_count = min(p_count, mem_cap)
        t_count = min(t_count, max(1, mem_cap * 2))

    raw_env = (env_map.get("PS5_SHADER_WORKERS") or "").strip()
    if raw_env:
        try:
            env_cap = max(1, int(raw_env))
            p_count = min(p_count, env_cap)
            t_count = min(t_count, env_cap)
        except ValueError:
            pass

    return max(1, t_count), max(1, p_count)


def prepare_offline_ps5_shader_cache(
    *,
    romfs_dir: Path,
    out_dir: Path = DEFAULT_SHADER_CACHE_DIR,
    caps: dict[str, Any] | None = None,
    exefs_dir: Path | None = None,
    xlate_dir: Path | None = None,
    force: bool = False,
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Self-contained PS5 offline shader census, pre-translation, and TKSPACK1 packing."""
    _log = log_cb or (lambda msg: print(msg, flush=True))
    resolved_caps = caps if caps is not None else load_ps5_caps(DEFAULT_CAPS_PATH)
    resolved_xlate_dir = (xlate_dir if xlate_dir is not None else DEFAULT_XLATE_DIR).resolve()
    target_dir = out_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    xlate_exe = resolve_xlate_binary(resolved_xlate_dir)
    if not xlate_exe.is_file():
        writable_xlate = target_dir.parent / "xlate"
        _log(f"[shaders] Building host {XLATE_BIN_NAME} into {writable_xlate}...")
        rc = run_build_xlate(writable_xlate)
        xlate_exe = resolve_xlate_binary(writable_xlate)
        resolved_xlate_dir = writable_xlate
        if rc != 0 or not xlate_exe.is_file():
            raise RuntimeError(f"Failed to build host {XLATE_BIN_NAME} (rc={rc})")

    xlate_id_file = xlate_exe.with_suffix(".id")
    base_id = (
        xlate_id_file.read_text(encoding="ascii").strip().lower()
        if xlate_id_file.is_file()
        else base_xlate_identity()
    )

    pack_path = target_dir / "shader-cache.pack"
    out_id_path = target_dir / f"{XLATE_BIN_NAME}.id"
    manifest_path = target_dir / "ps5_shader_manifest.json"
    manifest_ver = 0
    if manifest_path.is_file():
        try:
            manifest_ver = int(json.loads(manifest_path.read_text(encoding="utf-8")).get("ps5_shader_prep_version", 0))
        except Exception:
            manifest_ver = 0
    if (
        not force
        and manifest_ver >= 4
        and pack_path.is_file()
        and pack_path.stat().st_size > (1 << 20)
        and out_id_path.is_file()
        and out_id_path.read_text(encoding="ascii").strip().lower() == base_id
    ):
        _log(f"[shaders] Reusing existing PS5 shader-cache.pack ({pack_path.stat().st_size / (1024 * 1024):.1f} MiB)")
        return _write_id_and_manifest_files(
            target_dir=target_dir,
            caps=resolved_caps,
            base_id=base_id,
            effective_id=compute_ps5_xlate_id(resolved_caps, base_xlate_id=base_id),
        )

    resolved_romfs = romfs_dir.resolve()
    if not (resolved_romfs / "romfs.bin").is_file() or not (resolved_romfs / "index.json").is_file():
        raise FileNotFoundError(f"Expected packed romfs.bin + index.json under {resolved_romfs}")

    seed_work = target_dir.parent / "shaders-nvn2"
    seed_work.mkdir(parents=True, exist_ok=True)
    seed_bin = seed_work / "seed-nvn2.bin"
    if force or not seed_bin.is_file() or seed_bin.stat().st_size < 16:
        _log(f"[shaders] Scanning NVN1/NVN2 shaders internally from {resolved_romfs} -> {seed_bin}...")
        shader_census.scan_romfs_to_seed(resolved_romfs, seed_work)
        _augment_seed_nvn2_with_exefs(seed_bin=seed_bin, romfs_dir=resolved_romfs, exefs_dir=exefs_dir, log_cb=_log)

    has_seed_stages = seed_bin.is_file() and seed_bin.stat().st_size > 16
    prep_bin = _ensure_ps5_shader_prep(resolved_xlate_dir, _log)
    if prep_bin is not None and prep_bin.is_file() and os.access(prep_bin, os.X_OK):
        cpu = os.cpu_count() or 8
        t_count, p_count = _resolve_shader_worker_counts(cpu)
        prep_env = os.environ.copy()
        prep_env.update(ps5_host_caps_env(resolved_caps))
        prep_env[f"{SHADER_ENV_PREFIX}_XLATE"] = str(xlate_exe)
        prep_env[f"{SHADER_ENV_PREFIX}_XLATE_ID"] = base_id
        prep_env[f"{SHADER_ENV_PREFIX}_SHADER_CACHE"] = str(target_dir)
        variants_tsv = PROJECT_ROOT / "docs" / f"{PORT_SLUG}_shader_variants.tsv"
        variants_bin = seed_work / "variants.bin"
        extra_args: list[str] = []
        if variants_tsv.is_file():
            _tex_map = {"1d": 1, "1darray": 2, "buffer": 3, "2d": 4, "2darray": 5, "2dms": 6, "2dmsarray": 7, "3d": 8, "cube": 9, "cubearray": 10}
            _typ_map = {"float": 0, "sint": 1, "uint": 2}
            v_recs = bytearray()
            v_cnt = 0
            for ln in variants_tsv.read_text(encoding="utf-8").splitlines():
                if not ln.startswith("V\t"):
                    continue
                parts = ln.split("\t")
                if len(parts) < 4 or len(parts[1]) != 64:
                    continue
                deps = json.loads(parts[3])
                tex, img, fmt, attr, fout = bytearray(32), bytearray(32), bytearray(32), bytearray(32), bytearray(8)
                for s, t in deps.get("tex", {}).items():
                    tex[int(s)] = _tex_map.get(t, 0)
                for s, o in deps.get("img", {}).items():
                    img[int(s)] = _tex_map.get(o.get("type", ""), 0)
                    fmt[int(s)] = int(o.get("fmt", 0))
                for s, t in deps.get("attr", {}).items():
                    attr[int(s)] = _typ_map.get(t, 0)
                for s, t in deps.get("fout", {}).items():
                    fout[int(s)] = _typ_map.get(t, 0)
                v_recs += bytes.fromhex(parts[1]) + tex + img + fmt + attr + fout
                v_cnt += 1
            if v_cnt:
                variants_bin.write_bytes(struct.pack("<I", v_cnt) + bytes(v_recs))
                extra_args.append(str(variants_bin))
        prep_cmd = [str(prep_bin), str(seed_work), str(t_count), str(p_count), *extra_args]
        _log(f"[shaders] Translating seed pack ({t_count} threads, {p_count} workers)...")
        res = subprocess.run(prep_cmd, env=prep_env, check=False)
        if res.returncode == -9 and p_count > 1:
            _log("[shaders] ps5_shader_prep killed by SIGKILL (OOM); retrying once with 1 thread / 1 worker...")
            retry_cmd = [str(prep_bin), str(seed_work), "1", "1", *extra_args]
            subprocess.run(retry_cmd, env=prep_env, check=True)
        elif res.returncode != 0:
            raise subprocess.CalledProcessError(res.returncode, prep_cmd)
    else:
        if has_seed_stages:
            raise RuntimeError(
                "ps5_shader_prep helper binary is unavailable and could not be built; "
                "refusing to emit an empty shader-cache.pack."
            )
        _log("[shaders] note: ps5_shader_prep helper binary not pre-built; no shader stages in seed.")

    result = pack_ps5_shader_cache(
        cache_dir=target_dir,
        out_dir=target_dir,
        keep=False,
        caps=resolved_caps,
        base_xlate_id=base_id,
    )
    packed_count = int(result.get("packed_count", result.get("count", 0))) if isinstance(result, dict) else 0
    if has_seed_stages and packed_count == 0:
        raise RuntimeError(
            f"shader-cache.pack is empty (packed_count=0) despite non-empty seed-nvn2.bin ({seed_bin.stat().st_size} B)."
        )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Self-contained PS5 offline shader preparation wrapper.")
    parser.add_argument("--caps", type=Path, default=DEFAULT_CAPS_PATH)
    parser.add_argument("--check-caps", action="store_true")
    parser.add_argument("--build-xlate", action="store_true")
    parser.add_argument("--write-manifest", "--write-id", dest="write_manifest", action="store_true")
    parser.add_argument("--xlate-dir", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--prepare-ps5-romfs", type=Path, default=None)
    parser.add_argument("--exefs", type=Path, default=None)
    parser.add_argument("--pack-dir", type=Path, default=None)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)

    caps = load_ps5_caps(args.caps)
    if args.check_caps:
        base_id = base_xlate_identity()
        eff_id = compute_ps5_xlate_id(caps, base_xlate_id=base_id)
        print(json.dumps({"title_id": TITLE_ID, "base_xlate_id": base_id, "effective_ps5_xlate_id": eff_id, "dotnet": detect_dotnet()}, indent=2))
        return 0
    if args.build_xlate:
        return run_build_xlate(args.out_dir or args.xlate_dir)
    if args.prepare_ps5_romfs is not None:
        manifest = prepare_offline_ps5_shader_cache(
            romfs_dir=args.prepare_ps5_romfs,
            out_dir=args.out_dir or DEFAULT_SHADER_CACHE_DIR,
            caps=caps,
            exefs_dir=args.exefs,
            xlate_dir=args.xlate_dir,
            force=args.force,
        )
        print(json.dumps(manifest, indent=2))
        return 0
    if args.pack_dir is not None:
        manifest = pack_ps5_shader_cache(cache_dir=args.pack_dir, out_dir=args.out_dir, keep=args.keep, caps=caps)
        print(json.dumps(manifest, indent=2))
        return 0
    if args.write_manifest:
        base_id = base_xlate_identity()
        eff_id = compute_ps5_xlate_id(caps, base_xlate_id=base_id)
        manifest = _write_id_and_manifest_files(args.out_dir or DEFAULT_SHADER_CACHE_DIR, caps, base_id, eff_id)
        print(json.dumps(manifest, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
