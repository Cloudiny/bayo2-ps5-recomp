# ps5-switch-recomp-template — Parameterized port configuration loader & builder package metadata.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared port metadata loaded from port_config.json so new ports avoid mass hardcoded edits."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

__version__ = "0.2.0"

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_PORT_CONFIG: dict[str, Any] = {
    "version": "0.2.0",
    "slug": "port",
    "title": "Switch Port Template",
    "display_title": "Switch Port Template",
    "app_name": "PS5PortBuilder",
    "title_id": "PPSA99299",
    "upstream_repo": "upstream-pc-recomp",
    "github_repo": "",
    "gamebanana_game_id": 0,
    "default_res": "2560x1440",
    "default_fps_cap": 60,
    "default_hud_pos": "top_right",
    "supports_framegen": True,
    "default_ps_prompts_mod": None,
    "data_slug": "port-ps5",
    "ini_name": "port.ini",
    "runtime_lib": "libportrt_ps5.a",
    "xlate_bin": "port_xlate",
    "env_prefix": "PORT",
    "c_prefix": "port",
    "scenario": "monolithic_platform",
    "code_base": "0x40000000",
    "flexible_memory_bytes": 1073741824,
}


def load_port_config(project_root: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Load and normalize port_config.json from *project_root* (falling back to template defaults)."""
    cfg = dict(DEFAULT_PORT_CONFIG)
    cfg_path = project_root / "port_config.json"
    if cfg_path.is_file():
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            for key, value in loaded.items():
                if value is not None:
                    cfg[key] = value
    slug = str(cfg["slug"]).strip().lower()
    cfg["slug"] = slug
    cfg.setdefault("data_slug", f"{slug}-ps5")
    cfg.setdefault("ini_name", f"{slug}.ini")
    cfg.setdefault("runtime_lib", f"lib{slug}rt_ps5.a")
    cfg.setdefault("xlate_bin", f"{slug}_xlate")
    cfg.setdefault("env_prefix", slug.upper().replace("-", "_"))
    cfg.setdefault("c_prefix", slug.replace("-", "_"))
    return cfg


PORT_CONFIG: dict[str, Any] = load_port_config(PROJECT_ROOT)
__version__ = str(PORT_CONFIG.get("version") or __version__)
PORT_SLUG: str = str(PORT_CONFIG["slug"])
APP_TITLE: str = str(PORT_CONFIG["title"])
DISPLAY_TITLE: str = str(PORT_CONFIG.get("display_title") or APP_TITLE)
APP_NAME: str = str(PORT_CONFIG["app_name"])
TITLE_ID: str = str(PORT_CONFIG["title_id"])
UPSTREAM_REPO_NAME: str = str(PORT_CONFIG["upstream_repo"])
GITHUB_REPO: str = str(PORT_CONFIG.get("github_repo", "") or "").strip()
GITHUB_URL: str = f"https://github.com/{GITHUB_REPO}" if GITHUB_REPO else ""
GAMEBANANA_GAME_ID: int = int(PORT_CONFIG.get("gamebanana_game_id", 0) or 0)
DEFAULT_RES: str = str(PORT_CONFIG.get("default_res", "2560x1440") or "2560x1440")
DEFAULT_FPS_CAP: int = int(PORT_CONFIG.get("default_fps_cap", 60) or 60)
DEFAULT_HUD_POS: str = str(PORT_CONFIG.get("default_hud_pos", "top_right") or "top_right")
SUPPORTS_FRAMEGEN: bool = bool(PORT_CONFIG.get("supports_framegen", True))
DEFAULT_PS_PROMPTS_MOD: dict[str, Any] | None = (
    dict(PORT_CONFIG["default_ps_prompts_mod"])
    if isinstance(PORT_CONFIG.get("default_ps_prompts_mod"), dict)
    else None
)
DATA_SLUG: str = str(PORT_CONFIG["data_slug"])
INI_NAME: str = str(PORT_CONFIG["ini_name"])
RUNTIME_LIB_NAME: str = str(PORT_CONFIG["runtime_lib"])
XLATE_BIN_NAME: str = str(PORT_CONFIG["xlate_bin"])
ENV_PREFIX: str = str(PORT_CONFIG["env_prefix"])
C_PREFIX: str = str(PORT_CONFIG["c_prefix"])
FLEXIBLE_MEMORY_BYTES: int = int(PORT_CONFIG.get("flexible_memory_bytes", 1073741824))

REMOTE_TITLE_ROOT = f"/data/homebrew/{TITLE_ID}"
REMOTE_DATA_ROOT = f"/data/{DATA_SLUG}"


def env_get(suffix: str, default: str = "") -> str:
    """Read `<ENV_PREFIX>_<suffix>` from environment (or legacy `PS5_<suffix>` fallback)."""
    primary = os.environ.get(f"{ENV_PREFIX}_{suffix}", "").strip()
    if primary:
        return primary
    return os.environ.get(f"PS5_{suffix}", default).strip()


__all__ = [
    "APP_NAME",
    "APP_TITLE",
    "C_PREFIX",
    "DATA_SLUG",
    "DEFAULT_FPS_CAP",
    "DEFAULT_HUD_POS",
    "DEFAULT_PORT_CONFIG",
    "DEFAULT_RES",
    "DISPLAY_TITLE",
    "ENV_PREFIX",
    "FLEXIBLE_MEMORY_BYTES",
    "GAMEBANANA_GAME_ID",
    "GITHUB_REPO",
    "GITHUB_URL",
    "INI_NAME",
    "PORT_CONFIG",
    "PORT_SLUG",
    "PROJECT_ROOT",
    "REMOTE_DATA_ROOT",
    "REMOTE_TITLE_ROOT",
    "RUNTIME_LIB_NAME",
    "SUPPORTS_FRAMEGEN",
    "TITLE_ID",
    "UPSTREAM_REPO_NAME",
    "XLATE_BIN_NAME",
    "__version__",
    "env_get",
    "load_port_config",
]
