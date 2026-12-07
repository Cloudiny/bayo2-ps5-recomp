# SPDX-License-Identifier: GPL-3.0-or-later
"""TDD cross-compile and PS5 contract tests for ps5/win32_compat_ps5.c."""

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


def test_win32_compat_ps5_cross_compiles_for_prospero(tmp_path: Path) -> None:
    assert WIN32_COMPAT_PS5.is_file(), f"Missing {WIN32_COMPAT_PS5}"
    assert PS5_CLANG.is_file(), f"Missing PS5 clang at {PS5_CLANG}"

    obj_path = tmp_path / "win32_compat_ps5.o"
    cmd = [
        str(PS5_CLANG),
        "-target",
        "x86_64-sie-ps5",
        "-isysroot",
        str(PS5_SYSROOT),
        "-I",
        str(PS5_TARGET_INC),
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
        str(WIN32_COMPAT_PS5),
        "-o",
        str(obj_path),
    ]
    assert "/usr/include" not in " ".join(cmd)

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"Cross-compile failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert obj_path.is_file()
    raw = obj_path.read_bytes()
    assert len(raw) > 0
    assert raw[:4] == b"\x7fELF", "Compiled output is not an ELF object"

    nm_res = subprocess.run(
        [str(PS5_NM), "--defined-only", str(obj_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    defined_syms = {line.split()[-1] for line in nm_res.stdout.splitlines() if line.strip()}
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
