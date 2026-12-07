#!/usr/bin/env python3
# ps5-switch-recomp-template — Parameterized Switch-to-PS5 static recompilation build pipeline.
# SPDX-License-Identifier: GPL-3.0-or-later
"""End-to-end PS5 build pipeline parameterized by port_config.json (Zero external script dependencies)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder import (  # noqa: E402
    APP_NAME,
    APP_TITLE,
    DATA_SLUG,
    ENV_PREFIX,
    FLEXIBLE_MEMORY_BYTES,
    INI_NAME,
    PORT_SLUG,
    TITLE_ID,
    UPSTREAM_REPO_NAME,
    env_get,
)
from builder import romfs_index  # noqa: E402
from builder.ftp_deploy import SUPPORTED_STORAGE_ROOTS, normalize_storage_root  # noqa: E402

SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_runtime_ps5  # noqa: E402
import build_smoke_ps5  # noqa: E402
import gen_ps5_ini  # noqa: E402


def _resolve_upstream_root() -> Path:
    env_up = env_get("UPSTREAM_SRC")
    if env_up:
        return Path(env_up).expanduser().resolve()
    return PROJECT_ROOT.parent / UPSTREAM_REPO_NAME


def _resolve_sdk_dir() -> Path:
    env_sdk = env_get("PS5_SDK_SRC")
    if env_sdk:
        return Path(env_sdk).expanduser().resolve()
    return PROJECT_ROOT / "third_party" / "ps5-sdk"


UPSTREAM_ROOT = _resolve_upstream_root()
UPSTREAM_RECOMP = UPSTREAM_ROOT / "recomp"
UPSTREAM_TOOLS = UPSTREAM_ROOT / "tools"
UPSTREAM_RUNTIME = UPSTREAM_ROOT / "runtime"
PS5_DIR = PROJECT_ROOT / "ps5"
PS5_INCLUDE_DIR = PS5_DIR / "include"
SDK_DIR = _resolve_sdk_dir()
KIT_DIR = SDK_DIR / "kit"
TOOLS_DIR = SDK_DIR / "tools" / "bin"

DEFAULT_MODULES = ("main", "sdk")
GEN_WARN_FLAGS = (
    "-fno-strict-aliasing",
    "-Wno-return-type",
    "-Wno-unused-label",
    "-fvisibility=hidden",
)


def _upstream_python_env(extra_paths: list[Path] | None = None) -> dict[str, str]:
    """Build subprocess env clearing AppImage PYTHONSAFEPATH=1 for upstream scripts."""
    env = os.environ.copy()
    env.pop("PYTHONSAFEPATH", None)
    entries = [str(p) for p in (extra_paths or ()) if str(p)]
    if existing := env.get("PYTHONPATH", ""):
        entries.append(existing)
    if entries:
        env["PYTHONPATH"] = os.pathsep.join(entries)
    return env


def ps5_paths_for_storage(storage_root: str = "/data") -> dict[str, str]:
    norm = normalize_storage_root(storage_root)
    data_root = f"{norm}/{DATA_SLUG}"
    return {
        "exefs": f"{data_root}/game/exefs",
        "romfs": f"{data_root}/game/romfs",
        "profile": f"{data_root}/saves",
    }


def _writable_work_root(out_dir: Path | None = None) -> Path:
    """Return writable build root honoring WORK_ROOT / custom --out-dir/.work (zero $HOME writes)."""
    env_work = env_get("WORK_ROOT")
    if env_work:
        return Path(env_work).expanduser().resolve()
    if out_dir is not None:
        resolved_out = out_dir.expanduser().resolve()
        if str(resolved_out.parent) != "/":
            return resolved_out / ".work"
    if env_get("APPIMAGE_ROOT"):
        cwd = Path.cwd()
        if not str(cwd).startswith("/tmp/.mount_") and os.access(cwd, os.W_OK):
            root = cwd.parent if cwd.name == "out" and os.access(cwd.parent, os.W_OK) else cwd
            return root / ".work"
        return Path(f"/tmp/{APP_NAME}-work")
    return PROJECT_ROOT


def available_ram_bytes() -> int:
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError, AttributeError):
        return 8 * (1024**3)


def default_jobs() -> int:
    nproc = os.cpu_count() or 4
    free_gb = available_ram_bytes() // (1024**3)
    return min(nproc, max(2, free_gb // 3))


def write_if_changed(path: Path, text: str) -> bool:
    if path.is_file() and path.read_text(encoding="utf-8", errors="replace") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return True


def write_bytes_if_changed(path: Path, data: bytes) -> bool:
    if path.is_file() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


def write_rsp(path: Path, args: list[str]) -> str:
    lines = [f'"{arg.replace(chr(92), "/").replace(chr(34), chr(92) + chr(34))}"\n' for arg in args]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")
    return f"@{path}"


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def c_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def ninja_path(p: Path) -> str:
    return p.as_posix().replace("$", "$$").replace(" ", "$ ").replace(":", "$:")


def cmd_arg(s: str) -> str:
    return shlex.quote(s).replace("$", "$$")


def port_version() -> str:
    ver_file = PROJECT_ROOT / "VERSION"
    ver = ver_file.read_text(encoding="utf-8").strip() if ver_file.is_file() else "0.2.0-ps5"
    if "+" not in ver and (PROJECT_ROOT / ".git").exists():
        res = subprocess.run(
            ["git", "-C", str(PROJECT_ROOT), "rev-parse", "--short=7", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.stdout.strip():
            ver = f"{ver}+{res.stdout.strip()}"
    return ver


def discover_game_paths(game_dir: Path) -> tuple[Path, Path | None, Path | None, list[Path]]:
    """Discover (exefs_dir, base_romfs, update_romfs, dlc_romfs_dirs) in any standard layout."""
    updates_root = game_dir / "updates"
    update_dirs: list[tuple[int, Path]] = []
    if updates_root.is_dir():
        for child in updates_root.iterdir():
            if child.is_dir():
                ver = int(child.name) if child.name.isdigit() else 0
                update_dirs.append((ver, child))
        update_dirs.sort(key=lambda pair: pair[0], reverse=True)

    exefs_dir: Path | None = None
    upd_romfs: Path | None = None
    for _, cand in update_dirs:
        if exefs_dir is None and (cand / "exefs" / "main").is_file():
            exefs_dir = cand / "exefs"
        if upd_romfs is None and (cand / "romfs").is_dir():
            upd_romfs = cand / "romfs"

    if exefs_dir is None:
        for cand in (game_dir / "base" / "exefs", game_dir / "exefs"):
            if (cand / "main").is_file():
                exefs_dir = cand
                break
    if exefs_dir is None:
        raise SystemExit(f"Missing ExeFS ('main', 'sdk', 'rtld', 'main.npdm') under {game_dir}")

    base_romfs: Path | None = None
    for cand in (game_dir / "base" / "romfs", game_dir / "romfs"):
        if cand.is_dir():
            base_romfs = cand
            break

    dlc_dirs: list[Path] = []
    dlc_root = game_dir / "dlc"
    if dlc_root.is_dir():
        for child in sorted(dlc_root.iterdir()):
            if not child.is_dir():
                continue
            for sub in (child / "0" / "romfs", child / "romfs"):
                if sub.is_dir():
                    dlc_dirs.append(sub)
                    break

    return exefs_dir, base_romfs, upd_romfs, dlc_dirs


def validate_exefs(exefs_dir: Path, expected_path: Path | None = None) -> tuple[dict, dict[str, str]]:
    required = ("main", "sdk", "rtld", "main.npdm")
    for name in required:
        if not (exefs_dir / name).is_file():
            raise SystemExit(f"Missing required ExeFS file: {exefs_dir / name}")

    expected_data: dict = {}
    if expected_path is not None and expected_path.is_file():
        expected_data = json.loads(expected_path.read_text(encoding="utf-8"))
        want_hashes: dict[str, str] = expected_data.get("exefs_sha256", {})
        actual_hashes: dict[str, str] = {}
        for name in sorted(want_hashes):
            p = exefs_dir / name
            if not p.is_file():
                raise SystemExit(f"Missing expected ExeFS file {p}")
            digest = file_sha256(p)
            if digest.lower() != want_hashes[name].lower():
                raise SystemExit(
                    f"ExeFS SHA-256 mismatch for {p}: got {digest}, expected {want_hashes[name]}"
                )
            actual_hashes[name] = digest
        return expected_data, actual_hashes

    return expected_data, {name: file_sha256(exefs_dir / name) for name in required}


def read_layout(gen_dir: Path) -> list[tuple[str, int, int]]:
    data = json.loads((gen_dir / "layout.json").read_text(encoding="utf-8"))
    return [(m["name"], int(m["base"], 16), int(m["size"], 16)) for m in data]


def chunk_files(gen_dir: Path, mod: str) -> list[Path]:
    mod_dir = gen_dir / mod
    data = json.loads((mod_dir / "manifest.json").read_text(encoding="utf-8"))
    entries = data if isinstance(data, list) else data.get("chunks", data.get("files"))
    if entries is None:
        raise SystemExit(f'{mod_dir / "manifest.json"}: missing "chunks" or "files" list')
    names = [
        Path(entry if isinstance(entry, str) else entry.get("file", entry.get("path", entry.get("name")))).name
        for entry in entries
    ]
    table = f"{mod}_table.c"
    if table not in names:
        names.append(table)
    files = [mod_dir / n for n in names]
    missing = [str(f) for f in files if not f.is_file()]
    if missing:
        raise SystemExit(f"{mod}: {len(missing)} lifted C files missing (first: {missing[0]})")
    return files


def lifted_outputs_exist(gen_dir: Path, modules: tuple[str, ...]) -> bool:
    if not (gen_dir / "layout.json").is_file() or not (gen_dir / "layout.h").is_file():
        return False
    for mod in modules:
        if not (gen_dir / mod / "manifest.json").is_file():
            return False
        try:
            if not chunk_files(gen_dir, mod):
                return False
        except SystemExit:
            return False
    return True


def run_lift(
    exefs_dir: Path,
    gen_dir: Path,
    modules: tuple[str, ...],
    jobs: int,
    *,
    patches_txt: Path | None = None,
    force: bool = False,
) -> None:
    if not force and lifted_outputs_exist(gen_dir, modules):
        print(f"[lift] Reusing existing lifted C in {gen_dir}")
        return

    gen_py = UPSTREAM_RECOMP / "gen.py"
    if not gen_py.is_file():
        raise FileNotFoundError(
            f"Missing upstream generator: {gen_py}. "
            f"Clone {UPSTREAM_REPO_NAME} or set {ENV_PREFIX}_UPSTREAM_SRC."
        )

    gen_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(gen_py),
        "--exefs",
        str(exefs_dir),
        "--out",
        str(gen_dir),
        "--modules",
        ",".join(modules),
        "--jobs",
        str(jobs),
    ]
    if patches_txt is not None and patches_txt.is_file():
        cmd.extend(["--patches", str(patches_txt)])

    print(f"[lift] Running gen.py ({','.join(modules)}, jobs={jobs}) -> {gen_dir}")
    res = subprocess.run(
        cmd,
        cwd=UPSTREAM_ROOT,
        env=_upstream_python_env([UPSTREAM_RECOMP, UPSTREAM_TOOLS]),
        check=False,
    )
    if res.returncode != 0:
        raise SystemExit(f"recomp/gen.py failed (rc={res.returncode})")


def _scan_loose_tree_paths(root: Path) -> dict[str, tuple[Path, int]]:
    files: dict[str, tuple[Path, int]] = {}
    root_str = str(root)
    stack: list[str] = [root_str]
    while stack:
        cur = stack.pop()
        with os.scandir(cur) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    rel = os.path.relpath(entry.path, root_str).replace(os.sep, "/")
                    files[rel] = (Path(entry.path), entry.stat(follow_symlinks=False).st_size)
    return files


def _pack_tree_to_romfs_bin(
    file_paths: dict[str, tuple[Path, int]],
    out_image: Path,
    index_json_path: Path | None = None,
) -> tuple[int, str, list[dict[str, object]]]:
    ordered = sorted(file_paths.items(), key=lambda item: item[0].encode("utf-8"))
    entries: list[dict[str, object]] = []
    off = 0
    for rel, (_, size) in ordered:
        off += -off % 16
        entries.append({"path": rel, "offset": off, "size": size})
        off += size
    expected_size = off

    if out_image.is_file() and out_image.stat().st_size == expected_size:
        if index_json_path is not None and index_json_path.is_file():
            try:
                existing = json.loads(index_json_path.read_text(encoding="utf-8"))
                if (
                    existing.get("status") == "pass"
                    and existing.get("romfs_size") == expected_size
                    and len(existing.get("files", [])) == len(entries)
                    and isinstance(existing.get("romfs_sha256"), str)
                    and len(existing["romfs_sha256"]) == 64
                ):
                    print(
                        f"[romfs] Reusing existing packed {out_image} "
                        f"({len(entries):,} files, {expected_size / (1024**3):.2f} GiB)"
                    )
                    return expected_size, existing["romfs_sha256"], entries
            except (OSError, ValueError):
                pass
        elif index_json_path is None:
            return expected_size, "", entries

    out_image.parent.mkdir(parents=True, exist_ok=True)
    tmp_image = out_image.with_name(out_image.name + ".tmp")
    sha = hashlib.sha256()
    t0 = time.monotonic()
    chunk_size = 8 << 20
    cur_off = 0
    print(
        f"[romfs] Packing {len(ordered):,} merged files ({expected_size / (1024**3):.2f} GiB) -> {out_image} ...",
        flush=True,
    )
    try:
        with open(tmp_image, "wb") as dst:
            for idx, (_, (src_path, size)) in enumerate(ordered):
                pad = -cur_off % 16
                if pad:
                    zpad = b"\x00" * pad
                    dst.write(zpad)
                    sha.update(zpad)
                    cur_off += pad
                written = 0
                with open(src_path, "rb") as src:
                    while chunk := src.read(chunk_size):
                        dst.write(chunk)
                        sha.update(chunk)
                        written += len(chunk)
                if written != size:
                    raise OSError(
                        f"File size changed while packing {src_path}: expected {size}, wrote {written}"
                    )
                cur_off += written
                if idx and idx % 20000 == 0:
                    print(
                        f"[romfs]   {idx:,}/{len(ordered):,} files ({cur_off / (1024**3):.2f} GiB)...",
                        flush=True,
                    )
        os.replace(tmp_image, out_image)
    except Exception:
        tmp_image.unlink(missing_ok=True)
        raise

    digest = sha.hexdigest()
    if index_json_path is not None:
        index_json_path.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "status": "pass",
            "source": "packed merged base+update RomFS by scripts/build_port_ps5.py",
            "romfs_size": expected_size,
            "romfs_sha256": digest,
            "files": entries,
        }
        index_json_path.write_text(json.dumps(manifest), encoding="utf-8")

    print(
        f"[romfs] Packed {len(entries):,} files ({expected_size / (1024**3):.2f} GiB, "
        f"sha256={digest[:16]}...) in {time.monotonic() - t0:.1f}s -> {out_image}",
        flush=True,
    )
    return expected_size, digest, entries


def _build_loose_index_from_map(file_map: dict[str, int]) -> tuple[bytes, int, str, int]:
    entries: list[dict[str, object]] = []
    off = 0
    inv_hash = hashlib.sha256()
    for rel in sorted(file_map, key=lambda p: p.encode("utf-8")):
        size = file_map[rel]
        off += -off % 16
        entries.append({"path": rel, "offset": off, "size": size})
        inv_hash.update(f"{rel}\0{off}:{size}\n".encode("utf-8"))
        off += size
    manifest = {
        "status": "pass",
        "romfs_size": off,
        "romfs_sha256": inv_hash.hexdigest(),
        "files": entries,
    }
    return romfs_index.build_index(manifest), off, inv_hash.hexdigest(), len(entries)


def build_merged_romfs_index(game_dir: Path, build_dir: Path) -> dict[str, Any]:
    _, base_romfs, upd_romfs, dlc_dirs = discover_game_paths(game_dir)
    if base_romfs is None and upd_romfs is None:
        raise SystemExit(f"Missing RomFS directories under {game_dir}")

    t0 = time.monotonic()
    merged: dict[str, int] = {}
    base_count = 0
    upd_count = 0
    if base_romfs is not None:
        base_map = {k: v[1] for k, v in _scan_loose_tree_paths(base_romfs).items()}
        base_count = len(base_map)
        merged.update(base_map)
    if upd_romfs is not None:
        upd_map = {k: v[1] for k, v in _scan_loose_tree_paths(upd_romfs).items()}
        upd_count = len(upd_map)
        merged.update(upd_map)

    idx_bytes, virtual_size, inv_sha, file_count = _build_loose_index_from_map(merged)
    idx_sha = hashlib.sha256(idx_bytes).hexdigest()

    build_dir.mkdir(parents=True, exist_ok=True)
    write_bytes_if_changed(build_dir / "romfs-index.bin", idx_bytes)
    cfg_text = (
        "// RomFS image and index identity, generated by scripts/build_port_ps5.py; do not edit.\n"
        "#pragma once\n"
        f"#define ROMFS_IMAGE_SIZE {virtual_size}ull\n"
        f'#define ROMFS_IMAGE_SHA256 "{inv_sha}"\n'
        f'#define ROMFS_INDEX_SHA256 "{idx_sha}"\n'
        f"#define ROMFS_FILE_COUNT {file_count}ull\n"
    )
    write_if_changed(build_dir / "romfs_config.h", cfg_text)

    dlc_count = 0
    if dlc_dirs:
        dlc_merged: dict[str, int] = {}
        for d in dlc_dirs:
            dlc_merged.update({k: v[1] for k, v in _scan_loose_tree_paths(d).items()})
        aoc_bytes, _, _, dlc_count = _build_loose_index_from_map(dlc_merged)
        write_bytes_if_changed(build_dir / "aoc-0" / "aoc-index.bin", aoc_bytes)

    meta = {
        "game_dir": str(game_dir.resolve()),
        "base_file_count": base_count,
        "update_file_count": upd_count,
        "merged_file_count": file_count,
        "virtual_romfs_size": virtual_size,
        "romfs_index_bytes": len(idx_bytes),
        "romfs_index_sha256": idx_sha,
        "romfs_image_sha256": inv_sha,
        "dlc_file_count": dlc_count,
        "elapsed_s": round(time.monotonic() - t0, 2),
    }
    write_if_changed(build_dir / "romfs_meta.json", json.dumps(meta, indent=2) + "\n")
    print(
        f"[romfs] Merged {file_count} entries (base={base_count}, update={upd_count}, "
        f"dlc={dlc_count}), index={len(idx_bytes):,} B in {meta['elapsed_s']:.1f}s"
    )
    return meta


def stage_packed_game_files(
    game_dir: Path,
    out_dir: Path,
    build_dir: Path,
    *,
    include_dlc: bool = False,
) -> dict[str, Any]:
    exefs_src, base_romfs, upd_romfs, dlc_dirs = discover_game_paths(game_dir)
    exefs_dst = out_dir / "game" / "exefs"
    exefs_dst.mkdir(parents=True, exist_ok=True)
    staged_exefs: list[str] = []
    for name in ("main", "sdk", "rtld", "main.npdm"):
        src = exefs_src / name
        if src.is_file():
            dst = exefs_dst / name
            if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
                shutil.copy2(src, dst)
            staged_exefs.append(name)

    merged: dict[str, tuple[Path, int]] = {}
    if base_romfs is not None:
        merged.update(_scan_loose_tree_paths(base_romfs))
    if upd_romfs is not None:
        merged.update(_scan_loose_tree_paths(upd_romfs))
    if not merged:
        raise SystemExit(f"Missing RomFS files to pack under {game_dir}")

    romfs_out_dir = out_dir / "game" / "romfs"
    romfs_bin = romfs_out_dir / "romfs.bin"
    packed_size, packed_sha, entries = _pack_tree_to_romfs_bin(
        merged,
        romfs_bin,
        index_json_path=romfs_out_dir / "index.json",
    )

    idx_bytes = romfs_index.build_index(
        {"status": "pass", "romfs_size": packed_size, "romfs_sha256": packed_sha, "files": entries}
    )
    idx_sha = hashlib.sha256(idx_bytes).hexdigest()
    build_dir.mkdir(parents=True, exist_ok=True)
    write_bytes_if_changed(build_dir / "romfs-index.bin", idx_bytes)
    cfg_text = (
        "// RomFS image and index identity, generated by scripts/build_port_ps5.py; do not edit.\n"
        "#pragma once\n"
        f"#define ROMFS_IMAGE_SIZE {packed_size}ull\n"
        f'#define ROMFS_IMAGE_SHA256 "{packed_sha}"\n'
        f'#define ROMFS_INDEX_SHA256 "{idx_sha}"\n'
        f"#define ROMFS_FILE_COUNT {len(entries)}ull\n"
    )
    write_if_changed(build_dir / "romfs_config.h", cfg_text)

    dlc_packed_bin: Path | None = None
    if include_dlc and dlc_dirs:
        dlc_paths: dict[str, tuple[Path, int]] = {}
        for d in dlc_dirs:
            dlc_paths.update(_scan_loose_tree_paths(d))
        if dlc_paths:
            dlc_packed_bin = out_dir / "aoc-0" / "romfs.bin"
            _pack_tree_to_romfs_bin(dlc_paths, dlc_packed_bin, index_json_path=None)

    return {
        "exefs_files": staged_exefs,
        "romfs_bin": str(romfs_bin),
        "romfs_size": packed_size,
        "romfs_sha256": packed_sha,
        "romfs_file_count": len(entries),
        "dlc_romfs_bin": str(dlc_packed_bin) if dlc_packed_bin else None,
    }


def generate_modules_c(
    layout: list[tuple[str, int, int]],
    linked: list[str],
    hashes: dict[str, str],
    paths: dict[str, str | Path] | None = None,
    target: str = PORT_SLUG,
    expected: dict | None = None,
    port_ver: str | None = None,
) -> str:
    resolved_paths = {k: str(v) for k, v in (paths or ps5_paths_for_storage("/data")).items()}
    display = (expected or {}).get("display_version") or "1.0.0"
    ver_str = port_ver if port_ver is not None else port_version()

    lines = [
        "// Module glue generated by scripts/build_port_ps5.py; do not edit.",
        '#include "dispatch.h"',
        '#include "host.h"',
        '#include "layout.h"',
        "",
    ]
    for name, base, size in layout:
        u = name.upper()
        lines.append(
            f"_Static_assert(MOD_{u}_BASE == {base:#x}ull && MOD_{u}_SIZE == {size:#x}ull, "
            f'"layout.h and layout.json disagree on {name}");'
        )
    lines += ["", "const RtLayoutEntry rt_layout[] = {"]
    for name, _, _ in layout:
        lines.append(f'    {{"{name}", MOD_{name.upper()}_BASE, MOD_{name.upper()}_SIZE}},')
    lines += ["};", f"const int rt_layout_count = {len(layout)};", ""]

    for name in linked:
        lines += [
            f"extern const uint64_t {name}_fn_addrs[];",
            f"extern const GuestFn {name}_fn_ptrs[];",
            f"extern const uint64_t {name}_fn_count;",
        ]
    lines += ["", "int rt_linked_modules(RtModule *out, int max) {", "    int n = 0;"]
    for name in linked:
        u = name.upper()
        lines.append(
            f'    if (n < max) out[n++] = (RtModule){{"{name}", MOD_{u}_BASE, MOD_{u}_SIZE, '
            f"{name}_fn_addrs, {name}_fn_ptrs, {name}_fn_count}};"
        )
    lines += ["    return n;", "}", ""]

    lines += ["const RtFileHash rt_exefs_sha256[] = {"]
    for fname, digest in sorted(hashes.items()):
        lines.append(f"    {{{c_string(fname)}, {c_string(digest)}}},")
    lines += ["};", f"const int rt_exefs_sha256_count = {len(hashes)};", ""]

    for key in ("exefs", "romfs", "profile"):
        lines.append(f"const char rt_default_{key}[] = {c_string(resolved_paths[key])};")
    lines += [
        "const int rt_game_version = 0;",
        f"const char rt_game_target[] = {c_string(target)};",
        f"const char rt_game_display[] = {c_string(display)};",
        f"const char rt_port_version[] = {c_string(ver_str)};",
        "",
    ]
    return "\n".join(lines)


def build_ninja_for_chunks(
    gen_dir: Path,
    out_dir: Path,
    mods: dict[str, list[Path]],
    modules_c: Path,
    pool_depth: int,
    target_flags: list[str],
    *,
    staged_headers_dir: Path,
    clang_path: Path | None = None,
    extra_includes: list[Path] | None = None,
) -> tuple[str, list[Path]]:
    clang = clang_path or (TOOLS_DIR / "clang")
    inc_flags = [
        "-isystem",
        cmd_arg(str(staged_headers_dir)),
        "-I",
        cmd_arg(str(PS5_DIR)),
        "-I",
        cmd_arg(str(PS5_INCLUDE_DIR)),
        "-I",
        cmd_arg(str(UPSTREAM_RUNTIME)),
        "-I",
        cmd_arg(str(gen_dir)),
    ]
    if extra_includes:
        for inc in extra_includes:
            inc_flags.extend(["-I", cmd_arg(str(inc))])

    cflags = [
        *(cmd_arg(f) for f in target_flags),
        *(cmd_arg(d) for d in build_runtime_ps5.port_c_defines()),
        "-march=znver2",
        "-ffp-contract=off",
        "-O2",
        "-ffunction-sections",
        "-fdata-sections",
        "-DPORT_PS5=1",
        "-D_setjmp=setjmp",
        *GEN_WARN_FLAGS,
        *inc_flags,
    ]

    lines = [
        "# Generated by scripts/build_port_ps5.py; do not edit.",
        "ninja_required_version = 1.10",
        f"builddir = {ninja_path(out_dir)}",
        f"cc = {cmd_arg(clang.as_posix())}",
        f'cflags = {" ".join(cflags)}',
        "",
        "pool gen",
        f"  depth = {max(1, pool_depth)}",
        "",
        "rule cc_gen",
        "  command = $cc $cflags -MD -MF $out.d -c $in -o $out",
        "  deps = gcc",
        "  depfile = $out.d",
        "  description = CC $in",
        "",
    ]

    objs: list[Path] = []
    for mod, files in mods.items():
        for src in files:
            obj = out_dir / "obj" / mod / f"{src.stem}.o"
            lines.append(f"build {ninja_path(obj)}: cc_gen {ninja_path(src)}")
            lines.append("  pool = gen")
            objs.append(obj)

    mod_obj = out_dir / "obj" / f"{modules_c.stem}.o"
    lines.append(f"build {ninja_path(mod_obj)}: cc_gen {ninja_path(modules_c)}")
    lines.append("  pool = gen")
    objs.append(mod_obj)

    lines.append("build all_objs: phony " + " ".join(ninja_path(o) for o in objs))
    lines.append("default all_objs")
    lines.append("")
    return "\n".join(lines), objs


def _run_tool(cmd: list[str], what: str) -> subprocess.CompletedProcess[str]:
    print(f"[ps5] {what}: {' '.join(cmd[:6])}{' ...' if len(cmd) > 6 else ''}")
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        if res.stdout:
            print(res.stdout[-2000:], file=sys.stderr)
        if res.stderr:
            print(res.stderr[-2000:], file=sys.stderr)
        raise SystemExit(f"{what} failed (rc={res.returncode})")
    return res


def link_and_package(
    build_dir: Path,
    out_dir: Path,
    mode: str,
    runtime_lib: Path,
    obj_paths: list[Path],
    kit_data: dict[str, Any],
    *,
    storage_root: str = "/data",
) -> Path:
    lld = TOOLS_DIR / "ld.lld"
    nm = TOOLS_DIR / "llvm-nm"
    native_tool = TOOLS_DIR / "ps5-native-tool"
    for tool in (lld, nm, native_tool):
        if not tool.is_file():
            raise FileNotFoundError(f"Missing PS5 SDK tool: {tool}")

    place = lambda s: s.replace("{kit}", str(KIT_DIR))
    lk = kit_data["link"]
    sdk_lib = KIT_DIR / "sdk" / "target" / "lib"
    stubs = [str(KIT_DIR / "lib" / "stubs" / n) for n in ("libSceAgc.so", "libSceAgcDriver.so")]
    opus_objs = sorted(str(p) for p in (KIT_DIR / "obj").glob("opus_*.o"))
    ffmpeg_libs: list[str] = []
    if mode == "vulkan" and (KIT_DIR / "lib" / "libavcodec.a").is_file():
        ffmpeg_libs = [
            "--start-group",
            str(KIT_DIR / "lib" / "libavcodec.a"),
            str(KIT_DIR / "lib" / "libdav1d.a"),
            str(KIT_DIR / "lib" / "libavutil.a"),
            "--end-group",
        ]
    zstd_lib = KIT_DIR / "lib" / "libzstd.a"
    extra_archives = [str(zstd_lib)] if zstd_lib.is_file() else []

    mode_tag = "" if mode == "headless" else f"-{mode}"
    elf = build_dir / f"llvm-pie{mode_tag}.elf"
    link_map = build_dir / f"{PORT_SLUG}{mode_tag}.map"
    linker_script = PS5_DIR / "ps5-port.ld"

    link_args = (
        [
            "-m",
            "elf_x86_64",
            "-pie",
            "--eh-frame-hdr",
            "-z",
            "max-page-size=0x4000",
            "-mllvm",
            "-emulated-tls",
            "-T",
            str(linker_script),
            "-L",
            str(KIT_DIR / "link" / "native"),
        ]
        + [place(a) for a in lk["flags"]]
        + [
            "--version-script",
            str(KIT_DIR / "link" / "native" / "app-symbols.map"),
            "--exclude-libs=ALL",
            "--gc-sections",
            "-e",
            "_start",
            f"-Map={link_map}",
            "-o",
            str(elf),
            str(KIT_DIR / "obj" / "app_crt.o"),
            *(str(o) for o in obj_paths),
            "--whole-archive",
            str(runtime_lib),
            "--no-whole-archive",
            *opus_objs,
            *extra_archives,
            *ffmpeg_libs,
        ]
        + stubs
        + [place(a) for a in lk["inputs"]]
        + ["--as-needed"]
        + sorted(str(sdk_lib / f) for f in os.listdir(sdk_lib) if f.endswith(".so"))
        + ["--hash-style=gnu"]
    )

    rsp_path = build_dir / f"link{mode_tag}.rsp"
    _run_tool([str(lld), write_rsp(rsp_path, link_args)], f"ld.lld link {elf.name}")

    exported = set((KIT_DIR / "link" / "exported.txt").read_text(encoding="utf-8").split())

    def undefined(kinds: tuple[str, ...]) -> list[str]:
        out = subprocess.run(
            [str(nm), "-D", "--undefined-only", str(elf)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        syms: set[str] = set()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in kinds:
                syms.add(parts[1].split("@")[0])
        return sorted(syms)

    weak_unexported = [s for s in undefined(("w", "v")) if s not in exported]
    if weak_unexported:
        link_args_weak = link_args + [f"--defsym={s}=0" for s in weak_unexported]
        _run_tool([str(lld), write_rsp(rsp_path, link_args_weak)], "re-link resolving weak symbols")

    unresolved = [s for s in undefined(("U",)) if s not in exported]
    if unresolved:
        print("ERROR: unresolved U imports outside exported.txt:", file=sys.stderr)
        for sym in unresolved[:40]:
            print(f"  {sym}", file=sys.stderr)
        raise SystemExit(1)
    print("[ps5] Dynamic import check passed: 0 unresolved U imports outside exported.txt")

    out_dir.mkdir(parents=True, exist_ok=True)
    eboot_elf = build_dir / f"eboot{mode_tag}.elf.new"
    eboot_bin = out_dir / "eboot.bin"

    _run_tool(
        [
            str(native_tool),
            "link",
            "--in",
            str(elf),
            "--out",
            str(eboot_elf),
            "--stub-dir",
            str(sdk_lib),
            "--stub",
            str(KIT_DIR / "lib" / "stubs" / "libSceAgc.so"),
            "--stub",
            str(KIT_DIR / "lib" / "stubs" / "libSceAgcDriver.so"),
            "--module-sdk",
            "0x02000009",
            "--companion-sdk",
            "0x08050001",
            "--file-name",
            "eboot.elf",
        ],
        "ps5-native-tool link",
    )
    _run_tool(
        [
            str(native_tool),
            "self",
            "--sign",
            "--in",
            str(eboot_elf),
            "--out",
            str(eboot_bin),
            "--magic",
            "0x1D3D154F",
        ],
        "ps5-native-tool self --sign",
    )
    inspect_res = _run_tool(
        [str(native_tool), "self", "--inspect", "--file", str(eboot_bin)],
        "ps5-native-tool self --inspect",
    )
    inspect_text = f"{inspect_res.stdout}\n{inspect_res.stderr}".strip()
    print(inspect_text)
    if not re.search(r"\bvalid\b", inspect_text, re.IGNORECASE) or re.search(
        r"\binvalid\b", inspect_text, re.IGNORECASE
    ):
        raise RuntimeError(f"Signed FSELF failed inspection:\n{inspect_text}")

    sce_mod_out = out_dir / "sce_module"
    sce_sys_out = out_dir / "sce_sys"
    sce_mod_out.mkdir(parents=True, exist_ok=True)
    sce_sys_out.mkdir(parents=True, exist_ok=True)
    shutil.copy2(KIT_DIR / "title" / "sce_module" / "libc.prx", sce_mod_out / "libc.prx")

    concept_digits = "".join(ch for ch in TITLE_ID if ch.isdigit()) or "99299"
    clean_tag = re.sub(r"[^A-Z0-9]", "", PORT_SLUG.upper())[:12].ljust(4, "X")
    param = json.loads((KIT_DIR / "title" / "sce_sys" / "param.json").read_text(encoding="utf-8-sig"))
    param["titleId"] = TITLE_ID
    param["conceptId"] = concept_digits[-5:]
    param["contentId"] = f"UP9000-{TITLE_ID}_00-PS5{clean_tag}0000001"[:36]
    param["attribute3"] = 0x140040
    param.setdefault("kernel", {})["flexibleMemorySize"] = FLEXIBLE_MEMORY_BYTES
    suffix = " (Headless)" if mode == "headless" else ""
    param["localizedParameters"] = {
        "defaultLanguage": "en-US",
        "en-US": {"titleName": f"{APP_TITLE}{suffix}"},
        "es-MX": {"titleName": f"{APP_TITLE}{suffix}"},
        "es-ES": {"titleName": f"{APP_TITLE}{suffix}"},
    }
    write_if_changed(sce_sys_out / "param.json", json.dumps(param, indent=2) + "\n")
    if not (sce_sys_out / "icon0.png").is_file():
        build_smoke_ps5.write_port_placeholder_icon(sce_sys_out / "icon0.png", width=512, height=512)

    if (build_dir / "romfs-index.bin").is_file():
        shutil.copy2(build_dir / "romfs-index.bin", out_dir / "romfs-index.bin")
    if (build_dir / "aoc-0" / "aoc-index.bin").is_file():
        (out_dir / "aoc-0").mkdir(parents=True, exist_ok=True)
        shutil.copy2(build_dir / "aoc-0" / "aoc-index.bin", out_dir / "aoc-0" / "aoc-index.bin")

    if mode == "vulkan":
        caps_path = gen_ps5_ini.DEFAULT_CAPS_PATH
        if not caps_path.is_file():
            raise FileNotFoundError(f"Missing verified PS5 Vulkan caps JSON: {caps_path}")
        caps_data = json.loads(caps_path.read_text(encoding="utf-8"))
        ini_text = gen_ps5_ini.generate_ps5_ini(
            caps=caps_data,
            res="2560x1440",
            hz=60,
            frame_gen="fsr3",
            storage_root=storage_root,
        )
        write_if_changed(out_dir / INI_NAME, ini_text)
        print(f"[ps5] Bundled {out_dir / INI_NAME} from {caps_path.name} (storage={storage_root})")

    return eboot_bin


def build_port(
    game_dir: Path,
    mode: str = "headless",
    out_dir: Path | None = None,
    jobs: int | None = None,
    force_lift: bool = False,
    skip_romfs_index: bool = False,
    pack_romfs: bool | None = None,
    include_dlc: bool = False,
    storage_root: str = "/data",
) -> Path:
    t0 = time.monotonic()
    if mode not in ("headless", "vulkan"):
        raise ValueError(f"Unsupported mode: {mode}")

    resolved_game = game_dir.resolve()
    if not resolved_game.is_dir():
        raise SystemExit(f"Game directory does not exist: {resolved_game}")

    exefs_dir, _, _, _ = discover_game_paths(resolved_game)

    kit_json_path = KIT_DIR / "kit.json"
    if not kit_json_path.is_file():
        raise FileNotFoundError(f"Missing PS5 SDK kit.json: {kit_json_path}")
    kit_data = json.loads(kit_json_path.read_text(encoding="utf-8"))
    place = lambda s: s.replace("{kit}", str(KIT_DIR))
    target_flags = [place(f) for f in kit_data["target_flags"]]

    ninja_bin = shutil.which("ninja")
    if not ninja_bin:
        raise FileNotFoundError("ninja not found on PATH")

    job_count = jobs if jobs and jobs > 0 else default_jobs()
    work_root = _writable_work_root(out_dir=out_dir)
    build_dir = work_root / "build" / PORT_SLUG
    gen_dir = build_dir / "gen"
    resolved_out = (
        out_dir.expanduser().resolve()
        if out_dir is not None
        else work_root / "out" / (f"{TITLE_ID}-headless" if mode == "headless" else TITLE_ID)
    )

    expected_candidates = sorted((UPSTREAM_TOOLS / "data").glob("expected-*.json")) if (UPSTREAM_TOOLS / "data").is_dir() else []
    patches_candidates = sorted(UPSTREAM_RECOMP.glob("patches-*.txt")) if UPSTREAM_RECOMP.is_dir() else []

    expected_data, exefs_hashes = validate_exefs(exefs_dir, expected_candidates[0] if expected_candidates else None)
    print(f"[exefs] Validated {len(exefs_hashes)} files in {exefs_dir}")

    run_lift(
        exefs_dir,
        gen_dir,
        DEFAULT_MODULES,
        jobs=job_count,
        patches_txt=patches_candidates[0] if patches_candidates else None,
        force=force_lift,
    )

    idx_bin = build_dir / "romfs-index.bin"
    cfg_h = build_dir / "romfs_config.h"
    meta_json = build_dir / "romfs_meta.json"
    if skip_romfs_index:
        if idx_bin.is_file() and cfg_h.is_file():
            print(f"[romfs] --skip-romfs-index: reusing existing {idx_bin}")
        else:
            romfs_index.write_placeholder(build_dir)
            print("[romfs] --skip-romfs-index: wrote placeholder romfs_config.h")
    else:
        cached_ok = False
        if not force_lift and idx_bin.is_file() and cfg_h.is_file() and meta_json.is_file():
            try:
                prev = json.loads(meta_json.read_text(encoding="utf-8"))
                cached_ok = prev.get("game_dir") == str(resolved_game)
            except (OSError, ValueError):
                cached_ok = False
        if cached_ok:
            print(f"[romfs] Reusing cached {idx_bin}")
        else:
            build_merged_romfs_index(resolved_game, build_dir)

    should_pack_romfs = (mode == "vulkan") if pack_romfs is None else bool(pack_romfs)
    if should_pack_romfs and not skip_romfs_index:
        stage_packed_game_files(resolved_game, resolved_out, build_dir, include_dlc=include_dlc)

    layout = read_layout(gen_dir)
    mods = {m: chunk_files(gen_dir, m) for m in DEFAULT_MODULES}
    modules_c = build_dir / "modules.c"
    write_if_changed(
        modules_c,
        generate_modules_c(
            layout=layout,
            linked=list(DEFAULT_MODULES),
            hashes=exefs_hashes,
            paths=ps5_paths_for_storage(storage_root),
            target=PORT_SLUG,
            expected=expected_data,
        ),
    )

    build_root = work_root / "build"
    runtime_lib = build_runtime_ps5.build_runtime(
        mode=mode,
        jobs=job_count,
        force=False,
        gen_dir=gen_dir,
        romfs_config=cfg_h,
        build_root=build_root,
    )

    staged_headers_dir = build_runtime_ps5.ensure_staged_headers(build_root / "ps5-headers")
    ninja_text, obj_paths = build_ninja_for_chunks(
        gen_dir=gen_dir,
        out_dir=build_dir,
        mods=mods,
        modules_c=modules_c,
        pool_depth=job_count,
        target_flags=target_flags,
        staged_headers_dir=staged_headers_dir,
    )
    ninja_file = build_dir / "build.ninja"
    write_if_changed(ninja_file, ninja_text)

    total_chunks = sum(len(v) for v in mods.values())
    print(f"[compile] Building {total_chunks} lifted C units + modules.c with ninja -j {job_count}...")
    t_cc = time.monotonic()
    res = subprocess.run([ninja_bin, "-f", str(ninja_file), "-j", str(job_count)], cwd=work_root, check=False)
    if res.returncode != 0:
        raise SystemExit(f"ninja compile failed (rc={res.returncode})")
    print(f"[compile] Finished {len(obj_paths)} objects in {time.monotonic() - t_cc:.1f}s")

    eboot_bin = link_and_package(
        build_dir=build_dir,
        out_dir=resolved_out,
        mode=mode,
        runtime_lib=runtime_lib,
        obj_paths=obj_paths,
        kit_data=kit_data,
        storage_root=storage_root,
    )
    eboot_size = eboot_bin.stat().st_size
    eboot_sha = file_sha256(eboot_bin)
    print(
        f"[ok] Built signed PS5 FSELF ({APP_TITLE}): {eboot_bin} ({eboot_size:,} bytes, "
        f"{eboot_size / (1024 * 1024):.2f} MiB, sha256={eboot_sha}) in {time.monotonic() - t0:.1f}s"
    )
    return eboot_bin


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=f"Lift, cross-compile, and sign {APP_TITLE} for PS5.")
    parser.add_argument("--game-dir", type=Path, default=None, help=f"External game directory (or {ENV_PREFIX}_GAME_DIR).")
    parser.add_argument("--mode", choices=("headless", "vulkan"), default="headless", help="Runtime backend mode.")
    parser.add_argument("--out-dir", type=Path, default=None, help=f"Output package directory (default: out/{TITLE_ID}).")
    parser.add_argument("--jobs", type=int, default=None, help="Parallel lift/compile jobs.")
    parser.add_argument("--force-lift", action="store_true", help="Force re-running recomp/gen.py and RomFS scan.")
    parser.add_argument("--skip-romfs-index", action="store_true", help="Skip RomFS scan and reuse/emit placeholder.")
    parser.add_argument("--pack-romfs", action=argparse.BooleanOptionalAction, default=None, help="Pack merged RomFS + ExeFS.")
    parser.add_argument("--include-dlc", action="store_true", help="Pack optional DLC into aoc-0/romfs.bin.")
    parser.add_argument("--storage", choices=SUPPORTED_STORAGE_ROOTS, default="/data", help="PS5 storage root.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    game_val = args.game_dir or (Path(env_get("GAME_DIR")) if env_get("GAME_DIR") else None)
    if game_val is None:
        raise SystemExit(f"Pass --game-dir <path> or set {ENV_PREFIX}_GAME_DIR environment variable.")
    build_port(
        game_dir=game_val,
        mode=args.mode,
        out_dir=args.out_dir,
        jobs=args.jobs,
        force_lift=args.force_lift,
        skip_romfs_index=args.skip_romfs_index,
        pack_romfs=args.pack_romfs,
        include_dlc=args.include_dlc,
        storage_root=args.storage,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
