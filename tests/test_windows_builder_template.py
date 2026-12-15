"""Unit tests for parameterized Windows Builder & WSL2 packaging in the template."""
from __future__ import annotations

import re
import zipfile
from pathlib import Path
import pytest

from builder import APP_NAME, ENV_PREFIX, bundled_sdk
from scripts import make_windows_builder, prepare_private_wsl_image


def test_windows_runtime_lock_digests() -> None:
    lines = [
        line.strip()
        for line in make_windows_builder.LOCK.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert len(lines) >= 6
    for line in lines:
        digest, url = line.split()
        assert re.fullmatch(r"[0-9a-f]{64}", digest)
        assert url.startswith("https://")


def test_make_windows_builder_version_resource_and_cli() -> None:
    assert make_windows_builder._parse_version_tuple("0.2.3") == (0, 2, 3)
    assert make_windows_builder._parse_version_tuple("1.4.2rc1") == (1, 4, 2)
    blob = make_windows_builder.version_resource(0x0409, {"LegalCopyright": "GPL-3.0-or-later"})
    assert APP_NAME.encode("utf-16-le") in blob
    assert "VS_VERSION_INFO".encode("utf-16-le") in blob

    with pytest.raises(SystemExit):
        make_windows_builder.main(["--rootfs", "/tmp/only-rootfs.tar"])


def test_prepare_private_wsl_image_parameterization() -> None:
    setup = prepare_private_wsl_image.build_factory_setup("mygame")
    assert "mygame-builder-factory-v1" in setup
    assert "mygame-builder-image-v2" in setup
    assert "default=mygame" in setup
    assert "v1.4.321" in setup


def test_bundled_sdk_url_and_missing_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"{ENV_PREFIX}_PS5_KIT_URL", "https://example.invalid/ps5-kit-v1.tar.zst")
    assert bundled_sdk.default_sdk_url() == "https://example.invalid/ps5-kit-v1.tar.zst"
    assert bundled_sdk.installed_sdk() is None


def test_make_windows_builder_synthetic_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    out_zip = tmp_path / "out" / f"{APP_NAME}-test-windows-x64.zip"

    # Build tiny synthetic archives matching windows_runtime.lock filenames.
    lock_entries = []
    for idx, line in enumerate(make_windows_builder.LOCK.read_text(encoding="utf-8").splitlines()):
        if not line.strip() or line.strip().startswith("#"):
            continue
        _, url = line.split()
        fname = url.rsplit("/", 1)[-1]
        zpath = cache / fname
        with zipfile.ZipFile(zpath, "w") as zf:
            if fname.startswith("distlib-"):
                zf.writestr("distlib/w64.exe", b"MZ-SYNTHETIC-STUB")
                zf.writestr("distlib-0.4.4.dist-info/licenses/LICENSE.txt", b"PSF License\n")
            else:
                zf.writestr(f"stub_{idx}.txt", b"ok\n")
        lock_entries.append((make_windows_builder._file_sha256(zpath), url))

    fake_lock = tmp_path / "windows_runtime.lock"
    fake_lock.write_text("\n".join(f"{d} {u}" for d, u in lock_entries) + "\n", encoding="utf-8")
    monkeypatch.setattr(make_windows_builder, "LOCK", fake_lock)
    monkeypatch.setattr(
        make_windows_builder,
        "brand_launcher",
        lambda stub, _icon, launcher: launcher.write_bytes(stub),
    )

    result = make_windows_builder.build(cache, out_zip)
    assert result == out_zip
    assert out_zip.is_file()
    sha_file = Path(f"{out_zip}.sha256")
    assert sha_file.is_file()
    expected_sha = make_windows_builder._file_sha256(out_zip)
    assert sha_file.read_text(encoding="ascii").startswith(expected_sha)

    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
    assert f"{APP_NAME}/{APP_NAME}.exe" in names
    assert f"{APP_NAME}/RUNTIME-NOTICES.txt" in names
    assert f"{APP_NAME}/distlib-LICENSE.txt" in names
    assert f"{APP_NAME}/runtime/python314._pth" in names
    assert f"{APP_NAME}/project/port_config.json" in names


def test_gamebanana_extract_archive_uses_windows_tar_fallback(tmp_path: Path, monkeypatch) -> None:
    from builder import gamebanana

    archive = tmp_path / "bayo2_switch_ds4.7z"
    archive.write_bytes(b"7z-dummy")
    dest = tmp_path / "out"
    captured: list[list[str]] = []

    monkeypatch.setattr(gamebanana.os, "name", "nt")
    monkeypatch.setattr(
        gamebanana.shutil,
        "which",
        lambda name: r"C:\Windows\System32\tar.exe" if name == "tar" else None,
    )

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd, **_kw):
        captured.append(list(cmd))
        return _Proc()

    monkeypatch.setattr(gamebanana.subprocess, "run", _fake_run)
    gamebanana._extract_archive(archive, dest)
    assert captured == [[r"C:\Windows\System32\tar.exe", "-xf", str(archive), "-C", str(dest)]]


def test_wsl_entry_defaults_include_prompts_false() -> None:
    src = (Path(__file__).resolve().parents[1] / "builder" / "wsl_entry.py").read_text(encoding="utf-8")
    assert 'options.get("include_prompts", False)' in src
