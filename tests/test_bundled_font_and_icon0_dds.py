"""Regression tests for bundled fallback font (Issue #1 SIGSYS fix) and icon0.dds."""

from __future__ import annotations

from pathlib import Path

from builder import PROJECT_ROOT
from builder.cli import PROJECT_ROOT as CLI_PROJECT_ROOT


def test_bundled_dejavu_font_present_and_valid_ttf() -> None:
    font = PROJECT_ROOT / "builder" / "assets" / "DejaVuSans.ttf"
    assert font.is_file(), f"Missing bundled fallback font: {font}"
    data = font.read_bytes()
    assert len(data) > 100_000
    assert data[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"true")
    assert CLI_PROJECT_ROOT == PROJECT_ROOT


def test_win32_compat_creates_data_root_before_subdirs() -> None:
    src = (PROJECT_ROOT / "ps5" / "win32_compat_ps5.c").read_text(encoding="utf-8")
    assert "(void)mkdir(root, 0777);" in src
