# ps5-switch-recomp-template — ShadowMountPlus UFS2 All-in-One .ffpkg Packager (via BSD-2-Clause UFS2Tool).
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage an all-in-one /app0 tree and pack <TITLE_ID>.ffpkg (UFS2) for PS5 ShadowMountPlus."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from builder import ENV_PREFIX, INI_NAME, PORT_SLUG, PROJECT_ROOT, TITLE_ID

DEFAULT_UFS2TOOL_DLL = PROJECT_ROOT / "tools" / "ufs2tool" / "UFS2Tool.dll"


def resolve_ufs2tool_dll() -> Path:
    """Locate bundled UFS2Tool.dll (works both in repo checkout and AppImage)."""
    env = os.environ.get(f"{ENV_PREFIX}_UFS2TOOL_DLL", "").strip()
    if env:
        return Path(env).expanduser()
    return DEFAULT_UFS2TOOL_DLL


def compute_dynamic_bpi(stage_or_bytes: Path | int, file_count: int = 0) -> int:
    """Compute UFS2 bytes-per-inode (`-i`) so thousands of small files never exhaust inodes."""
    if isinstance(stage_or_bytes, Path):
        total_bytes = 0
        count = 0
        for item in stage_or_bytes.rglob("*"):
            if item.is_file():
                count += 1
                total_bytes += item.stat().st_size
    else:
        total_bytes = int(stage_or_bytes)
        count = int(file_count)
    min_inodes = max(count * 2 + 4096, 8192)
    bpi = total_bytes // min_inodes if total_bytes > 0 else 4096
    return max(4096, min(262144, bpi))


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    if src.is_symlink():
        src = src.resolve(strict=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _link_or_copy_tree(src_dir: Path, dst_dir: Path) -> int:
    count = 0
    for item in sorted(src_dir.rglob("*")):
        if item.is_symlink():
            try:
                item.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise FileNotFoundError(
                    f"Unresolvable symbolic link: {item}"
                ) from exc
        if not item.is_file():
            continue
        rel = item.relative_to(src_dir)
        _link_or_copy(item, dst_dir / rel)
        count += 1
    return count


def build_ffpkg(
    title_dir: Path,
    *,
    game_dir: Path,
    romfs_bin: Path | None = None,
    romfs_index: Path | None = None,
    shader_cache_dir: Path | None = None,
    out_ffpkg: Path | None = None,
    ufs2tool_dll: Path | None = None,
    dotnet: str = "dotnet",
    progress_cb: Callable[[str], None] | None = None,
) -> Path:
    """Pack a ShadowMountPlus-ready all-in-one UFS2 image (<TITLE_ID>.ffpkg).

    Layout mounted read-only at /app0 by ShadowMountPlus:
      /eboot.bin
      /sce_module/libc.prx
      /sce_sys/{param.json, icon0.png, pic0.dds, pic1.dds}
      /<game>.ini
      /romfs-index.bin
      /game/exefs/{main, main.npdm, rtld, sdk, subsdk0}
      /game/romfs/romfs.bin  (or loose romfs/ files if romfs.bin is not provided)
      /shader-cache/shader-cache.pack

    Writable per-user saves and runtime caches live in /data/<data-slug>/:
      /data/<data-slug>/saves/user_<uid>/   (isolated per PS5 user profile)
      /data/<data-slug>/<game>.ini           (seeded from /app0/<game>.ini on first launch)
      /data/<data-slug>/{logs, mesa-cache, pipeline-cache.bin}
    """
    log = progress_cb or (lambda _m: None)
    dll = Path(ufs2tool_dll) if ufs2tool_dll is not None else resolve_ufs2tool_dll()
    if not dll.is_file():
        raise FileNotFoundError(f"Bundled UFS2Tool.dll not found: {dll}")
    if shutil.which(dotnet) is None:
        raise RuntimeError(f"'{dotnet}' runtime is required to run UFS2Tool.dll")

    title_dir = Path(title_dir)
    game_dir = Path(game_dir)
    out_path = Path(out_ffpkg) if out_ffpkg is not None else (title_dir.parent / f"{TITLE_ID}.ffpkg")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    for req in (
        title_dir / "eboot.bin",
        title_dir / "sce_module" / "libc.prx",
        title_dir / "sce_sys" / "param.json",
    ):
        if not req.is_file():
            raise FileNotFoundError(f"Missing required PS5 title artifact for .ffpkg: {req}")

    if not (game_dir / "exefs").is_dir():
        raise FileNotFoundError(f"Game directory must contain exefs/: {game_dir}")

    with tempfile.TemporaryDirectory(dir=out_path.parent, prefix=".ffpkg-") as work:
        stage_dir = Path(work) / "app0"
        stage_dir.mkdir(parents=True, exist_ok=True)
        log(f"[ffpkg] Staging all-in-one /app0 tree -> {stage_dir} ...")
        _link_or_copy(title_dir / "eboot.bin", stage_dir / "eboot.bin")
        _link_or_copy(title_dir / "sce_module" / "libc.prx", stage_dir / "sce_module" / "libc.prx")
        for sname in ("param.json", "icon0.png", "icon0.dds", "pic0.dds", "pic1.dds"):
            sp = title_dir / "sce_sys" / sname
            if sp.is_file():
                _link_or_copy(sp, stage_dir / "sce_sys" / sname)

        ini_src = title_dir / INI_NAME
        if ini_src.is_file():
            # Strip any dev xlate = listen://... line so the .ffpkg boots 100% offline.
            ini_lines = [
                ln
                for ln in ini_src.read_text(encoding="utf-8", errors="replace").splitlines()
                if not ln.strip().lower().startswith("xlate =")
                and not ln.strip().lower().startswith("xlate=")
            ]
            (stage_dir / INI_NAME).write_text("\n".join(ini_lines) + "\n", encoding="utf-8")

        for app0_extra in ("main.elf", "sdk.elf", "main.npdm"):
            extra_src = title_dir / app0_extra
            if extra_src.is_file():
                _link_or_copy(extra_src, stage_dir / app0_extra)

        sysdata_src = title_dir / "sysdata"
        if sysdata_src.is_dir():
            _link_or_copy_tree(sysdata_src, stage_dir / "sysdata")

        n_ex = _link_or_copy_tree(game_dir / "exefs", stage_dir / "game" / "exefs")

        resolved_romfs_bin = (
            Path(romfs_bin)
            if romfs_bin is not None
            else (
                (title_dir / "game" / "romfs" / "romfs.bin")
                if (title_dir / "game" / "romfs" / "romfs.bin").is_file()
                else (game_dir / "romfs" / "romfs.bin")
            )
        )
        if resolved_romfs_bin.is_file():
            if resolved_romfs_bin.stat().st_size == 0:
                raise ValueError(f"Empty RomFS image: {resolved_romfs_bin}")
            _link_or_copy(resolved_romfs_bin, stage_dir / "game" / "romfs" / "romfs.bin")
            romfs_desc = f"packed romfs.bin ({resolved_romfs_bin.stat().st_size / (1024**3):.2f} GiB)"
        elif (game_dir / "romfs").is_dir():
            n_rm = _link_or_copy_tree(game_dir / "romfs", stage_dir / "game" / "romfs")
            romfs_desc = f"loose romfs ({n_rm} files)"
        else:
            raise FileNotFoundError(f"Missing romfs.bin or romfs/ under {game_dir}")

        for idx_cand in (
            Path(romfs_index) if romfs_index is not None else None,
            title_dir / "romfs-index.bin",
            title_dir / ".work" / "build" / PORT_SLUG / "romfs-index.bin",
            game_dir / "romfs-index.bin",
        ):
            if idx_cand is not None and idx_cand.is_file():
                _link_or_copy(idx_cand, stage_dir / "romfs-index.bin")
                break

        if shader_cache_dir is not None:
            sc = Path(shader_cache_dir)
            pack = sc if sc.is_file() else (sc / "shader-cache.pack")
            if not pack.is_file():
                pack = title_dir / "shader-cache" / "shader-cache.pack"
            if pack.is_file():
                _link_or_copy(pack, stage_dir / "shader-cache" / "shader-cache.pack")
                log(f"[ffpkg] Bundled offline shader pack: {pack.name} ({pack.stat().st_size / (1024**2):.1f} MiB)")

        mods_src = title_dir / "mods"
        if mods_src.is_dir() and any(mods_src.iterdir()):
            n_mods = _link_or_copy_tree(mods_src, stage_dir / "mods")
            log(f"[ffpkg] Bundled RomFS overlay mods/ ({n_mods} files, DualSense prompts)")

        bpi = compute_dynamic_bpi(stage_dir)
        log(f"[ffpkg] Staged exefs ({n_ex} files) + {romfs_desc} (-i {bpi}). Packing UFS2 image {out_path.name} ...")
        tmp_out = Path(work) / "image.ffpkg"
        subprocess.run(
            [
                dotnet,
                str(dll),
                "newfs",
                "-O",
                "2",
                "-b",
                "65536",
                "-f",
                "65536",
                "-m",
                "0",
                "-S",
                "4096",
                "-i",
                str(bpi),
                "-D",
                str(stage_dir),
                str(tmp_out),
            ],
            check=True,
        )
        log("[ffpkg] Verifying UFS2 filesystem integrity (fsck_ufs -nf) ...")
        fsck = subprocess.run(
            [dotnet, str(dll), "fsck_ufs", "-nf", str(tmp_out)],
            capture_output=True,
            text=True,
            check=False,
        )
        if fsck.returncode != 0 or "is clean" not in fsck.stdout:
            raise RuntimeError(f"UFS2 integrity check failed (rc={fsck.returncode}):\n{fsck.stdout}\n{fsck.stderr}")
        tmp_out.replace(out_path)
        size_gb = out_path.stat().st_size / (1024**3)
        log(f"[ok] All-in-one ShadowMountPlus .ffpkg ready & verified clean: {out_path} ({size_gb:.2f} GiB)")
        return out_path
