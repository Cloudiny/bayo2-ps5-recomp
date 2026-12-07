# SPDX-License-Identifier: GPL-3.0-or-later
"""TDD cross-compile and PS5 contract tests for ps5/ native runtime backends."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PS5_CLANG = REPO_ROOT / "third_party" / "ps5-sdk" / "tools" / "bin" / "clang"
PS5_NM = REPO_ROOT / "third_party" / "ps5-sdk" / "tools" / "bin" / "llvm-nm"
PS5_SYSROOT = REPO_ROOT / "third_party" / "ps5-sdk" / "kit" / "sdk"
PS5_TARGET_INC = PS5_SYSROOT / "target" / "include"

WIN32_COMPAT_PS5 = REPO_ROOT / "ps5" / "win32_compat_ps5.c"
WAVEOUT_PS5 = REPO_ROOT / "ps5" / "waveout_ps5.c"
NNPAD_PS5 = REPO_ROOT / "ps5" / "nnpad_ps5.c"
VK_WSI_PS5 = REPO_ROOT / "ps5" / "vk_wsi_ps5.c"


def _stage_vulkan_headers(tmp_path: Path) -> Path:
    """Stage ONLY vulkan/ and vk_video/ symlinks into tmp_path (never -I /usr/include)."""
    vk_inc = tmp_path / "vk_headers"
    vk_inc.mkdir(parents=True, exist_ok=True)
    for sub in ("vulkan", "vk_video"):
        src = Path("/usr/include") / sub
        assert src.is_dir(), f"Missing host Vulkan header directory: {src}"
        dst = vk_inc / sub
        if not dst.exists():
            dst.symlink_to(src, target_is_directory=True)
    return vk_inc


def _compile_ps5_obj(src: Path, tmp_path: Path, stage_vulkan: bool = False) -> Path:
    assert src.is_file(), f"Missing {src}"
    assert PS5_CLANG.is_file(), f"Missing PS5 clang at {PS5_CLANG}"

    obj_path = tmp_path / f"{src.stem}.o"
    cmd = [
        str(PS5_CLANG),
        "-target",
        "x86_64-sie-ps5",
        "-isysroot",
        str(PS5_SYSROOT),
        "-I",
        str(PS5_TARGET_INC),
    ]
    if stage_vulkan:
        vk_inc = _stage_vulkan_headers(tmp_path)
        cmd.extend(["-I", str(vk_inc)])
    cmd.extend(
        [
            "-I",
            str(REPO_ROOT / "third_party" / "upstream" / "runtime" / "linux"),
            "-I",
            str(REPO_ROOT / "third_party" / "upstream" / "runtime"),
            "-I",
            str(REPO_ROOT / "ps5"),
            "-D__PROSPERO__",
            "-include",
            str(REPO_ROOT / "ps5" / "bayo2_ps5_compat.h"),
            "-O2",
            "-Wall",
            "-Werror=implicit-function-declaration",
            "-c",
            str(src),
            "-o",
            str(obj_path),
        ]
    )
    assert "/usr/include" not in " ".join(cmd)

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"Cross-compile failed for {src.name}:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "warning:" not in res.stderr.lower(), f"Compiler warnings in {src.name}:\n{res.stderr}"
    assert obj_path.is_file()
    raw = obj_path.read_bytes()
    assert len(raw) > 0
    assert raw[:4] == b"\x7fELF", "Compiled output is not an ELF object"
    return obj_path


def _nm_symbols(obj_path: Path, flag: str) -> set[str]:
    nm_res = subprocess.run(
        [str(PS5_NM), flag, str(obj_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return {line.split()[-1] for line in nm_res.stdout.splitlines() if line.strip()}


def test_win32_compat_ps5_cross_compiles_for_prospero(tmp_path: Path) -> None:
    obj_path = _compile_ps5_obj(WIN32_COMPAT_PS5, tmp_path)
    defined_syms = _nm_symbols(obj_path, "--defined-only")
    expected_syms = {
        "VirtualAlloc",
        "VirtualFree",
        "VirtualProtect",
        "VirtualQuery",
        "GetWriteWatch",
        "ResetWriteWatch",
        "ConvertThreadToFiber",
        "CreateFiberEx",
        "SwitchToFiber",
        "DeleteFiber",
        "GetCurrentFiber",
        "GetFiberData",
        "QueryPerformanceCounter",
        "QueryPerformanceFrequency",
        "Sleep",
        "InitializeCriticalSection",
        "SleepConditionVariableCS",
        "CreateThread",
        "WaitForSingleObject",
        "CreateEventA",
        "SetEvent",
        "ResetEvent",
        "CreateFileA",
        "ReadFile",
        "WriteFile",
        "CloseHandle",
        "LoadLibraryA",
        "GetProcAddress",
        "ExitProcess",
        "AddVectoredExceptionHandler",
        "port_ps5_mem_back_range",
        "port_ps5_data_root",
        "bayo2_ps5_startup_housekeeping",
    }
    missing = sorted(expected_syms - defined_syms)
    assert not missing, f"Missing expected symbols in win32_compat_ps5.o: {missing}"


def test_win32_compat_ps5_contract_guards() -> None:
    assert WIN32_COMPAT_PS5.is_file(), f"Missing {WIN32_COMPAT_PS5}"
    text = WIN32_COMPAT_PS5.read_text(encoding="utf-8")

    forbidden = (
        "userfaultfd",
        "PAGEMAP_SCAN",
        "makecontext",
        "swapcontext",
        "ucontext.h",
        "SCE_KERNEL_WC_GARLIC",
    )
    for token in forbidden:
        assert token not in text, f"Forbidden Linux/WC_GARLIC token '{token}' found in win32_compat_ps5.c"

    assert (
        "BAYO2_PS5_DIRECT_MEM_TYPE" in text or "port_mem_ps5" in text
    ), "win32_compat_ps5.c must reference BAYO2_PS5_DIRECT_MEM_TYPE or port_mem_ps5"
    assert "sceKernelReadTsc" in text, "win32_compat_ps5.c must reference sceKernelReadTsc"
    assert "sceSystemServiceLoadExec" in text, "win32_compat_ps5.c must reference sceSystemServiceLoadExec"
    assert not re.search(
        r"sceKernelAllocateDirectMemory\s*\([^;]*,\s*3\s*,",
        text,
        re.DOTALL,
    ), "win32_compat_ps5.c must never pass direct memory type 3"


def test_waveout_ps5_cross_compiles_for_prospero(tmp_path: Path) -> None:
    obj_path = _compile_ps5_obj(WAVEOUT_PS5, tmp_path)
    defined = _nm_symbols(obj_path, "--defined-only")
    expected = {
        "waveOutOpen",
        "waveOutPrepareHeader",
        "waveOutUnprepareHeader",
        "waveOutWrite",
        "waveOutPause",
        "waveOutRestart",
        "waveOutReset",
        "waveOutGetPosition",
        "waveOutSetVolume",
        "waveOutClose",
    }
    missing = sorted(expected - defined)
    assert not missing, f"Missing waveOut exports in waveout_ps5.o: {missing}"

    undef = _nm_symbols(obj_path, "--undefined-only")
    for sym in ("sceAudioOutInit", "sceAudioOutOpen", "sceAudioOutOutput", "sceAudioOutClose", "scePthreadSetprio", "sceKernelUsleep"):
        assert sym in undef, f"waveout_ps5.o must reference libSceAudioOut/kernel symbol {sym}"


def test_waveout_ps5_contract_guards() -> None:
    assert WAVEOUT_PS5.is_file(), f"Missing {WAVEOUT_PS5}"
    text = WAVEOUT_PS5.read_text(encoding="utf-8")

    assert re.search(r"sceAudioOutOpen\s*\(\s*0x[Ff][Ff]", text), "waveout_ps5.c must open sceAudioOutOpen with 0xFF system user"
    assert re.search(r"scePthreadSetprio\s*\([^,]+,\s*600\s*\)", text), "waveout_ps5.c must set audio thread priority 600"
    assert "5333" in text, "waveout_ps5.c must pace errors with 5333 us"
    assert "4096" in text and ("_Atomic" in text or "atomic_" in text), "waveout_ps5.c must use a 4096-frame lock-free stereo ring"
    assert "240" in text, "waveout_ps5.c must implement 240-frame underrun crossfade"
    assert "SDL_" not in text, "waveout_ps5.c must not depend on SDL"


def test_nnpad_ps5_cross_compiles_for_prospero(tmp_path: Path) -> None:
    obj_path = _compile_ps5_obj(NNPAD_PS5, tmp_path)
    defined = _nm_symbols(obj_path, "--defined-only")
    expected = {
        "nnpad_button_prompts",
        "nnpad_prompts_by_letter",
        "nnpad_init",
        "nnpad_poll",
        "nnpad_present",
        "nnpad_get",
        "nnpad_rumble",
        "nnpad_disconnect",
        "nnpad_swap",
        "nnpad_keyboard_player",
        "nnpad_kb_vk",
        "nnpad_tool",
        "nnpad_selftest",
        "nnpad_mouse_cfg",
    }
    missing = sorted(expected - defined)
    assert not missing, f"Missing nnpad_* exports in nnpad_ps5.o: {missing}"

    undef = _nm_symbols(obj_path, "--undefined-only")
    for sym in (
        "sceUserServiceInitialize",
        "sceUserServiceGetInitialUser",
        "scePadInit",
        "scePadOpen",
        "scePadReadState",
        "scePadSetVibration",
        "scePadSetMotionSensorState",
    ):
        assert sym in undef, f"nnpad_ps5.o must reference {sym}"


def test_nnpad_ps5_contract_guards() -> None:
    assert NNPAD_PS5.is_file(), f"Missing {NNPAD_PS5}"
    text = NNPAD_PS5.read_text(encoding="utf-8")

    init_idx = text.find("sceUserServiceInitialize(")
    get_uid_idx = text.find("sceUserServiceGetInitialUser(")
    assert init_idx != -1 and get_uid_idx != -1 and init_idx < get_uid_idx, (
        "nnpad_ps5.c must call sceUserServiceInitialize before sceUserServiceGetInitialUser"
    )
    assert re.search(
        r"_Static_assert\s*\(\s*offsetof\s*\(\s*ScePadData\s*,\s*connected\s*\)\s*==\s*0x4[Cc]",
        text,
    ), "nnpad_ps5.c must _Static_assert offsetof(ScePadData, connected) == 0x4C"
    assert re.search(
        r"_Static_assert\s*\(\s*offsetof\s*\(\s*ScePadData\s*,\s*connected_count\s*\)\s*==\s*0x68",
        text,
    ), "nnpad_ps5.c must _Static_assert offsetof(ScePadData, connected_count) == 0x68"
    assert "450" in text, "nnpad_ps5.c must debounce L1+R1+Options menu chord by 450 ms"
    assert "100" in text and "scePadSetVibration" in text, "nnpad_ps5.c must retry rumble stop every 100 ms"
    assert "500" in text and "scePadSetMotionSensorState" in text, "nnpad_ps5.c must retry motion enable every 500 ms"
    assert "L3" in text and "R3" in text, "nnpad_ps5.c must implement L3+R3 HUD toggle"
    assert "SDL_" not in text, "nnpad_ps5.c must not depend on SDL"


def test_vk_wsi_ps5_cross_compiles_for_prospero(tmp_path: Path) -> None:
    obj_path = _compile_ps5_obj(VK_WSI_PS5, tmp_path, stage_vulkan=True)
    defined = _nm_symbols(obj_path, "--defined-only")
    expected = {
        "wsys_surface",
        "wsys_client_size",
        "gfx_window_vk_extensions",
        "gfx_window_vk_presentable",
        "bayo2_ps5_wsi_create_surface",
        "bayo2_ps5_wsi_round_refresh_hz",
        "bayo2_ps5_wsi_get_extent",
        "bayo2_ps5_wsi_get_refresh_hz",
        "bayo2_ps5_astc_cache_cap_bytes",
    }
    missing = sorted(expected - defined)
    assert not missing, f"Missing expected WSI/ASTC symbols in vk_wsi_ps5.o: {missing}"

    undef = _nm_symbols(obj_path, "--undefined-only")
    assert "vk_icdGetInstanceProcAddr" in undef, "vk_wsi_ps5.o must reference vk_icdGetInstanceProcAddr"


def test_vk_wsi_ps5_contract_guards() -> None:
    assert VK_WSI_PS5.is_file(), f"Missing {VK_WSI_PS5}"
    text = VK_WSI_PS5.read_text(encoding="utf-8")

    assert "VK_KHR_display" in text or "VK_KHR_DISPLAY_EXTENSION_NAME" in text
    assert "VK_STRUCTURE_TYPE_DISPLAY_SURFACE_CREATE_INFO_KHR" in text
    assert "(rate_mhz + 500u) / 1000u" in text
    assert "vk_icdGetInstanceProcAddr" in text
    assert "64u * 1024u * 1024u" in text or "64ULL * 1024ULL * 1024ULL" in text
    assert "SDL_" not in text, "vk_wsi_ps5.c must not depend on SDL"

