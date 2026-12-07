# ps5-switch-recomp-template — Tests for RomFS index, shaders, PYTHONSAFEPATH fix, INI, and preflight.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for self-contained shader tools, romfs_index, INI generator, and preflight audit."""

from __future__ import annotations

import json
import os
import struct
from pathlib import Path

from builder import DATA_SLUG, INI_NAME, XLATE_BIN_NAME, romfs_index
from scripts import gen_ps5_ini, pack_shader_cache, preflight_audit, prepare_ps5_shaders, shader_census


def test_romfs_index_roundtrip_and_loose_image(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "hello.txt").write_bytes(b"world")
    manifest = {
        "status": "pass",
        "romfs_size": 5,
        "romfs_sha256": "0" * 64,
        "files": [{"path": "a/hello.txt", "offset": 0, "size": 5}],
    }
    blob = romfs_index.build_index(manifest)
    assert blob[:8] == romfs_index.MAGIC
    loose = romfs_index.LooseImage({"loose": str(tmp_path), "files": manifest["files"]})
    assert list(loose.at.values())[0]["path"] == "a/hello.txt"
    loose.seek(0)
    assert loose.read(5) == b"world"


def test_prepare_ps5_shaders_clears_pythonsafepath(tmp_path: Path, monkeypatch: object) -> None:
    monkeypatch.setenv("PYTHONSAFEPATH", "1")  # type: ignore[attr-defined]
    monkeypatch.setenv("PYTHONPATH", "/existing/path")  # type: ignore[attr-defined]
    tool_dir = tmp_path / "tools"
    env = prepare_ps5_shaders._upstream_python_env(tool_dir)
    assert "PYTHONSAFEPATH" not in env
    assert env["PYTHONPATH"].startswith(str(tool_dir) + os.pathsep)


def _minimal_spirv() -> bytes:
    words = [
        0x07230203, 0x00010000, 0, 5, 0,
        0x00020011, 1,
        0x0003000E, 0, 1,
        0x0005000F, 5, 3, 0x6E69616D, 0,
        0x00060010, 3, 17, 1, 1, 1,
        0x00020013, 1,
        0x00030021, 2, 1,
        0x00050036, 1, 3, 0, 2,
        0x000200F8, 4,
        0x000100FD,
        0x00010038,
    ]
    return struct.pack(f"<{len(words)}I", *words)


def test_shader_census_and_pack_shader_cache_roundtrip(tmp_path: Path) -> None:
    # Build synthetic shader directory and test binary packing + truncated SPIR-V rejection
    cache_dir = tmp_path / "shader-cache"
    cache_dir.mkdir()
    spv_hash = "0123456789abcdef" * 4
    bad_hash = "fedcba9876543210" * 4
    (cache_dir / f"{spv_hash}.spv").write_bytes(_minimal_spirv())
    (cache_dir / f"{spv_hash}.res.json").write_text('{"bindings": []}', encoding="utf-8")
    (cache_dir / f"{bad_hash}.spv").write_bytes(_minimal_spirv()[:-4])

    pack_path = cache_dir / pack_shader_cache.PACK
    entries_total, packed_new, skipped_empty, _ = pack_shader_cache.pack(cache_dir)
    assert entries_total == 2 and packed_new == 2 and skipped_empty == 1
    raw = pack_path.read_bytes()
    assert raw[:8] == pack_shader_cache.MAGIC
    entries = struct.unpack_from("<I", raw, 8)[0]
    assert entries == 2

    # Confirm shader_census scan on empty indexed RomFS writes a valid empty seed-nvn2.bin
    empty_romfs = tmp_path / "empty_romfs"
    empty_romfs.mkdir()
    (empty_romfs / "index.json").write_text(
        json.dumps({"status": "pass", "loose": str(empty_romfs), "files": []}),
        encoding="utf-8",
    )
    seed_out = tmp_path / "seed_out"
    seed = shader_census.scan_romfs_to_seed(empty_romfs, seed_out)
    assert seed.is_file()
    assert seed.read_bytes()[:8] == b"DKBN2SD1"


def test_gen_ps5_ini_fsr3_and_storage(tmp_path: Path) -> None:
    caps = json.loads((Path(__file__).resolve().parent.parent / "docs" / "ps5_vk_caps.json").read_text())
    text = gen_ps5_ini.generate_ps5_ini(
        caps=caps,
        res="2560x1440",
        hz=120,
        frame_gen="fsr3",
        xlate_id="a" * 64,
        storage_root="/mnt/ext1",
    )
    assert "frame_gen = 2x" in text
    assert "frame_gen_by = fsr3" in text
    assert "fps_limit = 60" in text
    assert f"shader_cache = /mnt/ext1/{DATA_SLUG}/shader-cache" in text
    assert "memory = import" in text
    assert f"xlate_id = {'a' * 64}" in text
    assert XLATE_BIN_NAME and INI_NAME


def test_preflight_audit_detects_nvn2_and_scenario(tmp_path: Path) -> None:
    game = tmp_path / "sample_switch2"
    exefs = game / "exefs"
    romfs = game / "romfs"
    exefs.mkdir(parents=True)
    romfs.mkdir(parents=True)
    # Build minimal valid NSO0 header (text size 10 MiB, ro size 1 MiB, data size 1 MiB)
    nso = bytearray(0x40)
    nso[0:4] = b"NSO0"
    struct.pack_into("<I", nso, 0x18, 10 * 1024 * 1024)
    struct.pack_into("<I", nso, 0x28, 1024 * 1024)
    struct.pack_into("<I", nso, 0x38, 1024 * 1024)
    (exefs / "main").write_bytes(bytes(nso) + b"\x00" * 1024)
    (exefs / "sdk").write_bytes(b"NSO0" + b"\x00" * 60 + b"sdk_nnSdk\x00nin_ounce\x00nvn2\x00")
    (exefs / "rtld").write_bytes(b"NSO0" + b"\x00" * 60)
    npdm = bytearray(0x80)
    npdm[0:4] = b"META"
    npdm[0x0C] = 0x01  # 64-bit
    (exefs / "main.npdm").write_bytes(bytes(npdm))
    (romfs / "Data" / "Shader").mkdir(parents=True)
    (romfs / "Data" / "Shader" / "test.shader_archive").write_bytes(b"SARC")

    report = preflight_audit.audit_source(game, work_dir=tmp_path / "work")
    assert report["verdict"] == "HIGH_VIABILITY"
    assert report["exefs"]["markers"]["nvn2_switch2"] is True
    assert "Scenario A" in report["recommended_scenario"]
