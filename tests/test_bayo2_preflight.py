# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Bayonetta 2 v1.2 (v131072) decrypted-only preflight audit."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts.bayo2_preflight_audit import EXEFS_V12, EXPECTED_CPKS, audit_bayo2_dump, main

RETAIL_CPKS = (
    "data000.cpk",
    "data001.cpk",
    "data002.cpk",
    "data003.cpk",
    "data005.cpk",
    "data006.cpk",
)


def _make_mock_exefs_spec(contents: dict[str, bytes] | None = None) -> tuple[dict[str, bytes], dict[str, dict[str, object]]]:
    payloads = contents or {
        "main": b"MOCK_MAIN_NSO",
        "sdk": b"MOCK_SDK_NSO",
        "subsdk0": b"MOCK_SUBSDK0_NSO",
        "rtld": b"MOCK_RTLD_NSO",
        "main.npdm": b"MOCK_NPDM",
    }
    spec: dict[str, dict[str, object]] = {}
    for name, data in payloads.items():
        spec[name] = {
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "build_id": None if name == "main.npdm" else f"{name}_build_id",
        }
    return payloads, spec


def _populate_valid_dump(root: Path, payloads: dict[str, bytes], *, include_all_cpks: bool = True) -> Path:
    exefs = root / "exefs"
    exefs.mkdir(parents=True, exist_ok=True)
    for name, data in payloads.items():
        (exefs / name).write_bytes(data)

    romfs = root / "romfs"
    romfs.mkdir(parents=True, exist_ok=True)
    (romfs / "movie").mkdir(exist_ok=True)
    (romfs / "sound").mkdir(exist_ok=True)
    if include_all_cpks:
        for cpk_name in RETAIL_CPKS:
            (romfs / cpk_name).write_bytes(b"CPK ")
    return root


def test_exefs_v12_manifest_has_expected_entries() -> None:
    assert EXPECTED_CPKS == RETAIL_CPKS
    assert set(EXEFS_V12.keys()) == {"main", "sdk", "subsdk0", "rtld", "main.npdm"}
    assert EXEFS_V12["main"]["size"] == 13166635
    assert EXEFS_V12["main"]["sha256"] == "95b2d654ec9d9fe391f1a5ad991bcb5c0d1ed97105dce46e4360dce1d8a3356e"
    assert EXEFS_V12["main"]["build_id"] == "f19b2e01e1794f933a9720c1404bb6f600000000"
    assert EXEFS_V12["sdk"]["size"] == 4181288
    assert EXEFS_V12["sdk"]["sha256"] == "2b8824ba37e7ea3e0b7cc9853e5f81b643334374ce3a92efb2a49ae040f77d09"
    assert EXEFS_V12["sdk"]["build_id"] == "8ceabb1750539c3874cc9fab45cab335f784cc38"
    assert EXEFS_V12["subsdk0"]["size"] == 6072185
    assert EXEFS_V12["rtld"]["size"] == 7099
    assert EXEFS_V12["main.npdm"]["size"] == 1476
    assert EXEFS_V12["main.npdm"]["build_id"] is None


@pytest.mark.parametrize("ext", [".nsp", ".xci", ".nca", ".nsz", ".xcz"])
def test_rejects_folder_containing_encrypted_switch_containers(tmp_path: Path, ext: str) -> None:
    payloads, spec = _make_mock_exefs_spec()
    dump = _populate_valid_dump(tmp_path / f"dump_{ext.lstrip('.')}", payloads)
    (dump / f"game{ext}").write_bytes(b"ENCRYPTED")

    result = audit_bayo2_dump(dump, expected_exefs=spec)
    assert result["ok"] is False
    assert result["code"] == "decrypted_only"
    assert ext in result["message"].lower()


def test_rejects_nested_encrypted_container_and_container_file_path(tmp_path: Path) -> None:
    payloads, spec = _make_mock_exefs_spec()
    dump = _populate_valid_dump(tmp_path / "nested_enc", payloads)
    sub = dump / "updates"
    sub.mkdir()
    (sub / "patch.NCA").write_bytes(b"NCA")

    result = audit_bayo2_dump(dump, expected_exefs=spec)
    assert result["ok"] is False
    assert result["code"] == "decrypted_only"

    direct_file = tmp_path / "bayo2.nsp"
    direct_file.write_bytes(b"PFS0")
    file_result = audit_bayo2_dump(direct_file, expected_exefs=spec)
    assert file_result["ok"] is False
    assert file_result["code"] == "decrypted_only"


def test_rejects_missing_exefs_main_or_sdk_with_version_mismatch(tmp_path: Path) -> None:
    payloads, spec = _make_mock_exefs_spec()
    for missing_file in ("main", "sdk"):
        dump = _populate_valid_dump(tmp_path / f"missing_{missing_file}", payloads)
        (dump / "exefs" / missing_file).unlink()

        result = audit_bayo2_dump(dump, expected_exefs=spec)
        assert result["ok"] is False
        assert result["code"] == "version_mismatch"
        assert "v1.2 (v131072)" in result["message"]


def test_rejects_wrong_sha256_exefs_main_or_sdk_with_version_mismatch(tmp_path: Path) -> None:
    payloads, spec = _make_mock_exefs_spec()
    for bad_file in ("main", "sdk"):
        dump = _populate_valid_dump(tmp_path / f"bad_{bad_file}", payloads)
        (dump / "exefs" / bad_file).write_bytes(b"WRONG_V1_0_BINARY")

        result = audit_bayo2_dump(dump, expected_exefs=spec)
        assert result["ok"] is False
        assert result["code"] == "version_mismatch"
        assert "v1.2 (v131072)" in result["message"]


def test_rejects_missing_romfs_cpks_with_incomplete_romfs(tmp_path: Path) -> None:
    payloads, spec = _make_mock_exefs_spec()
    dump = _populate_valid_dump(tmp_path / "missing_cpk", payloads)
    (dump / "romfs" / "data005.cpk").unlink()

    result = audit_bayo2_dump(dump, expected_exefs=spec)
    assert result["ok"] is False
    assert result["code"] == "incomplete_romfs"
    assert result["missing_cpks"] == ["data005.cpk"]
    assert result["exefs"]["ok"] is True
    assert result["romfs"]["movie_dir"] is True
    assert result["romfs"]["sound_dir"] is True


def test_rejects_missing_romfs_movie_or_sound_dirs(tmp_path: Path) -> None:
    payloads, spec = _make_mock_exefs_spec()
    dump = _populate_valid_dump(tmp_path / "missing_movie", payloads)
    (dump / "romfs" / "movie").rmdir()

    result = audit_bayo2_dump(dump, expected_exefs=spec)
    assert result["ok"] is False
    assert result["code"] == "incomplete_romfs"
    assert result["romfs"]["movie_dir"] is False
    assert result["romfs"]["sound_dir"] is True


def test_accepts_complete_valid_v12_dump_and_check_romfs_false(tmp_path: Path) -> None:
    payloads, spec = _make_mock_exefs_spec()
    dump = _populate_valid_dump(tmp_path / "valid_dump", payloads, include_all_cpks=True)

    result = audit_bayo2_dump(dump, expected_exefs=spec)
    assert result["ok"] is True
    assert result["code"] == "ok"
    assert result["missing_cpks"] == []
    assert result["version"] == "v1.2 (v131072)"
    assert result["exefs"]["ok"] is True
    assert result["romfs"]["ok"] is True
    # Ensure JSON serializable
    json.dumps(result)

    # Also test check_romfs=False when CPKs are absent
    (dump / "romfs" / "data005.cpk").unlink()
    exefs_only = audit_bayo2_dump(dump, expected_exefs=spec, check_romfs=False)
    assert exefs_only["ok"] is True
    assert exefs_only["code"] == "ok"


def test_cli_exit_codes_and_quiet_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    payloads, spec = _make_mock_exefs_spec()
    dump = _populate_valid_dump(tmp_path / "cli_dump", payloads, include_all_cpks=True)

    # Without expected_exefs override, mock payloads fail real v1.2 SHA-256 check -> exit 1
    rc_fail = main([str(dump)])
    assert rc_fail == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["ok"] is False
    assert out_fail["code"] == "version_mismatch"

    # --quiet produces no stdout
    rc_quiet = main([str(dump), "--quiet"])
    assert rc_quiet == 1
    assert capsys.readouterr().out == ""
