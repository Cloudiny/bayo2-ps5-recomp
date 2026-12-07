#!/usr/bin/env python3
# ps5-switch-recomp-template — Thin CLI FTP deployer wrapper using builder/ftp_deploy.py.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Deploy built PS5 bundle safely using builder.ftp_deploy (supports /data, /mnt/ext1, /mnt/ext0, /mnt/usb0)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder import INI_NAME, TITLE_ID  # noqa: E402
from builder.ftp_deploy import (  # noqa: E402
    DEFAULT_PROMPTS_DIR,
    DEFAULT_SHADER_CACHE_DIR,
    DEFAULT_TITLE_DIR,
    SUPPORTED_STORAGE_ROOTS,
    deploy_full_title,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Save-safe incremental FTP deploy for {TITLE_ID}.")
    parser.add_argument("--host", default=os.environ.get("PS5_HOST", ""), help="PS5 IP or set PS5_HOST")
    parser.add_argument("--port", type=int, default=2121)
    parser.add_argument("--title-dir", type=Path, default=DEFAULT_TITLE_DIR)
    parser.add_argument("--storage", choices=SUPPORTED_STORAGE_ROOTS, default="/data")
    parser.add_argument("--ini", type=Path, default=None, help=f"Optional override for {INI_NAME}")
    parser.add_argument("--prompts-dir", type=Path, default=DEFAULT_PROMPTS_DIR)
    parser.add_argument("--prompts-layout", choices=("western", "nintendo"), default="western")
    parser.add_argument("--shaders-dir", type=Path, default=DEFAULT_SHADER_CACHE_DIR)
    parser.add_argument("--include-shaders", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--include-prompts", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--include-game", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    res = deploy_full_title(
        host=args.host,
        port=args.port,
        title_dir=args.title_dir,
        storage_root=args.storage,
        port_ini=args.ini,
        prompts_dir=args.prompts_dir,
        prompts_layout=args.prompts_layout,
        shader_cache_dir=args.shaders_dir,
        include_shaders=args.include_shaders,
        include_prompts=args.include_prompts,
        include_game=args.include_game,
        force=args.force,
        dry_run=args.dry_run,
        progress_cb=print,
    )
    print(f"[ok] deploy dry_run={res.dry_run} uploaded={len(res.uploaded)} skipped={len(res.skipped)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
