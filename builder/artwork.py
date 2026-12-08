# ps5-switch-recomp-template — Procedural PS5 artwork & 4K auto-fit cover/logo compositor.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Generate clean procedural PS5 title artwork (icon0.png, pic0.png, pic1.png)."""

from __future__ import annotations

import math
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from builder import APP_TITLE, PORT_SLUG, TITLE_ID


@dataclass
class ArtworkOptions:
    """User-supplied custom cover/logo composition options (never bundled in repo/AppImage)."""

    cover_image: Path | None = None
    logo_image: Path | None = None
    fit_mode: str = "cover"          # "cover" (fill/crop) or "contain" (blurred backdrop + fit)
    cover_zoom: float = 1.0          # 1.0 .. 2.5
    cover_offset_x: float = 0.0      # -0.5 .. +0.5
    cover_offset_y: float = 0.0      # -0.5 .. +0.5
    logo_scale: float = 0.86         # 0.25 .. 1.0 (fraction of icon0 width; 0.52x on 16:9 pic0)
    logo_offset_x: float = 0.0       # -0.5 .. +0.5
    logo_offset_y: float = 0.30      # -0.5 .. +0.5 (default lower-third on icon0)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

ARTWORK_SPECS: dict[str, tuple[int, int]] = {
    "icon0.png": (512, 512),
    "pic0.png": (1920, 1080),
    "pic1.png": (1920, 1080),
}

# Deep obsidian / gold / emerald template palette (RGBA).
PALETTE_BG_TOP = (5, 14, 34, 255)        # #050E22 (Deep Cosmic Sapphire)
PALETTE_BG_BOTTOM = (13, 37, 84, 255)    # #0D2554 (Bayonetta 2 Sapphire)
PALETTE_GOLD = (245, 197, 66, 255)       # #F5C542 (Moonlit Gold)
PALETTE_AMBER = (200, 148, 30, 255)      # #C8941E (Deep Moon Gold)
PALETTE_EMERALD = (75, 168, 255, 255)    # #4BA8FF (Electric Sapphire Glow)
PALETTE_CREAM = (238, 245, 255, 255)     # #EEF5FF (Moonlit Silver-White)


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)


def _encode_png_rgba(width: int, height: int, rows: list[bytes]) -> bytes:
    """Encode *rows* (each ``width * 4`` bytes) into a valid RGBA PNG byte stream."""
    raw = b"".join(b"\x00" + row for row in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw, level=6)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _lerp_rgba(c0: tuple[int, int, int, int], c1: tuple[int, int, int, int], t: float) -> bytes:
    inv = 1.0 - t
    return bytes(
        (
            int(c0[0] * inv + c1[0] * t),
            int(c0[1] * inv + c1[1] * t),
            int(c0[2] * inv + c1[2] * t),
            255,
        )
    )


def _render_pure_python_banner(width: int, height: int, variant: str) -> bytes:
    """Fast scanline-based procedural PNG generator using only Python stdlib."""
    gold_px = bytes(PALETTE_GOLD)
    amber_px = bytes(PALETTE_AMBER)
    emerald_px = bytes(PALETTE_EMERALD)
    card_px = bytes((24, 42, 35, 255))

    border = max(4, min(width, height) // 64)
    accent_h = max(6, height // 40)
    card_x0 = width // 8
    card_x1 = width - card_x0
    card_y0 = height // 4
    card_y1 = height - card_y0
    emblem_x0 = width // 2 - min(width, height) // 7
    emblem_x1 = width // 2 + min(width, height) // 7
    emblem_y0 = height // 2 - min(width, height) // 9
    emblem_y1 = height // 2 + min(width, height) // 9

    rows: list[bytes] = []
    for y in range(height):
        t = y / max(1, height - 1)
        if variant == "pic0.png":
            bg = _lerp_rgba(PALETTE_BG_BOTTOM, PALETTE_BG_TOP, t)
        else:
            bg = _lerp_rgba(PALETTE_BG_TOP, PALETTE_BG_BOTTOM, t)

        if y < border or y >= height - border:
            rows.append(gold_px * width)
            continue
        if border <= y < border + accent_h or height - border - accent_h <= y < height - border:
            rows.append(gold_px * border + emerald_px * (width - 2 * border) + gold_px * border)
            continue

        row = bytearray(bg * width)
        row[0 : border * 4] = gold_px * border
        row[(width - border) * 4 : width * 4] = gold_px * border

        if card_y0 <= y < card_y1:
            if y < card_y0 + border or y >= card_y1 - border:
                fill = amber_px
            else:
                fill = card_px
            row[card_x0 * 4 : card_x1 * 4] = fill * (card_x1 - card_x0)
            row[card_x0 * 4 : (card_x0 + border) * 4] = amber_px * border
            row[(card_x1 - border) * 4 : card_x1 * 4] = amber_px * border

        if emblem_y0 <= y < emblem_y1:
            # Diagonal stylized gold/emerald accent inside the emblem box.
            span = emblem_x1 - emblem_x0
            shift = int((y - emblem_y0) * 0.4)
            split = max(emblem_x0, min(emblem_x1, emblem_x0 + span // 2 + shift - (emblem_y1 - emblem_y0) // 5))
            row[emblem_x0 * 4 : split * 4] = gold_px * (split - emblem_x0)
            row[split * 4 : emblem_x1 * 4] = emerald_px * (emblem_x1 - split)

        rows.append(bytes(row))

    return _encode_png_rgba(width, height, rows)


def _render_with_pillow(width: int, height: int, variant: str) -> bytes:
    """Rich procedural PS5 title artwork via Pillow driven by port_config.json."""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGBA", (width, height), PALETTE_BG_TOP)
    draw = ImageDraw.Draw(img)

    # Vertical dark jungle gradient.
    top = PALETTE_BG_BOTTOM if variant == "pic0.png" else PALETTE_BG_TOP
    bot = PALETTE_BG_TOP if variant == "pic0.png" else PALETTE_BG_BOTTOM
    for y in range(height):
        t = y / max(1, height - 1)
        color = (
            int(top[0] * (1.0 - t) + bot[0] * t),
            int(top[1] * (1.0 - t) + bot[1] * t),
            int(top[2] * (1.0 - t) + bot[2] * t),
            255,
        )
        draw.line([(0, y), (width, y)], fill=color)

    # Subtle diagonal jungle-emerald energy rays.
    step = max(32, width // 14)
    for x in range(-height, width + height, step):
        draw.line([(x, height), (x + height // 2, 0)], fill=(46, 230, 166, 24), width=max(2, width // 256))

    # Outer gold & emerald frame.
    pad = max(8, min(width, height) // 48)
    draw.rectangle([pad, pad, width - pad - 1, height - pad - 1], outline=PALETTE_GOLD, width=max(3, pad // 3))
    inner = pad * 2
    draw.rectangle(
        [inner, inner, width - inner - 1, height - inner - 1],
        outline=PALETTE_EMERALD,
        width=max(2, pad // 5),
    )

    # Central banana-gold medallion arc.
    cx, cy = width // 2, int(height * (0.44 if variant == "icon0.png" else 0.46))
    r_outer = int(min(width, height) * 0.27)
    r_inner = int(r_outer * 0.78)
    draw.ellipse([cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer], fill=(19, 32, 27, 235), outline=PALETTE_GOLD, width=max(4, r_outer // 16))
    draw.arc(
        [cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner],
        start=205,
        end=25,
        fill=PALETTE_EMERALD,
        width=max(4, r_outer // 14),
    )

    # Stylized crescent gold emblem inside medallion.
    pts: list[tuple[float, float]] = []
    for deg in range(-50, 115, 5):
        rad = math.radians(deg)
        pts.append((cx + math.cos(rad) * r_inner * 0.62, cy + math.sin(rad) * r_inner * 0.62))
    for deg in range(110, -55, -5):
        rad = math.radians(deg)
        pts.append((cx - r_inner * 0.14 + math.cos(rad) * r_inner * 0.44, cy + math.sin(rad) * r_inner * 0.44))
    if len(pts) >= 3:
        draw.polygon(pts, fill=PALETTE_GOLD, outline=PALETTE_AMBER)

    # Crisp typography using Pillow's built-in scalable default font.
    def _load_font(size: int):
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()

    title_size = max(24, min(width, height) // (8 if variant == "icon0.png" else 11))
    sub_size = max(14, title_size // 2)
    font_title = _load_font(title_size)
    font_sub = _load_font(sub_size)

    if variant == "icon0.png":
        headline = f"{PORT_SLUG.upper()} PS5"
        subtitle = TITLE_ID
    elif variant == "pic0.png":
        headline = APP_TITLE.upper()
        subtitle = f"PS5 NATIVE RECOMPILATION  |  {TITLE_ID}  |  RADV NAVI21"
    else:
        headline = f"{PORT_SLUG.upper()}-PS5-RECOMP"
        subtitle = f"DUALSENSE  |  FSR 3.1  |  {TITLE_ID}"

    draw.text((cx, int(height * 0.77)), headline, fill=PALETTE_CREAM, font=font_title, anchor="mm")
    draw.text((cx, int(height * 0.87)), subtitle, fill=PALETTE_EMERALD, font=font_sub, anchor="mm")

    import io

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _fit_cover_image(
    cover_rgba,
    target_w: int,
    target_h: int,
    *,
    fit_mode: str = "cover",
    zoom: float = 1.0,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
):
    """Resize and frame a user-supplied cover image onto a (target_w, target_h) RGBA canvas."""
    from PIL import Image, ImageFilter

    zoom = max(1.0, min(2.5, float(zoom)))
    offset_x = max(-0.5, min(0.5, float(offset_x)))
    offset_y = max(-0.5, min(0.5, float(offset_y)))

    src_w, src_h = cover_rgba.size
    if fit_mode == "contain":
        # Blurred full-bleed backdrop + sharp centered image.
        scale_bg = max(target_w / max(1, src_w), target_h / max(1, src_h))
        bg = cover_rgba.resize(
            (max(1, int(round(src_w * scale_bg))), max(1, int(round(src_h * scale_bg)))),
            Image.Resampling.LANCZOS,
        )
        bx0 = (bg.width - target_w) // 2
        by0 = (bg.height - target_h) // 2
        canvas = bg.crop((bx0, by0, bx0 + target_w, by0 + target_h)).filter(ImageFilter.GaussianBlur(radius=24))
        fg_scale = min(target_w / max(1, src_w), target_h / max(1, src_h)) * zoom
        fg_w = max(1, int(round(src_w * fg_scale)))
        fg_h = max(1, int(round(src_h * fg_scale)))
        fg = cover_rgba.resize((fg_w, fg_h), Image.Resampling.LANCZOS)
        px = (target_w - fg_w) // 2 + int(round(offset_x * target_w))
        py = (target_h - fg_h) // 2 + int(round(offset_y * target_h))
        canvas.alpha_composite(fg, (px, py))
        return canvas

    # Default "cover" mode: full-bleed center crop with zoom & pan offsets.
    scale = max(target_w / max(1, src_w), target_h / max(1, src_h)) * zoom
    rw = max(target_w, int(round(src_w * scale)))
    rh = max(target_h, int(round(src_h * scale)))
    resized = cover_rgba.resize((rw, rh), Image.Resampling.LANCZOS)
    max_dx = rw - target_w
    max_dy = rh - target_h
    cx = int(round((0.5 - offset_x) * max_dx))
    cy = int(round((0.5 - offset_y) * max_dy))
    cx = max(0, min(max_dx, cx))
    cy = max(0, min(max_dy, cy))
    return resized.crop((cx, cy, cx + target_w, cy + target_h))


def _overlay_logo(
    canvas,
    logo_rgba,
    *,
    scale_frac: float,
    offset_x: float,
    offset_y: float,
    add_bottom_vignette: bool = True,
) -> None:
    """Composite a transparent user-supplied logo with soft drop shadow onto *canvas*."""
    from PIL import Image, ImageDraw, ImageFilter

    w, h = canvas.size
    if add_bottom_vignette:
        vig = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vig)
        y_start = int(h * 0.56)
        span = max(1, h - y_start)
        for y in range(y_start, h):
            alpha = int(165 * ((y - y_start) / span) ** 1.4)
            vdraw.line([(0, y), (w, y)], fill=(0, 0, 0, alpha))
        canvas.alpha_composite(vig)

    scale_frac = max(0.20, min(1.0, float(scale_frac)))
    lw, lh = logo_rgba.size
    max_w = int(round(w * scale_frac))
    max_h = int(round(h * 0.48))
    ratio = min(max_w / max(1, lw), max_h / max(1, lh))
    nw = max(1, int(round(lw * ratio)))
    nh = max(1, int(round(lh * ratio)))
    logo_resized = logo_rgba.resize((nw, nh), Image.Resampling.LANCZOS)

    cx = int(round(w * (0.5 + max(-0.5, min(0.5, float(offset_x))))))
    cy = int(round(h * (0.5 + max(-0.5, min(0.5, float(offset_y))))))
    px = max(8, min(w - nw - 8, cx - nw // 2))
    py = max(8, min(h - nh - 8, cy - nh // 2))

    # Subtle drop shadow behind the logo for high contrast on bright covers.
    alpha_mask = logo_resized.getchannel("A")
    shadow = Image.new("RGBA", (nw, nh), (0, 0, 0, 180))
    shadow.putalpha(alpha_mask)
    pad = max(6, nw // 40)
    sh_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sh_layer.paste(shadow, (px, min(h - nh, py + pad // 2)))
    sh_layer = sh_layer.filter(ImageFilter.GaussianBlur(radius=max(3, pad // 2)))
    canvas.alpha_composite(sh_layer)
    canvas.alpha_composite(logo_resized, (px, py))


def compose_custom_artwork(out_dir: Path, options: ArtworkOptions) -> dict[str, Path]:
    """Compose PS5 ``icon0.png`` (512x512), ``pic0.png`` (1920x1080), and ``pic1.png`` (1920x1080)
    from user-supplied cover and/or logo files."""
    import io
    from PIL import Image

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    cover_im = (
        Image.open(options.cover_image).convert("RGBA")
        if options.cover_image is not None and Path(options.cover_image).is_file()
        else None
    )
    logo_im = (
        Image.open(options.logo_image).convert("RGBA")
        if options.logo_image is not None and Path(options.logo_image).is_file()
        else None
    )
    if cover_im is None and logo_im is None:
        return generate_port_artwork(out_path)

    written: dict[str, Path] = {}
    for filename, (width, height) in ARTWORK_SPECS.items():
        if cover_im is not None:
            # On square icon0.png, frame slightly tighter around center focal subject.
            eff_zoom = options.cover_zoom * (1.06 if filename == "icon0.png" else 1.0)
            canvas = _fit_cover_image(
                cover_im,
                width,
                height,
                fit_mode=options.fit_mode,
                zoom=eff_zoom,
                offset_x=options.cover_offset_x,
                offset_y=options.cover_offset_y,
            )
        else:
            canvas = Image.open(io.BytesIO(_render_with_pillow(width, height, filename))).convert("RGBA")

        if logo_im is not None:
            if filename == "icon0.png":
                _overlay_logo(
                    canvas,
                    logo_im,
                    scale_frac=options.logo_scale,
                    offset_x=options.logo_offset_x,
                    offset_y=options.logo_offset_y,
                    add_bottom_vignette=True,
                )
            elif filename == "pic0.png":
                # 16:9 hero banner: place logo cleanly in lower-left / adjusted offset.
                pic_ox = options.logo_offset_x if options.logo_offset_x != 0.0 else -0.26
                pic_oy = options.logo_offset_y if options.logo_offset_y != 0.30 else 0.28
                _overlay_logo(
                    canvas,
                    logo_im,
                    scale_frac=max(0.24, min(0.65, options.logo_scale * 0.50)),
                    offset_x=pic_ox,
                    offset_y=pic_oy,
                    add_bottom_vignette=True,
                )
            # pic1.png stays clean full-bleed cover background without overlapping text.

        buf = io.BytesIO()
        canvas.save(buf, format="PNG", optimize=True)
        target = out_path / filename
        target.write_bytes(buf.getvalue())
        written[filename] = target

    return written


def generate_port_artwork(
    out_dir: Path,
    *,
    use_pillow: bool = True,
    options: ArtworkOptions | None = None,
) -> dict[str, Path]:
    """Generate ``icon0.png`` (512x512), ``pic0.png`` (1920x1080), and ``pic1.png`` (1920x1080)."""
    if options is not None and (options.cover_image is not None or options.logo_image is not None):
        return compose_custom_artwork(out_dir, options)

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    pillow_available = False
    if use_pillow:
        try:
            import PIL.Image  # noqa: F401
            pillow_available = True
        except ImportError:
            pillow_available = False

    written: dict[str, Path] = {}
    for filename, (width, height) in ARTWORK_SPECS.items():
        if pillow_available:
            data = _render_with_pillow(width, height, filename)
        else:
            data = _render_pure_python_banner(width, height, filename)
        target = out_path / filename
        target.write_bytes(data)
        written[filename] = target
    return written
