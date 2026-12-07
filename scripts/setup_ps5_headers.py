#!/usr/bin/env python3
# ps5-switch-recomp-template — Stage isolated PS5 third-party headers without exposing /usr/include.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage isolated third-party headers under build/ps5-headers/ for PS5 cross-compilation."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder import env_get  # noqa: E402

DEFAULT_OUT_DIR = PROJECT_ROOT / "build" / "ps5-headers"
DEFAULT_VMA_URL = (
    "https://raw.githubusercontent.com/GPUOpen-LibrariesAndSDKs/"
    "VulkanMemoryAllocator/v3.3.0/include/vk_mem_alloc.h"
)
SYSTEM_VMA_HEADER = Path("/usr/include/vma/vk_mem_alloc.h")

HOST_SYMLINK_SOURCES: dict[str, Path] = {
    "vulkan": Path("/usr/include/vulkan"),
    "vk_video": Path("/usr/include/vk_video"),
    "opus": Path("/usr/include/opus"),
    "zstd.h": Path("/usr/include/zstd.h"),
    "zstd_errors.h": Path("/usr/include/zstd_errors.h"),
}


def resolve_vma_header(vma_header: Path | None = None) -> Path | None:
    if vma_header is not None:
        candidate = vma_header.expanduser()
        if not candidate.is_file():
            raise FileNotFoundError(f"VMA header not found at --vma-header: {candidate}")
        return candidate

    env_path = env_get("VMA_HEADER")
    if env_path:
        candidate = Path(env_path).expanduser()
        if not candidate.is_file():
            raise FileNotFoundError(f"VMA header not found at VMA_HEADER: {candidate}")
        return candidate

    if SYSTEM_VMA_HEADER.is_file():
        return SYSTEM_VMA_HEADER
    return None


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _download_vma_header(dest: Path, url: str = DEFAULT_VMA_URL) -> None:
    tmp = dest.with_name(dest.name + ".tmp")
    with urllib.request.urlopen(url, timeout=30) as resp:
        data = resp.read()
    if not data:
        raise RuntimeError(f"Downloaded empty VMA header from {url}")
    tmp.write_bytes(data)
    tmp.replace(dest)


def stage_ps5_headers(
    out_dir: Path = DEFAULT_OUT_DIR,
    vma_header: Path | None = None,
    vma_url: str = DEFAULT_VMA_URL,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    allowed_top = set(HOST_SYMLINK_SOURCES) | {"vma"}
    for entry in list(out_dir.iterdir()):
        if entry.name not in allowed_top:
            _remove_path(entry)

    for name, src in HOST_SYMLINK_SOURCES.items():
        if not src.exists():
            raise FileNotFoundError(f"Required host header path does not exist: {src}")
        dst = out_dir / name
        _remove_path(dst)
        try:
            dst.symlink_to(src, target_is_directory=src.is_dir())
        except OSError:
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)

    vma_dir = out_dir / "vma"
    if vma_dir.is_symlink() or vma_dir.is_file():
        vma_dir.unlink()
    vma_dir.mkdir(parents=True, exist_ok=True)
    for entry in list(vma_dir.iterdir()):
        if entry.name != "vk_mem_alloc.h":
            _remove_path(entry)

    vma_dst = vma_dir / "vk_mem_alloc.h"
    if vma_dst.is_symlink() or vma_dst.is_dir():
        _remove_path(vma_dst)

    resolved_vma = resolve_vma_header(vma_header)
    if resolved_vma is not None:
        shutil.copy2(resolved_vma, vma_dst)
    else:
        _download_vma_header(vma_dst, url=vma_url)

    return out_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage isolated PS5 headers into build/ps5-headers/.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--vma-header", type=Path, default=None)
    args = parser.parse_args(argv)
    staged = stage_ps5_headers(args.out, vma_header=args.vma_header)
    print(f"[ok] Isolated PS5 headers staged at {staged}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
