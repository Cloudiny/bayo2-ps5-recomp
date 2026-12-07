#!/usr/bin/env python3
# ps5-switch-recomp-template — Dev-only TCP bridge forwarding PS5 plat_child_start() to host totk_xlate --serve.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Dev TCP bridge for live PS5 shader discovery (Golden Rule Stage 2 -> 0-miss offline lock)."""

from __future__ import annotations

import argparse
import json
import socket
import struct
import subprocess
import tempfile
import threading
from pathlib import Path


def _recv_exact(sock: socket.socket, n: int) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < n:
        part = sock.recv(n - len(chunks))
        if not part:
            return None
        chunks.extend(part)
    return bytes(chunks)


def _handle_client(conn: socket.socket, addr: tuple[str, int], xlate_exe: Path) -> None:
    print(f"[bridge] PS5 connected from {addr[0]}:{addr[1]}", flush=True)
    proc = subprocess.Popen(
        [str(xlate_exe), "--serve"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None
    translated = 0
    failed = 0
    try:
        with tempfile.TemporaryDirectory(prefix="ps5_xlate_bridge_") as tmp:
            tmp_dir = Path(tmp)
            out_dir = tmp_dir / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            idx = 0
            while True:
                hdr = _recv_exact(conn, 8)
                if hdr is None:
                    break
                line_len, code_len = struct.unpack("<II", hdr)
                if line_len > (1 << 20) or code_len > (32 << 20):
                    break
                raw_line = _recv_exact(conn, line_len)
                if raw_line is None:
                    break
                raw_code = _recv_exact(conn, code_len) if code_len else b""
                if raw_code is None:
                    break

                idx += 1
                code_file = tmp_dir / f"job_{idx}.code"
                code_file.write_bytes(raw_code)

                req = json.loads(raw_line.decode("utf-8"))
                job = req.get("job", req)
                key = str(job["key"])
                job["code"] = str(code_file)
                req["out"] = str(out_dir)

                proc.stdin.write((json.dumps(req, separators=(",", ":")) + "\n").encode("utf-8"))
                proc.stdin.flush()

                reply_line = proc.stdout.readline()
                if not reply_line:
                    break
                reply_bytes = reply_line.rstrip(b"\r\n")

                spv_path = out_dir / f"{key}.spv"
                res_path = out_dir / f"{key}.res.json"
                spv_bytes = spv_path.read_bytes() if spv_path.is_file() else b""
                res_bytes = res_path.read_bytes() if res_path.is_file() else b""

                if reply_bytes.startswith(b"ok "):
                    translated += 1
                    if translated <= 5 or translated % 20 == 0:
                        print(
                            f"[bridge] ok #{translated} key={key[:12]}.. spv={len(spv_bytes)}B res={len(res_bytes)}B",
                            flush=True,
                        )
                else:
                    failed += 1
                    print(f"[bridge] FAIL #{failed}: {reply_bytes.decode('utf-8', 'replace')}", flush=True)

                conn.sendall(struct.pack("<III", len(reply_bytes), len(spv_bytes), len(res_bytes)))
                conn.sendall(reply_bytes)
                if spv_bytes:
                    conn.sendall(spv_bytes)
                if res_bytes:
                    conn.sendall(res_bytes)

                code_file.unlink(missing_ok=True)
                spv_path.unlink(missing_ok=True)
                res_path.unlink(missing_ok=True)
    except Exception as exc:
        print(f"[bridge] client {addr} error: {exc}", flush=True)
    finally:
        conn.close()
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        print(f"[bridge] disconnected {addr[0]}:{addr[1]} (ok={translated}, fail={failed})", flush=True)


def _connect_worker(host: str, port: int, xlate_exe: Path, worker_id: int) -> None:
    import time

    while True:
        try:
            sock = socket.create_connection((host, port), timeout=5)
            sock.settimeout(None)
            _handle_client(sock, (host, port), xlate_exe)
        except OSError:
            time.sleep(0.5)


def main() -> int:
    ap = argparse.ArgumentParser(description="TCP bridge for live PS5 shader translation.")
    ap.add_argument("--xlate", type=Path, required=True, help="Path to host totk_xlate executable")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=19113)
    ap.add_argument("--connect", default=None, help="Outbound connect mode: <ps5_ip>:<port> (matches listen://<port>)")
    ap.add_argument("--workers", type=int, default=2, help="Outbound worker connections in --connect mode")
    args = ap.parse_args()
    if not args.xlate.is_file():
        raise SystemExit(f"Missing translator executable: {args.xlate}")

    if args.connect:
        host, port_s = args.connect.rsplit(":", 1)
        port = int(port_s)
        print(f"[bridge] Outbound connect mode ({args.workers} workers) -> {host}:{port} ({args.xlate})", flush=True)
        threads = [
            threading.Thread(target=_connect_worker, args=(host, port, args.xlate, i), daemon=True)
            for i in range(max(1, args.workers))
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return 0

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(16)
    print(f"[bridge] Listening on {args.host}:{args.port} -> {args.xlate}", flush=True)
    while True:
        conn, addr = srv.accept()
        t = threading.Thread(target=_handle_client, args=(conn, addr, args.xlate), daemon=True)
        t.start()


if __name__ == "__main__":
    raise SystemExit(main())
