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


def test_vendored_vulkan_headers_define_anti_lag_and_win_stage(tmp_path: Path) -> None:
    from scripts.build_bayo2_ps5 import stage_ps5_includes

    vk_core = PROJECT_ROOT / "third_party" / "vulkan-headers" / "include" / "vulkan" / "vulkan_core.h"
    assert vk_core.is_file(), f"Missing vendored Vulkan headers: {vk_core}"
    txt = vk_core.read_text(encoding="utf-8", errors="ignore")
    assert "PFN_vkAntiLagUpdateAMD" in txt
    assert "VkAntiLagDataAMD" in txt

    staged = stage_ps5_includes(tmp_path)
    assert (staged / "vulkan").resolve() == (PROJECT_ROOT / "third_party" / "vulkan-headers" / "include" / "vulkan").resolve()
    assert (staged / "vk_video").resolve() == (PROJECT_ROOT / "third_party" / "vulkan-headers" / "include" / "vk_video").resolve()


def test_compile_prewarm_tool_falls_back_to_glslang_cli_on_link_failure(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    from scripts import prepare_bayo2_shaders as pbs

    orig_is_file = Path.is_file

    def fake_is_file(self: Path) -> bool:
        if str(self) == "/usr/include/glslang/Include/glslang_c_interface.h":
            return True
        if str(self) == "/usr/include/shaderc/shaderc.h":
            return False
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", fake_is_file)
    monkeypatch.setattr(pbs.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("clang", "glslangValidator") else None)

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if "-lglslang" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "undefined reference to glslang::InitializeProcess")
        assert "-DBAYO2_USE_GLSLANG_CLI" in cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(pbs.subprocess, "run", fake_run)
    out = pbs.compile_prewarm_tool(out_dir=tmp_path)
    assert out == tmp_path.resolve() / "bayo2_shader_prewarm"
    assert len(calls) == 2
    assert "-lglslang" in calls[0]
    assert "-DBAYO2_USE_GLSLANG_CLI" in calls[1]
