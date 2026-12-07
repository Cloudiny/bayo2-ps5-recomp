# ps5-switch-recomp-template — Private offline WSL2 worker backend for Windows.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Private offline WSL2 worker for Windows; never touches personal WSL distributions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from builder import APP_NAME, ENV_PREFIX, PORT_SLUG, PROJECT_ROOT
from builder.build_cancel import CANCELLED_PREFIX, BuildCancelled

RESULT = f"{ENV_PREFIX}_RESULT "
PROGRESS = f"{ENV_PREFIX}_PROGRESS "
DISTRO = f"{APP_NAME}-v2"
USER = re.sub(r"[^a-z0-9_-]", "", PORT_SLUG.lower()) or "ps5builder"
MARKER = f"{USER}-builder-image-v2"
MARKER_PATH = f"/etc/{USER}-builder-image"
ROOTFS = "wsl-rootfs.tar"

_WSL_UNC_RE = re.compile(r"^[\\/]{2}(wsl\$|wsl\.localhost)[\\/]([^\\/]+)", re.IGNORECASE)
_PATH_OPTION_KEYS: tuple[str, ...] = (
    "sdk_dir",
    "game_dir",
    "game_input",
    "title_dir",
    "shader_cache_dir",
    "shaders_dir",
    "prompts_dir",
    "keys_path",
    "out_ffpkg",
    "ffpkg_out",
    "cover_image",
    "logo_image",
)


def decode_wsl(raw: bytes) -> str:
    """WSL diagnostics can be UTF-16LE; Linux worker protocol is UTF-8."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace").replace("\x00", "").strip()
    if raw and raw.count(b"\x00") > len(raw) / 5:
        odd = raw[1::2].count(0)
        even = raw[::2].count(0)
        return raw.decode("utf-16-le" if odd >= even else "utf-16-be", errors="replace").replace("\x00", "").strip()
    return raw.decode("utf-8", errors="replace").strip()


def validate_host_path(path: str | Path, *, allowed_distro: str = DISTRO) -> None:
    """Reject UNC paths targeting foreign WSL distributions (`\\\\wsl$\\...` or `\\\\wsl.localhost\\...`)."""
    raw = str(path)
    match = _WSL_UNC_RE.match(raw)
    if match:
        target_distro = match.group(2)
        if not allowed_distro or target_distro.casefold() != allowed_distro.casefold():
            raise ValueError(
                f"Refusing path targeting foreign WSL distribution '{target_distro}': {raw}"
            )


def resolve_rootfs_paths(project_root: Path = PROJECT_ROOT) -> tuple[Path, Path]:
    """Locate wsl-rootfs.tar and its .sha256 sidecar (project/ root first, then project/wsl/)."""
    for base in (project_root, project_root / "wsl"):
        img = base / ROOTFS
        chk = base / f"{ROOTFS}.sha256"
        if img.is_file() and chk.is_file():
            return img, chk
    return project_root / ROOTFS, project_root / f"{ROOTFS}.sha256"


def _wsl(*args: Any, timeout: int = 120) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["wsl.exe", *map(str, args)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "WSL2 is not installed. Enable WSL2 in Windows (administrator approval and reboot may be required), "
            f"then reopen {APP_NAME}."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "WSL did not respond. Check Windows virtualization and WSL service health; "
            "no personal distributions were removed."
        ) from exc


def _checked(*args: Any, timeout: int = 120) -> str:
    proc = _wsl(*args, timeout=timeout)
    if proc.returncode:
        raise RuntimeError(
            "WSL operation failed: " + decode_wsl(proc.stdout) + "\n" + decode_wsl(proc.stderr)
        )
    return decode_wsl(proc.stdout)


def _storage() -> Path:
    env_home = os.environ.get(f"{ENV_PREFIX}_WSL_HOME", "").strip()
    if env_home:
        return Path(env_home)
    return Path(os.environ["LOCALAPPDATA"]) / APP_NAME / "wsl"


@contextmanager
def _setup_lock(root: Path):
    import msvcrt

    root.mkdir(parents=True, exist_ok=True)
    with (root / "setup.lock").open("a+b") as f:
        f.seek(0, 2)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError(
                f"Another {APP_NAME} instance is initializing WSL. Try again after it completes."
            ) from exc
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def ensure_private_distro(progress=None) -> str:
    """Import or verify the private isolated WSL2 distribution."""
    root = _storage()
    with _setup_lock(root):
        listing = _wsl("--list", "--quiet")
        names = {
            line.strip().lstrip("\ufeff").casefold()
            for line in decode_wsl(listing.stdout).splitlines()
        }
        if DISTRO.casefold() not in names:
            image, checksum = resolve_rootfs_paths(PROJECT_ROOT)
            if not image.is_file() or not checksum.is_file():
                raise RuntimeError(
                    "The offline WSL filesystem is missing. Extract the complete release ZIP."
                )
            expected = checksum.read_text(encoding="ascii").split()[0].lower()
            if progress:
                progress(1, "[WSL2] Checking bundled Linux filesystem...")
            if _sha256(image) != expected:
                raise RuntimeError(
                    "Bundled Linux filesystem checksum mismatch. Extract a fresh release ZIP."
                )
            dest = root / DISTRO
            if dest.exists() and any(dest.iterdir()):
                raise RuntimeError(
                    f"Private WSL install directory is not empty: {dest}. "
                    "No files were removed. Inspect it before retrying."
                )
            dest.mkdir(parents=True, exist_ok=True)
            if progress:
                progress(2, "[WSL2] Importing private Linux environment (first launch only)...")
            _checked("--import", DISTRO, dest, image, "--version", "2", timeout=1800)
        marker = _checked("-d", DISTRO, "-u", USER, "--cd", "/", "--exec", "/bin/cat", MARKER_PATH)
        if marker != MARKER:
            raise RuntimeError(
                f"Existing {DISTRO} does not match {APP_NAME}'s image. It was not modified or removed."
            )
        if progress:
            progress(3, "[WSL2] Private Linux environment ready.")
    return DISTRO


def _live_progress(line: str, pct: int) -> tuple[int, str]:
    """Display child output; estimate overall progress only within known stages."""
    match = re.search(r"\[detail\] (\d+)/(\d+)", line)
    if match and 5 <= pct < 15:
        done, total = map(int, match.groups())
        if total > 0:
            pct = max(pct, min(14, 8 + int(6 * done / total)))
    match = re.search(r"(?:C generated:|emitted)\s*(\d+)/(\d+) chunks", line)
    if match and 15 <= pct < 26:
        done, total = map(int, match.groups())
        if total > 0:
            pct = max(pct, min(25, 16 + int(9 * done / total)))
    match = re.search(r"(?:\[cc\]\s+|\[)(\d+)/(\d+)(?:\]\s+(?:CXX|CC))?", line)
    if match and 15 <= pct < 50:
        done, total = map(int, match.groups())
        if total > 0:
            pct = max(pct, min(49, 26 + int(23 * done / total)))
    match = re.search(r"(?:\[shaders\]|translated|validated)\s+([\d,]+)/([\d,]+)", line)
    if match and 50 <= pct < 88:
        done, total = (int(v.replace(",", "")) for v in match.groups())
        if total > 0:
            pct = max(pct, min(87, 58 + int(29 * min(done, total) / total)))
    return pct, line


def _invoke(action: str, options: dict[str, Any], progress=None, cancel_file: Path | None = None) -> Any:
    for key in _PATH_OPTION_KEYS:
        if options.get(key) is not None:
            validate_host_path(options[key])

    distro = ensure_private_distro(progress)
    command = [
        "wsl.exe",
        "--distribution",
        distro,
        "--user",
        USER,
        "--cd",
        str(PROJECT_ROOT),
        "--exec",
        "/usr/bin/python3",
        "-u",
        "-m",
        "builder.wsl_entry",
        action,
    ]
    serialized_options = {
        k: str(v.absolute()) if isinstance(v, Path) else v for k, v in options.items()
    }
    payload = json.dumps(serialized_options)
    if cancel_file is not None:
        command[-2:] = ["builder.wsl_supervisor"]
        payload = json.dumps(
            {"action": action, "options": serialized_options, "cancel_file": str(cancel_file)}
        )

    tail: deque[bytes] = deque(maxlen=32)
    cancelled = None
    result = None
    pct = 3
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        raise RuntimeError(f"Unable to start private WSL worker: {exc}") from exc

    with proc:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write((payload + "\n").encode("utf-8"))
            proc.stdin.close()
        except BrokenPipeError:
            pass
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line.startswith(RESULT):
                result = json.loads(line[len(RESULT) :])
            elif line.startswith(CANCELLED_PREFIX):
                cancelled = json.loads(line[len(CANCELLED_PREFIX) :])
            elif line.startswith(PROGRESS):
                next_pct, message = json.loads(line[len(PROGRESS) :])
                pct = max(pct, int(next_pct))
                if action in ("build", "ffpkg"):
                    pct, message = _live_progress(message, pct)
                if progress:
                    progress(pct, message)
            elif raw.strip():
                tail.append(raw)
                message = decode_wsl(raw)
                if message:
                    pct, message = _live_progress(message, pct)
                    if progress:
                        progress(pct, message)
        rc = proc.wait()
        if rc == 0 and cancelled is not None:
            raise BuildCancelled(cancelled)
        if rc or result is None:
            raise RuntimeError(
                f"WSL build backend failed (exit {rc}).\n" + decode_wsl(b"".join(tail))
            )
    return result


def collect_readiness(
    title_dir=None,
    shader_cache_dir=None,
    *,
    sdk_dir=None,
    progress_cb=None,
) -> dict[str, Any]:
    """Probe toolchain & readiness inside the private WSL2 worker."""
    report = _invoke(
        "check",
        dict(title_dir=title_dir, shader_cache_dir=shader_cache_dir, sdk_dir=sdk_dir),
        progress_cb,
    )
    report["pyqt6_ok"] = True
    return report


def run_full_build(*, progress_cb=None, cancel_request=None, **options) -> Path:
    """Run the PS5 build inside the private WSL2 worker with optional cancellation."""
    if cancel_request is None:
        return Path(_invoke("build", options, progress_cb))
    if cancel_request.requested():
        raise BuildCancelled("Cancelled before compilation began.")
    with tempfile.TemporaryDirectory(prefix=f"{PORT_SLUG}-cancel-") as temp:
        signal_path = Path(temp) / "cancel"
        cancel_request.bind(signal_path)
        try:
            return Path(_invoke("build", options, progress_cb, cancel_file=signal_path))
        finally:
            cancel_request.unbind()


def run_ffpkg(*, progress_cb=None, cancel_request=None, **options) -> Path:
    """Pack `<TITLE_ID>.ffpkg` inside the private WSL2 worker."""
    if cancel_request is None:
        return Path(_invoke("ffpkg", options, progress_cb))
    if cancel_request.requested():
        raise BuildCancelled("Cancelled before .ffpkg packaging began.")
    with tempfile.TemporaryDirectory(prefix=f"{PORT_SLUG}-cancel-") as temp:
        signal_path = Path(temp) / "cancel"
        cancel_request.bind(signal_path)
        try:
            return Path(_invoke("ffpkg", options, progress_cb, cancel_file=signal_path))
        finally:
            cancel_request.unbind()


def generate_artwork(title_dir, cover_image=None, logo_image=None, *, progress_cb=None, **options) -> Path:
    """Generate icon0.png + 4K BC7 pic0.dds/pic1.dds inside the private WSL2 worker."""
    return Path(
        _invoke(
            "artwork",
            dict(title_dir=title_dir, cover_image=cover_image, logo_image=logo_image, **options),
            progress_cb,
        )
    )


run_wsl_build = run_full_build
run_wsl_ffpkg = run_ffpkg
