# bayo2-ps5-recomp — TDD tests for Sapphire GUI, AppImage/Windows packaging, README, and CREDITS.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify builder/gui.py, make_appimage.py, make_windows_builder.py, README.md, and CREDITS.md."""

from __future__ import annotations

import ast
import py_compile
import re
import zipfile
from pathlib import Path

import pytest

from builder import APP_NAME, PORT_SLUG, TITLE_ID
from scripts import make_appimage, make_windows_builder

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_gui_compiles_ast_sapphire_palette_and_security(tmp_path: Path) -> None:
    gui_path = PROJECT_ROOT / "builder" / "gui.py"
    py_compile.compile(str(gui_path), cfile=str(tmp_path / "gui.pyc"), doraise=True)

    src = gui_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(gui_path))
    assert any(
        isinstance(node, ast.FunctionDef) and node.name == "_build_qt_classes"
        for node in tree.body
    )

    # Title ID & Sapphire Blue & Moonlit Silver palette tokens
    assert TITLE_ID == "PPSA99205"
    for color in ("#06101f", "#0b1c36", "#2585ff", "#5cc8ff", "#e8f1ff"):
        assert color in src.lower(), f"Missing Sapphire/Moonlit palette token {color} in builder/gui.py"

    # Zero prod.keys / .xci / .nsp decryption UI fields
    assert "keys_edit" not in src
    assert "browse_keys" not in src
    assert "*.xci" not in src
    assert "*.nsp" not in src
    assert 'FORBIDDEN_ENCRYPTED_EXTS' in src
    assert '".xci"' in src and '".nsp"' in src

    # _set_busy(True) locks self.stack.setEnabled(False) via setEnabled(not busy)
    busy_match = re.search(r"def _set_busy\(self,.*?\n(?=        def )", src, re.DOTALL)
    assert busy_match is not None
    assert "self.stack.setEnabled(not busy)" in busy_match.group(0)

    # .ffpkg checked by default
    ffpkg_match = re.search(r"self\.chk_ffpkg\s*=\s*QCheckBox\(\).*?self\.chk_ffpkg\.setChecked\(True\)", src, re.DOTALL)
    assert ffpkg_match is not None


def test_readme_is_100pct_english_with_required_sections() -> None:
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")

    # 100% English (no Spanish markers from template)
    for forbidden_es in (
        "Español",
        "Contenido del Esqueleto",
        "Uso Rápido",
        "Licencia y Higiene Legal",
        "Compilar Smoke",
        "Requisitos del Sistema",
    ):
        assert forbidden_es not in readme, f"Spanish text leaked into README.md: {forbidden_es}"

    # Required sections & exact commands
    assert "Disk Space Requirements" in readme
    assert "ps5-kit-v1" in readme
    assert "tar --zstd -xf ps5-kit-v1.tar.zst -C ~/ps5-kit" in readme
    assert "--strip-components=1" not in readme
    assert "bayo2-ps5-recomp/releases/download/ps5-kit-v1/ps5-kit-v1.tar.zst" in readme
    for other_repo in ("bayo3-ps5-recomp", "dkb-ps5-recomp", "totk-ps5-recomp", "oot-ps5-recomp", "orbitals-ps5-recomp"):
        assert other_repo not in readme, f"Cross-repo link leaked into README.md: {other_repo}"

    assert "AppImage" in readme
    assert "WSL2" in readme
    assert "wsl --install --no-distribution" in readme
    assert "NOTICE" in readme
    assert "K0NL/B2recomp" in readme
    assert "GPL-3.0" in readme


def test_credits_md_lists_required_upstream_and_authors() -> None:
    credits = (PROJECT_ROOT / "CREDITS.md").read_text(encoding="utf-8")
    for required in (
        "K0NL/B2recomp",
        "ps5-payload-dev/sdk",
        "PS5_Mesa",
        "UFS2Tool",
        "Cloudiny",
    ):
        assert required in credits, f"Missing required credit in CREDITS.md: {required}"
    assert "Español" not in credits


def test_make_appimage_bundles_required_files_and_rejects_assets(tmp_path: Path) -> None:
    appdir = make_appimage.stage_appdir(
        tmp_path / "AppDir",
        bundle_sdk=False,
        bundle_xlate=False,
        bundle_runtime_lib=False,
    )
    share = appdir / "usr" / "share" / f"{PORT_SLUG}-ps5-recomp"
    for rel in (
        "NOTICE",
        "LICENSE",
        "CREDITS.md",
        "third_party/upstream/LICENSE",
        "third_party/upstream/NOTICE.md",
        "docs/bayo2_shader_variants.tsv",
    ):
        assert (share / rel).exists(), f"Missing bundled AppDir file: {rel}"

    apprun = (appdir / "AppRun").read_text(encoding="utf-8")
    assert 'PYTHONPATH="$SHARE_ROOT:$SHARE_ROOT/_pydeps${PYTHONPATH:+:$PYTHONPATH}"' in apprun

    # Rejection checks
    for bad_rel in (
        "usr/share/bad.nsp",
        "usr/share/bad.xci",
        "usr/share/prod.keys",
        "usr/share/custom.keys",
        "usr/share/eboot.bin",
        "usr/share/shader-cache/shader-cache.pack",
    ):
        bad_file = appdir / bad_rel
        bad_file.parent.mkdir(parents=True, exist_ok=True)
        bad_file.write_bytes(b"BAD")
        with pytest.raises(RuntimeError, match="AppDir hygiene violation"):
            make_appimage.assert_appdir_clean(appdir)
        bad_file.unlink()


def test_make_windows_builder_bundles_legal_notices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    out_zip = tmp_path / "out" / f"{APP_NAME}-legal-test-windows-x64.zip"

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

    make_windows_builder.build(cache, out_zip)
    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
    for doc_name in ("NOTICE", "LICENSE", "CREDITS.md"):
        assert f"{APP_NAME}/{doc_name}" in names
        assert f"{APP_NAME}/project/{doc_name}" in names
