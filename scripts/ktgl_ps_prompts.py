#!/usr/bin/env python3
# NOTE (ps5-switch-recomp-template): This reference generator is SPECIFIC to
# Koei Tecmo KTGL archives (root.rdb + NX2 block-linear BC3 .fdata, e.g. KTGL musou titles).
# For non-KTGL engines (UE5, Nintendo EPD/Grezzo, etc.), keep this as a reference pattern
# and implement an engine-specific non-destructive RomFS overlay generator emitting mods/manifest.tsv.
"""Generate a non-destructive PlayStation DualSense button prompt mod for KTGL.

Reads the user's decrypted Switch 2 RomFS (`b6e28c40/`) and emits a standalone
overlay under `<out_mods_dir>/b6e28c40/` (`HWAOI_ROMFS_MODS`) containing:
  - `0x2caf44e9.fdata` (fid `0x26d64c25`, 1024x1024): inline UI/menu/tutorial
    button icons (A/B/X/Y -> Cross/Circle/Square/Triangle, L/R/ZL/ZR ->
    L1/R1/L2/R2, +/- -> Options/Touchpad).
  - `0xcc3ddbb3.fdata` (fid `0x975b7775`, 2048x1024): in-game combat HUD
    combo diamond clusters (44 face-button glyphs).
  - `root.rdb`: patched index entries pointing to the uncompressed `.fdata`
    overlays.

Zero copyrighted assets are bundled in this script. Only the 4x4 BC3 blocks
touched by replaced icons are re-encoded; all other blocks remain bit-for-bit
identical to the source RomFS.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import math
import os
import struct
import zlib
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageDraw

# Target KTGL archives inside romfs/b6e28c40/
FID_UI_ICONS = 0x26D64C25
FDATA_UI_ICONS = "0x2caf44e9.fdata"

FID_COMBAT_HUD = 0x975B7775
FDATA_COMBAT_HUD = "0xcc3ddbb3.fdata"

# Button mappings: Switch logical button -> PlayStation DualSense symbol.
# Default "ps5" matches runtime's pad_layout=auto (XBOX_PADS on DualSense):
#   Cross (South) = A, Circle (East) = B, Square (West) = X, Triangle (North) = Y.
# Optional "nintendo" matches pad_layout=nintendo (positional diamond):
#   Circle (East) = A, Cross (South) = B, Triangle (North) = X, Square (West) = Y.
LAYOUT_MAPS: dict[str, dict[str, str]] = {
    "ps5": {"A": "cross", "B": "circle", "X": "square", "Y": "triangle"},
    "nintendo": {"A": "circle", "B": "cross", "X": "triangle", "Y": "square"},
}

# Exact icon bounding boxes in 0x26d64c25 (1024x1024).
UI_FACE_BOXES: dict[str, tuple[int, int, int, int]] = {
    "A": (923, 479, 965, 521),
    "B": (977, 479, 1019, 521),
    "X": (5, 515, 47, 557),
    "Y": (59, 515, 101, 557),
}

UI_SHOULDER_BOXES: dict[str, tuple[int, int, int, int]] = {
    "L": (493, 574, 533, 606),
    "R": (545, 574, 585, 606),
    "ZL": (601, 572, 639, 608),
    "ZR": (655, 572, 693, 608),
}

UI_SYSTEM_BOXES: dict[str, tuple[int, int, int, int]] = {
    "PLUS_RAW": (9, 627, 43, 661),
    "MINUS_RAW": (63, 634, 97, 654),
    "PLUS_CIRC": (118, 628, 151, 661),
    "MINUS_CIRC": (172, 628, 205, 661),
}

# Exact 44 face-button glyph centers in 0x975b7775 (2048x1024) combat clusters.
COMBAT_GLYPHS: list[tuple[str, float, float]] = [
    # Row 1 - X (top)
    ("X", 355.5, 657.5),
    ("X", 488.5, 657.5),
    ("X", 754.5, 657.5),
    ("X", 887.5, 657.5),
    ("X", 1020.5, 657.5),
    # Row 1 - Y (left) & A (right)
    ("Y", 319.5, 693.5),
    ("Y", 452.5, 693.5),
    ("A", 524.0, 693.5),
    ("Y", 585.5, 693.5),
    ("A", 657.5, 693.5),
    ("A", 790.5, 693.5),
    ("Y", 851.5, 693.5),
    ("Y", 986.5, 693.5),
    # Row 1 - B (bottom)
    ("B", 355.0, 729.5),
    ("B", 621.0, 729.5),
    ("B", 754.0, 729.5),
    ("B", 887.0, 729.5),
    # Singleton X on far right
    ("X", 1980.5, 754.5),
    # Row 2 - X (top) + singleton Y
    ("X", 355.5, 790.5),
    ("X", 754.5, 790.5),
    ("X", 887.5, 790.5),
    ("X", 1286.5, 790.5),
    ("X", 1685.5, 790.5),
    ("Y", 1811.5, 790.5),
    # Row 2 - Y (left) & A (right)
    ("Y", 319.5, 826.5),
    ("A", 391.5, 826.5),
    ("Y", 455.0, 826.5),
    ("Y", 851.5, 826.5),
    ("A", 923.5, 826.5),
    ("Y", 987.0, 826.5),
    ("A", 1056.0, 826.5),
    ("A", 1189.5, 826.5),
    ("A", 1322.5, 826.5),
    ("Y", 1383.5, 826.5),
    ("A", 1455.5, 826.5),
    ("A", 1588.0, 826.5),
    ("A", 1721.5, 826.5),
    # Row 2 - B (bottom)
    ("B", 355.0, 862.5),
    ("B", 488.0, 862.5),
    ("B", 621.0, 862.5),
    ("B", 754.0, 862.5),
    ("B", 1419.0, 862.5),
    ("B", 1552.0, 862.5),
    ("B", 1685.0, 862.5),
]


# ---------------------------------------------------------------------------
# Switch 2 (NX2) block-linear swizzle / deswizzle (mirrors tex_deswizzle.c)
# ---------------------------------------------------------------------------
def gob_off_nx2(x: int, y: int) -> int:
    return (
        ((x % 64) // 32) * 256
        + ((y % 8) // 4) * 128
        + ((x % 32) // 16) * 64
        + ((y % 4) // 2) * 32
        + (y % 2) * 16
        + (x % 16)
    )


def deswizzle_nx2(data: bytes, bw: int, bh: int, bpp: int = 16, th: int = 4) -> bytearray:
    row_bytes = bw * bpp
    bh_gobs = 1 << th
    gobs_x = (row_bytes + 63) // 64
    block = 512 * bh_gobs
    out = bytearray(row_bytes * bh)
    for y in range(bh):
        by_blk = (y // (8 * bh_gobs)) * gobs_x * block
        in_blk_gob = ((y % (8 * bh_gobs)) // 8) * 512
        for x in range(bw):
            xb = x * bpp
            src = by_blk + (xb // 64) * block + in_blk_gob + gob_off_nx2(xb, y)
            dst = (y * bw + x) * bpp
            out[dst : dst + bpp] = data[src : src + bpp]
    return out


def swizzle_nx2(linear: bytes | bytearray, bw: int, bh: int, bpp: int = 16, th: int = 4) -> bytearray:
    row_bytes = bw * bpp
    bh_gobs = 1 << th
    gobs_x = (row_bytes + 63) // 64
    block = 512 * bh_gobs
    out = bytearray(len(linear))
    for y in range(bh):
        by_blk = (y // (8 * bh_gobs)) * gobs_x * block
        in_blk_gob = ((y % (8 * bh_gobs)) // 8) * 512
        for x in range(bw):
            xb = x * bpp
            dst = by_blk + (xb // 64) * block + in_blk_gob + gob_off_nx2(xb, y)
            src = (y * bw + x) * bpp
            out[dst : dst + bpp] = linear[src : src + bpp]
    return out


# ---------------------------------------------------------------------------
# BC3 (DXT5) decode (via Pillow DX10 DDS) and pure-Python block encoder
# ---------------------------------------------------------------------------
def decode_bc3_linear(raw: bytes | bytearray, w: int, h: int) -> Image.Image:
    hdr = b"DDS " + struct.pack("<I", 124)
    flags = 0x1 | 0x2 | 0x4 | 0x1000 | 0x80000
    pitch = (w // 4) * (h // 4) * 16
    hdr += struct.pack("<IIIIIII", flags, h, w, pitch, 0, 1, 0)
    hdr += b"\x00" * 40
    hdr += struct.pack("<II4sIIIII", 32, 0x4, b"DX10", 0, 0, 0, 0, 0)
    hdr += struct.pack("<IIIII", 0x1000, 0, 0, 0, 0)
    hdr += struct.pack("<IIIII", 77, 3, 0, 1, 0)  # DXGI_FORMAT_BC3_UNORM
    return Image.open(io.BytesIO(hdr + bytes(raw))).convert("RGBA")


def _rgb888_to_565(r: int, g: int, b: int) -> int:
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def _rgb565_to_888(c: int) -> tuple[int, int, int]:
    r = (c >> 11) & 31
    g = (c >> 5) & 63
    b = c & 31
    return ((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2))


def encode_bc3_block(pixels: list[tuple[int, int, int, int]]) -> bytes:
    """Encode 16 RGBA pixels (4x4 row-major) into one 16-byte BC3 (DXT5) block."""
    # --- Alpha (8 bytes: a0, a1, 48-bit 3-bit indices) ---
    alphas = [p[3] for p in pixels]
    a_min = min(alphas)
    a_max = max(alphas)
    if a_min == a_max:
        alpha_hdr = struct.pack("<BB", a_max, a_min)
        alpha_bits = 0
    else:
        a0, a1 = a_max, a_min  # a0 > a1 -> 8-value interpolated ramp
        pal_a = [
            a0,
            a1,
            (6 * a0 + 1 * a1 + 3) // 7,
            (5 * a0 + 2 * a1 + 3) // 7,
            (4 * a0 + 3 * a1 + 3) // 7,
            (3 * a0 + 4 * a1 + 3) // 7,
            (2 * a0 + 5 * a1 + 3) // 7,
            (1 * a0 + 6 * a1 + 3) // 7,
        ]
        alpha_bits = 0
        for i, a in enumerate(alphas):
            best_j = 0
            best_d = 999
            for j, pa in enumerate(pal_a):
                d = abs(a - pa)
                if d < best_d:
                    best_d = d
                    best_j = j
            alpha_bits |= best_j << (3 * i)
        alpha_hdr = struct.pack("<BB", a0, a1)
    alpha_bytes = alpha_hdr + alpha_bits.to_bytes(6, "little")

    # --- Color (8 bytes: c0, c1, 32-bit 2-bit indices) ---
    # Ignore fully transparent pixels when picking RGB endpoints so alpha edges stay clean.
    vis = [(p[0], p[1], p[2]) for p in pixels if p[3] > 8]
    if not vis:
        vis = [(0, 0, 0)]
    # Pick endpoints by luminance min/max (ideal for monochrome/UI glyphs)
    lum = [30 * r + 59 * g + 11 * b for r, g, b in vis]
    c_hi = vis[lum.index(max(lum))]
    c_lo = vis[lum.index(min(lum))]
    c0 = _rgb888_to_565(*c_hi)
    c1 = _rgb888_to_565(*c_lo)
    if c0 < c1:
        c0, c1 = c1, c0
    if c0 == c1:
        color_bytes = struct.pack("<HHI", c0, c1, 0)
    else:
        r0, g0, b0 = _rgb565_to_888(c0)
        r1, g1, b1 = _rgb565_to_888(c1)
        pal_c = [
            (r0, g0, b0),
            (r1, g1, b1),
            ((2 * r0 + r1 + 1) // 3, (2 * g0 + g1 + 1) // 3, (2 * b0 + b1 + 1) // 3),
            ((r0 + 2 * r1 + 1) // 3, (g0 + 2 * g1 + 1) // 3, (b0 + 2 * b1 + 1) // 3),
        ]
        cbits = 0
        for i, (r, g, b, a) in enumerate(pixels):
            if a <= 8:
                best_j = 0
            else:
                best_j = 0
                best_d = 1 << 30
                for j, (pr, pg, pb) in enumerate(pal_c):
                    d = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
                    if d < best_d:
                        best_d = d
                        best_j = j
            cbits |= best_j << (2 * i)
        color_bytes = struct.pack("<HHI", c0, c1, cbits)

    return alpha_bytes + color_bytes


def patch_bc3_blocks(
    linear_bc3: bytearray,
    img: Image.Image,
    dirty_boxes: Iterable[tuple[int, int, int, int]],
) -> None:
    """Re-encode ONLY the 4x4 BC3 blocks intersecting dirty_boxes."""
    w, h = img.size
    bw = w // 4
    px = img.load()
    touched: set[tuple[int, int]] = set()
    for x0, y0, x1, y1 in dirty_boxes:
        bx0 = max(0, x0 // 4)
        by0 = max(0, y0 // 4)
        bx1 = min(bw - 1, (x1 - 1) // 4)
        by1 = min((h // 4) - 1, (y1 - 1) // 4)
        for by in range(by0, by1 + 1):
            for bx in range(bx0, bx1 + 1):
                touched.add((bx, by))
    for bx, by in touched:
        block_px = [
            px[bx * 4 + dx, by * 4 + dy]
            for dy in range(4)
            for dx in range(4)
        ]
        off = (by * bw + bx) * 16
        linear_bc3[off : off + 16] = encode_bc3_block(block_px)


# ---------------------------------------------------------------------------
# Vector DualSense symbol renderer (4x supersampled, zero external fonts)
# ---------------------------------------------------------------------------
def _draw_ps_symbol(
    draw: ImageDraw.ImageDraw,
    sym: str,
    cx: float,
    cy: float,
    radius: float,
    color: tuple[int, int, int, int],
    stroke: float,
) -> None:
    w = max(1, int(round(stroke)))
    if sym == "cross":
        d = radius * 0.78
        draw.line([(cx - d, cy - d), (cx + d, cy + d)], fill=color, width=w)
        draw.line([(cx + d, cy - d), (cx - d, cy + d)], fill=color, width=w)
        # Round line caps
        r_cap = w / 2.0
        for ex, ey in ((cx - d, cy - d), (cx + d, cy + d), (cx + d, cy - d), (cx - d, cy + d)):
            draw.ellipse([ex - r_cap, ey - r_cap, ex + r_cap, ey + r_cap], fill=color)
    elif sym == "circle":
        r = radius * 0.88
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=color, width=w)
    elif sym == "square":
        d = radius * 0.78
        draw.rectangle([cx - d, cy - d, cx + d, cy + d], outline=color, width=w)
    elif sym == "triangle":
        # Equilateral triangle optically centered
        r = radius * 0.96
        top = (cx, cy - r * 0.92)
        bl = (cx - r * 0.88, cy + r * 0.68)
        br = (cx + r * 0.88, cy + r * 0.68)
        draw.line([top, br, bl, top], fill=color, width=w, joint="curve")
        r_cap = w / 2.0
        for ex, ey in (top, bl, br):
            draw.ellipse([ex - r_cap, ey - r_cap, ex + r_cap, ey + r_cap], fill=color)


def _draw_vector_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    cx: float,
    cy: float,
    height: float,
    color: tuple[int, int, int, int],
    stroke: float,
) -> None:
    """Draw clean geometric sans-serif glyphs for L1, R1, L2, R2 without TTF."""
    w = max(1, int(round(stroke)))
    cw = height * 0.56
    gap = height * 0.22
    total_w = len(text) * cw + (len(text) - 1) * gap
    x0 = cx - total_w / 2.0
    y0 = cy - height / 2.0
    y1 = cy + height / 2.0
    ym = cy

    def seg(ax: float, ay: float, bx: float, by: float) -> None:
        draw.line([(ax, ay), (bx, by)], fill=color, width=w)
        r = w / 2.0
        draw.ellipse([ax - r, ay - r, ax + r, ay + r], fill=color)
        draw.ellipse([bx - r, by - r, bx + r, by + r], fill=color)

    for i, ch in enumerate(text):
        lx = x0 + i * (cw + gap)
        rx = lx + cw
        if ch == "L":
            seg(lx + cw * 0.12, y0, lx + cw * 0.12, y1)
            seg(lx + cw * 0.12, y1, rx, y1)
        elif ch == "R":
            seg(lx + cw * 0.10, y0, lx + cw * 0.10, y1)
            seg(lx + cw * 0.10, y0, rx - cw * 0.22, y0)
            seg(lx + cw * 0.10, ym, rx - cw * 0.22, ym)
            # Right loop arc
            draw.arc(
                [rx - cw * 0.52, y0 - w * 0.45, rx + cw * 0.04, ym + w * 0.45],
                start=270,
                end=90,
                fill=color,
                width=w,
            )
            seg(lx + cw * 0.52, ym, rx - cw * 0.04, y1)
        elif ch == "1":
            mx = lx + cw * 0.52
            seg(mx, y0, mx, y1)
            seg(lx + cw * 0.18, y0 + height * 0.22, mx, y0)
            seg(lx + cw * 0.16, y1, rx - cw * 0.10, y1)
        elif ch == "2":
            # Clean geometric 2
            draw.arc(
                [lx + cw * 0.04, y0 - w * 0.25, rx - cw * 0.04, ym + height * 0.08],
                start=195,
                end=25,
                fill=color,
                width=w,
            )
            seg(rx - cw * 0.08, ym - height * 0.02, lx + cw * 0.06, y1)
            seg(lx + cw * 0.06, y1, rx - cw * 0.04, y1)


def _render_ui_face_button(size: tuple[int, int], sym: str) -> Image.Image:
    """Render a crisp 4x-supersampled white circle with transparent PS symbol cutout."""
    ss = 4
    w, h = size
    canvas = Image.new("RGBA", (w * ss, h * ss), (255, 255, 255, 0))
    draw = ImageDraw.Draw(canvas)
    cx, cy = (w * ss) / 2.0, (h * ss) / 2.0
    rad = min(w, h) * ss * 0.47
    draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=(255, 255, 255, 255))
    # Cut out the DualSense symbol to transparent (alpha=0, RGB stays white for clean premult/filtering)
    _draw_ps_symbol(draw, sym, cx, cy, rad * 0.58, (255, 255, 255, 0), stroke=rad * 0.20)
    return canvas.resize((w, h), Image.Resampling.LANCZOS)


def _render_ui_shoulder(size: tuple[int, int], label: str, is_trigger: bool, is_right: bool) -> Image.Image:
    """Render a crisp 4x-supersampled white L1/R1/L2/R2 pill with cutout text."""
    ss = 4
    w, h = size
    W, H = w * ss, h * ss
    canvas = Image.new("RGBA", (W, H), (255, 255, 255, 0))
    draw = ImageDraw.Draw(canvas)
    pad_x = W * 0.04
    pad_y = H * 0.08
    if is_trigger:
        # Rounded trapezoid silhouette for L2 / R2
        r = H * 0.20
        draw.rounded_rectangle([pad_x, pad_y, W - pad_x, H - pad_y], radius=r, fill=(255, 255, 255, 255))
    else:
        # Sleek angled bumper silhouette for L1 / R1
        r = H * 0.26
        draw.rounded_rectangle([pad_x, pad_y + H * 0.06, W - pad_x, H - pad_y], radius=r, fill=(255, 255, 255, 255))
    _draw_vector_text(
        draw,
        label,
        W / 2.0,
        H / 2.0 + (0.0 if is_trigger else H * 0.03),
        H * 0.50,
        (255, 255, 255, 0),
        stroke=H * 0.11,
    )
    return canvas.resize((w, h), Image.Resampling.LANCZOS)


def _render_ui_system_icon(size: tuple[int, int], kind: str) -> Image.Image:
    """Render DualSense Options (3 bars) or Touchpad (rounded rect) icon."""
    ss = 4
    w, h = size
    W, H = w * ss, h * ss
    canvas = Image.new("RGBA", (W, H), (255, 255, 255, 0))
    draw = ImageDraw.Draw(canvas)
    cx, cy = W / 2.0, H / 2.0
    if kind == "PLUS_CIRC":
        rad = min(W, H) * 0.46
        draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=(255, 255, 255, 255))
        bw = rad * 1.05
        bh = rad * 0.20
        for dy in (-rad * 0.42, 0.0, rad * 0.42):
            draw.rounded_rectangle(
                [cx - bw / 2, cy + dy - bh / 2, cx + bw / 2, cy + dy + bh / 2],
                radius=bh / 2,
                fill=(255, 255, 255, 0),
            )
    elif kind == "PLUS_RAW":
        bw = W * 0.72
        bh = H * 0.16
        for dy in (-H * 0.26, 0.0, H * 0.26):
            draw.rounded_rectangle(
                [cx - bw / 2, cy + dy - bh / 2, cx + bw / 2, cy + dy + bh / 2],
                radius=bh / 2,
                fill=(255, 255, 255, 255),
            )
    elif kind == "MINUS_CIRC":
        rad = min(W, H) * 0.46
        draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=(255, 255, 255, 255))
        rw, rh = rad * 1.15, rad * 0.72
        draw.rounded_rectangle(
            [cx - rw / 2, cy - rh / 2, cx + rw / 2, cy + rh / 2],
            radius=rh * 0.28,
            outline=(255, 255, 255, 0),
            width=max(1, int(round(rad * 0.18))),
        )
    elif kind == "MINUS_RAW":
        rw, rh = W * 0.84, H * 0.78
        draw.rounded_rectangle(
            [cx - rw / 2, cy - rh / 2, cx + rw / 2, cy + rh / 2],
            radius=rh * 0.26,
            outline=(255, 255, 255, 255),
            width=max(1, int(round(H * 0.18))),
        )
    return canvas.resize((w, h), Image.Resampling.LANCZOS)


def _patch_combat_glyph(img: Image.Image, cx: float, cy: float, sym: str) -> tuple[int, int, int, int]:
    """Replace one X/Y/A/B glyph inside a dark combat button circle with a PS symbol."""
    # Erase existing letter inside a 24x24 box (preserving the dark button circle alpha)
    px = img.load()
    x0 = int(round(cx - 12))
    y0 = int(round(cy - 12))
    x1 = x0 + 24
    y1 = y0 + 24
    # Sample dark circle interior color from corners of the 24x24 box (use darkest valid pixel so seam is invisible)
    samples = []
    for sy in (y0, y0 + 1, y1 - 2, y1 - 1):
        for sx in (x0, x0 + 1, x1 - 2, x1 - 1):
            r, g, b, a = px[sx, sy]
            if a > 200 and r < 40:
                samples.append((r, g, b))
    if samples:
        bg_rgb = min(samples, key=lambda c: c[0] + c[1] + c[2])
    else:
        bg_rgb = (10, 10, 10)

    # Render 4x supersampled PS symbol
    ss = 4
    sz = 24
    patch = Image.new("RGBA", (sz * ss, sz * ss), (0, 0, 0, 0))
    draw = ImageDraw.Draw(patch)
    _draw_ps_symbol(
        draw,
        sym,
        (sz * ss) / 2.0,
        (sz * ss) / 2.0,
        radius=9.2 * ss,
        color=(224, 224, 224, 255),
        stroke=2.1 * ss,
    )
    sym_img = patch.resize((sz, sz), Image.Resampling.LANCZOS)
    spx = sym_img.load()

    for dy in range(sz):
        for dx in range(sz):
            orig_r, orig_g, orig_b, orig_a = px[x0 + dx, y0 + dy]
            if orig_a < 16:
                continue
            sr, sg, sb, sa = spx[dx, dy]
            if sa == 0:
                px[x0 + dx, y0 + dy] = (bg_rgb[0], bg_rgb[1], bg_rgb[2], orig_a)
            else:
                t = sa / 255.0
                nr = int(round(bg_rgb[0] * (1.0 - t) + sr * t))
                ng = int(round(bg_rgb[1] * (1.0 - t) + sg * t))
                nb = int(round(bg_rgb[2] * (1.0 - t) + sb * t))
                px[x0 + dx, y0 + dy] = (nr, ng, nb, orig_a)

    return (x0, y0, x1, y1)


# ---------------------------------------------------------------------------
# KTGL PDRK0000 / IDRK0000 / root.rdb reader & uncompressed writer
# ---------------------------------------------------------------------------
def decompress_single_fdata(path: Path) -> tuple[bytes, bytes, bytes]:
    """Read a single-entry PDRK0000/IDRK0000 .fdata.

    Returns (pdrk_hdr_16b, idrk_hdr_full, decompressed_g1t).
    """
    raw = path.read_bytes()
    if raw[:8] != b"PDRK0000" or raw[0x10:0x18] != b"IDRK0000":
        raise ValueError(f"Unsupported .fdata header in {path}")
    entry_sz, comp_sz, uncomp_sz, hdr_extra, fid, kid, flags = struct.unpack_from("<QQQIIII", raw, 0x18)
    idrk_hdr_len = entry_sz - comp_sz
    pdrk_hdr = raw[:0x10]
    idrk_hdr = raw[0x10 : 0x10 + idrk_hdr_len]

    if (flags & 0x00400000) == 0:
        return pdrk_hdr, idrk_hdr, raw[0x10 + idrk_hdr_len : 0x10 + entry_sz]

    # 10-byte chunk framing: uint16 clen + 8-byte meta + zlib stream
    out = bytearray()
    p = 0x10 + idrk_hdr_len
    end = 0x10 + entry_sz
    while p + 10 <= end and len(out) < uncomp_sz:
        clen = struct.unpack_from("<H", raw, p)[0]
        if clen == 0:
            break
        out.extend(zlib.decompress(raw[p + 10 : p + 10 + clen]))
        p += 10 + clen
    if len(out) != uncomp_sz:
        raise ValueError(f"Decompression size mismatch in {path}: got {len(out)}, expected {uncomp_sz}")
    return pdrk_hdr, idrk_hdr, bytes(out)


def append_uncompressed_fdata(orig_fdata: bytes, orig_idrk_hdr: bytes, payload: bytes) -> tuple[bytes, int, int]:
    """Append an uncompressed IDRK0000 entry to the end of orig_fdata (16-byte aligned).

    Preserves every existing entry in orig_fdata at its original byte offset.
    Returns (new_fdata_bytes, new_entry_offset, new_entry_sz).
    """
    hdr = bytearray(orig_idrk_hdr)
    hdr_len = len(hdr)
    payload_len = len(payload)
    entry_sz = hdr_len + payload_len
    # Update entry_sz (u64 @ +8), comp_sz (u64 @ +16), uncomp_sz (u64 @ +24),
    # flags (u32 @ +0x2c), and payload CRC32 (u32 @ +0x30).
    struct.pack_into("<QQQ", hdr, 8, entry_sz, payload_len, payload_len)
    orig_flags = struct.unpack_from("<I", hdr, 0x2C)[0]
    struct.pack_into("<I", hdr, 0x2C, orig_flags & ~0x00400000)
    struct.pack_into("<I", hdr, 0x30, zlib.crc32(payload) & 0xFFFFFFFF)

    pad = (-len(orig_fdata)) & 0xF
    new_off = len(orig_fdata) + pad
    return orig_fdata + (b"\x00" * pad) + bytes(hdr) + payload, new_off, entry_sz


def patch_root_rdb(orig_rdb: bytes, updates: dict[int, tuple[int, int, int]]) -> bytes:
    """Patch root.rdb entries for fids in `updates`: fid -> (new_off, new_entry_sz, new_uncomp_sz)."""
    rdb = bytearray(orig_rdb)
    pos = 0x20
    patched = 0
    while pos + 0x38 <= len(rdb):
        if rdb[pos : pos + 8] != b"IDRK0000":
            nxt = rdb.find(b"IDRK0000", pos)
            if nxt < 0:
                break
            pos = nxt
        entry_sz, ext_sz, uncomp_sz, hdr_extra = struct.unpack_from("<QQQI", rdb, pos + 8)
        fid, kid, flags = struct.unpack_from("<III", rdb, pos + 0x24)
        if fid in updates:
            new_off, new_fdata_entry_sz, new_uncomp_sz = updates[fid]
            # Clear compressed bit (0x00400000), keep external .fdata bit (0x00020000)
            struct.pack_into("<Q", rdb, pos + 24, new_uncomp_sz)
            struct.pack_into("<I", rdb, pos + 0x2C, flags & ~0x00400000)
            # Update 13-byte locator at end of record:
            # [0]=0x01, [1]=0x04, [2..5]=u32 offset, [6..9]=u32 fdata_entry_sz, [10..12]=rdx_idx
            loc_off = pos + entry_sz - ext_sz
            if ext_sz == 13 and rdb[loc_off] == 0x01 and rdb[loc_off + 1] == 0x04:
                struct.pack_into("<II", rdb, loc_off + 2, new_off, new_fdata_entry_sz)
            else:
                raise ValueError(f"Unexpected root.rdb locator for fid=0x{fid:08x}: ext_sz={ext_sz}")
            patched += 1
            if patched == len(updates):
                break
        pos += (entry_sz + 3) & ~3
    if patched != len(updates):
        raise ValueError(f"Only patched {patched}/{len(updates)} entries in root.rdb")
    return bytes(rdb)


def _find_romfs_file(romfs_dirs: list[Path], rel: str) -> Path:
    for d in romfs_dirs:
        p = d / rel
        if p.is_file():
            return p
    raise FileNotFoundError(f"Could not find {rel} in {[str(d) for d in romfs_dirs]}")


def generate_ps_prompts_mod(
    romfs_dirs: list[Path],
    out_mods_dir: Path,
    layout: str = "ps5",
    preview_dir: Path | None = None,
) -> dict[str, Path]:
    """Generate the DualSense button prompt overlay under out_mods_dir/b6e28c40/."""
    if layout not in LAYOUT_MAPS:
        raise ValueError(f"Unsupported layout {layout!r}; expected one of {list(LAYOUT_MAPS)}")
    lmap = LAYOUT_MAPS[layout]

    out_b6 = out_mods_dir / "b6e28c40"
    out_b6.mkdir(parents=True, exist_ok=True)
    if preview_dir is not None:
        preview_dir.mkdir(parents=True, exist_ok=True)

    rdb_updates: dict[int, tuple[int, int, int]] = {}
    outputs: dict[str, Path] = {}

    # 1. Patch 0x26d64c25 (0x2caf44e9.fdata) — 1024x1024 inline UI prompts
    p_ui = _find_romfs_file(romfs_dirs, f"b6e28c40/{FDATA_UI_ICONS}")
    orig_fdata_ui = p_ui.read_bytes()
    pdrk_ui, idrk_ui, g1t_ui = decompress_single_fdata(p_ui)
    w_ui, h_ui = 1024, 1024
    pix_off_ui = 0x34
    lin_ui = deswizzle_nx2(g1t_ui[pix_off_ui:], w_ui // 4, h_ui // 4, 16, 4)
    img_ui = decode_bc3_linear(lin_ui, w_ui, h_ui)

    dirty_ui: list[tuple[int, int, int, int]] = []
    # Face buttons A, B, X, Y
    for btn, box in UI_FACE_BOXES.items():
        x0, y0, x1, y1 = box
        icon = _render_ui_face_button((x1 - x0, y1 - y0), lmap[btn])
        img_ui.paste(icon, (x0, y0))
        dirty_ui.append(box)
    # Shoulder / trigger buttons L, R, ZL, ZR -> L1, R1, L2, R2
    shoulder_labels = {
        "L": ("L1", False, False),
        "R": ("R1", False, True),
        "ZL": ("L2", True, False),
        "ZR": ("R2", True, True),
    }
    for btn, box in UI_SHOULDER_BOXES.items():
        x0, y0, x1, y1 = box
        lbl, is_trig, is_r = shoulder_labels[btn]
        icon = _render_ui_shoulder((x1 - x0, y1 - y0), lbl, is_trig, is_r)
        img_ui.paste(icon, (x0, y0))
        dirty_ui.append(box)
    # System buttons + / - -> Options / Touchpad
    for kind, box in UI_SYSTEM_BOXES.items():
        x0, y0, x1, y1 = box
        icon = _render_ui_system_icon((x1 - x0, y1 - y0), kind)
        img_ui.paste(icon, (x0, y0))
        dirty_ui.append(box)

    patch_bc3_blocks(lin_ui, img_ui, dirty_ui)
    swiz_ui = swizzle_nx2(lin_ui, w_ui // 4, h_ui // 4, 16, 4)
    new_g1t_ui = g1t_ui[:pix_off_ui] + bytes(swiz_ui)
    fdata_ui, off_ui, entry_sz_ui = append_uncompressed_fdata(orig_fdata_ui, idrk_ui, new_g1t_ui)
    out_ui = out_b6 / FDATA_UI_ICONS
    out_ui.write_bytes(fdata_ui)
    rdb_updates[FID_UI_ICONS] = (off_ui, entry_sz_ui, len(new_g1t_ui))
    outputs["ui_icons"] = out_ui

    if preview_dir is not None:
        # Round-trip decode from the actual swizzled output to verify 100% fidelity!
        rt_ui = decode_bc3_linear(deswizzle_nx2(new_g1t_ui[pix_off_ui:], w_ui // 4, h_ui // 4, 16, 4), w_ui, h_ui)
        crop = rt_ui.crop((0, 456, 1024, 676))
        bg = Image.new("RGBA", crop.size, (26, 30, 38, 255))
        bg.alpha_composite(crop)
        bg.save(preview_dir / f"preview_ui_{layout}.png")

    # 2. Patch 0x975b7775 (0xcc3ddbb3.fdata) — 2048x1024 combat HUD clusters
    p_hud = _find_romfs_file(romfs_dirs, f"b6e28c40/{FDATA_COMBAT_HUD}")
    orig_fdata_hud = p_hud.read_bytes()
    pdrk_hud, idrk_hud, g1t_hud = decompress_single_fdata(p_hud)
    w_hud, h_hud = 2048, 1024
    pix_off_hud = 0x34
    lin_hud = deswizzle_nx2(g1t_hud[pix_off_hud:], w_hud // 4, h_hud // 4, 16, 4)
    img_hud = decode_bc3_linear(lin_hud, w_hud, h_hud)

    dirty_hud: list[tuple[int, int, int, int]] = []
    for btn, cx, cy in COMBAT_GLYPHS:
        dirty_hud.append(_patch_combat_glyph(img_hud, cx, cy, lmap[btn]))

    patch_bc3_blocks(lin_hud, img_hud, dirty_hud)
    swiz_hud = swizzle_nx2(lin_hud, w_hud // 4, h_hud // 4, 16, 4)
    new_g1t_hud = g1t_hud[:pix_off_hud] + bytes(swiz_hud)
    fdata_hud, off_hud, entry_sz_hud = append_uncompressed_fdata(orig_fdata_hud, idrk_hud, new_g1t_hud)
    out_hud = out_b6 / FDATA_COMBAT_HUD
    out_hud.write_bytes(fdata_hud)
    rdb_updates[FID_COMBAT_HUD] = (off_hud, entry_sz_hud, len(new_g1t_hud))
    outputs["combat_hud"] = out_hud

    if preview_dir is not None:
        rt_hud = decode_bc3_linear(deswizzle_nx2(new_g1t_hud[pix_off_hud:], w_hud // 4, h_hud // 4, 16, 4), w_hud, h_hud)
        crop = rt_hud.crop((280, 620, 2020, 900))
        bg = Image.new("RGBA", crop.size, (26, 30, 38, 255))
        bg.alpha_composite(crop)
        bg.save(preview_dir / f"preview_hud_{layout}.png")

    # 3. Patch root.rdb
    p_rdb = _find_romfs_file(romfs_dirs, "b6e28c40/root.rdb")
    orig_rdb_bytes = p_rdb.read_bytes()
    new_rdb = patch_root_rdb(orig_rdb_bytes, rdb_updates)
    out_rdb = out_b6 / "root.rdb"
    out_rdb.write_bytes(new_rdb)
    outputs["root_rdb"] = out_rdb

    # 4. Write manifest.tsv for runtime RomFS overlay loader (romfs.c)
    def _sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    manifest_rows = [
        "# PlayStation DualSense button prompts overlay (generated locally from user RomFS)",
        f"b6e28c40/{FDATA_UI_ICONS}\t{len(fdata_ui)}\t{_sha256(fdata_ui)}\t{_sha256(orig_fdata_ui)}",
        f"b6e28c40/{FDATA_COMBAT_HUD}\t{len(fdata_hud)}\t{_sha256(fdata_hud)}\t{_sha256(orig_fdata_hud)}",
        f"b6e28c40/root.rdb\t{len(new_rdb)}\t{_sha256(new_rdb)}\t{_sha256(orig_rdb_bytes)}",
    ]
    out_manifest = out_mods_dir / "manifest.tsv"
    out_manifest.write_text("\n".join(manifest_rows) + "\n", encoding="utf-8")
    outputs["manifest"] = out_manifest

    return outputs


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate PlayStation DualSense button prompts mod for KTGL")
    ap.add_argument("--romfs", action="append", required=True, help="Decrypted romfs dir (pass update first, base second)")
    ap.add_argument("--out", required=True, help="Output mods/ directory (writes <out>/b6e28c40/...)")
    ap.add_argument("--layout", choices=["ps5", "nintendo"], default="ps5", help="Button prompt layout (default: ps5)")
    ap.add_argument("--preview-dir", default=None, help="Optional directory to save round-trip PNG previews")
    args = ap.parse_args()

    romfs_dirs = [Path(p) for p in args.romfs]
    preview_dir = Path(args.preview_dir) if args.preview_dir else None
    outs = generate_ps_prompts_mod(romfs_dirs, Path(args.out), layout=args.layout, preview_dir=preview_dir)
    for k, p in outs.items():
        print(f"[ps-prompts] {k}: {p} ({p.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
