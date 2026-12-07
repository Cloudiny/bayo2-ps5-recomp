#!/usr/bin/env python3
# ps5-switch-recomp-template — Per-port legal metadata-only shader answer variant merger.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Decode TOTKSANS records from shader-answers.bin (PC playthrough or PS5 xlate_tcp_bridge)
and merge unique legal metadata-only rows (code_hash + stage + tex/img/attr/fout types,
zero game bytecode) strictly into THIS port's docs/<PORT_SLUG>_shader_variants.tsv.

Per-port isolation:
- Target TSV is derived from builder.PORT_SLUG (never shared across projects).
- Default PS5 FTP path is derived from builder.DATA_SLUG (/data/<DATA_SLUG>/shader-answers.bin).
- Optional --seed-nvn2 filters records to code_hashes present in this port's own game dump.
"""

from __future__ import annotations

import argparse
import ftplib
import io
import json
import struct
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder import DATA_SLUG, GAME_DISPLAY_NAME, PORT_SLUG, TITLE_ID  # noqa: E402

DEFAULT_TSV = PROJECT_ROOT / "docs" / f"{PORT_SLUG}_shader_variants.tsv"
DEFAULT_REMOTE_PATH = f"/data/{DATA_SLUG}/shader-answers.bin"
HEADER_LINE = (
    f"# {GAME_DISPLAY_NAME} ({TITLE_ID}) — Legal Metadata-Only Shader Answer Variants "
    "(MIT / Zero Game Bytecode — Strictly Scoped to This Port)"
)

STAGE_NAMES = {0: "vs", 1: "tcs", 2: "tes", 3: "gs", 4: "fs", 5: "cs"}
TEX_NAMES = {
    1: "1d",
    2: "1darray",
    3: "buffer",
    4: "2d",
    5: "2darray",
    6: "2dms",
    7: "2dmsarray",
    8: "3d",
    9: "cube",
    10: "cubearray",
}
TYP_NAMES = {0: "float", 1: "sint", 2: "uint"}


def decode_answers_bin(data: bytes) -> list[tuple[str, str, str]]:
    """Return list of (code_hash_hex, stage_name, canonical_json) from TOTKSANS bytes."""
    if len(data) < 16 or data[:8] != b"TOTKSANS":
        raise ValueError("Invalid shader-answers.bin header (expected TOTKSANS)")
    version, rec_size = struct.unpack_from("<II", data, 8)
    if version not in (1, 2) or rec_size < 204:
        raise ValueError(f"Unsupported TOTKSANS version={version} rec_size={rec_size}")

    rows: list[tuple[str, str, str]] = []
    pos = 16
    while pos + rec_size <= len(data):
        rec = data[pos : pos + rec_size]
        pos += rec_size
        stage_id = struct.unpack_from("<I", rec, 0)[0]
        stage = STAGE_NAMES.get(stage_id)
        if stage is None:
            continue
        code_hash = rec[4:36].hex()
        tex_type = rec[68:100]
        img_type = rec[100:132]
        img_fmt = rec[132:164]
        attr_type = rec[164:196]
        frag_out = rec[196:204]

        deps: dict[str, dict[str, object]] = {}
        tex_map = {str(i): TEX_NAMES[t] for i, t in enumerate(tex_type) if t in TEX_NAMES}
        if tex_map:
            deps["tex"] = tex_map
        img_map = {
            str(i): {"type": TEX_NAMES[t], "fmt": int(img_fmt[i])}
            for i, t in enumerate(img_type)
            if t in TEX_NAMES
        }
        if img_map:
            deps["img"] = img_map
        attr_map = {str(i): TYP_NAMES[t] for i, t in enumerate(attr_type) if t in TYP_NAMES and t != 0}
        if attr_map:
            deps["attr"] = attr_map
        fout_map = {str(i): TYP_NAMES[t] for i, t in enumerate(frag_out) if t in TYP_NAMES and t != 0}
        if fout_map:
            deps["fout"] = fout_map

        if not deps:
            continue
        deps_json = json.dumps(deps, sort_keys=True, separators=(",", ":"))
        rows.append((code_hash, stage, deps_json))
    return rows


def fetch_answers_via_ftp(host: str, port: int, remote_path: str) -> bytes:
    ftp = ftplib.FTP()
    ftp.connect(host, port, timeout=15)
    ftp.login("anonymous", "")
    buf = io.BytesIO()
    ftp.retrbinary(f"RETR {remote_path}", buf.write)
    ftp.quit()
    return buf.getvalue()


def merge_into_tsv(tsv_path: Path, new_rows: list[tuple[str, str, str]]) -> tuple[int, int]:
    existing: set[tuple[str, str, str]] = set()
    if tsv_path.is_file():
        for ln in tsv_path.read_text(encoding="utf-8").splitlines():
            if not ln.startswith("V\t"):
                continue
            parts = ln.split("\t")
            if len(parts) >= 4:
                try:
                    norm = json.dumps(json.loads(parts[3]), sort_keys=True, separators=(",", ":"))
                except Exception:
                    norm = parts[3]
                existing.add((parts[1].lower(), parts[2].lower(), norm))

    before = len(existing)
    for ch, st, dj in new_rows:
        existing.add((ch.lower(), st.lower(), dj))
    added = len(existing) - before

    sorted_rows = sorted(existing, key=lambda r: (r[0], r[1], r[2]))
    lines = [HEADER_LINE] + [f"V\t{ch}\t{st}\t{dj}" for ch, st, dj in sorted_rows]
    tsv_path.parent.mkdir(parents=True, exist_ok=True)
    tsv_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return len(existing), added


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=f"Merge shader-answers.bin variants strictly into {DEFAULT_TSV.name} ({PORT_SLUG} / {TITLE_ID})"
    )
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--file", type=Path, help="Local shader-answers.bin path (from PC or PS5)")
    src.add_argument("--ftp-host", type=str, help=f"PS5 FTP IP address to fetch {DEFAULT_REMOTE_PATH}")
    ap.add_argument("--ftp-port", type=int, default=2121)
    ap.add_argument("--remote-path", type=str, default=DEFAULT_REMOTE_PATH)
    ap.add_argument("--tsv", type=Path, default=DEFAULT_TSV)
    args = ap.parse_args(argv)

    if args.ftp_host and DATA_SLUG not in args.remote_path:
        print(
            f"[error] Refusing cross-project merge: --remote-path ({args.remote_path}) does not match "
            f"this port's DATA_SLUG ({DATA_SLUG}).",
            file=sys.stderr,
        )
        return 2

    raw = args.file.read_bytes() if args.file else fetch_answers_via_ftp(args.ftp_host, args.ftp_port, args.remote_path)
    rows = decode_answers_bin(raw)
    total, added = merge_into_tsv(args.tsv, rows)
    print(f"[ok] [{PORT_SLUG}/{TITLE_ID}] Decoded {len(rows)} records -> {args.tsv} now has {total} unique variants (+{added} new)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
