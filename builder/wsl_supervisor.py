# ps5-switch-recomp-template — Linux-only process-group supervisor for cancellable WSL2 builds.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Linux-only supervisor. Cancel just this build's process group, never personal WSL distros."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from builder import APP_NAME, INI_NAME, PORT_SLUG, TITLE_ID
from builder.build_cancel import CANCELLED_PREFIX

MARKER = ".build-session.json"
MAGIC = f"{PORT_SLUG}-build-session-v1"


def _title_files_for(title_name: str) -> set[str]:
    return {
        f"{title_name}/eboot.bin",
        f"{title_name}/{INI_NAME}",
        f"{title_name}/language.txt",
        f"{title_name}/{PORT_SLUG}_data_root.txt",
        f"{title_name}/sce_sys/param.json",
        f"{title_name}/sce_sys/icon0.png",
        f"{title_name}/sce_sys/pic0.png",
        f"{title_name}/sce_sys/pic1.png",
        f"{title_name}/sce_sys/pic0.dds",
        f"{title_name}/sce_sys/pic1.dds",
        f"{title_name}/sce_module/libc.prx",
    }


def linux_path(path: str | Path) -> Path:
    """Convert a Windows path to a Linux Path via `wslpath` (`shell=False`)."""
    return Path(
        subprocess.check_output(
            ["wslpath", "-u", str(path)],
            text=True,
            shell=False,
        ).strip()
    )


def write_state(path: Path, data: dict[str, Any]) -> None:
    """Atomically persist build session ownership state."""
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{PORT_SLUG}-session-",
        delete=False,
    ) as f:
        tmp = Path(f.name)
        json.dump(data, f)
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _ffpkg_stage_names(root: Path) -> set[str]:
    return {
        p.name
        for p in (*root.glob(".ffpkg-*"), *root.glob(".*_ffpkg_stage_*"))
    }


def prepare_workspace(title: Path, shader: Path):
    """Record ownership only for pre-absent allowlisted paths; never claim existing packages or files."""
    root = title.parent.resolve()
    if title.name not in (TITLE_ID, f"{TITLE_ID}-vulkan"):
        raise ValueError("Unexpected title output folder")
    root.mkdir(parents=True, exist_ok=True)
    marker = root / MARKER
    if marker.is_symlink():
        raise RuntimeError("Build session marker is a symbolic link")

    tname = title.name
    title_files = _title_files_for(tname)
    allowed = {
        "_work",
        "extracted-dumps",
        tname,
        f"{tname}/.work",
        f"{tname}/analysis",
        f"{title.name}/game",
        f"{tname}/extract",
        f"{tname}/extract/romfs",
        f"{tname}/mods",
        f"{tname}/spirv",
        f"{tname}/shader-cache",
        f"{tname}/sce_sys",
        f"{tname}/sce_module",
        "spirv",
        "shader-cache",
        "analysis",
        "extract",
        "extract/romfs",
        "mods",
    } | title_files

    if not shader.resolve().is_relative_to(root):
        raise ValueError("Shader output must be inside the selected build output folder")
    if shader in (root / "spirv", root / "shader_cache", root / "shader-cache"):
        allowed.add(shader.name)
    elif shader in (title / "spirv", title / "shader_cache", title / "shader-cache"):
        allowed.add(f"{tname}/{shader.name}")

    owned: set[str] = set()
    if marker.is_file():
        state = json.loads(marker.read_text(encoding="utf-8"))
        if state.get("magic") != MAGIC or state.get("root") != str(root):
            raise RuntimeError("Unexpected build session marker; inspect the output folder")
        owned = set(state.get("owned", [])) & allowed

    for name in allowed:
        p = root / name
        if not p.exists() and not p.is_symlink():
            owned.add(name)

    state = {"magic": MAGIC, "root": str(root), "owned": sorted(owned)}
    write_state(marker, state)
    stage_dirs = _ffpkg_stage_names(root)
    shader_stages = {p.name for p in shader.glob(".shader-pack-*")}
    return root, marker, state, title_files, stage_dirs, shader_stages


def remove_tree(root: Path, path: Path, *, allow_file: bool = False) -> None:
    """Safely remove a builder-owned directory or allowlisted file, rejecting symlinks and escapes."""
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise RuntimeError(f"Refusing to delete linked or external directory: {path}")
    if allow_file:
        if path.is_file():
            path.unlink()
        elif path.exists():
            raise RuntimeError(f"Refusing to delete an unexpected directory: {path}")
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        raise RuntimeError(f"Refusing to delete a non-directory: {path}")


def cleanup(workspace, shader: Path, mode: str) -> list[str]:
    """Clean temporary staging directories and (on 'discard') builder-owned partial outputs."""
    root, marker, state, title_files, stage_dirs, shader_stages = workspace
    errors: list[str] = []
    targets = [
        p
        for p in (*root.glob(".ffpkg-*"), *root.glob(".*_ffpkg_stage_*"))
        if p.name not in stage_dirs
    ]
    targets += [p for p in shader.glob(".shader-pack-*") if p.name not in shader_stages]
    if mode == "discard":
        targets += [
            root / name
            for name in sorted(state["owned"], key=lambda s: s.count("/"), reverse=True)
        ]
    for path in targets:
        try:
            rel_posix = path.relative_to(root).as_posix()
            remove_tree(root, path, allow_file=rel_posix in title_files)
        except Exception as exc:
            errors.append(str(exc))
    if mode == "discard" and not errors:
        state["owned"] = []
        marker.unlink(missing_ok=True)
    return errors


def stop_group(proc: subprocess.Popen[Any], grace: float = 2.0) -> None:
    """Terminate inherited process group, including compiler grandchildren, and verify via /proc."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=15)
    deadline = time.monotonic() + 15
    while True:
        live = []
        for p in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = p.read_text().rsplit(")", 1)[1].split()
                if int(fields[2]) == proc.pid and fields[0] not in ("Z", "X"):
                    live.append(p)
            except (OSError, ValueError, IndexError):
                pass
        if not live:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "Could not confirm all compiler processes stopped; no files deleted"
            )
        time.sleep(0.1)


def supervise(
    options: dict[str, Any],
    cancel_file: str | Path,
    child_command: list[str] | None = None,
    convert=linux_path,
    *,
    action: str = "build",
) -> int:
    """Supervise `builder.wsl_entry <action>` with atomic process-group cancel & safe cleanup."""
    if action not in ("build", "ffpkg"):
        raise ValueError(f"Unsupported supervised action: {action!r}")

    title = convert(options["title_dir"])
    raw_shader = options.get("shader_cache_dir") or options.get("shaders_dir")
    shader = convert(raw_shader) if raw_shader is not None else (title / "shader-cache")
    title = title.parent.resolve() / title.name
    shader = shader.parent.resolve() / shader.name
    cancel_path = convert(cancel_file)

    def requested() -> str | None:
        try:
            mode = cancel_path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return None
        return mode if mode in ("keep", "discard") else None

    lock_path = Path.home() / f".{PORT_SLUG}-build.lock"
    with lock_path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"Another {APP_NAME} build is already active") from exc
        if requested():
            print(
                CANCELLED_PREFIX + json.dumps("Cancelled before compilation began; no output changed."),
                flush=True,
            )
            return 0
        workspace = prepare_workspace(title, shader)
        proc = subprocess.Popen(
            child_command or [sys.executable, "-u", "-m", "builder.wsl_entry", action],
            stdin=subprocess.PIPE,
            start_new_session=True,
            shell=False,
        )
        try:
            assert proc.stdin is not None
            try:
                proc.stdin.write((json.dumps(options) + "\n").encode("utf-8"))
                proc.stdin.close()
            except BrokenPipeError:
                pass
            while True:
                rc = proc.poll()
                if rc is not None:
                    if rc == 0:
                        workspace[1].unlink(missing_ok=True)
                    return rc
                mode = requested()
                if mode:
                    print("[cancel] Stopping active Linux build processes...", flush=True)
                    stop_group(proc)
                    errors = cleanup(workspace, shader, mode)
                    if errors:
                        msg = "Build stopped, but some files could not be removed: " + "; ".join(errors)
                    elif mode == "discard":
                        msg = (
                            "Build cancelled. Builder-owned incomplete output discarded; "
                            "pre-existing files and final packages preserved."
                        )
                    else:
                        msg = (
                            "Build interrupted. Reusable progress kept. "
                            "Use Build PS5 with the same inputs and output folder to resume."
                        )
                    print(CANCELLED_PREFIX + json.dumps(msg), flush=True)
                    return 0
                time.sleep(0.2)
        finally:
            if proc.poll() is None:
                stop_group(proc)


if __name__ == "__main__":
    try:
        data = json.loads(sys.stdin.readline())
        sys.exit(
            supervise(
                data["options"],
                data["cancel_file"],
                action=str(data.get("action", "build")),
            )
        )
    except Exception as exc:
        print(f"[err] {exc}", flush=True)
        sys.exit(1)
