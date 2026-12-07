#!/usr/bin/env python3
# ps5-switch-recomp-template — Self-contained Switch 1 / Switch 2 viability & FMEM preflight auditor.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit any unpacked Switch 1/2 dump OR .nup/.nx/.xci/.nsp container BEFORE writing port code.

Reports 64-bit status, Title ID, NSO0 decompressed .text size vs PS5 FMEM budget (720 MiB vs 1 GiB),
graphics API (NVN1 Maxwell vs NVN2 Ampere vs Vulkan), engine hints, and recommended Scenario (A/B/C).
Zero external repo scripts required for .nup/.nx inspection.
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder.game_source import resolve_game_source  # noqa: E402


def parse_npdm(npdm_path: Path) -> dict[str, object]:
    """Parse Nintendo Switch main.npdm META header (title name, 64-bit flag, ACI0 program ID)."""
    data = npdm_path.read_bytes()
    if len(data) < 0x80 or data[:4] != b"META":
        return {"valid": False, "error": "Invalid META magic"}
    flags = data[0x0C]
    is_64bit = bool(flags & 0x01)
    title_name = data[0x20:0x30].split(b"\x00", 1)[0].decode("utf-8", "replace")
    aci0_off, _ = struct.unpack_from("<II", data, 0x70)
    program_id = None
    if aci0_off + 0x18 <= len(data) and data[aci0_off : aci0_off + 4] == b"ACI0":
        program_id = f"{struct.unpack_from('<Q', data, aci0_off + 0x10)[0]:016x}"
    return {
        "valid": True,
        "is_64bit": is_64bit,
        "title_name": title_name,
        "program_id": program_id,
        "flags": f"0x{flags:02x}",
    }


def scan_nso_markers(exefs_dir: Path) -> dict[str, object]:
    """Inspect NSO0 headers, decompressed .text sizes, NVN1/NVN2, and engine signatures."""
    modules: list[dict[str, object]] = []
    markers = {
        "nvn2_switch2": False,
        "nvn1_switch1": False,
        "unity": False,
        "unreal": False,
        "nintendo_module_system": False,
        "ffmpeg_or_vpx_movie": False,
    }
    total_text_bytes = 0
    for p in sorted(exefs_dir.iterdir()):
        if not p.is_file() or p.name == "main.npdm":
            continue
        blob = p.read_bytes()
        is_nso = blob[:4] == b"NSO0" and len(blob) >= 0x40
        text_size = struct.unpack_from("<I", blob, 0x18)[0] if is_nso else 0
        if is_nso:
            total_text_bytes += text_size
        modules.append({"name": p.name, "size_bytes": len(blob), "text_bytes": text_size, "is_nso0": is_nso})
        low = blob.lower()
        if b"nvn2" in low or b"nin_ounce" in low:
            markers["nvn2_switch2"] = True
        if b"nvnBootstrapLoader" in blob or b"libnvn" in blob:
            markers["nvn1_switch1"] = True
        if b"UnityEngine" in blob or b"il2cpp" in blob:
            markers["unity"] = True
        if b"UnrealEngine" in blob or b"UE4" in blob or b"UE5" in blob:
            markers["unreal"] = True
        if b"nn::os::" in blob or b"sead::" in blob or b"agl::" in blob:
            markers["nintendo_module_system"] = True
        if b"movie::Decoder" in blob or b"VP9" in blob:
            markers["ffmpeg_or_vpx_movie"] = True
    return {
        "modules": modules,
        "total_text_bytes": total_text_bytes,
        "total_text_mib": round(total_text_bytes / (1024 * 1024), 2),
        "markers": markers,
    }


def audit_source(
    source: Path,
    *,
    work_dir: Path,
    upstream_root: Path | None = None,
    keys_path: Path | None = None,
) -> dict[str, object]:
    dump_dir = resolve_game_source(
        source,
        work_dir=work_dir,
        upstream_root=upstream_root,
        keys_path=keys_path,
        log_cb=print,
    )
    exefs = dump_dir / "exefs"
    if not exefs.is_dir():
        updates = dump_dir / "updates"
        if updates.is_dir():
            cands = sorted((d / "exefs" for d in updates.iterdir() if d.is_dir() and (d / "exefs").is_dir()))
            if cands:
                exefs = cands[-1]
    npdm = parse_npdm(exefs / "main.npdm") if (exefs / "main.npdm").is_file() else {"valid": False}
    nso = scan_nso_markers(exefs)

    verdict = "HIGH_VIABILITY"
    scenario = "Scenario A (Monolithic platform/platform.h)"
    notes: list[str] = []
    if not npdm.get("is_64bit"):
        verdict = "BLOCKED_32BIT"
        notes.append("Binary is 32-bit ARMv7; AArch64 static lifter requires 64-bit Switch binaries.")
    else:
        notes.append("64-bit AArch64 confirmed (compatible with AArch64->C static lifter).")

    text_mib = float(nso.get("total_text_mib", 0.0))
    if text_mib > 80.0:
        notes.append(
            f"Large AArch64 .text ({text_mib} MiB): relocate CODE_BASE=0x40000000, set flexibleMemorySize=1 GiB, "
            "build lifted C with -Oz -fno-unwind-tables, and verify with a ~20 MiB smoke eboot first."
        )
    if nso["markers"]["unreal"]:
        verdict = "MEDIUM_COMPLEXITY_UNREAL"
        scenario = "Scenario B (SwitchRecomp UE4/UE5 static module + IoStore NXSPACK1)"
        notes.append("Unreal Engine detected; plan for IoStore shaders and FW 13.59 3-window <=16 GiB VA map.")
    elif nso["markers"]["unity"]:
        verdict = "MEDIUM_COMPLEXITY_UNITY"
        scenario = "Scenario C (Unity/IL2CPP — verify shader & GC/thread hooks before full build)"
        notes.append("Unity/IL2CPP detected; audit GC/thread hooks carefully.")
    if nso["markers"]["nvn2_switch2"]:
        notes.append("Switch 2 NVN2 detected — enable Ampere lowering -> SPIR-V pipeline.")
    elif nso["markers"]["nvn1_switch1"]:
        notes.append("Switch 1 NVN1 (Maxwell) detected — shaders feed directly without Ampere lowering.")

    return {
        "dump_dir": str(dump_dir),
        "npdm": npdm,
        "exefs": nso,
        "recommended_scenario": scenario,
        "verdict": verdict,
        "notes": notes,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Preflight viability audit for Switch 1/2 -> PS5 ports.")
    ap.add_argument("source", type=Path, help="Unpacked dump folder OR .nup/.nx/.xci/.nsp/.zip file")
    ap.add_argument("--work-dir", type=Path, default=Path("/tmp/ps5_preflight_work"))
    ap.add_argument("--upstream", type=Path, default=None, help="Optional upstream repo for .xci/.nsp extract.py")
    ap.add_argument("--keys", type=Path, default=None, help="Optional prod.keys for .xci/.nsp")
    args = ap.parse_args(argv)
    report = audit_source(args.source, work_dir=args.work_dir, upstream_root=args.upstream, keys_path=args.keys)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
