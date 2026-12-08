"""Bootstrap verification tests for bayo2-ps5-recomp."""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_port_config_fields() -> None:
    cfg = json.loads((REPO_ROOT / "port_config.json").read_text(encoding="utf-8"))
    assert cfg["slug"] == "bayo2"
    assert cfg["title"] == "Bayonetta 2"
    assert cfg["display_title"] == "Bayonetta 2 (PS5)"
    assert cfg["title_id"] == "PPSA99205"
    assert cfg["upstream_repo"] == "upstream"
    assert cfg["env_prefix"] == "BAYO2"
    assert cfg["flexible_memory_bytes"] == 1073741824
    assert cfg["default_res"] == "2560x1440"
    assert cfg["default_fps_cap"] == 60
    assert cfg["supports_framegen"] is False
    assert cfg["gamebanana_game_id"] == 6745
    assert cfg["default_ps_prompts_mod"]["mod_id"] == 360121
    assert cfg["default_ps_prompts_mod"]["file_id"] == 872919
    assert cfg["github_repo"] == "Cloudiny/bayo2-ps5-recomp"
    assert cfg["github_url"] == "https://github.com/Cloudiny/bayo2-ps5-recomp"


def test_third_party_upstream_vendored_cleanly() -> None:
    upstream = REPO_ROOT / "third_party" / "upstream"
    assert upstream.is_dir()
    assert (upstream / "lifter" / "recomp_eh.py").is_file()
    assert (upstream / "runtime" / "linux" / "win32_compat.c").is_file()
    assert (upstream / "runtime" / "mx_translate.c").is_file()
    assert (upstream / "LICENSE").is_file()

    assert not (upstream / ".git").exists()
    assert not (upstream / "launcher").exists()

    forbidden_suffixes = {".nsp", ".xci", ".keys"}
    for path in upstream.rglob("*"):
        assert path.name != "eboot.bin", f"Forbidden game binary found: {path}"
        assert path.suffix.lower() not in forbidden_suffixes, f"Forbidden asset found: {path}"


def test_notice_contains_required_attributions() -> None:
    notice_path = REPO_ROOT / "NOTICE"
    assert notice_path.is_file()
    text = notice_path.read_text(encoding="utf-8")
    assert "Section 7(b)" in text
    assert "github.com/Cloudiny" in text
    assert "K0NL/B2recomp" in text


def test_gitignore_hygiene_patterns() -> None:
    gitignore_path = REPO_ROOT / ".gitignore"
    assert gitignore_path.is_file()
    lines = {
        line.strip()
        for line in gitignore_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    required_patterns = {
        "docs/GOLDEN_RULE*.md",
        "docs/*PLAN*.md",
        "docs/superpowers/",
        ".superpowers/",
        "build/",
        "out/",
        "*.ffpkg",
        "*.pack",
        "*.spv",
        "eboot.bin",
        "exefs/",
        "romfs/",
        "third_party/ps5-sdk",
        ".venv/",
    }
    missing = sorted(required_patterns - lines)
    assert not missing, f"Missing .gitignore patterns: {missing}"
