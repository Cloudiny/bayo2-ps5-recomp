#!/usr/bin/env python3
# bayo2-ps5-recomp — Non-mutating Bayo2 (v1.2) -> PS5 static FSELF / .ffpkg build orchestrator.
# SPDX-License-Identifier: GPL-3.0-or-later
"""End-to-end PS5 static build orchestrator for Bayo2 v1.2 (PPSA99205)."""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import gc
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, TypeVar

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

UPSTREAM_ROOT = PROJECT_ROOT / "third_party" / "upstream"
DEFAULT_PS5_SDK = PROJECT_ROOT / "third_party" / "ps5-sdk"
TITLE_ID = "PPSA99205"
DATA_SLUG = "bayo2-ps5"
INI_NAME = "bayo2.ini"
FLEXIBLE_MEMORY_BYTES = 1073741824  # 1 GiB

SUPPORTED_STORAGE_ROOTS: tuple[str, ...] = ("/data", "/mnt/ext0", "/mnt/ext1", "/mnt/usb0")
SUPPORTED_VA_MODES: tuple[str, ...] = ("primary", "w3")

T = TypeVar("T")


def read_mem_available_mib(meminfo_path: Path = Path("/proc/meminfo")) -> int | None:
    """Return live MemAvailable in MiB from /proc/meminfo, or None if unavailable."""
    try:
        for line in meminfo_path.read_text(encoding="ascii", errors="ignore").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1]) // 1024
    except (OSError, ValueError):
        return None
    return None


def default_jobs(
    *,
    budget_mib: int = 768,
    reserve_mib: int = 1024,
    max_jobs: int = 24,
    meminfo_path: Path = Path("/proc/meminfo"),
) -> int:
    """Compute parallel clang worker count from live MemAvailable after codegen exits (Rule 12c)."""
    cpu_cap = max(1, min(max_jobs, os.cpu_count() or 4))
    avail_mib = read_mem_available_mib(meminfo_path)
    if avail_mib is None:
        return cpu_cap
    usable_mib = max(0, avail_mib - max(0, reserve_mib))
    mem_cap = max(1, usable_mib // max(1, budget_mib))
    return max(1, min(cpu_cap, mem_cap))

# Fallback mirror of third_party/upstream/scripts/build_runtime.py HOST_SOURCES
DEFAULT_UPSTREAM_HOST_SOURCES: tuple[str, ...] = (
    "hostrt.c",
    "boot.c",
    "nnsdk.c",
    "libcxx.c",
    "os_threads.c",
    "nvn_stub.c",
    "nvn_gl.c",
    "nvn_vk.c",
    "mx_translate.c",
    "tex_decode.c",
    "nnfs.c",
    "clib.c",
    "nntime.c",
    "nnhid.c",
    "nnpad_sdl.c",
    "gen/sdkdata.c",
    "display.c",
    "nnpl.c",
    "nnfontll.c",
    "nnmovie.c",
    "nnmisc.c",
    "nnaudio.c",
    "nnmovie_mf.c",
    "nniostream.c",
    "nncxxrt.c",
    "nncxxlib.c",
    "nnlibc2.c",
    "gen/sdklift_gen.c",
    "sdklift_rt.c",
    "nnsdk2.c",
    "nnapplet.c",
    "nnalbum.c",
    "nnnet.c",
    "nnfsdir.c",
    "nnunwind.c",
    "nvn_sdk.c",
    "nvn_c4.c",
    "nvn_c5.c",
    "gfx_options.c",
    "hitch.c",
    "r0_removed.c",
    "r2_imports.c",
    "watch.c",
    "gamedll.c",
)

EXCLUDED_LINUX_OR_DLL_SOURCES: frozenset[str] = frozenset(
    {
        "win32_compat.c",
        "waveout_sdl.c",
        "nnpad_sdl.c",
        "vk_glslang_shim.c",
        "gamedll.c",
    }
)

PS5_REQUIRED_C_SOURCES: tuple[str, ...] = (
    "ps5/win32_compat_ps5.c",
    "ps5/waveout_ps5.c",
    "ps5/nnpad_ps5.c",
    "ps5/vk_wsi_ps5.c",
    "ps5/sdl_wsi_shim_ps5.c",
    "ps5/port_vk_dispatch.c",
    "ps5/vk_glslang_ps5.c",
    "ps5/port_fast_mem_ps5.c",
    "ps5/port_clock_wrap_ps5.c",
    "ps5/port_heap_guard_ps5.c",
)

PS5_LOWLEVEL_WRAP_FLAGS: tuple[str, ...] = (
    "--wrap=clock_gettime",
    "--wrap=linear_context_with_opts",
    "--wrap=ps5_heap_malloc",
    "--wrap=ps5_heap_calloc",
    "--wrap=ps5_heap_memalign",
    "--wrap=ps5_heap_realloc",
    "--wrap=ps5_heap_free",
    "--wrap=ps5_heap_usable_size",
    "--wrap=ps5_heap_owns",
)

PS5_OPTIONAL_HUD_CPP_SOURCES: tuple[str, ...] = (
    "ps5/hud_menu_ps5.cpp",
    "ps5/panel_blend_ps5.cpp",
    "ps5/overlay_present_ps5.cpp",
    "ps5/framegen_ps5.cpp",
)

W3_HOSTRT_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("GUEST_BASE", "0x2400000000ULL"),
    ("IMPORT_BASE", "0x2C00000000ULL"),
    ("HOSTFN_BASE", "0x2E00000000ULL"),
)

_MALLOC_WRAPPER_TEXT = """\
/* Staged PS5 malloc.h wrapper so upstream #include <windows.h> -> <malloc.h>
 * never hits PS5 FreeBSD <malloc.h> (#if __STDC__ #error). */
#ifndef BAYO2_PS5_MALLOC_WRAPPER_H
#define BAYO2_PS5_MALLOC_WRAPPER_H
#include <stdlib.h>
#include <malloc_np.h>
#endif
"""


def _write_if_changed(path: Path, text: str) -> bool:
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == text:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return True


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def resolve_ps5_sdk(cli_sdk: Path | None = None) -> Path:
    """Locate the ps5-kit toolchain & SDK directory."""
    candidates = [
        cli_sdk,
        Path(os.environ["BAYO2_PS5_SDK_SRC"]) if os.environ.get("BAYO2_PS5_SDK_SRC") else None,
        Path(os.environ["PS5_SDK_SRC"]) if os.environ.get("PS5_SDK_SRC") else None,
        DEFAULT_PS5_SDK,
        Path.home() / "ps5-kit",
    ]
    for cand in candidates:
        if cand and (cand / "tools" / "bin" / "clang").exists() and (cand / "kit" / "kit.json").is_file():
            return cand.resolve()
    raise FileNotFoundError(
        "PS5 Homebrew SDK (ps5-kit) not found. Configure third_party/ps5-sdk, --sdk-dir, or BAYO2_PS5_SDK_SRC."
    )


def stage_ps5_includes(
    work_root: Path | str,
    va_mode: str = "primary",
    *,
    upstream_root: Path | None = None,
) -> Path:
    """Stage isolated Vulkan symlinks, malloc.h wrapper, and optional W3 hostrt.h override.

    Never exposes host /usr/include directly to x86_64-sie-ps5 and never mutates
    third_party/upstream/.
    """
    if va_mode not in SUPPORTED_VA_MODES:
        raise ValueError(f"Unsupported va_mode {va_mode!r}; expected one of {SUPPORTED_VA_MODES}")

    inc_root = Path(work_root) / "ps5_stage_inc"
    inc_root.mkdir(parents=True, exist_ok=True)

    vk_bases = (
        PROJECT_ROOT / "third_party" / "vulkan-headers" / "include",
        Path("/usr/local/include"),
        Path("/usr/include"),
    )
    for name in ("vulkan", "vk_video"):
        sys_dir = next(
            (
                base / name
                for base in vk_bases
                if (base / name).is_dir()
            ),
            None,
        )
        dst_dir = inc_root / name
        if sys_dir is not None:
            if dst_dir.is_symlink():
                if dst_dir.resolve() == sys_dir.resolve():
                    continue
                dst_dir.unlink()
            elif dst_dir.exists():
                _remove_path(dst_dir)
            dst_dir.symlink_to(sys_dir, target_is_directory=True)

    _write_if_changed(inc_root / "malloc.h", _MALLOC_WRAPPER_TEXT)

    up_root = Path(upstream_root) if upstream_root is not None else UPSTREAM_ROOT
    staged_hostrt = inc_root / "hostrt.h"
    if va_mode == "w3":
        src_hostrt = up_root / "runtime" / "hostrt.h"
        raw = src_hostrt.read_text(encoding="utf-8")
        patched = raw
        for macro, value in W3_HOSTRT_OVERRIDES:
            pattern = re.compile(rf"^(#define\s+{re.escape(macro)}\s+)\S+", re.MULTILINE)
            patched, count = pattern.subn(rf"\g<1>{value}", patched, count=1)
            if count != 1:
                raise RuntimeError(f"Expected #define {macro} in {src_hostrt}")
        _write_if_changed(staged_hostrt, patched)
    else:
        if staged_hostrt.exists() or staged_hostrt.is_symlink():
            _remove_path(staged_hostrt)

    return inc_root


def build_ps5_cc_args(
    sdk_dir: Path | str,
    stage_inc: Path | str,
    *,
    tu_kind: str = "runtime",
    src_path: Path | str | None = None,
    project_root: Path | str = PROJECT_ROOT,
    upstream_root: Path | str = UPSTREAM_ROOT,
    gen_dir: Path | str | None = None,
    opt: str | None = None,
    va_mode: str = "primary",
) -> list[str]:
    """Build x86_64-sie-ps5 clang invocation args for lifted C, runtime C, PS5 C, or C++20 HUD TUs."""
    if va_mode not in SUPPORTED_VA_MODES:
        raise ValueError(f"Unsupported va_mode {va_mode!r}; expected one of {SUPPORTED_VA_MODES}")

    sdk_root = Path(sdk_dir)
    proj_root = Path(project_root)
    up_root = Path(upstream_root)
    stage_path = Path(stage_inc)

    resolved_kind = tu_kind
    if src_path is not None and tu_kind == "runtime":
        src_p = Path(src_path)
        if src_p.suffix in (".cpp", ".cc", ".cxx"):
            resolved_kind = "hud_cpp"
        elif src_p.parent.name == "ps5":
            resolved_kind = "ps5_c"
        elif gen_dir is not None and Path(gen_dir) in src_p.parents:
            resolved_kind = "lifted"

    if resolved_kind not in ("lifted", "runtime", "ps5_c", "hud_cpp"):
        raise ValueError(f"Unsupported tu_kind {resolved_kind!r}")

    opt_flag = opt if opt is not None else "-O2"
    compat_hdr = proj_root / "ps5" / "bayo2_ps5_compat.h"

    args: list[str] = [
        str(sdk_root / "tools" / "bin" / "clang"),
        "-target",
        "x86_64-sie-ps5",
        "-march=znver2",
        "-ffp-contract=off",
        "-fvisibility-nodllstorageclass=default",
        "-fno-stack-protector",
        "-fno-plt",
        "-fdenormal-fp-math=ieee",
        "-fno-strict-aliasing",
        "-mcx16",
        "-fno-asynchronous-unwind-tables",
        "-fno-unwind-tables",
        "-ffunction-sections",
        "-fdata-sections",
        "-femulated-tls",
        "-isysroot",
        str(sdk_root / "kit" / "sdk"),
        "-I",
        str(stage_path),
    ]

    if resolved_kind == "hud_cpp":
        args.extend(
            [
                "-x",
                "c++",
                "-std=c++20",
                "-fno-exceptions",
                "-fno-rtti",
                "-isystem",
                str(sdk_root / "kit" / "sdk" / "target" / "include" / "c++" / "v1"),
            ]
        )

    args.extend(
        [
            "-isystem",
            str(sdk_root / "kit" / "sdk" / "target" / "include"),
            "-I",
            str(proj_root / "ps5"),
            "-I",
            str(proj_root / "ps5" / "include"),
            "-I",
            str(up_root / "runtime" / "linux"),
            "-I",
            str(up_root / "runtime"),
            "-I",
            str(up_root / "runtime" / "gen"),
        ]
    )

    if gen_dir is not None:
        args.extend(["-I", str(gen_dir)])

    args.extend(
        [
            "-D__PROSPERO__",
            "-DPORT_PS5=1",
            "-D_GNU_SOURCE",
            '-DPORT_SLUG="bayo2"',
            '-DPORT_TITLE="Bayo2"',
            f'-DPORT_TITLE_ID="{TITLE_ID}"',
            f'-DPORT_DATA_SLUG="{DATA_SLUG}"',
            f'-DPORT_INI_NAME="{INI_NAME}"',
            '-DPORT_ENV_PREFIX="BAYO2"',
            "-DNDEBUG",
        ]
    )

    if va_mode == "w3":
        args.append("-DBAYO2_PS5_VA_W3=1")

    args.extend(["-include", str(compat_hdr), opt_flag])

    if resolved_kind == "lifted":
        args.extend(["-w", "-Dinline=inline __attribute__((always_inline))"])
    elif resolved_kind == "runtime":
        args.extend(["-w", "-fdeclspec"])
        if src_path is not None and Path(src_path).name == "boot.c":
            args.append("-Dmain=bayo2_upstream_main")
        elif src_path is not None and Path(src_path).name == "hostrt.c":
            args.append("-Daudit_startup=bayo2_ps5_audit_startup_unused")
    elif resolved_kind == "ps5_c":
        args.extend(["-Wall", "-Werror=implicit-function-declaration"])
        if src_path is not None and Path(src_path).name == "port_fast_mem_ps5.c":
            args.extend(["-fno-builtin-memcmp", "-fno-builtin-bcmp"])
    else:  # hud_cpp
        args.extend(["-Wall", "-fdeclspec"])

    for tok in args:
        if "/usr/include" in tok:
            raise AssertionError(f"Host /usr/include must never appear in PS5 compiler args: {tok}")

    return args


def safe_swap_dir(target_dir: Path | str, fn: Callable[[], T]) -> T:
    """NTFS/exFAT/WSL2-safe directory swap using portable rename() and .prev backup.

    Moves pre-existing *target_dir* aside to ``<target_dir>.prev`` before calling *fn*,
    deletes ``.prev`` on success, and restores ``.prev`` on any exception. Never calls
    ``renameat2(RENAME_EXCHANGE)``.
    """
    target = Path(target_dir)
    backup = target.parent / f"{target.name}.prev"
    if backup.exists() or backup.is_symlink():
        _remove_path(backup)

    moved = False
    if target.exists() or target.is_symlink():
        target.rename(backup)
        moved = True

    try:
        result = fn()
    except BaseException:
        if moved:
            if target.exists() or target.is_symlink():
                _remove_path(target)
            if backup.exists() or backup.is_symlink():
                backup.rename(target)
        raise

    if moved and (backup.exists() or backup.is_symlink()):
        _remove_path(backup)
    return result


def _rsp_quote(arg: Path | str) -> str:
    raw = arg.as_posix() if isinstance(arg, Path) else str(arg)
    if any(ch in raw for ch in (" ", "\t", '"', "\\")):
        escaped = raw.replace("\\", "/").replace('"', '\\"')
        return f'"{escaped}"'
    return raw


def write_link_rsp(objs: Iterable[Path | str], rsp_path: Path | str) -> Path:
    """Write an ld.lld ``@link.rsp`` response file, quoting any path containing spaces."""
    rsp = Path(rsp_path)
    rsp.parent.mkdir(parents=True, exist_ok=True)
    lines = [_rsp_quote(item) for item in objs]
    rsp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return rsp


def sanitized_upstream_env(
    upstream_root: Path | str = UPSTREAM_ROOT,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Prepare a clean subprocess env for upstream scripts.

    Pops ``PYTHONSAFEPATH`` and prepends ``upstream_root`` and ``upstream_root/scripts``
    (plus ``upstream_root/lifter``) to ``PYTHONPATH``.
    """
    env = dict(base_env if base_env is not None else os.environ)
    env.pop("PYTHONSAFEPATH", None)
    up = Path(upstream_root).resolve()
    prepend = [str(up), str(up / "scripts"), str(up / "lifter")]
    existing = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    merged: list[str] = []
    for entry in prepend + existing:
        if entry not in merged:
            merged.append(entry)
    env["PYTHONPATH"] = os.pathsep.join(merged)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _read_upstream_host_sources(upstream_root: Path) -> list[str]:
    build_rt = upstream_root / "scripts" / "build_runtime.py"
    if build_rt.is_file():
        tree = ast.parse(build_rt.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                getattr(t, "id", None) == "HOST_SOURCES" for t in node.targets
            ):
                return [str(x) for x in ast.literal_eval(node.value)]
    return list(DEFAULT_UPSTREAM_HOST_SOURCES)


def collect_ps5_runtime_sources(
    project_root: Path | str = PROJECT_ROOT,
    *,
    upstream_root: Path | str | None = None,
) -> list[Path]:
    """Collect upstream runtime + PS5 replacement C sources and conditional C++20 HUD TUs."""
    proj = Path(project_root)
    up = Path(upstream_root) if upstream_root is not None else (proj / "third_party" / "upstream")
    up_rt = up / "runtime"

    sources: list[Path] = []
    seen: set[Path] = set()

    def add_source(path: Path) -> None:
        if path not in seen:
            seen.add(path)
            sources.append(path)

    for rel in _read_upstream_host_sources(up):
        if Path(rel).name in EXCLUDED_LINUX_OR_DLL_SOURCES:
            continue
        cand = up_rt / rel
        if cand.is_file():
            add_source(cand)

    gl_stubs = up_rt / "linux" / "gl_stubs.c"
    if gl_stubs.is_file():
        add_source(gl_stubs)

    for rel in PS5_REQUIRED_C_SOURCES:
        add_source(proj / rel)

    for rel in PS5_OPTIONAL_HUD_CPP_SOURCES:
        cand = proj / rel
        if cand.is_file():
            add_source(cand)

    return sources


def _locate_exefs_romfs(game_dir: Path) -> tuple[Path | None, Path | None]:
    exefs_dir = next(
        (cand for cand in (game_dir / "exefs", game_dir / "base" / "exefs") if (cand / "main").is_file()),
        None,
    )
    romfs_dir = next(
        (cand for cand in (game_dir / "romfs", game_dir / "base" / "romfs") if cand.is_dir()),
        None,
    )
    return exefs_dir, romfs_dir


def _stage_upstream_workspace(
    src_upstream: Path,
    dst_upstream: Path,
    exefs_dir: Path,
    *,
    stage_inc: Path | None = None,
    va_mode: str = "primary",
) -> None:
    """Create an isolated writable mirror of third_party/upstream inside .work/upstream_work."""
    dst_upstream.mkdir(parents=True, exist_ok=True)
    for child in src_upstream.iterdir():
        name = child.name
        if name in ("targets", "build", "build-linux"):
            continue
        dst_child = dst_upstream / name
        if name in ("lifter", "runtime", "scripts"):
            dst_child.mkdir(parents=True, exist_ok=True)
            for item in child.iterdir():
                if item.name in ("__pycache__", "gen"):
                    continue
                target_item = dst_child / item.name
                if item.is_dir():
                    if not target_item.exists():
                        target_item.symlink_to(item, target_is_directory=True)
                else:
                    if not target_item.exists():
                        if item.suffix == ".py":
                            shutil.copy2(item, target_item)
                        else:
                            target_item.symlink_to(item)
            if name == "runtime":
                gen_dst = dst_child / "gen"
                gen_dst.mkdir(parents=True, exist_ok=True)
                make_gen_src = child / "gen" / "make_gen.py"
                make_gen_dst = gen_dst / "make_gen.py"
                if make_gen_src.is_file() and not make_gen_dst.exists():
                    shutil.copy2(make_gen_src, make_gen_dst)
                if va_mode == "w3" and stage_inc is not None and (stage_inc / "hostrt.h").is_file():
                    w3_dst = dst_child / "hostrt.h"
                    if w3_dst.is_symlink() or w3_dst.exists():
                        _remove_path(w3_dst)
                    shutil.copy2(stage_inc / "hostrt.h", w3_dst)
        else:
            if not dst_child.exists():
                dst_child.symlink_to(child, target_is_directory=child.is_dir())

    staged_exefs = dst_upstream / "targets" / "exefs"
    staged_exefs.mkdir(parents=True, exist_ok=True)
    for item in exefs_dir.iterdir():
        if item.is_file():
            shutil.copy2(item, staged_exefs / item.name)


def run_lifter_pipeline(
    *,
    exefs_dir: Path,
    work_root: Path,
    jobs: int,
    upstream_root: Path = UPSTREAM_ROOT,
    stage_inc: Path | None = None,
    va_mode: str = "primary",
) -> tuple[Path, Path]:
    """Run NSO->ELF, make_gen + sdklift, recomp_eh, and fps_patch inside <work_root>."""
    upstream_work = work_root / "upstream_work"
    gen_eh_dir = work_root / "gen_eh"
    env = sanitized_upstream_env(upstream_work)

    def _prepare_and_lift() -> None:
        upstream_work.mkdir(parents=True, exist_ok=True)
        _stage_upstream_workspace(
            upstream_root,
            upstream_work,
            exefs_dir,
            stage_inc=stage_inc,
            va_mode=va_mode,
        )
        staged_exefs = upstream_work / "targets" / "exefs"
        nso2elf = upstream_work / "tools" / "extract" / "nso2elf.py"
        for mod in ("main", "sdk"):
            subprocess.run(
                [sys.executable, str(nso2elf), str(staged_exefs / mod), str(staged_exefs / f"{mod}.elf")],
                check=True,
                env=env,
            )

        make_gen = upstream_work / "runtime" / "gen" / "make_gen.py"
        subprocess.run([sys.executable, str(make_gen)], cwd=str(upstream_work / "runtime" / "gen"), check=True, env=env)

        sdklift = upstream_work / "lifter" / "sdklift.py"
        subprocess.run([sys.executable, str(sdklift), "gen"], cwd=str(upstream_work / "lifter"), check=True, env=env)

        recomp_eh = upstream_work / "lifter" / "recomp_eh.py"
        subprocess.run(
            [sys.executable, str(recomp_eh), str(gen_eh_dir), str(max(1, jobs))],
            cwd=str(upstream_work / "lifter"),
            check=True,
            env=env,
        )

        fps_patch = upstream_work / "scripts" / "fps_patch.py"
        subprocess.run(
            [sys.executable, str(fps_patch), f"--gen={gen_eh_dir}", "--inplace"],
            cwd=str(upstream_work),
            check=True,
            env=env,
        )

        for fix_name in ("event_fix.py", "prompt_fix.py"):
            fix_script = upstream_work / "scripts" / fix_name
            if fix_script.is_file():
                subprocess.run(
                    [sys.executable, str(fix_script), f"--gen={gen_eh_dir}"],
                    cwd=str(upstream_work),
                    check=True,
                    env=env,
                )

    safe_swap_dir(upstream_work, lambda: safe_swap_dir(gen_eh_dir, _prepare_and_lift))
    return upstream_work, gen_eh_dir


def _emit_static_eh_shim(work_root: Path) -> Path:
    shim = work_root / "ps5_static_eh_bind.c"
    text = """\
#include "runtime.h"
typedef struct { uint64_t lp; void (*fn)(Ctx *, uint64_t); } NroResume;
extern const NroResume resume_table_main[];
extern const int resume_count_main;
void game_eh_bind(void (*catch_call)(Ctx *, void (*)(Ctx *, uint64_t)), const NroResume **table, int *count) {
    (void)catch_call;
    *table = resume_table_main;
    *count = resume_count_main;
}
"""
    _write_if_changed(shim, text)
    return shim


def compile_ps5_objects(
    *,
    sdk_dir: Path,
    work_root: Path,
    stage_inc: Path,
    upstream_work: Path,
    gen_eh_dir: Path,
    jobs: int,
    va_mode: str,
) -> list[Path]:
    """Cross-compile lifted C chunks, upstream runtime C, and PS5 runtime/HUD TUs in parallel."""
    obj_root = work_root / "obj"
    obj_root.mkdir(parents=True, exist_ok=True)

    tasks: list[tuple[Path, Path, list[str]]] = []

    lifted_files = sorted(gen_eh_dir.glob("*.c"))
    lifted_base = build_ps5_cc_args(
        sdk_dir,
        stage_inc,
        tu_kind="lifted",
        upstream_root=upstream_work,
        gen_dir=gen_eh_dir,
        opt="-O2",
        va_mode=va_mode,
    )
    for src in lifted_files:
        obj = obj_root / "gen" / f"{src.stem}.o"
        obj.parent.mkdir(parents=True, exist_ok=True)
        tasks.append((src, obj, lifted_base + ["-c", str(src), "-o", str(obj)]))

    rt_sources = collect_ps5_runtime_sources(PROJECT_ROOT, upstream_root=upstream_work)
    static_shim = _emit_static_eh_shim(work_root)
    rt_sources.append(static_shim)

    for src in rt_sources:
        if src.suffix in (".cpp", ".cc", ".cxx"):
            tu_kind = "hud_cpp"
        elif src.parent == PROJECT_ROOT / "ps5":
            tu_kind = "ps5_c"
        else:
            tu_kind = "runtime"
        cmd_base = build_ps5_cc_args(
            sdk_dir,
            stage_inc,
            tu_kind=tu_kind,
            src_path=src,
            upstream_root=upstream_work,
            gen_dir=gen_eh_dir,
            opt="-O2",
            va_mode=va_mode,
        )
        obj = obj_root / "rt" / f"{src.stem}.o"
        obj.parent.mkdir(parents=True, exist_ok=True)
        tasks.append((src, obj, cmd_base + ["-c", str(src), "-o", str(obj)]))

    total = len(tasks)
    built: list[Path] = [obj for _, obj, _ in tasks]
    # Rule 12c (LPT): schedule largest generated/runtime C/C++ translation units first to avoid
    # a single-core long tail at the end of parallel clang cross-compilation.
    scheduled_tasks = sorted(
        tasks,
        key=lambda item: (-(item[0].stat().st_size if item[0].is_file() else 0), item[0].name),
    )

    def _compile_one(item: tuple[Path, Path, list[str]]) -> tuple[Path, int, str]:
        src, _obj, cmd = item
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return src, res.returncode, (res.stdout + res.stderr)

    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = [pool.submit(_compile_one, item) for item in scheduled_tasks]
        for fut in concurrent.futures.as_completed(futures):
            src, rc, output = fut.result()
            done += 1
            print(f"[detail] {done}/{total} Compiled {src.name}", flush=True)
            if rc != 0:
                raise RuntimeError(f"PS5 compile failed for {src} (rc={rc}):\n{output[-2000:]}")

    return built


def link_and_sign_fself(
    *,
    sdk_dir: Path,
    work_root: Path,
    objs: list[Path],
    out_dir: Path,
) -> Path:
    """Link static PIE ELF via ld.lld @link.rsp, create/sign FSELF, and verify via --inspect."""
    kit = sdk_dir / "kit"
    tools_bin = sdk_dir / "tools" / "bin"
    lld = tools_bin / "ld.lld"
    nm = tools_bin / "llvm-nm"
    native_tool = tools_bin / "ps5-native-tool"
    for tool in (lld, nm, native_tool):
        if not tool.is_file():
            raise FileNotFoundError(f"Missing PS5 SDK tool: {tool}")

    info = json.loads((kit / "kit.json").read_text(encoding="utf-8"))
    lk = info["link"]
    sdk_lib = kit / "sdk" / "target" / "lib"

    def place(s: str) -> str:
        return s.replace("{kit}", str(kit)).replace("{KIT}", str(kit)).replace("{SDK}", str(kit / "sdk"))

    stubs = [str(kit / "lib" / "stubs" / n) for n in ("libSceAgc.so", "libSceAgcDriver.so")]
    elf = work_root / "bayo2-llvm-pie.elf"
    link_map = work_root / "bayo2.map"
    linker_script = PROJECT_ROOT / "ps5" / "ps5-port.ld"

    static_libs = [
        str(kit / "lib" / n)
        for n in ("libavcodec.a", "libdav1d.a", "libavutil.a", "libzstd.a")
        if (kit / "lib" / n).is_file()
    ]
    opus_objs = sorted(str(p) for p in (kit / "obj").glob("opus_*.o"))

    app_syms_map = work_root / "bayo2_app_symbols.map"
    _write_if_changed(app_syms_map, "{\n    local:\n        *;\n};\n")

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
            str(kit / "link" / "native"),
        ]
        + [place(a) for a in lk["flags"]]
        + list(PS5_LOWLEVEL_WRAP_FLAGS)
        + [
            "--version-script",
            str(app_syms_map),
            "--exclude-libs=ALL",
            "--gc-sections",
            "-e",
            "_start",
            f"-Map={link_map}",
            "-o",
            str(elf),
            str(kit / "obj" / "app_crt.o"),
            *[str(o) for o in objs],
            *opus_objs,
            *static_libs,
        ]
        + stubs
        + [place(a) for a in lk["inputs"]]
        + ["--as-needed"]
        + sorted(str(sdk_lib / f) for f in os.listdir(sdk_lib) if f.endswith(".so"))
        + ["--hash-style=gnu"]
    )

    rsp_path = write_link_rsp(link_args, work_root / "link.rsp")
    subprocess.run([str(lld), f"@{rsp_path}"], check=True)

    exported = set((kit / "link" / "exported.txt").read_text(encoding="utf-8").split())

    def undefined(kinds: tuple[str, ...]) -> list[str]:
        res = subprocess.run([str(nm), "-D", "--undefined-only", str(elf)], check=True, capture_output=True, text=True)
        syms: set[str] = set()
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in kinds:
                syms.add(parts[1].split("@")[0])
        return sorted(syms)

    weak_unexported = [s for s in undefined(("w", "v")) if s not in exported]
    if weak_unexported:
        rsp_path = write_link_rsp(link_args + [f"--defsym={s}=0" for s in weak_unexported], rsp_path)
        subprocess.run([str(lld), f"@{rsp_path}"], check=True)

    unresolved = [s for s in undefined(("U",)) if s not in exported]
    if unresolved:
        raise RuntimeError("Unresolved dynamic imports not in PS5 exported.txt:\n  " + "\n  ".join(unresolved[:30]))

    out_dir.mkdir(parents=True, exist_ok=True)
    eboot_elf = work_root / "eboot.elf.new"
    eboot_bin = out_dir / "eboot.bin"
    subprocess.run(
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
            str(kit / "lib" / "stubs" / "libSceAgc.so"),
            "--stub",
            str(kit / "lib" / "stubs" / "libSceAgcDriver.so"),
            "--module-sdk",
            "0x02000009",
            "--companion-sdk",
            "0x08050001",
            "--file-name",
            "eboot.elf",
        ],
        check=True,
    )
    subprocess.run(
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
        check=True,
    )
    inspect_res = subprocess.run(
        [str(native_tool), "self", "--inspect", "--file", str(eboot_bin)],
        check=True,
        capture_output=True,
        text=True,
    )
    inspect_text = f"{inspect_res.stdout}\n{inspect_res.stderr}".strip()
    print(inspect_text)
    if not re.search(r"\bvalid\b", inspect_text, re.IGNORECASE) or re.search(
        r"\binvalid\b", inspect_text, re.IGNORECASE
    ):
        raise RuntimeError(f"Signed FSELF failed inspection:\n{inspect_text}")
    return eboot_bin


def emit_title_metadata_and_configs(
    *,
    sdk_dir: Path,
    out_dir: Path,
    storage_root: str,
) -> None:
    """Emit sce_module/libc.prx, sce_sys/param.json (1 GiB FMEM), bayo2_data_root.txt, and bayo2.ini."""
    from builder import APP_TITLE
    from builder.ftp_deploy import normalize_storage_root
    import gen_ps5_ini

    kit = sdk_dir / "kit"
    sce_mod_out = out_dir / "sce_module"
    sce_sys_out = out_dir / "sce_sys"
    sce_mod_out.mkdir(parents=True, exist_ok=True)
    sce_sys_out.mkdir(parents=True, exist_ok=True)

    libc_prx = kit / "title" / "sce_module" / "libc.prx"
    if libc_prx.is_file():
        shutil.copy2(libc_prx, sce_mod_out / "libc.prx")

    param_tpl = kit / "title" / "sce_sys" / "param.json"
    if param_tpl.is_file():
        param = json.loads(param_tpl.read_text(encoding="utf-8-sig"))
    else:
        param = {
            "ageLevel": {"default": 0},
            "applicationCategoryType": 0,
            "applicationDrmType": "free",
            "attribute": 0,
            "attribute2": 0,
            "contentVersion": "01.000.000",
            "downloadDataSize": 256,
            "gameIntent": {"permittedIntents": [{"intentType": "launchActivity"}]},
            "masterVersion": "01.00",
            "requiredSystemSoftwareVersion": "0x0000000000000000",
            "sdkVersion": "0x0000000000000000",
            "versionFileUri": "",
        }
    param["titleId"] = TITLE_ID
    param["conceptId"] = "99205"
    param["contentId"] = f"UP9000-{TITLE_ID}_00-PS5BAYO20000001"
    param["attribute3"] = 0x140040
    kernel_cfg = param.setdefault("kernel", {})
    kernel_cfg["flexibleMemorySize"] = FLEXIBLE_MEMORY_BYTES
    kernel_cfg["cpuPageTableSize"] = 134217728
    kernel_cfg["gpuPageTableSize"] = 67108864
    param["localizedParameters"] = {
        "defaultLanguage": "en-US",
        "en-US": {"titleName": APP_TITLE},
        "es-MX": {"titleName": APP_TITLE},
        "es-ES": {"titleName": APP_TITLE},
    }
    _write_if_changed(sce_sys_out / "param.json", json.dumps(param, indent=2) + "\n")

    norm_storage = normalize_storage_root(storage_root)
    _write_if_changed(out_dir / "bayo2_data_root.txt", f"{norm_storage}/{DATA_SLUG}\n")

    caps_path = gen_ps5_ini.DEFAULT_CAPS_PATH
    caps_data = json.loads(caps_path.read_text(encoding="utf-8")) if caps_path.is_file() else {}
    ini_text = gen_ps5_ini.generate_ps5_ini(
        caps=caps_data,
        res="2560x1440",
        hz=60,
        frame_gen="off",
        storage_root=norm_storage,
    )
    _write_if_changed(out_dir / INI_NAME, ini_text)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Build Bayo2 PS5 (PPSA99205) static FSELF and .ffpkg.")
    ap.add_argument("--game-dir", type=Path, default=None, help="Decrypted Bayo2 v1.2 dump (exefs/ + romfs/)")
    ap.add_argument("--out-dir", type=Path, default=PROJECT_ROOT / "out" / TITLE_ID, help="Output PS5 title directory")
    ap.add_argument("--sdk-dir", type=Path, default=None, help="Path to ps5-kit SDK directory")
    ap.add_argument("--storage", choices=SUPPORTED_STORAGE_ROOTS, default="/data", help="PS5 writable storage root")
    ap.add_argument("--va-mode", choices=SUPPORTED_VA_MODES, default="primary", help="PS5 VA layout mode")
    ap.add_argument(
        "--jobs",
        "-j",
        type=int,
        default=None,
        help="Parallel compile/lift jobs (default: auto-sized from live MemAvailable post-codegen)",
    )
    ap.add_argument("--skip-shaders", action="store_true", help="Skip offline B2SPACK1 shader prewarm")
    ap.add_argument("--ffpkg", action="store_true", help="Pack UFS2 PPSA99205.ffpkg image via builder/ffpkg.py")
    ap.add_argument("--cover", type=Path, default=None, help="Optional cover image for 4K BC7 artwork")
    ap.add_argument("--logo", type=Path, default=None, help="Optional logo image for 4K BC7 artwork")
    ap.add_argument("--dry-run", action="store_true", help="Print resolved build plan without executing or mutating")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir = args.out_dir.expanduser().resolve()
    work_root = out_dir / ".work"

    if args.dry_run:
        resolved_jobs = args.jobs if args.jobs is not None else default_jobs(budget_mib=768, reserve_mib=1024)
        plan = {
            "title_id": TITLE_ID,
            "game_dir": str(args.game_dir) if args.game_dir else None,
            "out_dir": str(out_dir),
            "work_root": str(work_root),
            "sdk_dir": str(args.sdk_dir) if args.sdk_dir else "auto",
            "storage": args.storage,
            "va_mode": args.va_mode,
            "jobs": resolved_jobs,
            "skip_shaders": bool(args.skip_shaders),
            "ffpkg": bool(args.ffpkg),
            "cover": str(args.cover) if args.cover else None,
            "logo": str(args.logo) if args.logo else None,
            "flexibleMemorySize": FLEXIBLE_MEMORY_BYTES,
            "steps": [
                "1. bayo2_preflight_audit (decrypted v1.2 only)",
                "2. safe_swap_dir + nso2elf + make_gen + sdklift + recomp_eh + fps_patch",
                "3. parallel x86_64-sie-ps5 cross-compile (-O2 lifted, -femulated-tls C++20 HUD)",
                "4. ld.lld @link.rsp -> PIE ELF -> ps5-native-tool link/sign/inspect",
                "5. prepare_bayo2_shaders -> shader-cache.pack (B2SPACK1)" if not args.skip_shaders else "5. [skipped] shaders",
                "6. bayo2_data_root.txt + bayo2.ini + artwork + PPSA99205.ffpkg",
            ],
        }
        print(json.dumps(plan, indent=2))
        return 0

    if args.game_dir is None:
        print("ERROR: --game-dir is required unless --dry-run is specified.", file=sys.stderr)
        return 2

    t0 = time.monotonic()
    sdk_dir = resolve_ps5_sdk(args.sdk_dir)
    game_dir = args.game_dir.expanduser().resolve()

    import bayo2_preflight_audit

    audit = bayo2_preflight_audit.audit_bayo2_dump(game_dir)
    if not audit["ok"]:
        print(f"ERROR: Preflight failed: {audit['message']}", file=sys.stderr)
        return 1

    exefs_dir, romfs_dir = _locate_exefs_romfs(game_dir)
    if exefs_dir is None or romfs_dir is None:
        print(f"ERROR: Could not locate exefs/ and romfs/ under {game_dir}", file=sys.stderr)
        return 2

    work_root.mkdir(parents=True, exist_ok=True)

    # Upfront host-tool preflight BEFORE the long 443-file compile (Issue #3)
    if not args.skip_shaders:
        import prepare_bayo2_shaders

        prepare_bayo2_shaders.compile_prewarm_tool(work_root / "shader-prewarm")
    if args.ffpkg and not shutil.which("dotnet"):
        print(
            "ERROR: --ffpkg requires 'dotnet' (.NET SDK) on PATH; install dotnet-sdk before building.",
            file=sys.stderr,
        )
        return 1

    stage_inc = stage_ps5_includes(work_root, va_mode=args.va_mode)

    lift_jobs = args.jobs if args.jobs is not None else default_jobs(budget_mib=768, reserve_mib=1024)
    upstream_work, gen_eh_dir = run_lifter_pipeline(
        exefs_dir=exefs_dir,
        work_root=work_root,
        jobs=lift_jobs,
        stage_inc=stage_inc,
        va_mode=args.va_mode,
    )
    gc.collect()

    # Rule 12c: compute parallel clang worker count from live MemAvailable AFTER codegen exits.
    compile_jobs = args.jobs if args.jobs is not None else default_jobs(budget_mib=768, reserve_mib=1024)
    avail_mib = read_mem_available_mib()
    if avail_mib is not None:
        print(
            f"[bayo2-ps5] Post-codegen MemAvailable={avail_mib} MiB -> clang jobs={compile_jobs}",
            flush=True,
        )

    objs = compile_ps5_objects(
        sdk_dir=sdk_dir,
        work_root=work_root,
        stage_inc=stage_inc,
        upstream_work=upstream_work,
        gen_eh_dir=gen_eh_dir,
        jobs=compile_jobs,
        va_mode=args.va_mode,
    )

    eboot_bin = link_and_sign_fself(
        sdk_dir=sdk_dir,
        work_root=work_root,
        objs=objs,
        out_dir=out_dir,
    )

    emit_title_metadata_and_configs(
        sdk_dir=sdk_dir,
        out_dir=out_dir,
        storage_root=args.storage,
    )

    shader_cache_dir = out_dir / "shader-cache"
    if not args.skip_shaders:
        import prepare_bayo2_shaders

        prepare_bayo2_shaders.prepare_bayo2_shaders(
            romfs_dir=romfs_dir,
            exefs_dir=exefs_dir,
            out_dir=shader_cache_dir,
            jobs=compile_jobs,
            build_dir=work_root / "shader-prewarm",
        )

    if args.cover is not None or args.logo is not None or args.ffpkg:
        from builder.artwork_task import generate_artwork

        generate_artwork(
            out_dir,
            cover_image=args.cover,
            logo_image=args.logo,
        )

    if args.ffpkg:
        from builder.ffpkg import build_ffpkg

        build_ffpkg(
            out_dir,
            game_dir=game_dir,
            shader_cache_dir=shader_cache_dir if shader_cache_dir.is_dir() else None,
            out_ffpkg=out_dir.parent / f"{TITLE_ID}.ffpkg",
            progress_cb=print,
        )

    print(
        f"[bayo2-ps5] SUCCESS: {eboot_bin} ({eboot_bin.stat().st_size / (1 << 20):.2f} MiB) "
        f"in {time.monotonic() - t0:.1f}s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
