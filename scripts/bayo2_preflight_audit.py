#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Bayonetta 2 Switch v1.2 (v131072) decrypted-only preflight audit."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path

TARGET_VERSION = "v1.2 (v131072)"
ENCRYPTED_EXTENSIONS = (".nsp", ".xci", ".nca", ".nsz", ".xcz")
EXPECTED_CPKS = (
    "data000.cpk",
    "data001.cpk",
    "data002.cpk",
    "data003.cpk",
    "data005.cpk",
    "data006.cpk",
)

EXEFS_V12: dict[str, dict[str, object]] = {
    "main": {
        "size": 13166635,
        "sha256": "95b2d654ec9d9fe391f1a5ad991bcb5c0d1ed97105dce46e4360dce1d8a3356e",
        "build_id": "f19b2e01e1794f933a9720c1404bb6f600000000",
    },
    "sdk": {
        "size": 4181288,
        "sha256": "2b8824ba37e7ea3e0b7cc9853e5f81b643334374ce3a92efb2a49ae040f77d09",
        "build_id": "8ceabb1750539c3874cc9fab45cab335f784cc38",
    },
    "subsdk0": {
        "size": 6072185,
        "sha256": "348d4bf6ca468fdabd455ed41bebb6b37b221c5c694cf2a7b4e81fc55feae779",
        "build_id": "a82aa14c5d5a359ad04dc4eab9f5d5901315ee5e",
    },
    "rtld": {
        "size": 7099,
        "sha256": "c2d9a6e220bf93bc8196b3ea58080f1cd88cf6820508bd9b10e76dc5bb79b92a",
        "build_id": "4044eca5abc5055b1b0bb8b9babe1c9b524a4579",
    },
    "main.npdm": {
        "size": 1476,
        "sha256": "4b9cbd4e3baf419381d70560cacea255b9c2e5726a82ba779f893e8a22aac702",
        "build_id": None,
    },
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _find_encrypted_containers(dump_dir: Path) -> list[str]:
    if dump_dir.is_file():
        return [dump_dir.name] if dump_dir.suffix.lower() in ENCRYPTED_EXTENSIONS else []
    if not dump_dir.is_dir():
        return []

    found: list[str] = []
    for root, _dirs, files in os.walk(dump_dir):
        root_path = Path(root)
        for name in files:
            if Path(name).suffix.lower() in ENCRYPTED_EXTENSIONS:
                found.append(str((root_path / name).relative_to(dump_dir)))
    return sorted(found)


def _audit_exefs(
    exefs_dir: Path,
    spec: Mapping[str, Mapping[str, object]],
) -> dict[str, object]:
    files_report: dict[str, dict[str, object]] = {}
    issues: list[str] = []

    if not exefs_dir.is_dir():
        issues.append("missing exefs/ directory")

    for name, expected in spec.items():
        file_path = exefs_dir / name
        expected_size = int(expected["size"])  # type: ignore[arg-type]
        expected_sha256 = str(expected["sha256"])
        expected_build_id = expected.get("build_id")

        if not file_path.is_file():
            files_report[name] = {
                "present": False,
                "match": False,
                "expected_size": expected_size,
                "expected_sha256": expected_sha256,
                "expected_build_id": expected_build_id,
                "actual_size": None,
                "actual_sha256": None,
            }
            issues.append(f"missing exefs/{name}")
            continue

        actual_size = file_path.stat().st_size
        actual_sha256 = _sha256_file(file_path)
        match = actual_size == expected_size and actual_sha256 == expected_sha256
        files_report[name] = {
            "present": True,
            "match": match,
            "expected_size": expected_size,
            "expected_sha256": expected_sha256,
            "expected_build_id": expected_build_id,
            "actual_size": actual_size,
            "actual_sha256": actual_sha256,
        }
        if not match:
            issues.append(f"mismatch on exefs/{name} (size={actual_size}, sha256={actual_sha256})")

    return {
        "ok": len(issues) == 0,
        "dir_exists": exefs_dir.is_dir(),
        "files": files_report,
        "issues": issues,
    }


def _audit_romfs(romfs_dir: Path) -> tuple[dict[str, object], list[str]]:
    cpks: dict[str, dict[str, object]] = {}
    missing_cpks: list[str] = []

    for cpk_name in EXPECTED_CPKS:
        cpk_path = romfs_dir / cpk_name
        present = cpk_path.is_file()
        cpks[cpk_name] = {
            "present": present,
            "size": cpk_path.stat().st_size if present else None,
        }
        if not present:
            missing_cpks.append(cpk_name)

    movie_dir = (romfs_dir / "movie").is_dir()
    sound_dir = (romfs_dir / "sound").is_dir()
    ok = romfs_dir.is_dir() and not missing_cpks and movie_dir and sound_dir

    return {
        "ok": ok,
        "checked": True,
        "dir_exists": romfs_dir.is_dir(),
        "cpks": cpks,
        "movie_dir": movie_dir,
        "sound_dir": sound_dir,
    }, missing_cpks


def audit_bayo2_dump(
    dump_dir: Path,
    *,
    expected_exefs: Mapping[str, Mapping[str, object]] | None = None,
    check_romfs: bool = True,
) -> dict[str, object]:
    """Validate a decrypted Bayonetta 2 Switch v1.2 (v131072) dump directory."""
    dump_path = Path(dump_dir)
    spec = expected_exefs if expected_exefs is not None else EXEFS_V12

    encrypted = _find_encrypted_containers(dump_path)
    if encrypted:
        return {
            "ok": False,
            "code": "decrypted_only",
            "message": (
                "Decrypted-only policy violation: encrypted Switch container(s) found "
                f"({', '.join(encrypted)}). Extract/decrypt externally before running preflight."
            ),
            "exefs": {"ok": False, "dir_exists": False, "files": {}, "issues": []},
            "romfs": {"ok": False, "checked": False},
            "missing_cpks": [],
            "version": TARGET_VERSION,
        }

    if not dump_path.is_dir():
        return {
            "ok": False,
            "code": "missing_dump",
            "message": f"Dump directory not found: {dump_path}. Expected decrypted Bayonetta 2 {TARGET_VERSION} dump.",
            "exefs": {"ok": False, "dir_exists": False, "files": {}, "issues": []},
            "romfs": {"ok": False, "checked": False},
            "missing_cpks": [],
            "version": TARGET_VERSION,
        }

    exefs_report = _audit_exefs(dump_path / "exefs", spec)
    if not exefs_report["ok"]:
        issues = ", ".join(exefs_report["issues"])  # type: ignore[arg-type]
        return {
            "ok": False,
            "code": "version_mismatch",
            "message": f"ExeFS validation failed; expected Bayonetta 2 {TARGET_VERSION} ({issues}).",
            "exefs": exefs_report,
            "romfs": {"ok": False, "checked": False},
            "missing_cpks": [],
            "version": TARGET_VERSION,
        }

    if not check_romfs:
        return {
            "ok": True,
            "code": "ok",
            "message": f"Bayonetta 2 {TARGET_VERSION} ExeFS verified (RomFS check skipped).",
            "exefs": exefs_report,
            "romfs": {"ok": True, "checked": False},
            "missing_cpks": [],
            "version": TARGET_VERSION,
        }

    romfs_report, missing_cpks = _audit_romfs(dump_path / "romfs")
    if not romfs_report["ok"]:
        problems: list[str] = []
        if not romfs_report["dir_exists"]:
            problems.append("missing romfs/ directory")
        if missing_cpks:
            problems.append(f"missing CPKs: {', '.join(missing_cpks)}")
        if not romfs_report["movie_dir"]:
            problems.append("missing romfs/movie/")
        if not romfs_report["sound_dir"]:
            problems.append("missing romfs/sound/")
        return {
            "ok": False,
            "code": "incomplete_romfs",
            "message": f"Bayonetta 2 {TARGET_VERSION} ExeFS matched, but RomFS is incomplete ({'; '.join(problems)}).",
            "exefs": exefs_report,
            "romfs": romfs_report,
            "missing_cpks": missing_cpks,
            "version": TARGET_VERSION,
        }

    return {
        "ok": True,
        "code": "ok",
        "message": f"Bayonetta 2 {TARGET_VERSION} decrypted dump verified.",
        "exefs": exefs_report,
        "romfs": romfs_report,
        "missing_cpks": [],
        "version": TARGET_VERSION,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Preflight audit for a decrypted Bayonetta 2 Switch v1.2 (v131072) dump."
    )
    parser.add_argument("dump_dir", type=Path, help="Path to unpacked Bayonetta 2 dump directory")
    parser.add_argument("--quiet", "-q", action="store_true", help="Suppress JSON stdout output")
    args = parser.parse_args(argv)

    result = audit_bayo2_dump(args.dump_dir)
    if not args.quiet:
        print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
