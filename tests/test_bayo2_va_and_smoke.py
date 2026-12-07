# SPDX-License-Identifier: GPL-3.0-or-later
"""TDD tests for Bayonetta 2 PS5 VA layout, compat header, and PPSA99205 smoke probe."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VA_HEADER = REPO_ROOT / "ps5" / "bayo2_ps5_va.h"
COMPAT_HEADER = REPO_ROOT / "ps5" / "bayo2_ps5_compat.h"
SMOKE_SRC = REPO_ROOT / "smoke" / "ps5_smoke.c"

W3_LO = 0x2400000000
W3_HI = 0x4000000000
MAX_RESERVE_CHUNK = 0x400000000  # 16 GiB


def _parse_int_defines(header_text: str) -> dict[str, int]:
    defines: dict[str, int] = {}
    pattern = re.compile(
        r"^\s*#define\s+(BAYO2_PS5_[A-Z0-9_]+)\s+\(?\s*(0x[0-9A-Fa-f]+|\d+)(?:ULL|UL|U|LL|L)?\s*\)?",
        re.MULTILINE,
    )
    for match in pattern.finditer(header_text):
        name, raw = match.group(1), match.group(2)
        defines[name] = int(raw, 0)
    return defines


def test_bayo2_ps5_va_constants_and_w3_bounds() -> None:
    assert VA_HEADER.is_file(), f"Missing {VA_HEADER}"
    text = VA_HEADER.read_text(encoding="utf-8")
    defs = _parse_int_defines(text)

    assert defs.get("BAYO2_PS5_GUEST_BASE_PRIMARY") == 0x7100000000
    assert defs.get("BAYO2_PS5_GUEST_BASE_W3") == 0x2400000000
    assert defs.get("BAYO2_PS5_IMPORT_BASE_W3") == 0x2C00000000
    assert defs.get("BAYO2_PS5_HOSTFN_BASE_W3") == 0x2E00000000
    assert defs.get("BAYO2_PS5_DIRECT_MEM_TYPE") == 12

    # Collect every *_BASE_W3 with a matching *_SIZE (either *_SIZE_W3 or *_SIZE)
    w3_regions: list[tuple[str, int, int]] = []
    for name, base in defs.items():
        if not name.endswith("_BASE_W3"):
            continue
        stem = name[: -len("_BASE_W3")]
        size = defs.get(f"{stem}_SIZE_W3")
        if size is None:
            size = defs.get(f"{stem}_SIZE")
        assert size is not None, f"Missing size macro for {name}"
        assert size > 0, f"{name} size must be > 0"
        assert size <= MAX_RESERVE_CHUNK, f"{name} size 0x{size:x} exceeds 16 GiB limit"
        assert size % 0x10000 == 0, f"{name} size 0x{size:x} must be 64 KiB aligned"
        assert base % 0x10000 == 0, f"{name} base 0x{base:x} must be 64 KiB aligned"
        assert base >= W3_LO, f"{name} base 0x{base:x} below W3_LO (0x{W3_LO:x})"
        assert base + size <= W3_HI, f"{name} end 0x{base + size:x} exceeds W3_HI (0x{W3_HI:x})"
        w3_regions.append((stem, base, base + size))

    assert len(w3_regions) >= 3, "Expected at least guest, import, and hostfn W3 regions"

    # Verify W3 regions are pairwise disjoint
    w3_regions.sort(key=lambda item: item[1])
    for idx in range(len(w3_regions) - 1):
        name_a, _, end_a = w3_regions[idx]
        name_b, start_b, _ = w3_regions[idx + 1]
        assert end_a <= start_b, (
            f"W3 region overlap between {name_a} (end=0x{end_a:x}) and {name_b} (start=0x{start_b:x})"
        )


def test_bayo2_ps5_compat_provides_prospero_shims() -> None:
    assert COMPAT_HEADER.is_file(), f"Missing {COMPAT_HEADER}"
    text = COMPAT_HEADER.read_text(encoding="utf-8")

    assert re.search(r"#\s*(?:ifdef\s+__PROSPERO__|if\s+defined\s*\(\s*__PROSPERO__\s*\))", text), (
        "Compat header must guard PS5 shims with #ifdef __PROSPERO__"
    )
    for sym in ("timegm", "tmpfile", "readlink", "gettid"):
        assert re.search(rf"\b{sym}\b", text), f"Compat header missing shim for {sym}"


def test_ps5_smoke_probes_bayo2_va_and_direct_mem_type() -> None:
    assert SMOKE_SRC.is_file(), f"Missing {SMOKE_SRC}"
    text = SMOKE_SRC.read_text(encoding="utf-8")

    assert "PPSA99205" in text, "smoke/ps5_smoke.c must reference Title ID PPSA99205"
    assert '#include "bayo2_ps5_va.h"' in text, "smoke/ps5_smoke.c must include bayo2_ps5_va.h"
    assert "BAYO2_PS5_GUEST_BASE_PRIMARY" in text, "smoke/ps5_smoke.c must probe primary 0x7100000000 VA"
    assert "BAYO2_PS5_GUEST_BASE_W3" in text, "smoke/ps5_smoke.c must probe W3 VA window"
    assert "BAYO2_PS5_DIRECT_MEM_TYPE" in text, "smoke/ps5_smoke.c must use BAYO2_PS5_DIRECT_MEM_TYPE (12)"

    # Ensure raw direct memory type 3 (GPU-coherent/incompatible) is never passed
    assert "PS5_KERNEL_DIRECT_TYPE_CPU" not in text or "BAYO2_PS5_DIRECT_MEM_TYPE" in text
    assert not re.search(
        r"sceKernelAllocateDirectMemory\s*\([^;]*,\s*3\s*,",
        text,
        re.DOTALL,
    ), "smoke/ps5_smoke.c must never pass direct memory type 3"
