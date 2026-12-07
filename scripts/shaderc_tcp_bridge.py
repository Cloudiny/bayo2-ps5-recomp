#!/usr/bin/env python3
# eow-ps5-recomp — Dev-only TCP GLSL -> SPIR-V bridge for live PS5 shader discovery.
# Protocol:
#   Req:  [uint32_le shaderc_kind][uint32_le glsl_len][glsl_bytes]
#   Resp: [uint32_le status (0=ok, 1=err)][uint32_le payload_len][spv_or_err_bytes]
# SPDX-License-Identifier: GPL-3.0-or-later
"""Multithreaded glslc TCP bridge for live PS5 shader compilation + disk cache warmup."""

from __future__ import annotations

import argparse
import hashlib
import socket
import struct
import subprocess
import threading

STAGE_MAP = {
    0: "vert",  # shaderc_vertex_shader
    1: "frag",  # shaderc_fragment_shader
    2: "comp",  # shaderc_compute_shader
    3: "geom",  # shaderc_geometry_shader
    4: "tesc",  # shaderc_tess_control_shader
    5: "tese",  # shaderc_tess_evaluation_shader
}

_CACHE: dict[tuple[int, str], bytes] = {}
_LOCK = threading.Lock()
_STATS = {"compiled": 0, "cached": 0, "failed": 0}


def _recv_exact(conn: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _compile_glsl(kind: int, glsl: bytes) -> tuple[int, bytes]:
    stage = STAGE_MAP.get(kind, "frag")
    key = (kind, hashlib.sha256(glsl).hexdigest())
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _STATS["cached"] += 1
            return 0, hit

    res = subprocess.run(
        ["glslc", "--target-env=vulkan1.3", "-O0", f"-fshader-stage={stage}", "-x", "glsl", "-", "-o", "-"],
        input=glsl,
        capture_output=True,
        check=False,
    )
    if res.returncode != 0 or len(res.stdout) < 20:
        err = (res.stderr or b"glslc failed")[:1024]
        with _LOCK:
            _STATS["failed"] += 1
            n = _STATS["failed"]
        print(f"[shaderc-bridge] FAIL #{n} ({stage}): {err.decode('utf-8', 'replace').strip()[:200]}", flush=True)
        return 1, err

    spv = res.stdout
    with _LOCK:
        _CACHE[key] = spv
        _STATS["compiled"] += 1
        n = _STATS["compiled"]
    if n <= 20 or n % 25 == 0:
        print(f"[shaderc-bridge] OK #{n} ({stage}: {len(glsl)} B -> {len(spv)} B SPV)", flush=True)
    return 0, spv


def _handle(conn: socket.socket, addr: tuple[str, int]) -> None:
    try:
        hdr = _recv_exact(conn, 8)
        if not hdr:
            return
        kind, length = struct.unpack("<II", hdr)
        if length == 0 or length > 8 * 1024 * 1024:
            conn.sendall(struct.pack("<II", 1, 0))
            return
        glsl = _recv_exact(conn, length)
        if glsl is None:
            return
        status, payload = _compile_glsl(kind, glsl)
        conn.sendall(struct.pack("<II", status, len(payload)) + payload)
    except Exception as exc:
        print(f"[shaderc-bridge] client {addr} error: {exc}", flush=True)
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="GLSL -> SPIR-V TCP bridge for PS5 EoWRecomp.")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=19450)
    args = ap.parse_args()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(64)
    print(f"[shaderc-bridge] listening on {args.host}:{args.port} (glslc Vulkan 1.3)", flush=True)
    while True:
        conn, addr = srv.accept()
        threading.Thread(target=_handle, args=(conn, addr), daemon=True).start()


if __name__ == "__main__":
    raise SystemExit(main())
