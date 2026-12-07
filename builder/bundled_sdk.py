# ps5-switch-recomp-template — Parameterized bundled Linux PS5 SDK installer for WSL2.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Install the packaged open-source Linux PS5 SDK (`ps5-kit-v1`) in the WSL user's cache."""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from pathlib import Path

from builder import ENV_PREFIX, PORT_CONFIG, PORT_SLUG, PROJECT_ROOT

ARCHIVE = "ps5-kit-v1.tar.zst"
DIGEST = "57f1c2a98b915eae28435387452bb91979a6b14847ffc9cc42a94903a4596081"


def default_sdk_url() -> str:
    """Return the port's own `ps5-kit-v1` release download URL (Rule 15)."""
    env_url = os.environ.get(f"{ENV_PREFIX}_PS5_KIT_URL", "").strip()
    if env_url:
        return env_url
    cfg_url = str(PORT_CONFIG.get("sdk_url", "")).strip()
    if cfg_url:
        return cfg_url
    repo = str(PORT_CONFIG.get("github_repo", "")).strip()
    if repo:
        return f"https://github.com/{repo}/releases/download/ps5-kit-v1/{ARCHIVE}"
    return ""


def installed_sdk() -> Path | None:
    """Extract and cache a bundled `ps5-kit-v1.tar.zst` placed at `PROJECT_ROOT`."""
    archive = PROJECT_ROOT / ARCHIVE
    if not archive.is_file():
        return None
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / f"{PORT_SLUG}-builder"
    destination = cache / DIGEST
    if destination.is_dir():
        return destination
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        stage = Path(temp) / "sdk"
        stage.mkdir()
        with archive.open("rb") as stream:
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            if digest.hexdigest() != DIGEST:
                raise ValueError(
                    "Bundled SDK checksum failed. Extract a fresh copy of the Windows ZIP."
                )
            stream.seek(0)
            proc = subprocess.run(
                ["tar", "-x", "--zstd", "-f", "-", "-C", str(stage)],
                stdin=stream,
                stderr=subprocess.PIPE,
                text=True,
            )
            if proc.returncode:
                raise RuntimeError(
                    "Unable to extract the bundled SDK. Check disk space and install zstd in WSL. "
                    f"{proc.stderr.strip()}"
                )
        try:
            stage.rename(destination)
        except OSError:
            if not destination.is_dir():
                raise
    return destination
