#!/usr/bin/env python3
# ps5-switch-recomp-template — Parameterized PS5 INI generator from verified Vulkan caps.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Generate port.ini locked to verified RADV NAVI21 capabilities, storage root, and FrameGen."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder import (  # noqa: E402
    DATA_SLUG,
    INI_NAME,
    PORT_SLUG,
    TITLE_ID,
    UPSTREAM_REPO_NAME,
    XLATE_BIN_NAME,
)
from builder.ftp_deploy import SUPPORTED_STORAGE_ROOTS, normalize_storage_root  # noqa: E402

DEFAULT_CAPS_PATH = PROJECT_ROOT / "docs" / "ps5_vk_caps.json"
DEFAULT_OUT_PATH = Path(f"/data/{DATA_SLUG}/{INI_NAME}")

VALID_RES = ("1920x1080", "2560x1440", "3840x2160")
VALID_HZ = (60, 120)
VALID_FRAME_GEN = ("off", "fsr3")
VALID_HUD_POS = ("top_right", "top_center", "top_left", "bottom_left", "bottom_right", "off")


def _detect_default_xlate_id() -> str | None:
    for path in (
        PROJECT_ROOT / "build" / "xlate" / f"{XLATE_BIN_NAME}.id",
        PROJECT_ROOT / "build" / "shader-cache" / f"{XLATE_BIN_NAME}.id",
    ):
        if path.is_file():
            raw = path.read_text(encoding="ascii", errors="ignore").strip().lower()
            if len(raw) == 64 and all(c in "0123456789abcdef" for c in raw):
                return raw
    return None


def generate_ps5_ini(
    caps: dict[str, Any],
    res: str = "2560x1440",
    hz: int = 60,
    frame_gen: str = "fsr3",
    *,
    fps_hud: bool = True,
    fps_hud_pos: str = "top_right",
    packed_romfs: bool = True,
    xlate_id: str | None = None,
    storage_root: str = "/data",
) -> str:
    """Render a hardware-safe PS5 runtime INI string."""
    if res not in VALID_RES:
        raise ValueError(f"Unsupported --res {res!r}; expected one of {VALID_RES}")
    if hz not in VALID_HZ:
        raise ValueError(f"Unsupported --hz {hz!r}; expected one of {VALID_HZ}")
    if frame_gen not in VALID_FRAME_GEN:
        raise ValueError(f"Unsupported --frame-gen {frame_gen!r}; expected one of {VALID_FRAME_GEN}")
    if fps_hud_pos not in VALID_HUD_POS:
        raise ValueError(f"Unsupported --fps-hud-pos {fps_hud_pos!r}; expected one of {VALID_HUD_POS}")
    hud_enabled = bool(fps_hud) and fps_hud_pos != "off"
    norm_storage = normalize_storage_root(storage_root)
    data_root = f"{norm_storage}/{DATA_SLUG}"

    resolved_xlate_id = (
        xlate_id.strip().lower()
        if isinstance(xlate_id, str) and xlate_id.strip()
        else _detect_default_xlate_id()
    )
    if resolved_xlate_id is not None and not (
        len(resolved_xlate_id) == 64 and all(c in "0123456789abcdef" for c in resolved_xlate_id)
    ):
        raise ValueError(f"Invalid xlate_id {resolved_xlate_id!r}; expected 64-char hex SHA-256")

    ext_mem = caps.get("ext_mem_host", {})
    uma_status = str(ext_mem.get("status", "UNKNOWN"))
    shadow_on = int(ext_mem.get("shadow_on", 0))
    uma_zero_copy = uma_status == "UMA_ZERO_COPY_OK" and shadow_on == 0
    memory_mode = "import" if uma_zero_copy else "mirror"

    gpu_name = str(caps.get("gpu", "PlayStation 5 GPU (RADV NAVI21)"))
    firmware = str(caps.get("firmware", "unknown"))
    vulkan_api = str(caps.get("vulkan_api", "1.4"))
    mem_mib = caps.get("memory_mib", {})
    direct_total = int(mem_mib.get("direct_total", 12016))
    flexible_free = int(mem_mib.get("flexible_free", 696))

    if frame_gen == "fsr3":
        fg_value = "2x"
        fg_by_value = "fsr3"
        vk_present_value = "mailbox"
        fps_limit_value = "60" if hz == 120 else "30"
    else:
        fg_value = "off"
        fg_by_value = "builtin"
        vk_present_value = "fifo"
        fps_limit_value = str(hz)

    lines = [
        f"# {PORT_SLUG}-ps5-recomp — PS5 Fat/Slim configuration ({data_root}/{INI_NAME})",
        f"# Title ID: {TITLE_ID} | Upstream: {UPSTREAM_REPO_NAME} | Profile: {caps.get('ps5_profile', 'fat_slim_attr3_0x140040')}",
        f"# GPU: {gpu_name} | Vulkan {vulkan_api} | FW {firmware}",
        f"# Memory: {direct_total} MiB DMEM / {flexible_free} MiB FMEM free | ext_mem_host={uma_status} (shadow_on={shadow_on})",
        "",
        "[display]",
        "device_profile = desktop",
        "window_mode = fullscreen",
        "fullscreen = 1",
        "splash = 0",
        "console = 0",
        f"window_size = {res}",
        f"output_res = {res}",
        "scene_res = auto",
        "upscaler = fsr3",
        "dlss_mode = quality",
        "window_filter = fsr1",
        "sharpness = 80",
        f"frame_gen = {fg_value}",
        f"frame_gen_by = {fg_by_value}",
        f"vk_present = {vk_present_value}",
        "assume_focus = 1",
        "",
        "[frame rate]",
        f"fps_limit = {fps_limit_value}",
        "realtime = 1",
        "highfps_fix = 1",
        "",
        "[performance]",
        "async_preempt = 0",
        "replay_threads = 0",
        "gpl = 0",
        "pipe_sync = 1",
        "feedback = restart",
        "astc_bc = 1",
        "astc_bc1 = 1",
        "vk_subgroup_pin = 1",
        f"memory = {memory_mode}",
        "mirror_budget = 1536",
        "mem_avail_reserve_mb = 220",
        "vram_headroom = 0",
        f"shader_cache = {data_root}/shader-cache",
        f"pipeline_cache = {data_root}/pipeline-cache.bin",
    ]
    if resolved_xlate_id is not None:
        lines.append(f"xlate_id = {resolved_xlate_id}")
    lines += [
        "",
        "[input]",
        "pad_prompts = playstation",
        "",
        "[overlay]",
        f"fps_hud = {1 if hud_enabled else 0}",
        f"fps_hud_pos = {fps_hud_pos}",
        "",
        "[files]",
        f"# romfs_dir = {data_root}/game/romfs" if packed_romfs else f"romfs_dir = {data_root}/game/romfs",
        f"romfs_mods = {data_root}/mods",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Generate {INI_NAME} from verified PS5 Vulkan caps.")
    parser.add_argument("--caps", type=Path, default=DEFAULT_CAPS_PATH)
    parser.add_argument("--res", choices=VALID_RES, default="2560x1440")
    parser.add_argument("--hz", type=int, choices=VALID_HZ, default=60)
    parser.add_argument("--frame-gen", choices=VALID_FRAME_GEN, default="fsr3")
    parser.add_argument("--fps-hud", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--fps-hud-pos", choices=VALID_HUD_POS, default="top_right")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_PATH)
    parser.add_argument("--packed-romfs", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--xlate-id", type=str, default=None)
    parser.add_argument("--storage", choices=SUPPORTED_STORAGE_ROOTS, default="/data")
    args = parser.parse_args(argv)
    if not args.caps.is_file():
        print(f"ERROR: missing caps JSON: {args.caps}", file=sys.stderr)
        return 1
    caps = json.loads(args.caps.read_text(encoding="utf-8"))
    ini_text = generate_ps5_ini(
        caps=caps,
        res=args.res,
        hz=args.hz,
        frame_gen=args.frame_gen,
        fps_hud=args.fps_hud,
        fps_hud_pos=args.fps_hud_pos,
        packed_romfs=args.packed_romfs,
        xlate_id=args.xlate_id,
        storage_root=args.storage,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(ini_text, encoding="utf-8", newline="\n")
    print(f"[ok] wrote {args.out} (res={args.res}, hz={args.hz}, frame_gen={args.frame_gen}, hud={args.fps_hud_pos}, storage={args.storage})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
