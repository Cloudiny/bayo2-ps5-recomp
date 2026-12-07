#!/usr/bin/env python3
# ps5-switch-recomp-template — Self-contained PlayStation button prompt font overlay generator.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Patch Nintendo Switch Font/Font*.bfarc.zs (NinDev-HardKey.bfotf) with PlayStation prompts.

Zero external repo script dependency: uses internal builder.romfs_index + Python zstd directly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder import ENV_PREFIX, env_get, romfs_index  # noqa: E402

try:
    from compression import zstd as _zstd

    def _dict_id(data: bytes):
        return _zstd.get_frame_info(data).dictionary_id

    def _make_dict(raw: bytes):
        return _zstd.ZstdDict(raw)

    def zstd_decompress(data: bytes, dictionary=None) -> bytes:
        return _zstd.decompress(data, zstd_dict=dictionary)

    def zstd_compress(data: bytes) -> bytes:
        return _zstd.compress(data, level=9)
except ImportError:
    try:
        import zstandard as _zs  # type: ignore[import-not-found]
    except ImportError:
        _zs = None

    def _dict_id(data: bytes):
        return _zs.get_frame_parameters(data).dict_id if _zs is not None else 0

    def _make_dict(raw: bytes):
        return _zs.ZstdCompressionDict(raw) if _zs is not None else None

    def zstd_decompress(data: bytes, dictionary=None) -> bytes:
        if _zs is None:
            raise RuntimeError("zstd requires Python 3.14 (compression.zstd) or zstandard package")
        return _zs.ZstdDecompressor(dict_data=dictionary).decompress(data, max_output_size=1 << 30)

    def zstd_compress(data: bytes) -> bytes:
        if _zs is None:
            raise RuntimeError("zstd requires Python 3.14 (compression.zstd) or zstandard package")
        return _zs.ZstdCompressor(level=9).compress(data)

LAYOUT_MAP: dict[str, str] = {"western": "xbox", "nintendo": "nintendo"}
LAYOUT_DIR_NAME: dict[str, str] = {
    "western": "romfs-patches-ps",
    "nintendo": "romfs-patches-ps-nintendo",
}
FONT_MEMBER = "scft/NinDev-HardKey.bfotf"
FONT_ARCHIVE_RE = re.compile(r"^Font(_\w+)?\.Nin_\w+\.bfarc\.zs$")
FONT_ROMFS_RE = re.compile(r"Font/Font(_\w+)?\.Nin_\w+\.bfarc\.zs")

CX, CY, STROKE = 1318, 745, 310
LAYOUTS = {"xbox": "sewn", "nintendo": "esnw"}
FACE_CODES = (0xE0E0, 0xE0E1, 0xE0E2, 0xE0E3)
POS_SYMBOL = {"s": "cross", "e": "circle", "w": "square", "n": "triangle"}
DIAMOND_AT = {"e": 0xE0AB, "s": 0xE0AC, "n": 0xE0AD, "w": 0xE0AE}
PAIR_DIAMONDS = (0xE0CB, 0xE0CE)
LABELS = {0xE0E4: (0xE0E6, 1), 0xE0E5: (0xE0E7, 1), 0xE0E6: (0xE0E6, 2), 0xE0E7: (0xE0E7, 2)}


def _jitter(pts, amount=18, seed=1):
    out = []
    for i, (x, y) in enumerate(pts):
        a = math.sin((i + 1) * 12.9898 * seed) * 43758.5453
        b = math.sin((i + 1) * 78.233 * seed) * 12345.678
        out.append((x + (a - math.floor(a) - 0.5) * 2 * amount, y + (b - math.floor(b) - 0.5) * 2 * amount))
    return out


def _area(pts):
    return sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1] for i in range(len(pts))) / 2


def _wind(pts, ccw):
    return pts if (_area(pts) > 0) == ccw else pts[::-1]


def _rot(pts, deg, cx=CX, cy=CY):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return [(cx + (x - cx) * c - (y - cy) * s, cy + (x - cx) * s + (y - cy) * c) for x, y in pts]


def _poly(pts):
    return [("M", pts[0])] + [("L", p) for p in pts[1:]]


def _cross(size=760, w=STROKE):
    h = w / 2
    plus = [
        (CX - h, CY + size), (CX + h, CY + size), (CX + h, CY + h), (CX + size, CY + h),
        (CX + size, CY - h), (CX + h, CY - h), (CX + h, CY - size), (CX - h, CY - size),
        (CX - h, CY - h), (CX - size, CY - h), (CX - size, CY + h), (CX - h, CY + h),
    ]
    return [_poly(_wind(_jitter(_rot(plus, 45), seed=3), False))]


def _square(half=580, w=290):
    o = [(CX - half, CY - half), (CX + half, CY - half), (CX + half, CY + half), (CX - half, CY + half)]
    i = [(CX - half + w, CY - half + w), (CX + half - w, CY - half + w), (CX + half - w, CY + half - w), (CX - half + w, CY + half - w)]
    return [_poly(_wind(_jitter(_rot(o, 3), seed=5), False)), _poly(_wind(_jitter(_rot(i, 3), 12, seed=7), True))]


def _triangle(r=900, w=255):
    cy = CY - 90
    ri = r - 2 * w
    o = [(CX + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a))) for a in (90, 210, 330)]
    i = [(CX + ri * math.cos(math.radians(a)), cy + ri * math.sin(math.radians(a))) for a in (90, 210, 330)]
    return [_poly(_wind(_jitter(o, 20, seed=9), False)), _poly(_wind(_jitter(i, 10, seed=11), True))]


def _circle_contour(r, ccw):
    k = 4 / 3 * math.tan(math.pi / 8)
    pts = []
    for j in range(4):
        a0, a1 = math.pi / 2 * j, math.pi / 2 * (j + 1)
        p0 = (CX + r * math.cos(a0), CY + r * math.sin(a0))
        p3 = (CX + r * math.cos(a1), CY + r * math.sin(a1))
        pts.append((p0, (p0[0] - k * r * math.sin(a0), p0[1] + k * r * math.cos(a0)),
                    (p3[0] + k * r * math.sin(a1), p3[1] - k * r * math.cos(a1)), p3))
    if not ccw:
        pts = [(p3, p2, p1, p0) for p0, p1, p2, p3 in reversed(pts)]
    return [("M", pts[0][0])] + [("C", (p1, p2, p3)) for _, p1, p2, p3 in pts]


def _circle(r=680, w=275):
    return [_circle_contour(r, False), _circle_contour(r - w, True)]


DIGIT_1 = [(250, 0), (530, 0), (530, 1008), (320, 1008), (70, 870), (70, 640), (250, 730)]
DIGIT_2 = [
    (30, 0), (600, 0), (600, 240), (330, 240), (505, 455), (580, 590), (595, 740), (560, 880), (460, 975),
    (305, 1008), (150, 978), (55, 890), (18, 755), (262, 728), (282, 790), (312, 805), (345, 785), (352, 735),
    (322, 660), (30, 270),
]


def _digit(which, x0, y0):
    pts = DIGIT_1 if which == 1 else DIGIT_2
    return [_poly(_wind(_jitter([(x0 + x, y0 + y) for x, y in pts], 10, seed=13 + which), False))]


def _options_bars(n=3, length=1050, thick=210, gap=120):
    out, top = [], CY + (n * thick + (n - 1) * gap) / 2
    for k in range(n):
        y1 = top - k * (thick + gap)
        y0 = y1 - thick
        bar = [(CX - length / 2, y0), (CX + length / 2, y0), (CX + length / 2, y1), (CX - length / 2, y1)]
        out.append(_poly(_wind(_jitter(bar, 14, seed=17 + k), False)))
    return out


def _create_rays(thick=190):
    out = []
    for k, (deg, start, length) in enumerate(((140, 330, 430), (90, 300, 520), (40, 330, 430))):
        a = math.radians(deg)
        ux, uy = math.cos(a), math.sin(a)
        nx, ny = -uy, ux
        base = (CX + ux * start, CY - 420 + uy * start)
        tip = (base[0] + ux * length, base[1] + uy * length)
        h = thick / 2
        bar = [(base[0] + nx * h, base[1] + ny * h), (tip[0] + nx * h, tip[1] + ny * h),
               (tip[0] - nx * h, tip[1] - ny * h), (base[0] - nx * h, base[1] - ny * h)]
        out.append(_poly(_wind(_jitter(bar, 12, seed=23 + k), False)))
    return out


SYMBOLS = {"cross": _cross, "circle": _circle, "square": _square, "triangle": _triangle}


def _face_spec(layout: str) -> str:
    spec = LAYOUTS.get(layout, layout)
    if sorted(spec) != sorted("sewn"):
        raise ValueError(f"Unsupported layout {layout!r}")
    return spec


def _face(layout: str) -> dict[int, str]:
    return {code: POS_SYMBOL[pos] for code, pos in zip(FACE_CODES, _face_spec(layout))}


def _diamond_sources(layout: str) -> dict[int, int]:
    spec = _face_spec(layout)
    out = {DIAMOND_AT[home]: DIAMOND_AT[pos] for home, pos in zip(LAYOUTS["nintendo"], spec)}
    if spec == LAYOUTS["xbox"]:
        out[PAIR_DIAMONDS[0]], out[PAIR_DIAMONDS[1]] = PAIR_DIAMONDS[1], PAIR_DIAMONDS[0]
    return {a: b for a, b in out.items() if a != b}


def _read_index(data: bytes, pos: int):
    count = struct.unpack_from(">H", data, pos)[0]
    if not count:
        return [], pos + 2
    size = data[pos + 2]
    offs = [int.from_bytes(data[pos + 3 + i * size : pos + 3 + (i + 1) * size], "big") for i in range(count + 1)]
    first = pos + 2 + (count + 1) * size
    return [bytes(data[first + offs[i] : first + offs[i + 1]]) for i in range(count)], first + offs[-1]


def _write_index(items: list[bytes]) -> bytes:
    if not items:
        return b"\0\0"
    offs, total = [1], 1
    for it in items:
        total += len(it)
        offs.append(total)
    size = 1 if total < 0x100 else 2 if total < 0x10000 else 3 if total < 0x1000000 else 4
    return struct.pack(">HB", len(items), size) + b"".join(o.to_bytes(size, "big") for o in offs) + b"".join(items)


def _read_dict(data: bytes):
    out, operands, start, pos = [], [], 0, 0
    while pos < len(data):
        b = data[pos]
        if b <= 21:
            op = (12, data[pos + 1]) if b == 12 else b
            end = pos + (2 if b == 12 else 1)
            out.append((op, operands, data[start:pos]))
            operands, start, pos = [], end, end
        elif b == 28:
            operands.append(struct.unpack_from(">h", data, pos + 1)[0])
            pos += 3
        elif b == 29:
            operands.append(struct.unpack_from(">i", data, pos + 1)[0])
            pos += 5
        elif b == 30:
            pos += 1
            while data[pos] & 0x0F != 0x0F and data[pos] & 0xF0 != 0xF0:
                pos += 1
            pos += 1
            operands.append(None)
        elif b <= 246:
            operands.append(b - 139)
            pos += 1
        elif b <= 250:
            operands.append((b - 247) * 256 + data[pos + 1] + 108)
            pos += 2
        else:
            operands.append(-(b - 251) * 256 - data[pos + 1] - 108)
            pos += 2
    return out


def _charstring_contours(code: bytes, subrs: list[bytes], gsubrs: list[bytes]):
    def bias(n: int) -> int:
        return 107 if n < 1240 else 1131 if n < 33900 else 32768

    stack, contours, cur = [], [], None
    x = y = 0.0
    nstems = 0
    width = None
    first = [True]

    def take_width(expected_even: bool) -> None:
        nonlocal width
        if first[0]:
            first[0] = False
            if (len(stack) % 2 == 1) == expected_even:
                width = stack.pop(0)

    def move(dx, dy):
        nonlocal x, y, cur
        x, y = x + dx, y + dy
        cur = [("M", (x, y))]
        contours.append(cur)

    def line(dx, dy):
        nonlocal x, y
        x, y = x + dx, y + dy
        cur.append(("L", (x, y)))

    def curve(a, b, c, d, e, f):
        nonlocal x, y
        p1 = (x + a, y + b)
        p2 = (p1[0] + c, p1[1] + d)
        p3 = (p2[0] + e, p2[1] + f)
        x, y = p3
        cur.append(("C", (p1, p2, p3)))

    def run(prog: bytes):
        nonlocal nstems
        pos = 0
        while pos < len(prog):
            b = prog[pos]
            pos += 1
            if b >= 32 or b == 28 or b == 255:
                if b == 28:
                    stack.append(struct.unpack_from(">h", prog, pos)[0]); pos += 2
                elif b == 255:
                    stack.append(struct.unpack_from(">i", prog, pos)[0] / 65536); pos += 4
                elif b <= 246:
                    stack.append(b - 139)
                elif b <= 250:
                    stack.append((b - 247) * 256 + prog[pos] + 108); pos += 1
                else:
                    stack.append(-(b - 251) * 256 - prog[pos] - 108); pos += 1
                continue
            if b in (1, 3, 18, 23):
                take_width(True); nstems += len(stack) // 2; stack.clear()
            elif b in (19, 20):
                take_width(True); nstems += len(stack) // 2; stack.clear(); pos += (nstems + 7) // 8
            elif b == 21:
                take_width(True); move(stack[-2], stack[-1]); stack.clear()
            elif b == 22:
                take_width(False); move(stack[-1], 0); stack.clear()
            elif b == 4:
                take_width(False); move(0, stack[-1]); stack.clear()
            elif b == 5:
                for i in range(0, len(stack) - 1, 2): line(stack[i], stack[i + 1])
                stack.clear()
            elif b in (6, 7):
                horiz = b == 6
                for v in stack: line(v, 0) if horiz else line(0, v); horiz = not horiz
                stack.clear()
            elif b == 8:
                for i in range(0, len(stack) - 5, 6): curve(*stack[i : i + 6])
                stack.clear()
            elif b == 24:
                n = len(stack) - 2
                for i in range(0, n, 6): curve(*stack[i : i + 6])
                line(stack[-2], stack[-1]); stack.clear()
            elif b == 25:
                n = len(stack) - 6
                for i in range(0, n, 2): line(stack[i], stack[i + 1])
                curve(*stack[-6:]); stack.clear()
            elif b in (26, 27):
                s = list(stack)
                first_off = s.pop(0) if len(s) % 4 == 1 else 0
                for i in range(0, len(s), 4):
                    a, c, d, e = s[i : i + 4]
                    curve(first_off if i == 0 else 0, a, c, d, 0, e) if b == 26 else curve(a, first_off if i == 0 else 0, c, d, e, 0)
                stack.clear()
            elif b in (30, 31):
                s = list(stack)
                horiz = b == 31
                i = 0
                while i + 4 <= len(s):
                    last = i + 8 > len(s)
                    extra = s[i + 4] if last and i + 5 == len(s) else 0
                    if horiz: curve(s[i], 0, s[i + 1], s[i + 2], extra, s[i + 3])
                    else: curve(0, s[i], s[i + 1], s[i + 2], s[i + 3], extra)
                    horiz = not horiz
                    i += 4
                stack.clear()
            elif b == 10:
                run(subrs[int(stack.pop()) + bias(len(subrs))])
            elif b == 29:
                run(gsubrs[int(stack.pop()) + bias(len(gsubrs))])
            elif b == 11:
                return
            elif b == 14:
                take_width(False); stack.clear(); return
            else:
                raise ValueError(f"unsupported charstring opcode {b}")

    run(code)
    return width, contours


def _num(v: float) -> bytes:
    iv = int(round(v))
    return bytes([iv + 139]) if -107 <= iv <= 107 else struct.pack(">bh", 28, iv)


def _encode_charstring(width, contours) -> bytes:
    out, x, y, first = bytearray(), 0, 0, True
    for c in contours:
        for op, a in c:
            if op == "M":
                px, py = round(a[0]), round(a[1])
                if first and width is not None: out += _num(width)
                first = False; out += _num(px - x) + _num(py - y) + b"\x15"; x, y = px, py
            elif op == "L":
                px, py = round(a[0]), round(a[1])
                out += _num(px - x) + _num(py - y) + b"\x05"; x, y = px, py
            else:
                for p in a:
                    px, py = round(p[0]), round(p[1])
                    out += _num(px - x) + _num(py - y); x, y = px, py
                out += b"\x08"
    if first and width is not None: out += _num(width)
    return bytes(out + b"\x0e")


def _bbox(c):
    pts = [p for op, a in c for p in ((a,) if op != "C" else a)]
    return min(p[0] for p in pts), max(p[0] for p in pts), min(p[1] for p in pts), max(p[1] for p in pts)


def _charset_length(data: bytes, pos: int, nglyphs: int) -> int:
    fmt = data[pos]
    if fmt == 0:
        return 1 + 2 * (nglyphs - 1)
    covered, p = 1, pos + 1
    while covered < nglyphs:
        left = data[p + 2] if fmt == 1 else struct.unpack_from(">H", data, p + 2)[0]
        p += 3 if fmt == 1 else 4
        covered += left + 1
    return p - pos


class _Cff:
    def __init__(self, data: bytes) -> None:
        hdr = data[2]
        self.header = data[:hdr]
        _, pos = _read_index(data, hdr)
        self.name_index = data[hdr:pos]
        tops, pos2 = _read_index(data, pos)
        self.top = _read_dict(tops[0])
        _, pos3 = _read_index(data, pos2)
        self.strings = data[pos2:pos3]
        self.gsubrs, pos4 = _read_index(data, pos3)
        self.gsubr_bytes = data[pos3:pos4]
        ops = {op: operands for op, operands, _ in self.top}
        self.charstrings, _ = _read_index(data, ops[17][0])
        psize, poff = ops[18]
        private = _read_dict(data[poff : poff + psize])
        pops = {op: operands for op, operands, _ in private}
        self.subrs: list[bytes] = []
        end = poff + psize
        if 19 in pops:
            self.subrs, end = _read_index(data, poff + pops[19][0])
        self.private_block = data[poff:end]
        self.private_size = psize
        cs_at = ops[15][0] if 15 in ops else 0
        self.charset = data[cs_at : cs_at + _charset_length(data, cs_at, len(self.charstrings))] if cs_at > 2 else None

    def glyph(self, gid: int):
        return _charstring_contours(self.charstrings[gid], self.subrs, self.gsubrs)

    def build(self) -> bytes:
        def int5(v: int) -> bytes:
            return b"\x1d" + struct.pack(">i", v)

        def top_bytes(charset_off: int, cs_off: int, priv_off: int) -> bytes:
            out = bytearray()
            for op, _, raw in self.top:
                if op == 15:
                    raw = int5(charset_off) if self.charset is not None else raw
                elif op == 17:
                    raw = int5(cs_off)
                elif op == 18:
                    raw = int5(self.private_size) + int5(priv_off)
                out += raw + (bytes(op) if isinstance(op, tuple) else bytes([op]))
            return bytes(out)

        charstrings = _write_index(self.charstrings)
        top_len = len(_write_index([top_bytes(0, 0, 0)]))
        base = len(self.header) + len(self.name_index) + top_len + len(self.strings) + len(self.gsubr_bytes)
        charset_off = base
        cs_off = charset_off + (len(self.charset) if self.charset is not None else 0)
        priv_off = cs_off + len(charstrings)
        top = _write_index([top_bytes(charset_off, cs_off, priv_off)])
        return (
            bytes(self.header) + bytes(self.name_index) + top + bytes(self.strings) + bytes(self.gsubr_bytes)
            + (bytes(self.charset) if self.charset is not None else b"") + charstrings + bytes(self.private_block)
        )


def _sfnt_tables(font: bytes) -> dict[bytes, bytes]:
    return {
        struct.unpack_from(">4s", font, 12 + 16 * k)[0]: font[offset : offset + length]
        for k in range(struct.unpack_from(">H", font, 4)[0])
        for _, _, offset, length in (struct.unpack_from(">4sIII", font, 12 + 16 * k),)
    }


def _checksum(data: bytes) -> int:
    data = bytes(data) + bytes(-len(data) % 4)
    return sum(struct.unpack(f">{len(data) // 4}I", data)) & 0xFFFFFFFF


def _sfnt_build(font: bytes, tables: dict[bytes, bytes]) -> bytes:
    n = struct.unpack_from(">H", font, 4)[0]
    tags = [struct.unpack_from(">4s", font, 12 + 16 * k)[0] for k in range(n)]
    order = sorted(tags, key=lambda t: struct.unpack_from(">I", font, 12 + 16 * tags.index(t) + 8)[0])
    head = bytearray(tables[b"head"])
    struct.pack_into(">I", head, 8, 0)
    tables = {**tables, b"head": bytes(head)}
    out = bytearray(font[: 12 + 16 * n])
    offsets: dict[bytes, int] = {}
    for t in order:
        out += bytes(-len(out) % 4)
        offsets[t] = len(out)
        out += tables[t]
    out += bytes(-len(out) % 4)
    for k, t in enumerate(tags):
        struct.pack_into(">4sIII", out, 12 + 16 * k, t, _checksum(tables[t]), offsets[t], len(tables[t]))
    struct.pack_into(">I", out, offsets[b"head"] + 8, (0xB1B0AFBA - _checksum(out)) & 0xFFFFFFFF)
    return bytes(out)


def _cmap_lookup(cmap: bytes, code: int) -> int:
    for k in range(struct.unpack_from(">H", cmap, 2)[0]):
        platform, encoding, offset = struct.unpack_from(">HHI", cmap, 4 + 8 * k)
        if (platform, encoding) != (3, 1) or struct.unpack_from(">H", cmap, offset)[0] != 4:
            continue
        seg = struct.unpack_from(">H", cmap, offset + 6)[0] // 2
        for s in range(seg):
            end = struct.unpack_from(">H", cmap, offset + 14 + 2 * s)[0]
            start = struct.unpack_from(">H", cmap, offset + 16 + 2 * seg + 2 * s)[0]
            if not start <= code <= end:
                continue
            delta = struct.unpack_from(">h", cmap, offset + 16 + 4 * seg + 2 * s)[0]
            at = offset + 16 + 6 * seg + 2 * s
            ro = struct.unpack_from(">H", cmap, at)[0]
            glyph = code if not ro else struct.unpack_from(">H", cmap, at + ro + 2 * (code - start))[0]
            return (glyph + delta) & 0xFFFF if glyph else 0
    raise ValueError(f"U+{code:04X} not found in font cmap")


def _plate_of(contours):
    return max(contours, key=lambda c: _bbox(c)[1] - _bbox(c)[0])


def _shifted(c, dx: float):
    return [(op, (a[0] + dx, a[1]) if op != "C" else tuple((p[0] + dx, p[1]) for p in a)) for op, a in c]


def _patch_ps_font(font: bytes, layout: str) -> bytes:
    tables = _sfnt_tables(font)
    cff = _Cff(tables[b"CFF "])
    moves = _diamond_sources(layout)
    gid = {code: _cmap_lookup(tables[b"cmap"], code) for code in (*FACE_CODES, *LABELS, 0xE0EF, 0xE0F0, *moves)}
    original = {code: cff.glyph(g) for code, g in gid.items()}
    new = {}
    for code, sym in _face(layout).items():
        width, cs = original[code]
        new[code] = _encode_charstring(width, [_plate_of(cs)] + SYMBOLS[sym]())
    for code, (source, which) in LABELS.items():
        width, cs = original[code]
        plate = _plate_of(cs)
        _, src = original[source]
        inner = [c for c in src if c is not _plate_of(src)]
        z = min(inner, key=lambda c: _bbox(c)[0])
        letter = [c for c in inner if _bbox(c)[0] > _bbox(z)[1] - 40]
        lx0, lx1, ly0 = min(_bbox(c)[0] for c in letter), max(_bbox(c)[1] for c in letter), min(_bbox(c)[2] for c in letter)
        gap, dw = 90, 600 * (0.82 if which == 1 else 1.0)
        px0, px1 = _bbox(plate)[0], _bbox(plate)[1]
        start = (px0 + px1) / 2 - ((lx1 - lx0) + gap + dw) / 2
        moved = [_shifted(c, start - lx0) for c in letter]
        new[code] = _encode_charstring(width, [plate] + moved + _digit(which, start + (lx1 - lx0) + gap - (60 if which == 1 else 0), ly0))
    for code, art in ((0xE0EF, _options_bars), (0xE0F0, _create_rays)):
        width, cs = original[code]
        new[code] = _encode_charstring(width, [_plate_of(cs)] + art())
    for a, b in moves.items():
        new[a] = cff.charstrings[gid[b]]
    for code, cs in new.items():
        cff.charstrings[gid[code]] = cs
    return _sfnt_build(font, {**tables, b"CFF ": cff.build()})


def _bfotf_unwrap(data: bytes) -> tuple[bytes, bytes]:
    key = bytes(x ^ y for x, y in zip(data[4:8], struct.pack(">I", len(data) - 8)))
    return key, bytes(x ^ key[i % 4] for i, x in enumerate(data[8:]))


def _bfotf_wrap(head4: bytes, key: bytes, font: bytes) -> bytes:
    plain = bytes(head4) + struct.pack(">I", len(font)) + font
    return plain[:4] + bytes(x ^ key[i % 4] for i, x in enumerate(plain[4:]))


def _sarc_nodes(data: bytes):
    assert data[:4] == b"SARC" and data[6:8] == b"\xff\xfe"
    header, size, start = struct.unpack_from("<HxxII", data, 4)
    assert size == len(data) and data[header : header + 4] == b"SFAT"
    count = struct.unpack_from("<H", data, header + 6)[0]
    names = header + 12 + count * 16 + 8
    out = []
    for i in range(count):
        node = header + 12 + i * 16
        _, attribute, lo, hi = struct.unpack_from("<4I", data, node)
        off = names + (attribute & 0xFFFFFF) * 4
        out.append((data[off : data.index(0, off, start)].decode("utf-8"), node, start + lo, start + hi))
    return out


def _sarc_replace(data: bytes, new: dict[str, bytes]) -> bytes:
    start = struct.unpack_from("<I", data, 12)[0]
    out = bytearray(data[:start])
    for name, node, lo, hi in sorted(_sarc_nodes(data), key=lambda n: n[2]):
        align = min(lo & -lo, 0x2000) if lo else 0x2000
        out += bytes(-len(out) % align)
        body = new.get(name, data[lo:hi])
        struct.pack_into("<II", out, node + 8, len(out) - start, len(out) - start + len(body))
        out += body
    struct.pack_into("<I", out, 8, len(out))
    return bytes(out)


def default_out_dir_for_layout(layout: str = "western", build_root: Path | None = None) -> Path:
    if layout not in LAYOUT_DIR_NAME:
        raise ValueError(f"Unsupported --layout {layout!r}")
    if build_root is not None:
        root = build_root
    elif env_get("APPIMAGE_ROOT"):
        root = Path.cwd() / "build"
    else:
        root = PROJECT_ROOT / "build"
    return root / LAYOUT_DIR_NAME[layout]


def resolve_romfs_source(romfs_dir: Path) -> tuple[str, Path, list[Path]]:
    resolved = romfs_dir.resolve()
    if not resolved.is_dir():
        raise FileNotFoundError(f"RomFS directory not found: {resolved}")
    if (resolved / "index.json").is_file():
        index = json.loads((resolved / "index.json").read_text(encoding="utf-8"))
        archives = [
            resolved / row["path"]
            for row in index.get("files", [])
            if FONT_ARCHIVE_RE.fullmatch(Path(row["path"]).name)
            and Path(row["path"]).parent.as_posix() == "Font"
        ]
        if archives:
            return "indexed", resolved, sorted(archives)
    candidates = [resolved]
    updates = resolved / "updates"
    if updates.is_dir():
        candidates.extend(sorted((d / "romfs" for d in updates.iterdir() if d.is_dir()), reverse=True))
    candidates.append(resolved / "base" / "romfs")
    for candidate in candidates:
        font_dir = candidate / "Font"
        if font_dir.is_dir():
            archives = sorted(p for p in font_dir.iterdir() if p.is_file() and FONT_ARCHIVE_RE.fullmatch(p.name))
            if archives:
                return "loose", candidate, archives
    return "none", resolved, []


def _generate_overlay(romfs: Path, out: Path, layout: str) -> int:
    index = json.loads((romfs / "index.json").read_text(encoding="utf-8"))
    if index.get("status") != "pass":
        raise ValueError("RomFS index did not pass integrity check")
    files = index["files"]
    lines = [f"# path\tsize\tsha256\toriginal_sha256 (scripts/ps_prompts.py --layout {layout})"]
    outputs, made = [], {}
    with romfs_index.open_image(romfs, index) as image:
        def read(row):
            image.seek(row["offset"])
            raw = image.read(row["size"])
            if len(raw) != row["size"]:
                raise ValueError(f"{row['path']}: packed resource truncated")
            return raw

        dictionaries = {}
        for row in files:
            if row["path"].lower().endswith("zsdic.pack.zs"):
                pack = zstd_decompress(read(row))
                for _, _, lo, hi in _sarc_nodes(pack):
                    member = pack[lo:hi]
                    if member[:4] == b"\x37\xa4\x30\xec":
                        dictionaries[struct.unpack_from("<I", member, 4)[0]] = _make_dict(member)

        archives = [r for r in files if FONT_ROMFS_RE.fullmatch(r["path"])]
        for row in archives:
            raw = read(row)
            sarc = zstd_decompress(raw, dictionaries.get(_dict_id(raw)))
            members = {name: (lo, hi) for name, _, lo, hi in _sarc_nodes(sarc)}
            if FONT_MEMBER not in members:
                continue
            lo, hi = members[FONT_MEMBER]
            wrapped = sarc[lo:hi]
            digest = hashlib.sha256(wrapped).hexdigest()
            if digest not in made:
                key, font = _bfotf_unwrap(wrapped)
                if font[:4] != b"OTTO":
                    continue
                made[digest] = _bfotf_wrap(wrapped[:4], key, _patch_ps_font(font, layout))
            patched = zstd_compress(_sarc_replace(sarc, {FONT_MEMBER: made[digest]}))
            outputs.append((row["path"], raw, patched))

    if not outputs:
        print(f"[prompts] note: no compatible {FONT_MEMBER} archives found in {romfs}; skipping prompt font patch.")
        return 0

    for path, raw, patched in outputs:
        dest = out / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(patched)
        lines.append("\t".join((path, str(len(patched)), hashlib.sha256(patched).hexdigest(), hashlib.sha256(raw).hexdigest())))
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "manifest.tsv.tmp"
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(out / "manifest.tsv")
    print(f"[ok] PlayStation prompts ({layout}): patched {len(outputs)} archives -> {out}")
    return len(outputs)


def generate_ps_prompts(romfs_dir: Path, out_dir: Path | None = None, layout: str = "western") -> dict[str, Any]:
    """Generate self-contained PlayStation prompt overlay into *out_dir*."""
    upstream_layout = LAYOUT_MAP[layout]
    resolved_out = (out_dir if out_dir is not None else default_out_dir_for_layout(layout)).resolve()
    kind, resolved_root, archives = resolve_romfs_source(romfs_dir)
    if kind == "none":
        print(f"[prompts] note: no Nintendo Font*.bfarc.zs found under {resolved_root}; skipping prompt patch.")
        return {"romfs_kind": "none", "romfs_root": str(resolved_root), "out_dir": str(resolved_out), "patched": 0}
    if kind == "indexed":
        patched = _generate_overlay(resolved_root, resolved_out, upstream_layout)
        return {"romfs_kind": kind, "romfs_root": str(resolved_root), "out_dir": str(resolved_out), "patched": patched}

    with tempfile.TemporaryDirectory(prefix="ps_prompts_idx_") as tmp:
        staging = Path(tmp)
        entries, off = [], 0
        for p in archives:
            size = p.stat().st_size
            entries.append({"path": p.relative_to(resolved_root).as_posix(), "offset": off, "size": size})
            off += size
        (staging / "index.json").write_text(
            json.dumps({"status": "pass", "loose": str(resolved_root), "romfs_size": off, "romfs_sha256": "0" * 64, "files": entries}),
            encoding="utf-8",
        )
        patched = _generate_overlay(staging, resolved_out, upstream_layout)
    return {"romfs_kind": kind, "romfs_root": str(resolved_root), "out_dir": str(resolved_out), "patched": patched}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Self-contained PlayStation prompt font overlay generator.")
    ap.add_argument("--romfs-dir", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, default=None)
    ap.add_argument("--layout", choices=tuple(LAYOUT_MAP), default="western")
    args = ap.parse_args(argv)
    generate_ps_prompts(romfs_dir=args.romfs_dir, out_dir=args.out_dir, layout=args.layout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
