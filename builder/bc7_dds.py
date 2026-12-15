# ps5-switch-recomp-template — Native PS5 4K DX10 BC7_UNORM DDS cover generator (pic0.dds / pic1.dds).
# SPDX-License-Identifier: GPL-3.0-or-later
"""Encode PS5 ShellUI Home Screen 4K backgrounds (3840x2160 DXGI_FORMAT_BC7_UNORM DDS)."""

from __future__ import annotations

import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

from builder import ENV_PREFIX, PORT_SLUG, env_get
from builder.artwork import ArtworkOptions, _fit_cover_image, _overlay_logo

DDS_MAGIC = b"DDS "
DDS_HEADER_SIZE = 124
DDS_DX10_HEADER_SIZE = 20
DDS_TOTAL_HEADER_SIZE = 4 + DDS_HEADER_SIZE + DDS_DX10_HEADER_SIZE  # 148 bytes
DXGI_FORMAT_BC7_UNORM = 98
PS5_HOME_DDS_SIZE: tuple[int, int] = (3840, 2160)

_BC7_MODE6_C_SRC = r"""
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const int W4[16] = {0, 4, 9, 13, 17, 21, 26, 30, 34, 38, 43, 47, 51, 55, 60, 64};

static inline void put_bits(uint64_t *lo, uint64_t *hi, int *pos, uint32_t val, int n) {
    int p = *pos;
    if (p < 64) {
        *lo |= ((uint64_t)val << p);
        if (p + n > 64) {
            *hi |= ((uint64_t)val >> (64 - p));
        }
    } else {
        *hi |= ((uint64_t)val << (p - 64));
    }
    *pos = p + n;
}

static void encode_block_mode6(const uint8_t rgba[16][4], uint8_t out[16]) {
    int minc[4] = {255, 255, 255, 255};
    int maxc[4] = {0, 0, 0, 0};
    for (int i = 0; i < 16; ++i) {
        for (int c = 0; c < 4; ++c) {
            if (rgba[i][c] < minc[c]) minc[c] = rgba[i][c];
            if (rgba[i][c] > maxc[c]) maxc[c] = rgba[i][c];
        }
    }
    int best_lo = 0, best_hi = 0;
    int dr = maxc[0] - minc[0], dg = maxc[1] - minc[1], db = maxc[2] - minc[2];
    int proj_min = 1 << 30, proj_max = -(1 << 30);
    for (int i = 0; i < 16; ++i) {
        int p = rgba[i][0] * dr + rgba[i][1] * dg + rgba[i][2] * db;
        if (p < proj_min) { proj_min = p; best_lo = i; }
        if (p > proj_max) { proj_max = p; best_hi = i; }
    }
    int e0[4], e1[4];
    for (int c = 0; c < 4; ++c) {
        e0[c] = rgba[best_lo][c];
        e1[c] = rgba[best_hi][c];
    }

    int p0 = ((e0[0] & 1) + (e0[1] & 1) + (e0[2] & 1) >= 2) ? 1 : 0;
    int p1 = ((e1[0] & 1) + (e1[1] & 1) + (e1[2] & 1) >= 2) ? 1 : 0;
    int q0[4], q1[4], d0[4], d1[4];
    for (int c = 0; c < 3; ++c) {
        q0[c] = e0[c] >> 1;
        q1[c] = e1[c] >> 1;
        d0[c] = (q0[c] << 1) | p0;
        d1[c] = (q1[c] << 1) | p1;
    }
    q0[3] = 127; q1[3] = 127;
    d0[3] = (127 << 1) | p0;
    d1[3] = (127 << 1) | p1;

    uint8_t idx[16];
    for (int i = 0; i < 16; ++i) {
        int best_k = 0;
        int best_err = 1 << 30;
        for (int k = 0; k < 16; ++k) {
            int w = W4[k];
            int rr = ((64 - w) * d0[0] + w * d1[0] + 32) >> 6;
            int gg = ((64 - w) * d0[1] + w * d1[1] + 32) >> 6;
            int bb = ((64 - w) * d0[2] + w * d1[2] + 32) >> 6;
            int er = rr - rgba[i][0];
            int eg = gg - rgba[i][1];
            int eb = bb - rgba[i][2];
            int err = er * er + eg * eg + eb * eb;
            if (err < best_err) { best_err = err; best_k = k; }
        }
        idx[i] = (uint8_t)best_k;
    }

    if (idx[0] >= 8) {
        for (int c = 0; c < 4; ++c) { int t = q0[c]; q0[c] = q1[c]; q1[c] = t; }
        int tp = p0; p0 = p1; p1 = tp;
        for (int i = 0; i < 16; ++i) idx[i] = (uint8_t)(15 - idx[i]);
    }

    uint64_t lo = 0, hi = 0;
    int pos = 0;
    put_bits(&lo, &hi, &pos, 0x40u, 7);
    put_bits(&lo, &hi, &pos, (uint32_t)q0[0], 7);
    put_bits(&lo, &hi, &pos, (uint32_t)q1[0], 7);
    put_bits(&lo, &hi, &pos, (uint32_t)q0[1], 7);
    put_bits(&lo, &hi, &pos, (uint32_t)q1[1], 7);
    put_bits(&lo, &hi, &pos, (uint32_t)q0[2], 7);
    put_bits(&lo, &hi, &pos, (uint32_t)q1[2], 7);
    put_bits(&lo, &hi, &pos, (uint32_t)q0[3], 7);
    put_bits(&lo, &hi, &pos, (uint32_t)q1[3], 7);
    put_bits(&lo, &hi, &pos, (uint32_t)p0, 1);
    put_bits(&lo, &hi, &pos, (uint32_t)p1, 1);
    put_bits(&lo, &hi, &pos, (uint32_t)idx[0], 3);
    for (int i = 1; i < 16; ++i) {
        put_bits(&lo, &hi, &pos, (uint32_t)idx[i], 4);
    }
    memcpy(out, &lo, 8);
    memcpy(out + 8, &hi, 8);
}

int main(int argc, char **argv) {
    if (argc != 5) return 2;
    int w = atoi(argv[1]), h = atoi(argv[2]);
    if (w <= 0 || h <= 0 || (w % 4) != 0 || (h % 4) != 0) return 4;
    FILE *fi = fopen(argv[3], "rb");
    FILE *fo = fopen(argv[4], "wb");
    if (!fi || !fo) return 1;

    size_t img_bytes = (size_t)w * (size_t)h * 4u;
    uint8_t *img = (uint8_t *)malloc(img_bytes);
    if (!img || fread(img, 1, img_bytes, fi) != img_bytes) {
        free(img);
        fclose(fi);
        fclose(fo);
        return 3;
    }
    fclose(fi);

    uint8_t hdr[148];
    memset(hdr, 0, sizeof(hdr));
    memcpy(hdr, "DDS ", 4);
    uint32_t *u = (uint32_t *)(hdr + 4);
    u[0] = 124u;
    u[1] = 0x00081007u;
    u[2] = (uint32_t)h;
    u[3] = (uint32_t)w;
    u[4] = (uint32_t)(w * h);
    u[5] = 1u;
    u[6] = 1u;
    u[18] = 32u;
    u[19] = 0x4u;
    memcpy(&u[20], "DX10", 4);
    u[26] = 0x1000u;
    u[31] = 98u;
    u[32] = 3u;
    u[33] = 0u;
    u[34] = 1u;
    u[35] = 0u;
    fwrite(hdr, 1, 148, fo);

    uint8_t blk_in[16][4], blk_out[16];
    for (int by = 0; by < h; by += 4) {
        for (int bx = 0; bx < w; bx += 4) {
            int k = 0;
            for (int y = 0; y < 4; ++y) {
                const uint8_t *row = img + ((size_t)(by + y) * (size_t)w + (size_t)bx) * 4u;
                for (int x = 0; x < 4; ++x) {
                    blk_in[k][0] = row[x * 4 + 0];
                    blk_in[k][1] = row[x * 4 + 1];
                    blk_in[k][2] = row[x * 4 + 2];
                    blk_in[k][3] = 255u;
                    k++;
                }
            }
            encode_block_mode6(blk_in, blk_out);
            fwrite(blk_out, 1, 16, fo);
        }
    }
    fclose(fo);
    free(img);
    return 0;
}
"""


def build_dds_bc7_header(width: int, height: int) -> bytes:
    """Build an exact 148-byte DDS + DX10 header for ``DXGI_FORMAT_BC7_UNORM`` (fmt 98)."""
    if width <= 0 or height <= 0 or (width % 4) != 0 or (height % 4) != 0:
        raise ValueError(f"BC7 DDS dimensions must be positive multiples of 4, got {width}x{height}")
    hdr = bytearray(DDS_TOTAL_HEADER_SIZE)
    hdr[0:4] = DDS_MAGIC
    struct.pack_into(
        "<7I",
        hdr,
        4,
        DDS_HEADER_SIZE,
        0x00081007,
        height,
        width,
        width * height,
        1,
        1,
    )
    struct.pack_into("<2I4s", hdr, 76, 32, 0x4, b"DX10")
    struct.pack_into("<I", hdr, 108, 0x1000)
    struct.pack_into("<5I", hdr, 128, DXGI_FORMAT_BC7_UNORM, 3, 0, 1, 0)
    return bytes(hdr)


def _ensure_native_encoder() -> Path | None:
    """Compile the tiny BC7 Mode 6 C helper once into cache if a C compiler exists."""
    cc = shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
    if not cc:
        return None
    work_root = env_get("WORK_ROOT")
    if work_root:
        cache_dir = Path(work_root) / "bc7-cache"
    else:
        cache_dir = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / f"{PORT_SLUG}-ps5-recomp"
    src_hash = hashlib.sha256(_BC7_MODE6_C_SRC.encode("utf-8")).hexdigest()[:12]
    bin_path = cache_dir / f"bc7_mode6_{src_hash}"
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        return bin_path
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        c_path = cache_dir / f"bc7_mode6_{src_hash}.c"
        c_path.write_text(_BC7_MODE6_C_SRC, encoding="utf-8")
        tmp_bin = cache_dir / f"bc7_mode6_{src_hash}.tmp"
        subprocess.run([cc, "-O3", str(c_path), "-o", str(tmp_bin)], check=True, capture_output=True)
        tmp_bin.replace(bin_path)
        return bin_path
    except (OSError, subprocess.SubprocessError):
        return None


def _encode_bc7_mode6_python(rgba: bytes, width: int, height: int) -> bytes:
    """Pure-Python BC7 Mode 6 encoder fallback (100% spec-compliant, no compiler required)."""
    w4 = (0, 4, 9, 13, 17, 21, 26, 30, 34, 38, 43, 47, 51, 55, 60, 64)
    out = bytearray(build_dds_bc7_header(width, height))
    stride = width * 4
    mv = memoryview(rgba)
    for by in range(0, height, 4):
        for bx in range(0, width, 4):
            pix: list[tuple[int, int, int]] = []
            rmin = gmin = bmin = 255
            rmax = gmax = bmax = 0
            for y in range(4):
                off = (by + y) * stride + bx * 4
                for x in range(4):
                    r = mv[off + x * 4]
                    g = mv[off + x * 4 + 1]
                    b = mv[off + x * 4 + 2]
                    pix.append((r, g, b))
                    if r < rmin:
                        rmin = r
                    if r > rmax:
                        rmax = r
                    if g < gmin:
                        gmin = g
                    if g > gmax:
                        gmax = g
                    if b < bmin:
                        bmin = b
                    if b > bmax:
                        bmax = b
            dr, dg, db = rmax - rmin, gmax - gmin, bmax - bmin
            e0 = pix[0]
            e1 = pix[0]
            pmin = 1 << 30
            pmax = -(1 << 30)
            for p in pix:
                proj = p[0] * dr + p[1] * dg + p[2] * db
                if proj < pmin:
                    pmin = proj
                    e0 = p
                if proj > pmax:
                    pmax = proj
                    e1 = p
            p0 = 1 if ((e0[0] & 1) + (e0[1] & 1) + (e0[2] & 1)) >= 2 else 0
            p1 = 1 if ((e1[0] & 1) + (e1[1] & 1) + (e1[2] & 1)) >= 2 else 0
            q0 = [e0[0] >> 1, e0[1] >> 1, e0[2] >> 1, 127]
            q1 = [e1[0] >> 1, e1[1] >> 1, e1[2] >> 1, 127]
            d0 = ((q0[0] << 1) | p0, (q0[1] << 1) | p0, (q0[2] << 1) | p0)
            d1 = ((q1[0] << 1) | p1, (q1[1] << 1) | p1, (q1[2] << 1) | p1)
            idxs: list[int] = []
            for r, g, b in pix:
                bk = 0
                berr = 1 << 30
                for k in range(16):
                    w = w4[k]
                    rr = ((64 - w) * d0[0] + w * d1[0] + 32) >> 6
                    gg = ((64 - w) * d0[1] + w * d1[1] + 32) >> 6
                    bb = ((64 - w) * d0[2] + w * d1[2] + 32) >> 6
                    err = (rr - r) ** 2 + (gg - g) ** 2 + (bb - b) ** 2
                    if err < berr:
                        berr = err
                        bk = k
                idxs.append(bk)
            if idxs[0] >= 8:
                q0, q1 = q1, q0
                p0, p1 = p1, p0
                idxs = [15 - i for i in idxs]
            val = 0x40
            pos = 7
            for bits, n in (
                (q0[0], 7), (q1[0], 7),
                (q0[1], 7), (q1[1], 7),
                (q0[2], 7), (q1[2], 7),
                (q0[3], 7), (q1[3], 7),
                (p0, 1), (p1, 1),
                (idxs[0], 3),
            ):
                val |= bits << pos
                pos += n
            for i in range(1, 16):
                val |= idxs[i] << pos
                pos += 4
            out.extend(val.to_bytes(16, "little"))
    return bytes(out)


def encode_rgba_to_bc7_dds(rgba_bytes: bytes, width: int, height: int, out_path: Path) -> Path:
    """Encode raw RGBA8 pixels into a PS5-ready ``DXGI_FORMAT_BC7_UNORM`` DDS file."""
    expected_in = width * height * 4
    if len(rgba_bytes) != expected_in:
        raise ValueError(f"Expected {expected_in} RGBA bytes for {width}x{height}, got {len(rgba_bytes)}")
    if (width % 4) != 0 or (height % 4) != 0:
        raise ValueError(f"BC7 DDS dimensions must be multiples of 4, got {width}x{height}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    encoder = _ensure_native_encoder()
    if encoder is not None:
        with tempfile.NamedTemporaryFile(prefix=f"{PORT_SLUG}_bc7_", suffix=".rgba", delete=False) as tf:
            tf.write(rgba_bytes)
            raw_path = Path(tf.name)
        try:
            subprocess.run([str(encoder), str(width), str(height), str(raw_path), str(out_path)], check=True)
            return out_path
        finally:
            raw_path.unlink(missing_ok=True)

    out_path.write_bytes(_encode_bc7_mode6_python(rgba_bytes, width, height))
    return out_path


def generate_ps5_home_dds(
    sce_sys_dir: Path,
    *,
    options: ArtworkOptions | None = None,
    size: tuple[int, int] = PS5_HOME_DDS_SIZE,
) -> dict[str, Path]:
    """Generate native PS5 Home Screen 4K ``pic0.dds`` and ``pic1.dds`` (``DXGI_FORMAT_BC7_UNORM``).

    When *options* supplies a high-resolution ``cover_image`` (and optional ``logo_image``),
    the 4K canvas is composed directly from the source files for maximum crispness. Otherwise,
    ``sce_sys_dir/pic1.png`` and ``sce_sys_dir/pic0.png`` are upscaled cleanly.
    """
    from PIL import Image  # noqa: PLC0415

    w, h = size
    sce_sys_dir.mkdir(parents=True, exist_ok=True)

    if options is not None and options.cover_image is not None and options.cover_image.is_file():
        cover_im = Image.open(options.cover_image).convert("RGBA")
        bg_clean = _fit_cover_image(
            cover_im,
            w,
            h,
            fit_mode=options.fit_mode,
            zoom=options.cover_zoom,
            offset_x=options.cover_offset_x,
            offset_y=options.cover_offset_y,
        )
        bg_logo = bg_clean.copy()
        if options.logo_image is not None and options.logo_image.is_file():
            logo_im = Image.open(options.logo_image).convert("RGBA")
            _overlay_logo(
                bg_logo,
                logo_im,
                scale_frac=max(0.20, min(0.55, options.logo_scale * 0.42)),
                offset_x=-0.27,
                offset_y=0.28,
            )
    else:
        src_clean = sce_sys_dir / "pic1.png"
        src_logo = sce_sys_dir / "pic0.png"
        if not src_clean.is_file() or not src_logo.is_file():
            raise FileNotFoundError(
                f"Expected pic0.png and pic1.png in {sce_sys_dir} before generating 4K BC7 DDS covers."
            )
        bg_clean = Image.open(src_clean).convert("RGBA").resize((w, h), Image.Resampling.LANCZOS)
        bg_logo = Image.open(src_logo).convert("RGBA").resize((w, h), Image.Resampling.LANCZOS)

    written: dict[str, Path] = {}
    written["pic0.dds"] = encode_rgba_to_bc7_dds(bg_logo.tobytes(), w, h, sce_sys_dir / "pic0.dds")
    written["pic1.dds"] = encode_rgba_to_bc7_dds(bg_clean.tobytes(), w, h, sce_sys_dir / "pic1.dds")
    icon_src = sce_sys_dir / "icon0.png"
    if icon_src.is_file():
        icon_im = Image.open(icon_src).convert("RGBA").resize((512, 512), Image.Resampling.LANCZOS)
        written["icon0.dds"] = encode_rgba_to_bc7_dds(icon_im.tobytes(), 512, 512, sce_sys_dir / "icon0.dds")
    return written
