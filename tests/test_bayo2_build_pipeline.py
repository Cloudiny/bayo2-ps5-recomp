# SPDX-License-Identifier: GPL-3.0-or-later
"""TDD unit tests for the non-mutating Bayo2 PS5 static build orchestrator."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_ROOT = REPO_ROOT / "third_party" / "upstream"


def _load_build_module():
    import scripts.build_bayo2_ps5 as mod

    return mod


def test_stage_ps5_includes_primary_symlinks_only_and_malloc_wrapper(tmp_path: Path) -> None:
    mod = _load_build_module()
    inc_root = mod.stage_ps5_includes(tmp_path, va_mode="primary")

    assert inc_root == tmp_path / "ps5_stage_inc"
    assert inc_root.is_dir()

    symlinks = sorted(p.name for p in inc_root.iterdir() if p.is_symlink())
    expected_symlinks = sorted(
        name
        for name in ("vulkan", "vk_video")
        if (Path("/usr/local/include") / name).is_dir() or (Path("/usr/include") / name).is_dir()
    )
    assert symlinks == expected_symlinks
    assert "include" not in {p.name for p in inc_root.iterdir()}

    malloc_h = inc_root / "malloc.h"
    assert malloc_h.is_file()
    assert not malloc_h.is_symlink()
    malloc_text = malloc_h.read_text(encoding="utf-8")
    assert "#include <stdlib.h>" in malloc_text
    assert "#include <malloc_np.h>" in malloc_text
    assert not (inc_root / "hostrt.h").exists()


def test_stage_ps5_includes_w3_relocates_hostrt_without_mutating_upstream(tmp_path: Path) -> None:
    mod = _load_build_module()
    upstream_hostrt = UPSTREAM_ROOT / "runtime" / "hostrt.h"
    before_bytes = upstream_hostrt.read_bytes()
    before_sha = hashlib.sha256(before_bytes).hexdigest()

    inc_root = mod.stage_ps5_includes(tmp_path, va_mode="w3")
    staged_hostrt = inc_root / "hostrt.h"
    assert staged_hostrt.is_file()
    assert not staged_hostrt.is_symlink()

    text = staged_hostrt.read_text(encoding="utf-8")
    assert "#define GUEST_BASE 0x2400000000ULL" in text
    assert "#define IMPORT_BASE 0x2C00000000ULL" in text
    assert "#define HOSTFN_BASE 0x2E00000000ULL" in text

    after_bytes = upstream_hostrt.read_bytes()
    assert hashlib.sha256(after_bytes).hexdigest() == before_sha
    assert b"0x7100000000ULL" in after_bytes

    # Switching back to primary removes stale staged hostrt.h
    mod.stage_ps5_includes(tmp_path, va_mode="primary")
    assert not staged_hostrt.exists()


def test_stage_ps5_includes_rejects_invalid_va_mode(tmp_path: Path) -> None:
    mod = _load_build_module()
    with pytest.raises(ValueError):
        mod.stage_ps5_includes(tmp_path, va_mode="invalid")


def test_build_ps5_cc_args_lifted_never_exposes_usr_include(tmp_path: Path) -> None:
    mod = _load_build_module()
    sdk_dir = REPO_ROOT / "third_party" / "ps5-sdk"
    stage_inc = tmp_path / "ps5_stage_inc"
    stage_inc.mkdir(parents=True, exist_ok=True)
    gen_dir = tmp_path / "gen_eh"
    gen_dir.mkdir(parents=True, exist_ok=True)

    args = mod.build_ps5_cc_args(sdk_dir, stage_inc, tu_kind="lifted", gen_dir=gen_dir)

    joined = " ".join(args)
    assert "/usr/include" not in joined
    for i, tok in enumerate(args):
        if tok in ("-I", "-isystem"):
            assert "/usr/include" not in args[i + 1]

    assert "-target" in args
    assert args[args.index("-target") + 1] == "x86_64-sie-ps5"
    for req in (
        "-mcx16",
        "-fno-strict-aliasing",
        "-fno-asynchronous-unwind-tables",
        "-fno-unwind-tables",
        "-O2",
    ):
        assert req in args

    assert "-include" in args
    compat_arg = args[args.index("-include") + 1]
    assert compat_arg.replace("\\", "/").endswith("ps5/bayo2_ps5_compat.h")


def test_build_ps5_cc_args_cpp20_hud_uses_femulated_tls(tmp_path: Path) -> None:
    mod = _load_build_module()
    sdk_dir = REPO_ROOT / "third_party" / "ps5-sdk"
    stage_inc = tmp_path / "ps5_stage_inc"
    stage_inc.mkdir(parents=True, exist_ok=True)

    args = mod.build_ps5_cc_args(sdk_dir, stage_inc, tu_kind="hud_cpp")

    assert "/usr/include" not in " ".join(args)
    assert "-target" in args
    assert args[args.index("-target") + 1] == "x86_64-sie-ps5"
    assert "-std=c++20" in args
    assert "-femulated-tls" in args
    assert "-mcx16" in args
    assert "-fno-strict-aliasing" in args
    assert "-fno-asynchronous-unwind-tables" in args
    assert "-fno-unwind-tables" in args
    assert "-include" in args
    assert args[args.index("-include") + 1].replace("\\", "/").endswith("ps5/bayo2_ps5_compat.h")


def test_safe_swap_dir_success_replaces_and_deletes_prev(tmp_path: Path) -> None:
    mod = _load_build_module()
    target = tmp_path / "gen_eh"
    target.mkdir()
    (target / "old.c").write_text("old", encoding="utf-8")

    def build_new() -> str:
        target.mkdir(parents=True, exist_ok=True)
        (target / "new.c").write_text("new", encoding="utf-8")
        return "ok"

    res = mod.safe_swap_dir(target, build_new)
    assert res == "ok"
    assert (target / "new.c").read_text(encoding="utf-8") == "new"
    assert not (target / "old.c").exists()
    assert not (tmp_path / "gen_eh.prev").exists()


def test_safe_swap_dir_exception_restores_prev(tmp_path: Path) -> None:
    mod = _load_build_module()
    target = tmp_path / "gen_eh"
    target.mkdir()
    (target / "old.c").write_text("keep_me", encoding="utf-8")

    def fail_midway() -> None:
        target.mkdir(parents=True, exist_ok=True)
        (target / "partial.c").write_text("broken", encoding="utf-8")
        raise RuntimeError("simulated lifter crash")

    with pytest.raises(RuntimeError, match="simulated lifter crash"):
        mod.safe_swap_dir(target, fail_midway)

    assert (target / "old.c").read_text(encoding="utf-8") == "keep_me"
    assert not (target / "partial.c").exists()
    assert not (tmp_path / "gen_eh.prev").exists()


def test_write_link_rsp_quotes_paths_containing_spaces(tmp_path: Path) -> None:
    mod = _load_build_module()
    rsp = tmp_path / "sub" / "link.rsp"
    items = [
        tmp_path / "plain.o",
        tmp_path / "dir with spaces" / "chunk 001.o",
        "-pie",
    ]
    out = mod.write_link_rsp(items, rsp)
    assert out == rsp
    lines = rsp.read_text(encoding="utf-8").splitlines()
    assert lines[0] == str(tmp_path / "plain.o")
    assert lines[1] == f'"{(tmp_path / "dir with spaces" / "chunk 001.o").as_posix()}"'
    assert lines[2] == "-pie"


def test_sanitized_upstream_env_strips_safepath_and_prepends_pythonpath(tmp_path: Path) -> None:
    mod = _load_build_module()
    up_root = tmp_path / "upstream"
    (up_root / "scripts").mkdir(parents=True)

    base = {
        "PATH": "/usr/bin",
        "PYTHONSAFEPATH": "1",
        "PYTHONPATH": "/custom/site",
    }
    env = mod.sanitized_upstream_env(up_root, base_env=base)
    assert "PYTHONSAFEPATH" not in env
    parts = env["PYTHONPATH"].split(os.pathsep)
    assert parts[0] == str(up_root.resolve())
    assert parts[1] == str((up_root / "scripts").resolve())
    assert "/custom/site" in parts


def test_collect_ps5_runtime_sources_replaces_linux_and_includes_hud_conditionally(tmp_path: Path) -> None:
    mod = _load_build_module()
    ps5_dir = tmp_path / "ps5"
    ps5_dir.mkdir(parents=True)
    for cname in (
        "win32_compat_ps5.c",
        "waveout_ps5.c",
        "nnpad_ps5.c",
        "vk_wsi_ps5.c",
        "vk_glslang_ps5.c",
    ):
        (ps5_dir / cname).write_text("/* stub */\n", encoding="utf-8")

    # Minimal upstream runtime layout inside tmp_path
    up_rt = tmp_path / "third_party" / "upstream" / "runtime"
    (up_rt / "gen").mkdir(parents=True)
    (up_rt / "linux").mkdir(parents=True)
    (up_rt / "hostrt.c").write_text("", encoding="utf-8")
    (up_rt / "boot.c").write_text("", encoding="utf-8")
    (up_rt / "nnpad_sdl.c").write_text("", encoding="utf-8")
    (up_rt / "vk_glslang_shim.c").write_text("", encoding="utf-8")
    (up_rt / "gamedll.c").write_text("", encoding="utf-8")
    (up_rt / "linux" / "win32_compat.c").write_text("", encoding="utf-8")
    (up_rt / "linux" / "waveout_sdl.c").write_text("", encoding="utf-8")
    (up_rt / "linux" / "gl_stubs.c").write_text("", encoding="utf-8")
    up_scripts = tmp_path / "third_party" / "upstream" / "scripts"
    up_scripts.mkdir(parents=True)
    (up_scripts / "build_runtime.py").write_text(
        "HOST_SOURCES = ['hostrt.c', 'boot.c', 'nnpad_sdl.c', 'gamedll.c']\n",
        encoding="utf-8",
    )

    sources_no_hud = mod.collect_ps5_runtime_sources(tmp_path)
    names_no_hud = {p.name for p in sources_no_hud}

    for forbidden in ("win32_compat.c", "waveout_sdl.c", "nnpad_sdl.c", "vk_glslang_shim.c", "gamedll.c"):
        assert forbidden not in names_no_hud

    for required in (
        "win32_compat_ps5.c",
        "waveout_ps5.c",
        "nnpad_ps5.c",
        "vk_wsi_ps5.c",
        "vk_glslang_ps5.c",
        "hostrt.c",
        "boot.c",
    ):
        assert required in names_no_hud

    for hud_cpp in ("hud_menu_ps5.cpp", "panel_blend_ps5.cpp", "framegen_ps5.cpp"):
        assert hud_cpp not in names_no_hud

    # Now create optional C++20 HUD TUs and confirm conditional inclusion
    for hud_cpp in ("hud_menu_ps5.cpp", "panel_blend_ps5.cpp", "framegen_ps5.cpp"):
        (ps5_dir / hud_cpp).write_text("// hud\n", encoding="utf-8")

    sources_with_hud = mod.collect_ps5_runtime_sources(tmp_path)
    names_with_hud = {p.name for p in sources_with_hud}
    for hud_cpp in ("hud_menu_ps5.cpp", "panel_blend_ps5.cpp", "framegen_ps5.cpp"):
        assert hud_cpp in names_with_hud


def test_collect_ps5_runtime_sources_real_repo() -> None:
    mod = _load_build_module()
    sources = mod.collect_ps5_runtime_sources(REPO_ROOT)
    names = {p.name for p in sources}
    for forbidden in ("win32_compat.c", "waveout_sdl.c", "nnpad_sdl.c", "vk_glslang_shim.c", "gamedll.c"):
        assert forbidden not in names
    for required in (
        "win32_compat_ps5.c",
        "waveout_ps5.c",
        "nnpad_ps5.c",
        "vk_wsi_ps5.c",
        "vk_glslang_ps5.c",
        "hostrt.c",
        "boot.c",
        "nnsdk.c",
        "nvn_vk.c",
    ):
        assert required in names


def test_cli_dry_run_accepts_full_flags_without_mutating_upstream(tmp_path: Path) -> None:
    mod = _load_build_module()
    out_dir = tmp_path / "PPSA99205"
    rc = mod.main(
        [
            "--out-dir",
            str(out_dir),
            "--storage",
            "/mnt/ext1",
            "--va-mode",
            "w3",
            "--jobs",
            "4",
            "--skip-shaders",
            "--ffpkg",
            "--dry-run",
        ]
    )
    assert rc == 0


def test_staged_includes_and_cc_args_cross_compile_windows_and_w3_hostrt(tmp_path: Path) -> None:
    sdk_dir = REPO_ROOT / "third_party" / "ps5-sdk"
    if not (sdk_dir / "tools" / "bin" / "clang").is_file():
        pytest.skip("ps5-sdk clang not installed")

    mod = _load_build_module()
    stage_inc = mod.stage_ps5_includes(tmp_path, va_mode="w3")

    probe_c = tmp_path / "probe_w3.c"
    probe_c.write_text(
        '#include <windows.h>\n'
        '#include <malloc.h>\n'
        '#include "hostrt.h"\n'
        '_Static_assert(GUEST_BASE == 0x2400000000ULL, "w3 guest base");\n'
        '_Static_assert(IMPORT_BASE == 0x2C00000000ULL, "w3 import base");\n'
        '_Static_assert(HOSTFN_BASE == 0x2E00000000ULL, "w3 hostfn base");\n'
        'int probe_fn(void) { void *p = _aligned_malloc(64, 16); _aligned_free(p); return 0; }\n',
        encoding="utf-8",
    )
    obj_c = tmp_path / "probe_w3.o"
    c_args = mod.build_ps5_cc_args(sdk_dir, stage_inc, tu_kind="runtime", va_mode="w3")
    res_c = subprocess.run(c_args + ["-c", str(probe_c), "-o", str(obj_c)], capture_output=True, text=True)
    assert res_c.returncode == 0, f"C cross-compile failed:\n{res_c.stderr}"
    assert obj_c.read_bytes()[:4] == b"\x7fELF"

    probe_cpp = tmp_path / "probe_hud.cpp"
    probe_cpp.write_text(
        '#include <cstdint>\n'
        'thread_local uint32_t g_hud_tls = 7;\n'
        'extern "C" uint32_t probe_hud_tls(void) { return g_hud_tls; }\n',
        encoding="utf-8",
    )
    obj_cpp = tmp_path / "probe_hud.o"
    cpp_args = mod.build_ps5_cc_args(sdk_dir, stage_inc, tu_kind="hud_cpp", va_mode="w3")
    res_cpp = subprocess.run(cpp_args + ["-c", str(probe_cpp), "-o", str(obj_cpp)], capture_output=True, text=True)
    assert res_cpp.returncode == 0, f"C++20 HUD cross-compile failed:\n{res_cpp.stderr}"
    assert obj_cpp.read_bytes()[:4] == b"\x7fELF"


def test_emit_title_metadata_and_configs_sets_1gib_fmem_and_data_root(tmp_path: Path) -> None:
    sdk_dir = REPO_ROOT / "third_party" / "ps5-sdk"
    mod = _load_build_module()
    out_dir = tmp_path / "out" / "PPSA99205"
    mod.emit_title_metadata_and_configs(sdk_dir=sdk_dir, out_dir=out_dir, storage_root="/mnt/ext1")

    param = json.loads((out_dir / "sce_sys" / "param.json").read_text(encoding="utf-8"))
    assert param["titleId"] == "PPSA99205"
    assert param["kernel"]["flexibleMemorySize"] == 1073741824

    assert (out_dir / "bayo2_data_root.txt").read_text(encoding="utf-8") == "/mnt/ext1/bayo2-ps5\n"
    ini_text = (out_dir / "bayo2.ini").read_text(encoding="utf-8")
    assert "/mnt/ext1/bayo2-ps5" in ini_text
    assert "frame_gen = off" in ini_text
    assert "fps_limit = 60" in ini_text

