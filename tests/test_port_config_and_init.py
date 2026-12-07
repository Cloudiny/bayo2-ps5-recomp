# ps5-switch-recomp-template — Tests for port_config.json and init_new_port.py bootstrap.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify new isolated port repositories can be initialized cleanly and tested independently."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from builder import DEFAULT_PORT_CONFIG, PORT_CONFIG, load_port_config
from scripts import init_new_port

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_port_config_schema_and_consistency() -> None:
    cfg = load_port_config(PROJECT_ROOT)
    for key in DEFAULT_PORT_CONFIG:
        assert key in cfg
        if key == "default_ps_prompts_mod":
            assert cfg[key] is None or isinstance(cfg[key], dict)
        else:
            assert cfg[key] is not None
    assert cfg["slug"]
    assert cfg["data_slug"] == f"{cfg['slug']}-ps5"
    assert cfg["ini_name"] == f"{cfg['slug']}.ini"
    assert PORT_CONFIG["app_name"].startswith("PS5")


def test_init_new_port_creates_isolated_git_repo(tmp_path: Path) -> None:
    target = tmp_path / "mk8-ps5-recomp"
    rc = init_new_port.main(
        [
            "--slug",
            "mk8",
            "--title",
            "Mario Kart 8 Deluxe",
            "--title-id",
            "PPSA99210",
            "--upstream-repo",
            "mk8-pc-recomp",
            "--scenario",
            "monolithic_platform",
            "--code-base",
            "0x40000000",
            "--fmem-mib",
            "1024",
            "--out",
            str(target),
            "--git-init",
        ]
    )
    assert rc == 0

    cfg = load_port_config(target)
    assert cfg["slug"] == "mk8"
    assert cfg["title"] == "Mario Kart 8 Deluxe"
    assert cfg["title_id"] == "PPSA99210"
    assert cfg["app_name"] == "PS5Mk8Builder"
    assert cfg["data_slug"] == "mk8-ps5"
    assert cfg["ini_name"] == "mk8.ini"
    assert cfg["runtime_lib"] == "libmk8rt_ps5.a"
    assert cfg["xlate_bin"] == "mk8_xlate"
    assert cfg["env_prefix"] == "MK8"
    assert cfg["flexible_memory_bytes"] == 1024 * 1024 * 1024

    caps = json.loads((target / "docs" / "ps5_vk_caps.json").read_text(encoding="utf-8"))
    assert caps["title_id"] == "PPSA99210"
    assert (target / "PORT_BOOTSTRAP.md").is_file()
    assert (target / "ps5" / "port_plat_ps5.h").is_file()
    assert (target / "scripts" / "build_port_ps5.py").is_file()

    git_res = subprocess.run(
        ["git", "-C", str(target), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert git_res.stdout.strip() == "true"
