# SPDX-License-Identifier: GPL-3.0-or-later
"""TDD tests for Sapphire PS5 Control Deck, alpha-blended panel compositor, and optional 2X FrameGen."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PS5_DIR = REPO_ROOT / "ps5"

HUD_MENU_CPP = PS5_DIR / "hud_menu_ps5.cpp"
PANEL_BLEND_CPP = PS5_DIR / "panel_blend_ps5.cpp"
PANEL_BLEND_SPV_H = PS5_DIR / "panel_blend_ps5_spv.h"
FRAMEGEN_CPP = PS5_DIR / "framegen_ps5.cpp"
FRAMEGEN_SPV_H = PS5_DIR / "framegen_ps5_spv.h"

ALL_HUD_FILES = (
    HUD_MENU_CPP,
    PANEL_BLEND_CPP,
    PANEL_BLEND_SPV_H,
    FRAMEGEN_CPP,
    FRAMEGEN_SPV_H,
)


def _extract_brace_block(src: str, anchor: str) -> str:
    idx = src.find(anchor)
    assert idx != -1, f"Anchor not found: {anchor}"
    start = src.find("{", idx)
    assert start != -1, f"Opening brace not found after: {anchor}"
    depth = 0
    for pos in range(start, len(src)):
        ch = src[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start : pos + 1]
    raise AssertionError(f"Unbalanced braces for: {anchor}")


def test_hud_files_exist_and_collected_by_build_pipeline() -> None:
    for path in ALL_HUD_FILES:
        assert path.is_file(), f"Missing HUD/compositor/FrameGen source: {path}"

    import scripts.build_bayo2_ps5 as build_mod

    sources = build_mod.collect_ps5_runtime_sources(REPO_ROOT)
    names = {p.name for p in sources}
    for cpp_name in ("hud_menu_ps5.cpp", "panel_blend_ps5.cpp", "framegen_ps5.cpp"):
        assert cpp_name in names, f"collect_ps5_runtime_sources() must pick up {cpp_name}"


@pytest.mark.parametrize(
    ("src_path", "expected_defined_syms"),
    [
        (
            HUD_MENU_CPP,
            {
                "bayo2_ps5_hud_process_pad",
                "bayo2_ps5_settings_panel",
                "bayo2_ps5_settings_panel_open",
                "bayo2_ps5_hud_position",
                "bayo2_ps5_boot_toast",
                "bayo2_ps5_hud_note_fg_frame",
                "bayo2_ps5_hud_audio_volume_pct",
                "bayo2_ps5_hud_render_scale",
                "bayo2_ps5_hud_fps_cap",
                "bayo2_ps5_hud_framegen_mode",
                "bayo2_ps5_hud_swap_confirm",
                "menu_toggle",
                "menu_perf_cycle",
                "menu_is_open",
            },
        ),
        (
            PANEL_BLEND_CPP,
            {
                "bayo2_ps5_panel_alpha_blend",
                "bayo2_ps5_panel_alpha_blend_slot",
                "bayo2_ps5_panel_release_slot",
            },
        ),
        (
            FRAMEGEN_CPP,
            {
                "bayo2_ps5_framegen_reset",
                "bayo2_ps5_framegen_round_refresh_hz",
                "bayo2_ps5_framegen_refresh_allows_2x",
                "bayo2_ps5_framegen_maybe_present_mid",
            },
        ),
    ],
)
def test_hud_cpp_units_cross_compile_prospero_zero_warnings(
    tmp_path: Path,
    src_path: Path,
    expected_defined_syms: set[str],
) -> None:
    assert src_path.is_file(), f"Missing {src_path}"
    import scripts.build_bayo2_ps5 as build_mod

    sdk_dir = REPO_ROOT / "third_party" / "ps5-sdk"
    clang = sdk_dir / "tools" / "bin" / "clang"
    nm = sdk_dir / "tools" / "bin" / "llvm-nm"
    assert clang.is_file(), f"Missing ps5-kit clang at {clang}"
    assert nm.is_file(), f"Missing ps5-kit llvm-nm at {nm}"

    stage_inc = build_mod.stage_ps5_includes(tmp_path)
    cc_args = build_mod.build_ps5_cc_args(
        sdk_dir,
        stage_inc,
        tu_kind="hud_cpp",
        src_path=src_path,
    )

    assert "-std=c++20" in cc_args
    assert "-femulated-tls" in cc_args
    assert cc_args[cc_args.index("-target") + 1] == "x86_64-sie-ps5"
    assert "/usr/include" not in " ".join(cc_args)

    obj_path = tmp_path / f"{src_path.stem}.o"
    res = subprocess.run(
        cc_args + ["-Werror", "-c", str(src_path), "-o", str(obj_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    output = f"{res.stdout}\n{res.stderr}"
    assert res.returncode == 0, f"Cross-compile failed for {src_path.name}:\n{output}"
    assert "warning:" not in output.lower(), f"Compiler warnings in {src_path.name}:\n{output}"
    assert obj_path.is_file()
    assert obj_path.read_bytes()[:4] == b"\x7fELF"

    nm_def = subprocess.run(
        [str(nm), "--defined-only", str(obj_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    defined = {line.split()[-1] for line in nm_def.stdout.splitlines() if line.strip()}
    missing = sorted(expected_defined_syms - defined)
    assert not missing, f"Missing expected C symbols in {obj_path.name}: {missing}"

    nm_all = subprocess.run(
        [str(nm), str(obj_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "_ZN2nx" not in nm_all.stdout, f"{src_path.name} must not depend on nx:: C++ namespaces"


def test_hud_menu_sapphire_palette_english_ascii_and_hygiene() -> None:
    for path in ALL_HUD_FILES:
        assert path.is_file(), f"Missing {path}"
        text = path.read_text(encoding="utf-8")
        # 100% ASCII across all HUD/panel/framegen source files (no em-dash, bullet, or non-ASCII chars)
        non_ascii = [(i, ch) for i, ch in enumerate(text) if ord(ch) >= 128]
        assert not non_ascii, f"Non-ASCII character(s) found in {path.name}: {non_ascii[:5]}"
        # Zero leaked bayo3 / literal game-name / forbidden template tokens
        for forbidden in ("bayo3", "bayonetta", "umbran", "ppsa99204"):
            assert not re.search(rf"\b{re.escape(forbidden)}\b", text, re.IGNORECASE), (
                f"Forbidden token '{forbidden}' found in {path.name}"
            )
        assert "nx::" not in text, f"Forbidden nx:: namespace found in {path.name}"

    hud_text = HUD_MENU_CPP.read_text(encoding="utf-8")
    assert "BAYO2" in hud_text
    assert "bayo2.ini" in hud_text

    # Distinct Sapphire Blue & Moonlit Silver palette (and no Bayo3 violet/gold constants)
    assert "kSapphire" in hud_text
    assert "kSilver" in hud_text or "kMoonlit" in hud_text
    for bayo3_hex in ("0xc7, 0x7d, 0xff", "0x9d, 0x4e, 0xdd", "0xf6, 0xd8, 0x89", "0xc4, 0x9b, 0x45"):
        assert bayo3_hex not in hud_text.lower(), f"Bayo3 violet/gold palette byte {bayo3_hex} leaked into hud_menu_ps5.cpp"

    # 100% English UI labels (no Spanish menu strings from Bayo3)
    for spanish in ("ESPANOL", "HUD DE FPS", "VOLUMEN AUDIO", "RESOLUCION", "MODO DE FPS", "IDIOMA", "SALIR AL INICIO"):
        assert spanish not in hud_text, f"Non-English UI string '{spanish}' must not appear in hud_menu_ps5.cpp"


def test_hud_menu_boot_toast_footer_and_compact_hud_attribution() -> None:
    assert HUD_MENU_CPP.is_file(), f"Missing {HUD_MENU_CPP}"
    hud_text = HUD_MENU_CPP.read_text(encoding="utf-8")

    # Discrete 4.5s boot toast (3.5s solid + 1.0s fade) with GITHUB.COM/CLOUDINY
    assert re.search(r"kBootToastHoldSec\s*=\s*3\.5", hud_text)
    assert re.search(r"kBootToastTotalSec\s*=\s*4\.5", hud_text)

    toast_fn = _extract_brace_block(hud_text, "void render_boot_toast_locked(")
    assert "GITHUB.COM/CLOUDINY" in toast_fn

    menu_fn = _extract_brace_block(hud_text, "void render_menu_locked(")
    assert "GITHUB.COM/CLOUDINY" in menu_fn

    compact_hud_fn = _extract_brace_block(hud_text, "void render_hud_locked(")
    assert "GITHUB" not in compact_hud_fn.upper()
    assert "CLOUDINY" not in compact_hud_fn.upper()
    assert "res_tag" in compact_hud_fn, "Compact FPS HUD must show active resolution badge"


def test_hud_menu_defaults_positions_autosave_and_close_rules() -> None:
    assert HUD_MENU_CPP.is_file(), f"Missing {HUD_MENU_CPP}"
    hud_text = HUD_MENU_CPP.read_text(encoding="utf-8")

    # Defaults: frame_gen = 0, fps_cap = 60, render_res = 2560x1440, 5-pos HUD default TR
    assert re.search(r"g_bayo2_ps5_framegen_mode\s*\{\s*0\s*\}", hud_text)
    assert re.search(r"g_bayo2_ps5_fps_cap\s*\{\s*60\s*\}", hud_text)
    assert '"2560x1440"' in hud_text
    assert '"1920x1080"' in hud_text
    assert '"3840x2160"' in hud_text
    assert '"1080P"' in hud_text
    assert '"1440P"' in hud_text
    assert '"4K"' in hud_text
    assert re.search(r"g_res_idx\s*=\s*1\b", hud_text), "Default resolution index must select 2560x1440 (1440P)"

    # 5-position FPS HUD: OFF / TL / TR / BL / BR, default TR
    for pos_label in ('"OFF"', '"TL"', '"TR"', '"BL"', '"BR"'):
        assert pos_label in hud_text, f"Missing 5-pos FPS HUD label {pos_label}"
    assert "top_center" not in hud_text, "Bayo2 uses 5-position HUD (OFF / TL / TR / BL / BR), not top_center"

    # Auto-save bayo2.ini on every setting change
    pad_fn = _extract_brace_block(hud_text, "int bayo2_ps5_hud_process_pad(")
    assert "if (dirty)" in pad_fn and "save_ps5_ini_locked()" in pad_fn
    save_fn = _extract_brace_block(hud_text, "void save_ps5_ini_locked(")
    assert "bayo2.ini" in save_fn
    assert "frame_gen = %d" in save_fn

    # Closes on Circle or repeating L1+R1+Options, NEVER on Options alone
    assert "(kBtnL1 | kBtnR1 | kBtnOptions)" in pad_fn
    assert "kBtnCircle" in pad_fn
    assert re.search(r"pressed\s*&\s*kBtnCircle", pad_fn), "Circle must close the Control Deck"
    assert not re.search(r"pressed\s*&\s*kBtnOptions(?!\s*\))", pad_fn), "Options alone must never toggle/close menu"


def test_panel_blend_recreates_image_view_on_resize_and_framegen_guards() -> None:
    assert PANEL_BLEND_CPP.is_file(), f"Missing {PANEL_BLEND_CPP}"
    pb_text = PANEL_BLEND_CPP.read_text(encoding="utf-8")

    blend_fn = _extract_brace_block(pb_text, "bool bayo2_ps5_panel_alpha_blend_slot(")
    assert "slot.w != panel_w || slot.h != panel_h" in blend_fn
    assert "DestroyImageView" in blend_fn
    assert "CreateImageView" in blend_fn
    assert "UpdateDescriptorSets" in blend_fn

    assert FRAMEGEN_CPP.is_file(), f"Missing {FRAMEGEN_CPP}"
    fg_text = FRAMEGEN_CPP.read_text(encoding="utf-8")
    assert "(rate_mhz + 500u) / 1000u" in fg_text
    assert "BindImageMemory" in fg_text

    # Every vkBindImageMemory / vkBindBufferMemory invocation must check VkResult != VK_SUCCESS
    bind_calls = re.findall(r"[^\n]*(?:BindImageMemory|BindBufferMemory)\s*\([^;]+;", fg_text)
    assert bind_calls, "Expected at least one BindImageMemory call in framegen_ps5.cpp"
    for call in bind_calls:
        assert "!= VK_SUCCESS" in call or "== VK_SUCCESS" in call, (
            f"Unchecked VkBind*Memory return value in framegen_ps5.cpp: {call}"
        )
