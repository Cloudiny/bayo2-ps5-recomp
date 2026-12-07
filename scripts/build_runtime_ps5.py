#!/usr/bin/env python3
# ps5-switch-recomp-template — Parameterized PS5 runtime archive cross-compiler.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cross-compile the PS5 runtime static archive (headless & Vulkan + FSR 3.1 FrameGen)."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder import (  # noqa: E402
    APP_NAME,
    APP_TITLE,
    DATA_SLUG,
    ENV_PREFIX,
    INI_NAME,
    PORT_SLUG,
    RUNTIME_LIB_NAME,
    TITLE_ID,
    UPSTREAM_REPO_NAME,
    env_get,
)

SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import setup_ps5_headers  # noqa: E402

_ENV_UPSTREAM = env_get("UPSTREAM_SRC")
_ENV_SDK = env_get("PS5_SDK_SRC")
UPSTREAM_RUNTIME = (
    Path(_ENV_UPSTREAM).expanduser().resolve() / "runtime"
    if _ENV_UPSTREAM
    else PROJECT_ROOT.parent / UPSTREAM_REPO_NAME / "runtime"
)
PS5_DIR = PROJECT_ROOT / "ps5"
PS5_INCLUDE_DIR = PS5_DIR / "include"
SDK_DIR = (
    Path(_ENV_SDK).expanduser().resolve()
    if _ENV_SDK
    else PROJECT_ROOT / "third_party" / "ps5-sdk"
)
KIT_DIR = SDK_DIR / "kit"
TOOLS_DIR = SDK_DIR / "tools" / "bin"
STAGED_HEADERS_DIR = PROJECT_ROOT / "build" / "ps5-headers"

FOREIGN_FILES = frozenset(
    {
        f"{PORT_SLUG}.rc",
        "darwin.c",
        "linux.c",
        "win32.c",
        "prof_win.c",
        "switch2_bluez.c",
        "switch2_win.c",
        "renhdrum_recomp_bridge.c",
    }
)

HEADLESS_SKIP_FILES = frozenset(
    {
        "gfx_window.c",
        "gfx_window_sdl.c",
        "gfx_window_win.c",
    }
)


def port_c_defines() -> list[str]:
    """Return preprocessor -D flags binding C sources to port_config.json."""
    def _c_str(val: str) -> str:
        esc = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{esc}"'

    return [
        f"-DPORT_SLUG={_c_str(PORT_SLUG)}",
        f"-DPORT_TITLE={_c_str(APP_TITLE)}",
        f"-DPORT_TITLE_ID={_c_str(TITLE_ID)}",
        f"-DPORT_DATA_SLUG={_c_str(DATA_SLUG)}",
        f"-DPORT_INI_NAME={_c_str(INI_NAME)}",
        f"-DPORT_ENV_PREFIX={_c_str(ENV_PREFIX)}",
    ]


def write_if_changed(path: Path, text: str) -> bool:
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return True


def resolve_ar() -> Path:
    for candidate in (
        TOOLS_DIR / "llvm-ar",
        shutil.which("llvm-ar"),
        shutil.which("ar"),
    ):
        if candidate:
            p = Path(candidate)
            if p.is_file():
                return p
    raise FileNotFoundError("Could not locate llvm-ar or ar in ps5-sdk/tools/bin or PATH")


def ensure_staged_headers(dest: Path | None = None) -> Path:
    target = dest if dest is not None else STAGED_HEADERS_DIR
    if (target / "vma" / "vk_mem_alloc.h").is_file() and (target / "zstd.h").is_file():
        return target
    return setup_ps5_headers.stage_ps5_headers(target)


def generate_menu_font_header(inc_dir: Path) -> Path | None:
    """Emit standard C byte array header for Roboto-Medium.ttf when present upstream."""
    font_path = UPSTREAM_RUNTIME / "ui" / "fonts" / "Roboto-Medium.ttf"
    if not font_path.is_file():
        return None
    raw = font_path.read_bytes()
    if len(raw) < 10_000:
        raise ValueError(f"Unexpectedly small menu font {font_path}: {len(raw)} bytes")
    out = inc_dir / "port_menu_font_data.h"
    header_tag = f"/* {PORT_SLUG}-ps5 generated font header: Roboto-Medium.ttf ({len(raw)} bytes) */\n"
    if out.is_file():
        try:
            with out.open("r", encoding="ascii") as f:
                if f.readline() == header_tag:
                    return out
        except OSError:
            pass
    lines = [
        header_tag,
        "#pragma once\n",
        f"static const unsigned char roboto_ttf[{len(raw)}] = {{\n",
    ]
    for i in range(0, len(raw), 16):
        chunk = raw[i : i + 16]
        lines.append("    " + ",".join(f"0x{b:02x}" for b in chunk) + ",\n")
    lines.append("};\n")
    write_if_changed(out, "".join(lines))
    return out


def generate_headless_headers(
    inc_dir: Path,
    write_layout: bool = True,
    write_romfs: bool = True,
) -> None:
    romfs_path = inc_dir / "romfs_config.h"
    layout_path = inc_dir / "layout.h"
    if write_romfs:
        romfs_cfg = (
            "// Phase 1 PS5 headless RomFS placeholder; do not edit.\n"
            "#pragma once\n"
            "#define ROMFS_IMAGE_SIZE 0ull\n"
            '#define ROMFS_IMAGE_SHA256 "0000000000000000000000000000000000000000000000000000000000000000"\n'
            '#define ROMFS_INDEX_SHA256 "0000000000000000000000000000000000000000000000000000000000000000"\n'
            "#define ROMFS_FILE_COUNT 0ull\n"
        )
        write_if_changed(romfs_path, romfs_cfg)
    else:
        romfs_path.unlink(missing_ok=True)

    if write_layout:
        layout_h = (
            "// Phase 1 PS5 headless module layout placeholder; do not edit.\n"
            "#pragma once\n"
            "#define MOD_MAIN_BASE 0x7000000000ull\n"
            "#define MOD_MAIN_SIZE 0x100000ull\n"
            "#define MOD_SDK_BASE 0x7000100000ull\n"
            "#define MOD_SDK_SIZE 0x100000ull\n"
            "#define MOD_COUNT 16\n"
            "#define MOD_LIST(X) X(main, MAIN) X(sdk, SDK)\n"
        )
        write_if_changed(layout_path, layout_h)
    else:
        layout_path.unlink(missing_ok=True)


def is_skipped_upstream(src: Path, mode: str) -> tuple[bool, str]:
    name = src.name
    stem = src.stem
    if stem.endswith("_probe") or stem.endswith("_probe_win"):
        return True, "standalone probe"
    if (
        stem.endswith("_win")
        or stem.endswith("_sdl")
        or stem.startswith("imgui_impl_sdl")
        or stem.startswith("imgui_impl_win")
        or name in FOREIGN_FILES
    ):
        return True, "foreign OS/window/transport"
    if mode == "headless":
        if name.startswith("vk_") or name in HEADLESS_SKIP_FILES:
            return True, "vulkan/window excluded in headless mode"
    return False, ""


def stage_ps5_branded_source(src: Path, rel: str, stage_dir: Path) -> Path:
    """Apply clean staged PS5 patches (FrameGen FIFO + swapchain +1) without mutating upstream."""
    if rel == "vk_framegen.c":
        text = src.read_text(encoding="utf-8")
        old_fifo_check = 'else if (strcmp(pmode, "mailbox") && strcmp(pmode, "immediate"))'
        if old_fifo_check in text:
            # PS5 WSI only exposes VK_PRESENT_MODE_FIFO_KHR; allow 2x AMD FSR 3.1 FG over FIFO.
            text = text.replace(
                old_fifo_check,
                'else if (mode != 2 && strcmp(pmode, "mailbox") && strcmp(pmode, "immediate"))',
                1,
            )
            out = stage_dir / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            write_if_changed(out, text)
            return out

    if rel == "vk_present.c":
        text = src.read_text(encoding="utf-8")
        modified = False
        old_count = "uint32_t count = caps.minImageCount + 1;"
        fg_key = f"{ENV_PREFIX}_FRAME_GEN"
        if old_count in text:
            new_count = (
                f'const char *fg_cfg = cfg_value("{fg_key}");\n'
                '    const int fg_on = fg_cfg && *fg_cfg && strcmp(fg_cfg, "off");\n'
                "    uint32_t count = caps.minImageCount + 1 + (fg_on ? 1u : 0u);"
            )
            text = text.replace(old_count, new_count, 1)
            modified = True

        old_live = f'    res_fov_live();\n    const char *e = cfg_value("{ENV_PREFIX}_VK_PRESENT");'
        if old_live in text:
            new_live = (
                "    res_fov_live();\n"
                "    static int fg_was_on = -1;\n"
                f'    const char *fg_live = cfg_value("{fg_key}");\n'
                '    int fg_now_on = fg_live && *fg_live && strcmp(fg_live, "off") ? 1 : 0;\n'
                "    if (started && fg_was_on != -1 && fg_now_on != fg_was_on) gfx_window_mark_dirty();\n"
                "    fg_was_on = fg_now_on;\n"
                f'    const char *e = cfg_value("{ENV_PREFIX}_VK_PRESENT");'
            )
            text = text.replace(old_live, new_live, 1)
            modified = True
        if modified:
            out = stage_dir / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            write_if_changed(out, text)
            return out

    return src


def _default_build_root() -> Path:
    """Return writable build root honoring WORK_ROOT and avoiding Read-Only SquashFS / $HOME."""
    work_root = env_get("WORK_ROOT")
    if work_root:
        return Path(work_root).expanduser().resolve() / "build"
    if env_get("APPIMAGE_ROOT"):
        cwd = Path.cwd()
        if str(cwd).startswith("/tmp/.mount_") or not os.access(cwd, os.W_OK):
            return Path(f"/tmp/{APP_NAME}-work") / "build"
        root = cwd.parent if cwd.name == "out" and os.access(cwd.parent, os.W_OK) else cwd
        return root / ".work" / "build"
    return PROJECT_ROOT / "build"


def collect_sources(
    mode: str,
    build_root: Path | None = None,
) -> tuple[list[tuple[Path, str]], list[dict[str, str]]]:
    """Return ([(src_path, rel_label)], skipped_records) for *mode*."""
    sources: list[tuple[Path, str]] = []
    skipped: list[dict[str, str]] = []
    resolved_build_root = (build_root if build_root is not None else _default_build_root()).resolve()
    stage_dir = resolved_build_root / mode / "ps5_ui"

    if UPSTREAM_RUNTIME.is_dir():
        patterns = ["*.c", "*.cpp", "platform/*.c"]
        if mode == "vulkan":
            patterns.extend(
                [
                    "ui/*.cpp",
                    "third_party/imgui/*.cpp",
                    "third_party/imgui/backends/*.cpp",
                ]
            )

        upstream_candidates = sorted(
            {p for pat in patterns for p in UPSTREAM_RUNTIME.glob(pat)},
            key=lambda p: p.relative_to(UPSTREAM_RUNTIME).as_posix(),
        )
        for src in upstream_candidates:
            rel = src.relative_to(UPSTREAM_RUNTIME).as_posix()
            skip, reason = is_skipped_upstream(src, mode)
            if skip:
                skipped.append({"path": f"upstream/{rel}", "reason": reason})
                continue
            effective_src = stage_ps5_branded_source(src, rel, stage_dir) if mode == "vulkan" else src
            sources.append((effective_src, f"upstream/{rel}"))
    elif mode != "standalone":
        raise FileNotFoundError(
            f"Missing upstream runtime directory: {UPSTREAM_RUNTIME}. "
            f"Clone {UPSTREAM_REPO_NAME} beside this repo or set {ENV_PREFIX}_UPSTREAM_SRC."
        )

    ps5_sources = [
        PS5_DIR / "port_platform_ps5.c",
        PS5_DIR / "port_mem_ps5.c",
        PS5_DIR / "port_display_ps5.c",
        PS5_DIR / "port_input_ps5.c",
        PS5_DIR / "port_audio_ps5.c",
    ]
    if mode == "vulkan":
        ps5_sources.extend(
            [
                PS5_DIR / "port_vk_dispatch.c",
                PS5_DIR / "port_video_ps5.c",
                PS5_DIR / "port_sdl_shim.c",
                PS5_DIR / "port_fg_bridge.c",
            ]
        )
    ps5_sources.append(PS5_DIR / "port_headless_stubs.c")

    for src in ps5_sources:
        if not src.is_file():
            raise FileNotFoundError(f"Missing PS5 runtime source: {src}")
        sources.append((src, f"ps5/{src.name}"))

    return sources, skipped


def parse_depfile(dep_path: Path) -> list[Path]:
    if not dep_path.is_file():
        return []
    raw = dep_path.read_text(encoding="utf-8", errors="replace").replace("\\\n", " ")
    if ":" not in raw:
        return []
    _, deps_part = raw.split(":", 1)
    return [Path(token) for token in shlex.split(deps_part)]


def needs_rebuild(src: Path, obj: Path, dep: Path, cmd_sig: str, sig_path: Path) -> bool:
    if not obj.is_file() or not sig_path.is_file():
        return True
    if sig_path.read_text(encoding="utf-8") != cmd_sig:
        return True
    obj_mtime = obj.stat().st_mtime
    if src.stat().st_mtime > obj_mtime:
        return True
    deps = parse_depfile(dep)
    if not deps:
        return True
    for d in deps:
        if not d.is_file() or d.stat().st_mtime > obj_mtime:
            return True
    return False


def build_runtime(
    mode: str,
    jobs: int,
    force: bool = False,
    gen_dir: Path | None = None,
    romfs_config: Path | None = None,
    build_root: Path | None = None,
) -> Path:
    if mode not in ("headless", "vulkan"):
        raise ValueError(f"Unsupported runtime build mode: {mode!r}")

    t0 = time.monotonic()
    clang = TOOLS_DIR / "clang"
    if not clang.is_file():
        raise FileNotFoundError(f"Missing PS5 SDK clang: {clang}")
    kit_json_path = KIT_DIR / "kit.json"
    if not kit_json_path.is_file():
        raise FileNotFoundError(f"Missing PS5 SDK kit.json: {kit_json_path}")

    resolved_gen_dir: Path | None = None
    if gen_dir is not None:
        resolved_gen_dir = gen_dir.resolve()
        if not (resolved_gen_dir / "layout.h").is_file():
            raise FileNotFoundError(f"Missing layout.h in --gen-dir: {resolved_gen_dir}")

    resolved_romfs_dir: Path | None = None
    if romfs_config is not None:
        p = romfs_config.resolve()
        if p.is_dir():
            if not (p / "romfs_config.h").is_file():
                raise FileNotFoundError(f"Missing romfs_config.h in --romfs-config dir: {p}")
            resolved_romfs_dir = p
        elif p.is_file():
            resolved_romfs_dir = p.parent
        else:
            raise FileNotFoundError(f"Missing --romfs-config path: {p}")

    resolved_build_root = (build_root if build_root is not None else _default_build_root()).resolve()
    ar = resolve_ar()
    staged_headers = ensure_staged_headers(resolved_build_root / "ps5-headers")

    mode_dir = resolved_build_root / mode
    inc_dir = mode_dir / "include"
    obj_dir = mode_dir / "obj"
    headless_name = (
        RUNTIME_LIB_NAME.replace("_ps5.a", "_headless_ps5.a")
        if RUNTIME_LIB_NAME.endswith("_ps5.a")
        else f"lib{PORT_SLUG}rt_headless_ps5.a"
    )
    archive_path = resolved_build_root / (RUNTIME_LIB_NAME if mode == "vulkan" else headless_name)
    manifest_path = mode_dir / "runtime_manifest.json"

    obj_dir.mkdir(parents=True, exist_ok=True)
    generate_headless_headers(
        inc_dir,
        write_layout=(resolved_gen_dir is None),
        write_romfs=(resolved_romfs_dir is None),
    )
    if mode == "vulkan":
        generate_menu_font_header(inc_dir)

    kit_data = json.loads(kit_json_path.read_text(encoding="utf-8"))
    place = lambda s: s.replace("{kit}", str(KIT_DIR))
    target_flags = [place(f) for f in kit_data["target_flags"]]

    extra_inc_flags: list[str] = []
    if resolved_gen_dir is not None:
        extra_inc_flags.append(f"-I{resolved_gen_dir}")
    if resolved_romfs_dir is not None and resolved_romfs_dir != resolved_gen_dir:
        extra_inc_flags.append(f"-I{resolved_romfs_dir}")

    common_flags = [
        *target_flags,
        *port_c_defines(),
        "-march=znver2",
        "-ffp-contract=off",
        "-O2",
        "-ffunction-sections",
        "-fdata-sections",
        "-fno-strict-aliasing",
        "-DPORT_PS5=1",
        *(
            [
                "-DPORT_PS5_VULKAN=1",
                # Avoid symbol collision with Mesa RADV's internal vk_sync_finish() in libvulkan_radeon.ps5.a
                f"-Dvk_sync_finish={PORT_SLUG}_vk_sync_finish",
                # Disable ImGui POSIX fork()/execvp() shell opener (unavailable on PS5)
                "-DIMGUI_DISABLE_DEFAULT_SHELL_FUNCTIONS=1",
            ]
            if mode == "vulkan"
            else []
        ),
        "-isystem",
        str(staged_headers),
        "-isystem",
        str(staged_headers / "vma"),
        f"-I{PS5_DIR}",
        f"-I{PS5_INCLUDE_DIR}",
        f"-I{UPSTREAM_RUNTIME}",
        f"-I{UPSTREAM_RUNTIME / 'ui'}",
        *(
            [f"-I{UPSTREAM_RUNTIME / 'third_party' / 'imgui'}"]
            if mode == "vulkan"
            else []
        ),
        *extra_inc_flags,
        f"-I{inc_dir}",
    ]
    cpp_extra_flags = [
        "-std=c++20",
        f"-I{UPSTREAM_RUNTIME / 'third_party' / 'eglantine'}",
        "-fno-exceptions",
    ]

    sources, skipped = collect_sources(mode, build_root=resolved_build_root)
    tasks: list[tuple[Path, str, Path, Path, Path, list[str], str]] = []
    for src, label in sources:
        rel_no_ext = label.replace("/", "__")
        obj = obj_dir / f"{rel_no_ext}.o"
        dep = obj_dir / f"{rel_no_ext}.d"
        sig = obj_dir / f"{rel_no_ext}.sig"
        flags = list(common_flags)
        if src.suffix == ".cpp":
            flags.extend(cpp_extra_flags)
        cmd = [str(clang), *flags, "-MD", "-MF", str(dep), "-c", str(src), "-o", str(obj)]
        cmd_sig = "\n".join(cmd)
        tasks.append((src, label, obj, dep, sig, cmd, cmd_sig))

    expected_artifacts = {p for _, _, obj, dep, sig, _, _ in tasks for p in (obj, dep, sig)}
    for stale in obj_dir.iterdir():
        if stale.is_file() and stale.suffix in (".o", ".d", ".sig") and stale not in expected_artifacts:
            stale.unlink(missing_ok=True)

    rebuilt = 0
    failures: list[dict[str, str]] = []

    def compile_one(item: tuple[Path, str, Path, Path, Path, list[str], str]) -> tuple[str, bool, str | None]:
        src, label, obj, dep, sig, cmd, cmd_sig = item
        if not force and not needs_rebuild(src, obj, dep, cmd_sig, sig):
            return label, False, None
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            err = f"{res.stdout}\n{res.stderr}".strip()
            return label, True, err
        sig.write_text(cmd_sig, encoding="utf-8")
        return label, True, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        for label, did_compile, err in pool.map(compile_one, tasks):
            if err is not None:
                failures.append({"file": label, "error": err})
                print(f"[FAIL] {label}:\n{err}", file=sys.stderr)
            elif did_compile:
                rebuilt += 1

    try:
        archive_label = str(archive_path.relative_to(PROJECT_ROOT))
    except ValueError:
        archive_label = str(archive_path)
    compiled_labels = [label for _, label, *_ in tasks]
    manifest = {
        "mode": mode,
        "archive": archive_label,
        "compiled": compiled_labels,
        "compiled_count": len(compiled_labels),
        "rebuilt_count": rebuilt,
        "skipped": skipped,
        "skipped_count": len(skipped),
        "failed": failures,
        "failed_count": len(failures),
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    if failures:
        raise SystemExit(f"Compilation failed for {len(failures)} file(s); see {manifest_path}")

    obj_paths = [str(obj) for _, _, obj, *_ in tasks]
    archive_path.unlink(missing_ok=True)
    ar_res = subprocess.run(
        [str(ar), "rcs", str(archive_path), *obj_paths],
        capture_output=True,
        text=True,
        check=False,
    )
    if ar_res.returncode != 0:
        raise SystemExit(f"{ar} failed (rc={ar_res.returncode}):\n{ar_res.stderr}")

    dt = time.monotonic() - t0
    size_mib = archive_path.stat().st_size / (1024 * 1024)
    print(
        f"[ok] {mode}: {len(tasks)} TUs ({rebuilt} compiled, {len(tasks) - rebuilt} cached), "
        f"{archive_label} ({size_mib:.2f} MiB) in {dt:.2f}s"
    )
    return archive_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=f"Cross-compile PS5 {UPSTREAM_REPO_NAME} runtime archive.")
    parser.add_argument(
        "--mode",
        choices=("headless", "vulkan"),
        default="headless",
        help="Runtime build mode (default: headless).",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=max(1, os.cpu_count() or 4),
        help="Parallel compile jobs (default: CPU count).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force recompiling all translation units.",
    )
    parser.add_argument(
        "--gen-dir",
        type=Path,
        default=None,
        help="Optional generated C directory containing real layout.h (and patches.h).",
    )
    parser.add_argument(
        "--romfs-config",
        type=Path,
        default=None,
        help="Optional path to real romfs_config.h (or directory containing it).",
    )
    parser.add_argument(
        "--build-root",
        type=Path,
        default=None,
        help="Optional writable build root directory.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    build_runtime(
        args.mode,
        jobs=args.jobs,
        force=args.force,
        gen_dir=args.gen_dir,
        romfs_config=args.romfs_config,
        build_root=args.build_root,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
