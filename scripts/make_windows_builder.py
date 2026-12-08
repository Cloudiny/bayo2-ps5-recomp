#!/usr/bin/env python3
# ps5-switch-recomp-template — Parameterized Windows x64 Desktop Builder packager.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Package <APP_NAME>-v<VER>-windows-x64.zip with Pillow and lief==0.17.6.

Supports both:
- Standard cross-packaged Windows ZIP (run on Linux or Windows with no extra flags).
- Self-contained Windows Offline ZIP with private WSL2 rootfs + verified `ps5-kit-v1`
  (pass `--rootfs`, `--rootfs-sha256`, and `--package-manifest` together).
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from builder import APP_NAME, APP_TITLE, PORT_SLUG, __version__, bundled_sdk  # noqa: E402
from scripts.make_appimage import _file_sha256, stage_appdir  # noqa: E402

APP_DISPLAY = f"PS5 {APP_TITLE} Builder"
LOCK = ROOT / "scripts" / "windows_runtime.lock"
DEFAULT_OUTPUT = ROOT / "out" / f"{APP_NAME}-v{__version__}-windows-x64.zip"
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)


def verified_download(cache: Path, url: str, expected_digest: str) -> Path:
    path = cache / url.rsplit("/", 1)[-1]
    cache.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if _file_sha256(path) != expected_digest:
            raise ValueError(
                f"Incorrect SHA-256 for cached file {path}. Remove it and retry."
            )
        return path
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        candidate = Path(temp) / path.name
        with urllib.request.urlopen(url, timeout=60) as response, candidate.open("wb") as target:
            shutil.copyfileobj(response, target)
        if _file_sha256(candidate) != expected_digest:
            raise ValueError(f"Incorrect SHA-256 for download {url}")
        candidate.replace(path)
    return path


def _parse_version_tuple(ver: str) -> tuple[int, int, int]:
    nums = [int(x) for x in re.findall(r"\d+", ver)]
    while len(nums) < 3:
        nums.append(0)
    return nums[0], nums[1], nums[2]


def version_resource(language: int, notices: dict[str, str]) -> bytes:
    def align(data: bytes) -> bytes:
        return data + bytes((-len(data)) % 4)

    def block(key: str, value: bytes = b"", children: tuple[bytes, ...] | list[bytes] = (), text: bool = False) -> bytes:
        name = (key + "\0").encode("utf-16-le")
        value_length = len(value) // 2 if text else len(value)
        data = align(struct.pack("<HHH", 0, value_length, int(text)) + name)
        data += value
        for child in children:
            data = align(data) + child
        return struct.pack("<H", len(data)) + data[2:]

    major, minor, patch = _parse_version_tuple(__version__)
    ms = (major << 16) | minor
    ls = patch << 16

    fixed = struct.pack(
        "<13I",
        0xFEEF04BD,
        0x00010000,
        ms,
        ls,
        ms,
        ls,
        0x3F,
        2,
        0x00040004,
        1,
        0,
        0,
        0,
    )

    strings = {
        **notices,
        "FileDescription": APP_DISPLAY,
        "FileVersion": f"{major}.{minor}.{patch}.0",
        "InternalName": APP_NAME,
        "OriginalFilename": f"{APP_NAME}.exe",
        "ProductName": APP_DISPLAY,
        "ProductVersion": __version__,
        "Comments": "PS5 Desktop Builder for Windows",
    }

    entries = [
        block(key, (value + "\0").encode("utf-16-le"), text=True)
        for key, value in strings.items()
    ]

    table = block(f"{language:04X}04B0", children=entries, text=True)
    string_info = block("StringFileInfo", children=[table], text=True)
    translation = block("Translation", struct.pack("<HH", language, 1200))
    var_info = block("VarFileInfo", children=[translation], text=True)

    return block("VS_VERSION_INFO", fixed, [string_info, var_info])


def write_windows_version(launcher: Path, binary) -> None:
    import ctypes
    from ctypes import wintypes

    notices: dict[str, str] = {}
    for version in binary.resources_manager.version:
        info = version.string_file_info
        if info is not None:
            for table in info.children:
                for entry in table.entries:
                    if entry.key in ("LegalCopyright", "LegalTrademarks"):
                        notices[entry.key] = entry.value

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    begin = kernel32.BeginUpdateResourceW
    begin.argtypes = [wintypes.LPCWSTR, wintypes.BOOL]
    begin.restype = wintypes.HANDLE

    update = kernel32.UpdateResourceW
    update.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.WORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    update.restype = wintypes.BOOL

    end = kernel32.EndUpdateResourceW
    end.argtypes = [wintypes.HANDLE, wintypes.BOOL]
    end.restype = wintypes.BOOL

    handle = begin(str(launcher.resolve()), False)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        import lief

        root = binary.resources_manager.get_node_type(lief.PE.ResourcesManager.TYPE.VERSION)
        if root is not None:
            for directory in root.childs:
                for old in directory.childs:
                    if directory.id == 1 and old.id == 0x0409:
                        continue
                    if not update(handle, 16, directory.id, old.id, None, 0):
                        raise ctypes.WinError(ctypes.get_last_error())

        payload = version_resource(0x0409, notices)
        buffer = ctypes.create_string_buffer(payload)
        if not update(handle, 16, 1, 0x0409, buffer, len(payload)):
            raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        end(handle, True)
        raise

    if not end(handle, False):
        raise ctypes.WinError(ctypes.get_last_error())


def brand_launcher(stub: bytes, image_path: Path, launcher: Path) -> None:
    import lief
    from PIL import Image

    binary = lief.PE.parse(stub)
    manager = binary.resources_manager
    with Image.open(image_path) as source:
        for old, size in zip(list(manager.icons), ICON_SIZES, strict=True):
            image = source.resize((size, size), Image.Resampling.LANCZOS)
            ico = io.BytesIO()
            image.save(ico, format="ICO", sizes=[(size, size)])
            new = lief.PE.ResourceIcon.from_serialization(ico.getvalue())
            new.id, new.lang, new.sublang = old.id, old.lang, old.sublang
            manager.change_icon(old, new)
    binary.write(str(launcher))
    if sys.platform == "win32":
        write_windows_version(launcher, binary)


def _resolve_icon_path(appdir: Path) -> Path:
    custom = ROOT / "builder" / "assets" / "builder-icon.png"
    if custom.is_file():
        return custom
    staged = appdir / f"{APP_NAME}.png"
    if staged.is_file():
        return staged
    raise FileNotFoundError(
        f"Builder icon not found at {custom} or {staged}"
    )


def write_launcher(folder: Path, distlib: zipfile.ZipFile, icon_path: Path) -> None:
    launcher = folder / f"{APP_NAME}.exe"
    brand_launcher(distlib.read("distlib/w64.exe"), icon_path, launcher)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as entry:
        entry.write(ROOT / "scripts" / "windows_gui.py", "__main__.py")
    with launcher.open("ab") as exe:
        exe.write(b"#!<launcher_dir>\\runtime\\pythonw.exe\n")
        exe.write(payload.getvalue())
    license_path = next(
        name for name in distlib.namelist() if name.endswith("/licenses/LICENSE.txt")
    )
    (folder / "distlib-LICENSE.txt").write_bytes(distlib.read(license_path))


def build(
    cache: Path,
    output: Path,
    *,
    rootfs: Path | None = None,
    rootfs_sha256: Path | None = None,
    package_manifest: Path | None = None,
    sdk_archive: Path | None = None,
    sdk_url: str | None = None,
) -> Path:
    digest: str | None = None
    if rootfs is not None:
        if rootfs_sha256 is None or package_manifest is None:
            raise ValueError("Rootfs checksum and installed-package manifest are required.")
        digest = rootfs_sha256.read_text(encoding="ascii").split()[0].lower()
        if len(digest) != 64 or _file_sha256(rootfs) != digest:
            raise ValueError("Private WSL rootfs SHA-256 mismatch.")
        if not package_manifest.is_file() or not package_manifest.stat().st_size:
            raise ValueError("Missing installed-package manifest.")
        if sdk_archive is None:
            url = sdk_url or bundled_sdk.default_sdk_url()
            if not url:
                raise ValueError(
                    "Provide --sdk-archive or --sdk-url (or set github_repo/sdk_url in port_config.json)."
                )
            sdk_archive = verified_download(cache, url, bundled_sdk.DIGEST)
        if _file_sha256(sdk_archive) != bundled_sdk.DIGEST:
            raise ValueError("Bundled SDK SHA-256 mismatch.")

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        work = Path(temp)
        folder = work / APP_NAME
        folder.mkdir()
        appdir = stage_appdir(
            work / "AppDir",
            bundle_sdk=False,
            bundle_runtime_lib=False,
            bundle_xlate=False,
        )
        icon_path = _resolve_icon_path(appdir)
        (appdir / "usr" / "share" / f"{PORT_SLUG}-ps5-recomp").rename(folder / "project")
        if rootfs is not None:
            assert digest is not None and sdk_archive is not None
            project = folder / "project"
            offline_doc = ROOT / "docs" / "windows-offline-release.md"
            if offline_doc.is_file():
                (project / "docs").mkdir(parents=True, exist_ok=True)
                shutil.copyfile(offline_doc, project / "docs" / "windows-offline-release.md")
            shutil.copyfile(rootfs, project / "wsl-rootfs.tar")
            (project / "wsl-rootfs.tar.sha256").write_text(digest + "\n", encoding="ascii")
            shutil.copyfile(package_manifest, project / "wsl-rootfs-packages.txt")
            shutil.copyfile(sdk_archive, project / bundled_sdk.ARCHIVE)
            (project / f"{bundled_sdk.ARCHIVE}.sha256").write_text(
                f"{bundled_sdk.DIGEST}  {bundled_sdk.ARCHIVE}\n",
                encoding="ascii",
            )
        shutil.copyfile(ROOT / "scripts" / "windows_runtime_sources.txt", folder / "RUNTIME-NOTICES.txt")
        for doc_name in ("NOTICE", "LICENSE", "CREDITS.md"):
            src_doc = ROOT / doc_name
            if src_doc.is_file():
                shutil.copyfile(src_doc, folder / doc_name)
        runtime = folder / "runtime"
        for line in LOCK.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            dep_digest, url = line.split()
            dependency = verified_download(cache, url, dep_digest)
            with zipfile.ZipFile(dependency) as archive:
                if dependency.name.startswith("distlib-"):
                    write_launcher(folder, archive, icon_path)
                elif dependency.suffix == ".whl":
                    archive.extractall(runtime / "packages")
                else:
                    archive.extractall(runtime)
        (runtime / "python314._pth").write_bytes(
            b"python314.zip\r\n.\r\npackages\r\n..\\project\r\n"
        )
        archive = Path(shutil.make_archive(str(work / "release"), "zip", work, APP_NAME))
        archive.replace(output)
    Path(f"{output}.sha256").write_text(
        f"{_file_sha256(output)}  {output.name}\n",
        encoding="ascii",
    )
    return output


def _maybe_reexec_with_deps(cache: Path, argv: list[str] | None) -> int | None:
    """Auto-bootstrap an isolated venv with lief==0.17.6 + Pillow when missing in host Python."""
    try:
        import lief  # noqa: F401
        from PIL import Image  # noqa: F401
        return None
    except ModuleNotFoundError:
        if os.environ.get("BAYO2_WIN_BUILDER_VENV") == "1":
            raise
    venv_dir = cache / "win-packager-venv"
    venv_py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not venv_py.is_file():
        cache.mkdir(parents=True, exist_ok=True)
        print(f"[win-builder] Bootstrapping isolated venv with lief==0.17.6 + Pillow in {venv_dir}...")
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
    subprocess.run(
        [str(venv_py), "-m", "pip", "install", "-q", "lief==0.17.6", "pillow"],
        check=True,
    )
    env = dict(os.environ)
    env["BAYO2_WIN_BUILDER_VENV"] = "1"
    cli_args = list(argv) if argv is not None else sys.argv[1:]
    res = subprocess.run([str(venv_py), str(Path(__file__).resolve()), *cli_args], env=env)
    return int(res.returncode)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=ROOT / "build" / "windows-downloads")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--rootfs",
        type=Path,
        default=None,
        help="Prepared private WSL2 rootfs archive (.tar) for offline Windows packaging.",
    )
    parser.add_argument(
        "--rootfs-sha256",
        type=Path,
        default=None,
        help="SHA-256 sidecar for --rootfs (required when --rootfs is provided).",
    )
    parser.add_argument(
        "--package-manifest",
        type=Path,
        default=None,
        help="Package manifest file for --rootfs (required when --rootfs is provided).",
    )
    parser.add_argument(
        "--sdk-archive",
        type=Path,
        default=None,
        help="Existing verified ps5-kit-v1.tar.zst archive; otherwise downloaded via --sdk-url.",
    )
    parser.add_argument(
        "--sdk-url",
        default=None,
        help="Override download URL for ps5-kit-v1.tar.zst (defaults to port's own release URL).",
    )
    args = parser.parse_args(argv)
    offline_args = (args.rootfs, args.rootfs_sha256, args.package_manifest)
    if any(offline_args) and not all(offline_args):
        parser.error("--rootfs, --rootfs-sha256, and --package-manifest must all be provided together")
    reexec_rc = _maybe_reexec_with_deps(args.cache, argv)
    if reexec_rc is not None:
        return reexec_rc
    out = build(
        args.cache,
        args.out,
        rootfs=args.rootfs,
        rootfs_sha256=args.rootfs_sha256,
        package_manifest=args.package_manifest,
        sdk_archive=args.sdk_archive,
        sdk_url=args.sdk_url,
    )
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
