#!/usr/bin/env python3
# ps5-switch-recomp-template — Autonomous PS5 FTP + Orbit Play Helper + ShadowMount+ test harness.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reusable Golden Rule autonomous PS5 test harness with atomic .tmp -> RNFR/RNTO IPC triggers."""

from __future__ import annotations

import argparse
import ftplib
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _ftp(host: str, port: int, timeout: float = 12.0) -> ftplib.FTP:
    c = ftplib.FTP()
    c.connect(host, port, timeout=timeout)
    c.login()
    c.set_pasv(True)
    return c


def _atomic_ftp_write(c: ftplib.FTP, remote_path: str, payload: bytes) -> None:
    """Upload to `<remote_path>.tmp` and issue atomic FTP `RNFR`/`RNTO` rename."""
    tmp_path = f"{remote_path}.tmp"
    c.storbinary(f"STOR {tmp_path}", io.BytesIO(payload))
    c.rename(tmp_path, remote_path)


def _orbit_key(token_path: Path) -> str:
    data = json.loads(token_path.read_text(encoding="utf-8"))
    key = str(data.get("key") or data.get("token") or "").strip()
    if not key:
        raise RuntimeError(f"No trust 'key' found in {token_path}")
    return key


def orbit_launch(host: str, orbit_port: int, title_id: str, token_path: Path) -> dict:
    """Acquire session, launch *title_id*, and immediately release session (zero 409 busy)."""
    key = _orbit_key(token_path)
    base = f"http://{host}:{orbit_port}"
    base_hdrs = {
        "X-Orbit-Play-Client": "1",
        "Authorization": f"Bearer {key}",
    }

    def _req(method: str, path: str, extra: dict[str, str] | None = None) -> dict:
        hdrs = dict(base_hdrs)
        if extra:
            hdrs.update(extra)
        req = urllib.request.Request(
            base + path,
            data=(b"" if method == "POST" else None),
            headers=hdrs,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            return json.loads(resp.read().decode("utf-8"))

    proof = None
    for attempt in range(5):
        try:
            sess = _req("GET", "/v1/session")
            proof = sess["proof"]
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 409 and attempt < 4:
                time.sleep(1.5)
                continue
            raise
    if not proof:
        raise RuntimeError("Failed to acquire Orbit Play session proof")

    review = {"X-Orbit-Play-Review": proof}
    _req("POST", "/v1/session", review)
    try:
        launched = _req("POST", f"/v1/games/{title_id}/launch", review)
    finally:
        try:
            _req("POST", "/v1/session/end", review)
        except Exception:
            pass
    return launched


def shadowmount_remount(host: str, title_id: str, shadow_port: int = 10101) -> dict:
    """Reset ShadowMount+ retry attempts and remount *title_id* without console reboot."""
    base = f"http://{host}:{shadow_port}/api/v1"

    def _post(path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    scan_res = _post("/scan", {"reset_attempts": True})
    mount_res = _post("/games/mount", {"title_id": title_id})
    return {"scan": scan_res, "mount": mount_res}


def remote_exit(host: str, ftp_port: int, data_root: str, wait_s: float = 5.0) -> None:
    c = _ftp(host, ftp_port)
    try:
        _atomic_ftp_write(c, f"{data_root}/exit.flag", b"1\n")
    finally:
        c.quit()
    if wait_s > 0:
        time.sleep(wait_s)


def send_input(host: str, ftp_port: int, data_root: str, cmd: str, *, wake: bool = False) -> None:
    if wake:
        c = _ftp(host, ftp_port)
        try:
            _atomic_ftp_write(c, f"{data_root}/cmd_input.txt", b"R3 50\n")
        finally:
            c.quit()
        time.sleep(0.75)
    c = _ftp(host, ftp_port)
    try:
        _atomic_ftp_write(c, f"{data_root}/cmd_input.txt", (cmd.strip() + "\n").encode("utf-8"))
    finally:
        c.quit()


def capture_snap(host: str, ftp_port: int, data_root: str, out_png: Path, wait_s: float = 1.5) -> Path:
    c = _ftp(host, ftp_port)
    try:
        _atomic_ftp_write(c, f"{data_root}/snap.flag", b"1\n")
    finally:
        c.quit()
    time.sleep(wait_s)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    c = _ftp(host, ftp_port)
    try:
        with out_png.open("wb") as fh:
            c.retrbinary(f"RETR {data_root}/logs/snap.png", fh.write)
    finally:
        c.quit()
    return out_png


def pull_logs(host: str, ftp_port: int, data_root: str, out_dir: Path, tail: int = 25) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    c = _ftp(host, ftp_port)
    try:
        names: list[str] = []
        try:
            listing: list[str] = []
            c.retrlines(f"LIST {data_root}/logs", listing.append)
            for ln in listing:
                parts = ln.split()
                if parts and parts[-1].endswith(".log"):
                    names.append(f"{data_root}/logs/{parts[-1]}")
        except Exception:
            pass
        if not names:
            names = [f"{data_root}/logs/app.log", f"{data_root}/logs/ps5.log"]
        for remote in names:
            if not remote.endswith(".log"):
                continue
            if not remote.startswith("/"):
                remote = f"{data_root}/logs/{remote}"
            buf = io.BytesIO()
            try:
                c.retrbinary(f"RETR {remote}", buf.write)
            except Exception:
                continue
            local = out_dir / Path(remote).name
            local.write_bytes(buf.getvalue())
            lines = buf.getvalue().decode("utf-8", "replace").splitlines()
            print(f"=== {local.name} ({len(lines)} lines, last {tail}) ===")
            print("\n".join(lines[-tail:]))
    finally:
        c.quit()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Autonomous PS5 FTP + Orbit Play + ShadowMount+ test harness.")
    ap.add_argument("--host", default=os.environ.get("PS5_HOST", ""), help="PS5 IP address (or set PS5_HOST)")
    ap.add_argument("--ftp-port", type=int, default=2121)
    ap.add_argument("--orbit-port", type=int, default=34179)
    ap.add_argument("--shadow-port", type=int, default=10101)
    ap.add_argument("--data-root", required=True, help="On-console data root (e.g. /data/<slug>-ps5)")
    ap.add_argument("--token-file", type=Path, default=Path.home() / ".orbit-play-token.json")
    ap.add_argument("--exit", dest="do_exit", action="store_true", help="Request clean remote exit via atomic exit.flag")
    ap.add_argument("--remount", metavar="TITLE_ID", default=None, help="Reset & remount TITLE_ID via ShadowMount+ API")
    ap.add_argument("--launch", metavar="TITLE_ID", default=None, help="Launch TITLE_ID via Orbit Play Helper")
    ap.add_argument("--input", dest="inputs", action="append", default=[], help="Inject button/stick (repeatable)")
    ap.add_argument("--wake", action="store_true", help="Send R3 50 wake pulse before first --input")
    ap.add_argument("--snap", type=Path, default=None, help="Trigger atomic snap.flag and save PNG locally")
    ap.add_argument("--logs", type=Path, default=None, help="Pull all *.log files into directory and print tails")
    ap.add_argument("--tail", type=int, default=25)
    args = ap.parse_args(argv)
    if not args.host:
        raise SystemExit("Provide --host <PS5_IP> or set PS5_HOST")

    root = args.data_root.rstrip("/")
    if args.do_exit:
        remote_exit(args.host, args.ftp_port, root)
        print("[ok] Remote exit requested atomically and waited 5s")
    if args.remount:
        res = shadowmount_remount(args.host, args.remount, shadow_port=args.shadow_port)
        print(f"[ok] ShadowMount+ remount {args.remount}: {res}")
    if args.launch:
        res = orbit_launch(args.host, args.orbit_port, args.launch, args.token_file)
        print(f"[ok] Launched {args.launch}: {res}")
    for i, cmd in enumerate(args.inputs):
        send_input(args.host, args.ftp_port, root, cmd, wake=(args.wake and i == 0))
        print(f"[ok] Injected atomically: {cmd}")
        if i + 1 < len(args.inputs):
            time.sleep(0.6)
    if args.snap:
        saved = capture_snap(args.host, args.ftp_port, root, args.snap)
        print(f"[ok] Captured swapchain PNG -> {saved} ({saved.stat().st_size} B)")
    if args.logs:
        pull_logs(args.host, args.ftp_port, root, args.logs, tail=args.tail)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
