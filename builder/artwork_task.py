# ps5-switch-recomp-template — Shared, Qt-free background artwork task.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Generate 512x512 icon0.png and 4K BC7_UNORM pic0.dds / pic1.dds atomically."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from builder.artwork import ArtworkOptions, generate_port_artwork
from builder.bc7_dds import _ensure_native_encoder, generate_ps5_home_dds


def generate_artwork(
    title_dir: Path | str,
    cover_image: Path | str | None = None,
    logo_image: Path | str | None = None,
    *,
    options: ArtworkOptions | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
    require_native: bool = False,
) -> Path:
    """Render and encode PS5 title artwork atomically into ``<title_dir>/sce_sys``."""

    def emit(pct: int, msg: str) -> None:
        if progress_cb is not None:
            progress_cb(pct, msg)

    sce_sys = Path(title_dir) / "sce_sys"
    cover = Path(cover_image) if cover_image is not None else None
    logo = Path(logo_image) if logo_image is not None else None
    if cover is not None and not cover.is_file():
        raise FileNotFoundError(f"Cover image not found: {cover}")
    if logo is not None and not logo.is_file():
        raise FileNotFoundError(f"Logo image not found: {logo}")
    if require_native:
        emit(10, "[art] Preparing native BC7 encoder...")
        if _ensure_native_encoder() is None:
            raise RuntimeError(
                "Native BC7 encoder unavailable; check C compiler and cache permissions."
            )

    opts = options or ArtworkOptions(cover_image=cover, logo_image=logo)
    sce_sys.mkdir(parents=True, exist_ok=True)
    # Keep existing artwork intact if rendering or encoding fails.
    with TemporaryDirectory(prefix=".artwork-", dir=sce_sys) as folder:
        staging = Path(folder)
        emit(20, "[art] Composing game icon and cover...")
        generate_port_artwork(staging, options=opts)
        emit(45, "[art] Encoding two 4K BC7 DDS backgrounds...")
        generate_ps5_home_dds(staging, options=opts)
        emit(90, "[art] Publishing generated artwork...")
        names = ("icon0.png", "icon0.dds", "pic0.dds", "pic1.dds")
        for name in names:
            if not (staging / name).is_file() or not (staging / name).stat().st_size:
                raise RuntimeError(f"Missing generated artwork: {name}")
        for name in names:
            (staging / name).replace(sce_sys / name)
        for stale in ("pic0.png", "pic1.png"):
            (sce_sys / stale).unlink(missing_ok=True)
    emit(100, f"[art] Artwork ready -> {sce_sys}")
    return sce_sys
