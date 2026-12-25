#!/usr/bin/env python3
# ps5-switch-recomp-template — Parameterized Linux x86_64 AppImage packager.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage AppDir and package <APP_NAME>-v<VER>-linux-x64.AppImage (zero game files or keys)."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import builder  # noqa: E402
from builder import (  # noqa: E402
    APP_NAME,
    APP_TITLE,
    DATA_SLUG,
    ENV_PREFIX,
    PORT_SLUG,
    RUNTIME_LIB_NAME,
    TITLE_ID,
    XLATE_BIN_NAME,
)
from builder.artwork import generate_port_artwork  # noqa: E402

APP_VERSION = builder.__version__
DEFAULT_APPIMAGE_NAME = f"{APP_NAME}-v{APP_VERSION}-linux-x64.AppImage"
DEFAULT_APPDIR = PROJECT_ROOT / "build" / "AppDir"
DEFAULT_OUT_PATH = PROJECT_ROOT / "out" / DEFAULT_APPIMAGE_NAME

ISOLATED_HEADER_ENTRIES: tuple[str, ...] = (
    "vulkan",
    "vk_video",
    "opus",
    "zstd.h",
    "zstd_errors.h",
    "vma",
)

FORBIDDEN_EXTENSIONS: tuple[str, ...] = (
    ".xci",
    ".nsp",
    ".nsz",
    ".xcz",
    ".nca",
    ".nup",
    ".nx",
    ".keys",
    ".bfarc.zs",
)
FORBIDDEN_DIRS: frozenset[str] = frozenset({"romfs", "exefs"})
FORBIDDEN_FILENAMES: frozenset[str] = frozenset(
    {
        "prod.keys",
        "title.keys",
        "eboot.bin",
        "romfs-index.bin",
        "aoc-index.bin",
        "shader-cache.pack",
    }
)
_LEGACY_PATTERN = re.compile(
    r"\b(totk|oot|longshot|hyrule|dkb|bananza|orbitals|bayo3|PPSA99198|PPSA99199|PPSA99200|PPSA99201|PPSA99204)\b",
    re.IGNORECASE,
)


def _check_forbidden_relpath(rel_posix: str) -> str | None:
    parts = [p.lower() for p in Path(rel_posix).parts]
    for p in parts:
        if p in FORBIDDEN_DIRS:
            return f"forbidden directory '{p}' in {rel_posix}"
        if p == "__pycache__":
            return f"bytecode cache '__pycache__' in {rel_posix}"
    name_lower = Path(rel_posix).name.lower()
    if name_lower in FORBIDDEN_FILENAMES:
        return f"forbidden filename '{name_lower}' in {rel_posix}"
    if any(name_lower.endswith(ext) for ext in FORBIDDEN_EXTENSIONS):
        return f"forbidden extension in {rel_posix}"
    if name_lower.endswith((".pyc", ".pyo")):
        return f"bytecode file '{name_lower}' in {rel_posix}"
    return None


def assert_appdir_clean(appdir: Path) -> None:
    """Abort if any game dump, key file, bytecode, or unrelated game token exists in *appdir*."""
    for root, dirnames, filenames in os.walk(appdir, followlinks=False):
        cur = Path(root)
        for d in dirnames:
            rel_dir = (cur / d).relative_to(appdir).as_posix()
            if d.lower() in FORBIDDEN_DIRS:
                raise RuntimeError(f"AppDir hygiene violation: forbidden dir '{rel_dir}'")
            if d == "__pycache__":
                raise RuntimeError(f"AppDir hygiene violation: __pycache__ at '{rel_dir}'")
        for fname in filenames:
            fpath = cur / fname
            rel = fpath.relative_to(appdir).as_posix()
            reason = _check_forbidden_relpath(rel)
            if reason is not None:
                raise RuntimeError(f"AppDir hygiene violation: {reason}")


def _file_sha256(path: Path, chunk_size: int = 65536) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while chunk := fp.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def _copy_clean_tree(src: Path, dst: Path, *, extra_ignore: tuple[str, ...] = ()) -> None:
    shutil.copytree(
        src,
        dst,
        symlinks=False,
        ignore=shutil.ignore_patterns(
            "__pycache__",
            "*.pyc",
            "*.pyo",
            "*~",
            "private",
            "out",
            ".work",
            ".nuget",
            "obj",
            "bin",
            *extra_ignore,
        ),
    )


def _copy_isolated_headers(src_headers: Path, dst_headers: Path) -> None:
    dst_headers.mkdir(parents=True, exist_ok=True)
    for entry in ISOLATED_HEADER_ENTRIES:
        src = src_headers / entry
        if not src.exists():
            continue
        dst = dst_headers / entry
        if src.is_dir():
            _copy_clean_tree(src, dst)
        else:
            shutil.copy2(src, dst, follow_symlinks=True)


def _write_apprun(appdir: Path) -> Path:
    share_dirname = f"{PORT_SLUG}-ps5-recomp"
    apprun = appdir / "AppRun"
    apprun.write_text(
        f"""#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
set -euo pipefail

APPDIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
SHARE_ROOT="$APPDIR/usr/share/{share_dirname}"

export PYTHONPATH="$SHARE_ROOT:$SHARE_ROOT/_pydeps${{PYTHONPATH:+:$PYTHONPATH}}"
export PYTHONSAFEPATH=1
export PYTHONDONTWRITEBYTECODE=1
export {ENV_PREFIX}_APPIMAGE_ROOT="$SHARE_ROOT"

if [ -z "${{{ENV_PREFIX}_PS5_SDK_SRC:-}}" ] && [ -d "$SHARE_ROOT/third_party/ps5-sdk" ]; then
    export {ENV_PREFIX}_PS5_SDK_SRC="$SHARE_ROOT/third_party/ps5-sdk"
fi

exec python3 -m builder.cli "$@"
""",
        encoding="utf-8",
    )
    apprun.chmod(0o755)
    return apprun


def _write_desktop(appdir: Path) -> Path:
    desktop = appdir / f"{APP_NAME}.desktop"
    desktop.write_text(
        f"""[Desktop Entry]
Type=Application
Name={APP_NAME}
Comment=Native PS5 Packager & Save-Safe FTP Deployer for {APP_TITLE} ({TITLE_ID})
Exec=AppRun
Icon={APP_NAME}
Terminal=false
Categories=Utility;Development;
""",
        encoding="utf-8",
    )
    return desktop


def _write_icon(appdir: Path) -> Path:
    custom_icon = PROJECT_ROOT / "builder" / "assets" / "builder-icon.png"
    icon_dst = appdir / f"{APP_NAME}.png"
    if custom_icon.is_file():
        shutil.copy2(custom_icon, icon_dst)
        shutil.copy2(custom_icon, appdir / ".DirIcon")
        return icon_dst
    with tempfile.TemporaryDirectory() as tmp:
        art = generate_port_artwork(Path(tmp))
        shutil.copy2(art["icon0.png"], icon_dst)
        shutil.copy2(art["icon0.png"], appdir / ".DirIcon")
        return icon_dst


def stage_appdir(
    appdir: Path,
    bundle_sdk: bool = False,
    bundle_xlate: bool = True,
    bundle_runtime_lib: bool = True,
) -> Path:
    """Stage clean game-free *appdir* for AppRun testing or appimagetool."""
    appdir = Path(appdir)
    if appdir.exists():
        shutil.rmtree(appdir)
    share_root = appdir / "usr" / "share" / f"{PORT_SLUG}-ps5-recomp"
    share_root.mkdir(parents=True, exist_ok=True)

    for dir_name in ("builder", "scripts", "ps5"):
        extra = ("gui.py",) if dir_name == "builder" else ()
        _copy_clean_tree(PROJECT_ROOT / dir_name, share_root / dir_name, extra_ignore=extra)

    for tool_name in ("ufs2tool", "nxshader", "nup"):
        tool_src = PROJECT_ROOT / "tools" / tool_name
        if tool_src.is_dir():
            _copy_clean_tree(tool_src, share_root / "tools" / tool_name)

    upstream_src = PROJECT_ROOT / "third_party" / "upstream"
    if upstream_src.is_dir():
        (share_root / "third_party").mkdir(parents=True, exist_ok=True)
        _copy_clean_tree(upstream_src, share_root / "third_party" / "upstream")
    vk_headers_src = PROJECT_ROOT / "third_party" / "vulkan-headers"
    if vk_headers_src.is_dir():
        (share_root / "third_party").mkdir(parents=True, exist_ok=True)
        _copy_clean_tree(vk_headers_src, share_root / "third_party" / "vulkan-headers")

    for doc_name in (
        "port_config.json",
        "LICENSE",
        "LICENSE-MIT",
        "NOTICE",
        "CREDITS.md",
        "README.md",
        "PORT_BOOTSTRAP.md",
        "requirements.txt",
    ):
        src_doc = PROJECT_ROOT / doc_name
        if src_doc.is_file():
            shutil.copy2(src_doc, share_root / doc_name)

    # Bundle pure-Python / ctypes lifter deps (e.g. capstone) from active env, system site-packages,
    # or PROJECT_ROOT/.venv so AppRun (which invokes host /usr/bin/python3) works out of the box.
    pydeps_dst = share_root / "_pydeps"
    pydeps_dst.mkdir(parents=True, exist_ok=True)
    for pkg_name in ("capstone",):
        pkg_src: Path | None = None
        spec = importlib.util.find_spec(pkg_name)
        if spec and spec.submodule_search_locations:
            cand = Path(next(iter(spec.submodule_search_locations)))
            if cand.is_dir():
                pkg_src = cand
        if pkg_src is None:
            for venv_sp in sorted((PROJECT_ROOT / ".venv").glob("lib/python*/site-packages")):
                cand = venv_sp / pkg_name
                if cand.is_dir():
                    pkg_src = cand
                    break
        if pkg_src is not None:
            _copy_clean_tree(pkg_src, pydeps_dst / pkg_name)

    (share_root / "docs").mkdir(parents=True, exist_ok=True)
    shutil.copy2(PROJECT_ROOT / "docs" / "ps5_vk_caps.json", share_root / "docs" / "ps5_vk_caps.json")
    variants_tsv = PROJECT_ROOT / "docs" / f"{PORT_SLUG}_shader_variants.tsv"
    if variants_tsv.is_file():
        shutil.copy2(variants_tsv, share_root / "docs" / f"{PORT_SLUG}_shader_variants.tsv")

    if bundle_runtime_lib:
        runtime_a = PROJECT_ROOT / "build" / RUNTIME_LIB_NAME
        if runtime_a.is_file():
            (share_root / "build").mkdir(parents=True, exist_ok=True)
            shutil.copy2(runtime_a, share_root / "build" / RUNTIME_LIB_NAME)
        headers_src = PROJECT_ROOT / "build" / "ps5-headers"
        if headers_src.is_dir():
            _copy_isolated_headers(headers_src, share_root / "build" / "ps5-headers")

    if bundle_xlate:
        xlate_bin = PROJECT_ROOT / "build" / "xlate" / XLATE_BIN_NAME
        xlate_id = PROJECT_ROOT / "build" / "xlate" / f"{XLATE_BIN_NAME}.id"
        prep_bin = PROJECT_ROOT / "build" / "xlate" / "ps5_shader_prep"
        xlate_dst = share_root / "build" / "xlate"
        if xlate_bin.is_file():
            xlate_dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(xlate_bin, xlate_dst / XLATE_BIN_NAME)
            (xlate_dst / XLATE_BIN_NAME).chmod(0o755)
            if xlate_id.is_file():
                shutil.copy2(xlate_id, xlate_dst / f"{XLATE_BIN_NAME}.id")
        if prep_bin.is_file():
            xlate_dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(prep_bin, xlate_dst / "ps5_shader_prep")
            (xlate_dst / "ps5_shader_prep").chmod(0o755)

    if bundle_sdk:
        sdk_src = PROJECT_ROOT / "third_party" / "ps5-sdk"
        if not sdk_src.is_dir():
            raise FileNotFoundError(f"Cannot bundle PS5 SDK: not found at {sdk_src}")
        (share_root / "third_party").mkdir(parents=True, exist_ok=True)
        shutil.copytree(sdk_src, share_root / "third_party" / "ps5-sdk", symlinks=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    _write_icon(appdir)
    _write_desktop(appdir)
    _write_apprun(appdir)
    assert_appdir_clean(appdir)
    return appdir


def find_appimagetool() -> Path:
    which = shutil.which("appimagetool")
    if which:
        return Path(which)
    local_bin = Path.home() / ".local" / "bin" / "appimagetool"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return local_bin
    raise FileNotFoundError("appimagetool not found on PATH or ~/.local/bin/appimagetool.")


def build_appimage(
    appdir: Path = DEFAULT_APPDIR,
    out_path: Path = DEFAULT_OUT_PATH,
    bundle_sdk: bool = False,
    bundle_xlate: bool = True,
    bundle_runtime_lib: bool = True,
) -> Path:
    stage_appdir(appdir, bundle_sdk=bundle_sdk, bundle_xlate=bundle_xlate, bundle_runtime_lib=bundle_runtime_lib)
    tool = find_appimagetool()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.setdefault("ARCH", "x86_64")
    tmp_out = out_path.with_suffix(".AppImage.new")
    if tmp_out.exists():
        tmp_out.unlink()
    subprocess.run([str(tool), "--no-appstream", str(appdir), str(tmp_out)], env=env, check=True)
    tmp_out.chmod(0o755)
    os.replace(tmp_out, out_path)
    sha_hex = _file_sha256(out_path)
    Path(f"{out_path}.sha256").write_text(f"{sha_hex}  {out_path.name}\n", encoding="utf-8")
    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Package {APP_NAME} Linux AppImage.")
    parser.add_argument("--appdir", type=Path, default=DEFAULT_APPDIR)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_PATH)
    parser.add_argument("--bundle-sdk", action="store_true")
    parser.add_argument("--no-xlate", action="store_true")
    parser.add_argument("--no-runtime-lib", action="store_true")
    parser.add_argument("--stage-only", action="store_true")
    args = parser.parse_args(argv)
    if args.stage_only:
        staged = stage_appdir(args.appdir, bundle_sdk=args.bundle_sdk, bundle_xlate=not args.no_xlate, bundle_runtime_lib=not args.no_runtime_lib)
        print(f"[ok] Staged clean AppDir: {staged}")
        return 0
    out_path = build_appimage(args.appdir, args.out, bundle_sdk=args.bundle_sdk, bundle_xlate=not args.no_xlate, bundle_runtime_lib=not args.no_runtime_lib)
    print(f"[ok] Built AppImage: {out_path} ({out_path.stat().st_size:,} B)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
