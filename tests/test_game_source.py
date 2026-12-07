# ps5-switch-recomp-template — Unit tests for self-contained game source resolver.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for builder/game_source.py and internal builder.nup_unpack."""

from __future__ import annotations

import tarfile
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from builder.game_source import (
    EXEFS_REQUIRED,
    is_supported_game_file,
    locate_extracted_dump,
    resolve_game_source,
)


def _create_fake_dump(root: Path) -> Path:
    exefs = root / "exefs"
    romfs = root / "romfs"
    exefs.mkdir(parents=True, exist_ok=True)
    romfs.mkdir(parents=True, exist_ok=True)
    for name in EXEFS_REQUIRED:
        (exefs / name).write_bytes(b"FAKE")
    return root


def test_supported_extensions() -> None:
    for ext in (".nup", ".nx", ".xci", ".nsp", ".zip", ".7z", ".tar", ".tar.gz", ".tgz", ".tar.xz"):
        assert is_supported_game_file(Path(f"game{ext}"))
    assert not is_supported_game_file(Path("readme.txt"))
    assert not is_supported_game_file(Path("cover.png"))


def test_resolve_unpacked_folder_direct_and_nested(tmp_path: Path) -> None:
    direct = _create_fake_dump(tmp_path / "direct")
    assert resolve_game_source(direct, work_dir=tmp_path / "work") == direct

    outer = tmp_path / "outer"
    nested = _create_fake_dump(outer / "SampleGame")
    assert locate_extracted_dump(outer) == nested
    assert resolve_game_source(outer, work_dir=tmp_path / "work") == nested


def test_resolve_zip_archive_and_reuse_cache(tmp_path: Path) -> None:
    src = _create_fake_dump(tmp_path / "src_dump")
    zip_path = tmp_path / "game_dump.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for p in src.rglob("*"):
            if p.is_file():
                zf.write(p, arcname=str(Path("GAME") / p.relative_to(src)))

    logs: list[str] = []
    work = tmp_path / "work"
    resolved = resolve_game_source(zip_path, work_dir=work, log_cb=logs.append)
    assert (resolved / "exefs" / "main").is_file()

    logs2: list[str] = []
    resolved2 = resolve_game_source(zip_path, work_dir=work, log_cb=logs2.append)
    assert resolved2 == resolved
    assert any("Reusing already-extracted" in line for line in logs2)


def test_resolve_zip_rejects_path_traversal(tmp_path: Path) -> None:
    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "nope")

    with pytest.raises(ValueError, match="Unsafe zip member path"):
        resolve_game_source(bad_zip, work_dir=tmp_path / "work")


def test_resolve_tar_gz_archive(tmp_path: Path) -> None:
    src = _create_fake_dump(tmp_path / "tar_src")
    tar_path = tmp_path / "game_dump.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(src, arcname="GAME")

    resolved = resolve_game_source(tar_path, work_dir=tmp_path / "work")
    assert (resolved / "exefs" / "main.npdm").is_file()


def test_resolve_nup_uses_internal_unpacker_without_external_scripts(tmp_path: Path) -> None:
    nup_file = tmp_path / "sample.nup"
    nup_file.write_bytes(b"NUP\x01")
    work = tmp_path / "work"

    def _fake_unpack(src: Path, out: Path, **_kwargs: object) -> dict[str, object]:
        assert src == nup_file
        _create_fake_dump(out)
        return {"status": "ok"}

    with mock.patch("builder.game_source.unpack_container", side_effect=_fake_unpack):
        resolved = resolve_game_source(nup_file, work_dir=work)
        assert (resolved / "exefs" / "main").is_file()


def test_resolve_xci_invokes_hactool_when_available(tmp_path: Path) -> None:
    xci_file = tmp_path / "game.xci"
    xci_file.write_bytes(b"XCI0")
    keys = tmp_path / "prod.keys"
    keys.write_text("header_key = 00\n", encoding="utf-8")
    work = tmp_path / "work"

    def _fake_hactool(cmd: list[str], **_kwargs: object) -> mock.Mock:
        assert "-t" in cmd and "xci" in cmd
        exefs_dir = Path(cmd[cmd.index("--exefsdir") + 1])
        romfs_dir = Path(cmd[cmd.index("--romfsdir") + 1])
        _create_fake_dump(exefs_dir.parent)
        romfs_dir.mkdir(parents=True, exist_ok=True)
        return mock.Mock(returncode=0, stdout="", stderr="")

    with (
        mock.patch("shutil.which", return_value="/usr/bin/hactool"),
        mock.patch("subprocess.run", side_effect=_fake_hactool),
    ):
        resolved = resolve_game_source(xci_file, work_dir=work, keys_path=keys)
        assert (resolved / "exefs" / "main").is_file()
