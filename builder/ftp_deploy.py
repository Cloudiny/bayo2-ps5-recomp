# ps5-switch-recomp-template — Full, save-safe, incremental PS5 FTP deployer.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Save-safe incremental FTP deployer supporting /data, /mnt/ext1, /mnt/ext0, and /mnt/usb0."""

from __future__ import annotations

import ftplib
import posixpath
import tempfile
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from builder import (
    APP_TITLE,
    DATA_SLUG,
    INI_NAME,
    PORT_SLUG,
    PROJECT_ROOT,
    REMOTE_DATA_ROOT,
    TITLE_ID,
    XLATE_BIN_NAME,
)

DEFAULT_TITLE_DIR = PROJECT_ROOT / "out" / f"{TITLE_ID}-vulkan"
PROMPTS_DIR_NAMES: dict[str, str] = {
    "western": "romfs-patches-ps",
    "nintendo": "romfs-patches-ps-nintendo",
}
DEFAULT_PROMPTS_DIR = PROJECT_ROOT / "build" / PROMPTS_DIR_NAMES["western"]
DEFAULT_PROMPTS_NINTENDO_DIR = PROJECT_ROOT / "build" / PROMPTS_DIR_NAMES["nintendo"]
DEFAULT_SHADER_CACHE_DIR = PROJECT_ROOT / "build" / "shader-cache"
DATA_ROOT_MARKER_NAME = f"{PORT_SLUG}_data_root.txt"

SUPPORTED_STORAGE_ROOTS: tuple[str, ...] = (
    "/data",
    "/mnt/ext1",
    "/mnt/ext0",
    "/mnt/usb0",
)

STORAGE_LABELS: dict[str, tuple[str, str]] = {
    "/data": ("SSD Interno (/data)", "Internal SSD (/data)"),
    "/mnt/ext1": (
        "SSD M.2 NVMe (/mnt/ext1) — sobrevive formateo PS5",
        "M.2 NVMe SSD (/mnt/ext1) — survives PS5 format",
    ),
    "/mnt/ext0": (
        "Almacenamiento USB Extendido (/mnt/ext0)",
        "Extended USB Storage (/mnt/ext0)",
    ),
    "/mnt/usb0": ("Unidad USB (/mnt/usb0)", "USB Drive (/mnt/usb0)"),
}

ALWAYS_UPLOAD_NAMES: frozenset[str] = frozenset(
    {
        f"{XLATE_BIN_NAME}.id",
        INI_NAME,
        DATA_ROOT_MARKER_NAME,
        "param.json",
        "manifest.tsv",
        "pipeline_seed.tsv",
    }
)
SIZE_SKIP_MIN_BYTES = 65536  # 64 KiB

TITLE_ARTWORK_PATHS: frozenset[str] = frozenset(
    f"{root}/homebrew/{TITLE_ID}/sce_sys/{name}"
    for root in SUPPORTED_STORAGE_ROOTS
    for name in ("icon0.png", "icon0.dds", "pic0.dds", "pic1.dds")
)
RUNTIME_BUILD_PATHS: frozenset[str] = frozenset(
    f"{root}/homebrew/{TITLE_ID}/eboot.bin" for root in SUPPORTED_STORAGE_ROOTS
)
STAGED_UPLOAD_PATHS: frozenset[str] = frozenset(
    f"{root}/{DATA_SLUG}/{member}"
    for root in SUPPORTED_STORAGE_ROOTS
    for member in ("game/romfs/romfs.bin", "shader-cache/shader-cache.pack")
)


def _always_upload(remote_path: str) -> bool:
    """Return True for fixed-size BC7 artwork, rebuilt binaries, and mutable metadata."""
    return (
        remote_path in TITLE_ARTWORK_PATHS
        or remote_path in RUNTIME_BUILD_PATHS
        or remote_path in STAGED_UPLOAD_PATHS
        or posixpath.basename(remote_path) in ALWAYS_UPLOAD_NAMES
    )


def normalize_storage_root(storage_root: str | None) -> str:
    """Normalize and validate a PS5 storage root (`/data`, `/mnt/ext1`, `/mnt/ext0`, `/mnt/usb0`)."""
    norm = "/" + (storage_root or "/data").strip().strip("/")
    if norm not in SUPPORTED_STORAGE_ROOTS:
        raise ValueError(
            f"Unsupported PS5 storage root: {storage_root!r}. "
            f"Choose one of: {', '.join(SUPPORTED_STORAGE_ROOTS)}"
        )
    return norm


def storage_paths(storage_root: str | None = "/data") -> tuple[str, str]:
    """Return ``(remote_title_dir, remote_data_dir)`` for the chosen PS5 storage root."""
    root = normalize_storage_root(storage_root)
    return f"{root}/homebrew/{TITLE_ID}", f"{root}/{DATA_SLUG}"


def planned_dirs_for_storage(storage_root: str | None = "/data") -> tuple[str, ...]:
    """Return all target PS5 directories to create/ensure for *storage_root*."""
    title_root, data_root = storage_paths(storage_root)
    return (
        data_root,
        f"{data_root}/logs",
        f"{data_root}/mesa-cache",
        f"{data_root}/shader-cache",
        f"{data_root}/romfs-patches-ps",
        f"{data_root}/romfs-patches-ps-nintendo",
        f"{data_root}/mods",
        f"{data_root}/game",
        f"{data_root}/game/exefs",
        f"{data_root}/game/romfs",
        f"{data_root}/aoc-0",
        f"{data_root}/saves",
        title_root,
        f"{title_root}/sce_module",
        f"{title_root}/sce_sys",
    )


ALLOWED_REMOTE_PREFIXES: tuple[str, ...] = tuple(
    prefix
    for root in SUPPORTED_STORAGE_ROOTS
    for prefix in storage_paths(root)
)
ALLOWED_FFPKG_PATHS: tuple[str, ...] = tuple(
    f"{root}/homebrew/{TITLE_ID}.ffpkg" for root in SUPPORTED_STORAGE_ROOTS
)

PROTECTED_SAVE_PREFIX = f"{REMOTE_DATA_ROOT}/saves"
PROTECTED_SAVE_PREFIXES: tuple[str, ...] = tuple(
    f"{storage_paths(root)[1]}/saves" for root in SUPPORTED_STORAGE_ROOTS
)

PLANNED_REMOTE_DIRS: tuple[str, ...] = planned_dirs_for_storage("/data")


def discover_ps5_storages(
    host: str,
    port: int = 2121,
    timeout: float = 6.0,
    ftp_factory: Callable[[], Any] | None = None,
) -> list[tuple[str, str, str]]:
    """Probe the PS5 over passive FTP and return available ``(root, label_es, label_en)`` drives."""
    ftp = ftp_factory() if ftp_factory is not None else ftplib.FTP()
    ftp.connect(host.strip(), port, timeout=timeout)
    ftp.login()
    ftp.set_pasv(True)
    found: list[tuple[str, str, str]] = [("/data", *STORAGE_LABELS["/data"])]
    try:
        for root in ("/mnt/ext1", "/mnt/ext0", "/mnt/usb0"):
            lines: list[str] = []
            try:
                ftp.retrlines(f"LIST {root}", lines.append)
            except Exception:
                continue
            entries = [
                cols[8].strip()
                for line in lines
                for cols in (line.split(None, 8),)
                if len(cols) >= 9 and cols[8].strip() not in (".", "..")
            ]
            if entries:
                found.append((root, *STORAGE_LABELS[root]))
    finally:
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass
    return found


def prompts_dir_name_for_layout(layout: str = "western") -> str:
    """Map layout ('western'|'nintendo') to PlayStation overlay folder name."""
    if layout not in PROMPTS_DIR_NAMES:
        raise ValueError(f"Unsupported prompts layout {layout!r}; expected one of {tuple(PROMPTS_DIR_NAMES)}")
    return PROMPTS_DIR_NAMES[layout]


def default_prompts_dir(layout: str = "western") -> Path:
    """Return local build overlay directory for *layout*."""
    return PROJECT_ROOT / "build" / prompts_dir_name_for_layout(layout)


def should_skip_by_size(
    remote_path: str,
    local_size: int,
    remote_size: int | None,
    *,
    force: bool = False,
) -> bool:
    """Return True if *remote_path* may be skipped by matching FTP SIZE."""
    if force or remote_size is None:
        return False
    if local_size <= SIZE_SKIP_MIN_BYTES:
        return False
    if _always_upload(remote_path):
        return False
    return remote_size == local_size


class ProtectedSavePathError(PermissionError, ValueError):
    """Raised when an operation attempts to write or delete inside ``<storage>/<data_slug>/saves/``."""


@dataclass
class DeployResult:
    """Summary returned by :func:`deploy_full_title`."""

    uploaded: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    dirs: list[str] = field(default_factory=list)
    dry_run: bool = False


def assert_safe_remote(remote_path: str) -> str:
    """Validate and normalize *remote_path*, restricting it to allowed PS5 port prefixes."""
    if not isinstance(remote_path, str) or not remote_path:
        raise ValueError(f"Unsafe empty remote path: {remote_path!r}")
    if "\\" in remote_path:
        raise ValueError(f"Backslashes are not allowed in remote path: {remote_path!r}")
    if "\x00" in remote_path or any(ord(ch) < 32 or ord(ch) == 127 for ch in remote_path):
        raise ValueError(f"Control characters are not allowed in remote path: {remote_path!r}")
    if not remote_path.startswith("/"):
        raise ValueError(f"Remote path must be absolute: {remote_path!r}")

    segments = remote_path.split("/")
    if any(seg in (".", "..") for seg in segments):
        raise ValueError(f"Dot traversal segments are not allowed in remote path: {remote_path!r}")

    norm = posixpath.normpath(remote_path)
    if norm not in ALLOWED_FFPKG_PATHS and not any(
        norm == prefix or norm.startswith(prefix + "/") for prefix in ALLOWED_REMOTE_PREFIXES
    ):
        raise ValueError(
            f"Remote path {norm!r} is outside allowed prefixes {ALLOWED_REMOTE_PREFIXES}"
        )
    return norm


def is_protected_save_path(remote_path: str) -> bool:
    """Return True if *remote_path* targets protected saves or user profile state on any drive.

    Protects across all supported storage roots:
      - ``<data_root>/saves`` and anything under it
      - ``<data_root>/user/save*`` (case-insensitive segment under ``user/`` starting with ``save``)
      - ``<data_root>/users.txt`` and ``<data_root>/user/users.txt``
    """
    norm = assert_safe_remote(remote_path)
    for root in SUPPORTED_STORAGE_ROOTS:
        _, data_root = storage_paths(root)
        if norm == f"{data_root}/saves" or norm.startswith(f"{data_root}/saves/"):
            return True
        if norm in (f"{data_root}/users.txt", f"{data_root}/user/users.txt"):
            return True
        user_prefix = f"{data_root}/user/"
        if norm.startswith(user_prefix):
            tail = norm[len(user_prefix) :]
            for seg in tail.split("/"):
                if seg.lower().startswith("save"):
                    return True
    return False


def _assert_writable_remote(remote_path: str) -> str:
    norm = assert_safe_remote(remote_path)
    if is_protected_save_path(norm):
        raise ProtectedSavePathError(
            f"Refusing to write or delete protected save path: {norm!r}"
        )
    return norm


def _matching_prefix(norm_path: str) -> str:
    for prefix in ALLOWED_REMOTE_PREFIXES:
        if norm_path == prefix or norm_path.startswith(prefix + "/"):
            return prefix
    raise ValueError(f"Remote path {norm_path!r} does not match allowed prefixes")


class PortFullFtpDeployer:
    """Passive, save-safe, incremental FTP client confined to configured PS5 paths."""

    def __init__(
        self,
        host: str,
        port: int = 2121,
        timeout: float = 300.0,
        ftp_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._ftp_factory: Callable[[], Any] = ftp_factory or ftplib.FTP
        self._ftp: Any | None = None

    def connect(self) -> None:
        if self._ftp is not None:
            return
        ftp = self._ftp_factory()
        ftp.connect(self.host, self.port, timeout=self.timeout)
        try:
            ftp.login()
            ftp.set_pasv(True)
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass
            raise
        self._ftp = ftp

    def __enter__(self) -> PortFullFtpDeployer:
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _require_ftp(self) -> Any:
        if self._ftp is None:
            raise RuntimeError("FTP connection is not open")
        return self._ftp

    def mkdir_p(self, remote_dir: str) -> None:
        """Create *remote_dir* starting from its allowed prefix without touching protected paths."""
        norm = assert_safe_remote(remote_dir)
        is_saves_root = any(norm == save_prefix for save_prefix in PROTECTED_SAVE_PREFIXES)
        if is_protected_save_path(norm) and not is_saves_root:
            raise ProtectedSavePathError(
                f"Refusing to create subdirectories inside protected save path: {norm!r}"
            )
        prefix = _matching_prefix(norm)
        ftp = self._require_ftp()

        if prefix.endswith(f"/homebrew/{TITLE_ID}"):
            homebrew_parent = prefix.rsplit("/", 1)[0]
            try:
                ftp.cwd(homebrew_parent)
            except ftplib.error_perm:
                try:
                    ftp.mkd(homebrew_parent)
                except ftplib.error_perm:
                    pass

        targets = [prefix]
        rel = norm[len(prefix) :].strip("/")
        if rel:
            cur = prefix
            for part in rel.split("/"):
                cur = f"{cur}/{part}"
                targets.append(cur)

        for target in targets:
            safe_target = assert_safe_remote(target)
            try:
                ftp.mkd(safe_target)
            except ftplib.error_perm as mkd_exc:
                try:
                    ftp.cwd(safe_target)
                except ftplib.error_perm:
                    raise mkd_exc

    def chmod_777(self, remote_path: str) -> None:
        safe = assert_safe_remote(remote_path)
        if any(safe.startswith(save_prefix + "/") for save_prefix in PROTECTED_SAVE_PREFIXES):
            raise ProtectedSavePathError(
                f"Refusing to chmod inside protected save directory: {safe!r}"
            )
        ftp = self._require_ftp()
        try:
            ftp.sendcmd(f"SITE CHMOD 777 {safe}")
        except ftplib.error_perm:
            pass

    def size_if_exists(self, remote_path: str) -> int | None:
        """Query remote file size via FTP ``SIZE``; return ``None`` if absent or unsupported."""
        safe = assert_safe_remote(remote_path)
        ftp = self._require_ftp()
        try:
            if hasattr(ftp, "size"):
                res = ftp.size(safe)
                return int(res) if res is not None else None
            resp = ftp.sendcmd(f"SIZE {safe}")
            parts = str(resp).split()
            if parts and parts[0] == "213" and len(parts) >= 2:
                return int(parts[1])
        except (ftplib.error_perm, ftplib.error_reply, ValueError, OSError):
            return None
        return None

    def delete_quiet(self, remote_path: str) -> None:
        safe = _assert_writable_remote(remote_path)
        ftp = self._require_ftp()
        try:
            ftp.delete(safe)
        except ftplib.error_perm:
            pass
        except ftplib.error_reply as exc:
            if not str(exc).startswith("226"):
                raise

    def upload_file(
        self,
        local_path: Path,
        remote_path: str,
        blocksize: int = 512 * 1024,
    ) -> str:
        safe = _assert_writable_remote(remote_path)
        if not local_path.is_file():
            raise FileNotFoundError(f"Missing local artifact: {local_path}")
        ftp = self._require_ftp()

        self.delete_quiet(safe)
        with local_path.open("rb") as fp:
            ftp.storbinary(f"STOR {safe}", fp, blocksize=blocksize)
        self.chmod_777(safe)
        return safe

    def upload_atomic(self, local_path: Path, remote_path: str, blocksize: int = 512 * 1024) -> str:
        """Upload via unique `<remote>.<uuid>.part`, verify SIZE, and rename atomically (`RNFR`/`RNTO`)."""
        safe = _assert_writable_remote(remote_path)
        tmp_remote = _assert_writable_remote(f"{safe}.{uuid.uuid4().hex}.part")
        ftp = self._require_ftp()
        try:
            self.upload_file(local_path, tmp_remote, blocksize=blocksize)
            received = self.size_if_exists(tmp_remote)
            if received is not None and received != local_path.stat().st_size:
                raise OSError(f"FTP transfer size mismatch: {safe}")
            ftp.rename(tmp_remote, safe)
            self.chmod_777(safe)
        except BaseException:
            with suppress(*ftplib.all_errors):
                self.delete_quiet(tmp_remote)
            raise
        return safe

    def close(self) -> None:
        if self._ftp is None:
            return
        ftp = self._ftp
        self._ftp = None
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass


def _collect_tree_uploads(
    local_root: Path,
    remote_root: str,
) -> tuple[list[str], list[tuple[Path, str]]]:
    """Collect subdirectories and file upload pairs under *local_root*."""
    if not local_root.is_dir():
        return [], []
    extra_dirs: list[str] = []
    uploads: list[tuple[Path, str]] = []
    seen_dirs: set[str] = set()
    for path in sorted(local_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(local_root).as_posix()
        remote_file = _assert_writable_remote(f"{remote_root}/{rel}")
        remote_parent = posixpath.dirname(remote_file)
        if remote_parent not in seen_dirs:
            seen_dirs.add(remote_parent)
            extra_dirs.append(remote_parent)
        uploads.append((path, remote_file))
    return extra_dirs, uploads


def _find_latest_update_subdir(game_dir: Path, subname: str) -> Path | None:
    updates = game_dir / "updates"
    if updates.is_dir():
        cands = sorted(
            (d / subname for d in updates.iterdir() if d.is_dir() and (d / subname).is_dir()),
            key=lambda p: p.parent.name,
        )
        if cands:
            return cands[-1]
    direct = game_dir / subname
    return direct if direct.is_dir() else None


def _build_full_upload_plan(
    title_dir: Path,
    *,
    storage_root: str = "/data",
    stage_dir: Path | None = None,
    port_ini: Path | None = None,
    prompts_dir: Path | None = None,
    prompts_layout: str = "western",
    shader_cache_dir: Path | None = None,
    game_dir: Path | None = None,
    include_shaders: bool = True,
    include_prompts: bool = True,
    include_game: bool = True,
) -> tuple[list[str], list[tuple[Path, str]]]:
    """Build directory creation list and ordered upload plan with ``param.json`` strictly LAST."""
    title_root, data_root = storage_paths(storage_root)
    eboot = title_dir / "eboot.bin"
    libc_prx = title_dir / "sce_module" / "libc.prx"
    param_json = title_dir / "sce_sys" / "param.json"

    for required in (eboot, libc_prx, param_json):
        if not required.is_file():
            raise FileNotFoundError(f"Missing required deployment artifact: {required}")

    dirs: list[str] = [assert_safe_remote(d) for d in planned_dirs_for_storage(storage_root)]
    plan: list[tuple[Path, str]] = [
        (eboot, _assert_writable_remote(f"{title_root}/eboot.bin")),
        (libc_prx, _assert_writable_remote(f"{title_root}/sce_module/libc.prx")),
    ]

    # Write storage marker beside eboot.bin so runtime resolves the chosen drive on boot.
    marker_root = stage_dir if stage_dir is not None else title_dir
    marker_file = marker_root / DATA_ROOT_MARKER_NAME
    if stage_dir is not None:
        marker_root.mkdir(parents=True, exist_ok=True)
        marker_file.write_text(f"{data_root}\n", encoding="utf-8", newline="\n")
    plan.append((marker_file, _assert_writable_remote(f"{title_root}/{DATA_ROOT_MARKER_NAME}")))

    for app0_extra in ("main.elf", "sdk.elf", "main.npdm"):
        extra_path = title_dir / app0_extra
        if extra_path.is_file():
            plan.append((extra_path, _assert_writable_remote(f"{title_root}/{app0_extra}")))

    staged_sysdata = title_dir / "sysdata"
    if staged_sysdata.is_dir():
        extra_dirs, sysdata_uploads = _collect_tree_uploads(
            staged_sysdata,
            f"{data_root}/sysdata",
        )
        dirs.extend(extra_dirs)
        plan.extend(sysdata_uploads)

    staged_mods = title_dir / "mods"
    if staged_mods.is_dir():
        extra_dirs, mods_uploads = _collect_tree_uploads(
            staged_mods,
            f"{data_root}/mods",
        )
        dirs.extend(extra_dirs)
        plan.extend(mods_uploads)

    has_dds_covers = (title_dir / "sce_sys" / "pic0.dds").is_file() and (
        title_dir / "sce_sys" / "pic1.dds"
    ).is_file()
    art_names = (
        ("icon0.png", "icon0.dds", "pic0.dds", "pic1.dds")
        if has_dds_covers
        else ("icon0.png", "icon0.dds", "pic0.png", "pic1.png", "pic0.dds", "pic1.dds")
    )
    for art_name in art_names:
        art_path = title_dir / "sce_sys" / art_name
        if art_path.is_file():
            plan.append((art_path, _assert_writable_remote(f"{title_root}/sce_sys/{art_name}")))

    ini_path = Path(port_ini) if port_ini is not None else (title_dir / INI_NAME)
    if ini_path.is_file():
        upload_ini = ini_path
        default_data_root = f"/data/{DATA_SLUG}"
        if normalize_storage_root(storage_root) != "/data" and stage_dir is not None:
            raw_ini = ini_path.read_text(encoding="utf-8")
            rewritten = raw_ini.replace(f"{default_data_root}/", f"{data_root}/").replace(
                default_data_root, data_root
            )
            upload_ini = stage_dir / INI_NAME
            upload_ini.write_text(rewritten, encoding="utf-8", newline="\n")
        plan.append((upload_ini, _assert_writable_remote(f"{data_root}/{INI_NAME}")))

    romfs_idx = title_dir / "romfs-index.bin"
    if romfs_idx.is_file():
        plan.append((romfs_idx, _assert_writable_remote(f"{data_root}/romfs-index.bin")))

    aoc_idx = title_dir / "aoc-0" / "aoc-index.bin"
    if aoc_idx.is_file():
        plan.append((aoc_idx, _assert_writable_remote(f"{data_root}/aoc-0/aoc-index.bin")))

    if include_game:
        aoc_romfs_bin = title_dir / "aoc-0" / "romfs.bin"
        if aoc_romfs_bin.is_file():
            plan.append((aoc_romfs_bin, _assert_writable_remote(f"{data_root}/aoc-0/romfs.bin")))

    if include_prompts and prompts_dir is not None and Path(prompts_dir).is_dir():
        resolved_prompts = Path(prompts_dir)
        remote_prompts_name = (
            PROMPTS_DIR_NAMES["nintendo"]
            if prompts_layout == "nintendo" or resolved_prompts.name == PROMPTS_DIR_NAMES["nintendo"]
            else prompts_dir_name_for_layout(prompts_layout)
        )
        extra_dirs, prompt_uploads = _collect_tree_uploads(
            resolved_prompts,
            f"{data_root}/{remote_prompts_name}",
        )
        dirs.extend(extra_dirs)
        plan.extend(prompt_uploads)

    if include_shaders:
        resolved_shaders: Path | None = None
        if shader_cache_dir is not None and Path(shader_cache_dir).is_dir():
            resolved_shaders = Path(shader_cache_dir)
        title_shaders = title_dir / "shader-cache"
        if (resolved_shaders is None or not (resolved_shaders / "shader-cache.pack").is_file()) and (
            title_shaders / "shader-cache.pack"
        ).is_file():
            resolved_shaders = title_shaders
        if resolved_shaders is not None and resolved_shaders.is_dir():
            pack_file = resolved_shaders / "shader-cache.pack"
            if pack_file.is_file():
                # shader-cache.pack already bundles all compiled SPIR-V binaries;
                # skip uploading 26k+ redundant loose spv/*.spv files over FTP.
                plan.append((pack_file, _assert_writable_remote(f"{data_root}/shader-cache/shader-cache.pack")))
            else:
                extra_dirs, shader_uploads = _collect_tree_uploads(
                    resolved_shaders,
                    f"{data_root}/shader-cache",
                )
                dirs.extend(extra_dirs)
                plan.extend(shader_uploads)

    if include_game:
        staged_game = title_dir / "game"
        staged_exefs = staged_game / "exefs"
        staged_romfs_bin = staged_game / "romfs" / "romfs.bin"
        if staged_exefs.is_dir():
            extra_dirs, exefs_uploads = _collect_tree_uploads(
                staged_exefs,
                f"{data_root}/game/exefs",
            )
            dirs.extend(extra_dirs)
            plan.extend(exefs_uploads)
        if staged_romfs_bin.is_file():
            plan.append(
                (staged_romfs_bin, _assert_writable_remote(f"{data_root}/game/romfs/romfs.bin"))
            )
        elif (staged_game / "romfs").is_dir():
            extra_dirs, romfs_uploads = _collect_tree_uploads(
                staged_game / "romfs",
                f"{data_root}/game/romfs",
            )
            dirs.extend(extra_dirs)
            plan.extend(romfs_uploads)
        elif game_dir is not None and Path(game_dir).is_dir():
            gd = Path(game_dir)
            exefs_sub = _find_latest_update_subdir(gd, "exefs")
            if not staged_exefs.is_dir() and exefs_sub is not None:
                extra_dirs, exefs_uploads = _collect_tree_uploads(
                    exefs_sub,
                    f"{data_root}/game/exefs",
                )
                dirs.extend(extra_dirs)
                plan.extend(exefs_uploads)
            romfs_sub = _find_latest_update_subdir(gd, "romfs") or (gd / "romfs")
            if (romfs_sub / "romfs.bin").is_file():
                plan.append(
                    (
                        romfs_sub / "romfs.bin",
                        _assert_writable_remote(f"{data_root}/game/romfs/romfs.bin"),
                    )
                )
            elif romfs_sub.is_dir():
                extra_dirs, romfs_uploads = _collect_tree_uploads(
                    romfs_sub,
                    f"{data_root}/game/romfs",
                )
                dirs.extend(extra_dirs)
                plan.extend(romfs_uploads)

    # param.json MUST be uploaded strictly LAST so shadowmount activates a complete bundle.
    plan.append((param_json, _assert_writable_remote(f"{title_root}/sce_sys/param.json")))

    dedup_dirs = list(dict.fromkeys(dirs))
    return dedup_dirs, plan


def deploy_full_title(
    host: str,
    port: int = 2121,
    title_dir: Path = DEFAULT_TITLE_DIR,
    *,
    storage_root: str = "/data",
    port_ini: Path | None = None,
    prompts_dir: Path | None = DEFAULT_PROMPTS_DIR,
    prompts_layout: str = "western",
    shader_cache_dir: Path | None = DEFAULT_SHADER_CACHE_DIR,
    game_dir: Path | None = None,
    include_shaders: bool = True,
    include_prompts: bool = True,
    include_game: bool = True,
    force: bool = False,
    dry_run: bool = False,
    ftp_factory: Callable[[], Any] | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> DeployResult:
    """Deploy the complete PS5 bundle and data layout over passive FTP ({APP_TITLE})."""
    resolved_storage = normalize_storage_root(storage_root)
    title_root, _ = storage_paths(resolved_storage)
    resolved_title = Path(title_dir)
    resolved_prompts = (
        default_prompts_dir(prompts_layout)
        if prompts_dir == DEFAULT_PROMPTS_DIR and prompts_layout == "nintendo"
        else prompts_dir
    )

    with tempfile.TemporaryDirectory(prefix=f"{PORT_SLUG}_ps5_deploy_") as tmp_dir_str:
        dirs, plan = _build_full_upload_plan(
            resolved_title,
            storage_root=resolved_storage,
            stage_dir=Path(tmp_dir_str),
            port_ini=port_ini,
            prompts_dir=resolved_prompts,
            prompts_layout=prompts_layout,
            shader_cache_dir=shader_cache_dir,
            game_dir=game_dir,
            include_shaders=include_shaders,
            include_prompts=include_prompts,
            include_game=include_game,
        )

        if dry_run:
            return DeployResult(
                uploaded=[remote for _, remote in plan],
                skipped=[],
                dirs=dirs,
                dry_run=True,
            )

        if not host or not host.strip():
            raise ValueError("PS5 host is required when dry_run is False")

        def _log(msg: str) -> None:
            if progress_cb is not None:
                progress_cb(msg)

        uploaded: list[str] = []
        skipped: list[str] = []
        has_dds_covers = (resolved_title / "sce_sys" / "pic0.dds").is_file() and (
            resolved_title / "sce_sys" / "pic1.dds"
        ).is_file()

        with PortFullFtpDeployer(host=host.strip(), port=port, ftp_factory=ftp_factory) as deployer:
            for remote_dir in dirs:
                deployer.mkdir_p(remote_dir)
                deployer.chmod_777(remote_dir)
                _log(f"mkdir {remote_dir}")

            if has_dds_covers:
                for stale_png in ("pic0.png", "pic1.png"):
                    deployer.delete_quiet(f"{title_root}/sce_sys/{stale_png}")

            for local_path, remote_path in plan:
                local_size = local_path.stat().st_size
                if remote_path in STAGED_UPLOAD_PATHS:
                    _log(f"upload atomic ({local_size:,} B): {remote_path}")
                    uploaded.append(deployer.upload_atomic(local_path, remote_path, blocksize=1024 * 1024))
                    continue
                if not force and local_size > SIZE_SKIP_MIN_BYTES and not _always_upload(remote_path):
                    remote_size = deployer.size_if_exists(remote_path)
                    if should_skip_by_size(remote_path, local_size, remote_size, force=force):
                        skipped.append(remote_path)
                        _log(f"skip (SIZE={local_size}): {remote_path}")
                        continue
                _log(f"upload ({local_size:,} B): {remote_path}")
                uploaded.append(deployer.upload_file(local_path, remote_path, blocksize=1024 * 1024))

        return DeployResult(
            uploaded=uploaded,
            skipped=skipped,
            dirs=dirs,
            dry_run=False,
        )


def deploy_ffpkg(
    host: str,
    port: int = 2121,
    ffpkg_path: Path | None = None,
    *,
    storage_root: str = "/mnt/ext1",
    dry_run: bool = False,
    ftp_factory: Callable[[], Any] | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> DeployResult:
    """Upload a verified all-in-one ShadowMountPlus .ffpkg image to <storage_root>/homebrew/."""
    resolved_storage = normalize_storage_root(storage_root)
    if ffpkg_path is None or not Path(ffpkg_path).is_file():
        raise FileNotFoundError(f"Missing .ffpkg image to deploy: {ffpkg_path}")
    local_ffpkg = Path(ffpkg_path)
    remote_dir = f"{resolved_storage}/homebrew"
    remote_path = _assert_writable_remote(f"{remote_dir}/{TITLE_ID}.ffpkg")

    if dry_run:
        return DeployResult(uploaded=[remote_path], skipped=[], dirs=[remote_dir], dry_run=True)

    def _log(msg: str) -> None:
        if progress_cb is not None:
            progress_cb(msg)

    with PortFullFtpDeployer(host=host.strip(), port=port, ftp_factory=ftp_factory) as deployer:
        ftp = deployer._require_ftp()
        try:
            ftp.cwd(remote_dir)
        except ftplib.error_perm:
            try:
                ftp.mkd(remote_dir)
            except ftplib.error_perm:
                pass
        try:
            ftp.sendcmd(f"SITE CHMOD 777 {remote_dir}")
        except ftplib.error_perm:
            pass
        size = local_ffpkg.stat().st_size
        _log(f"upload .ffpkg ({size / (1024**3):.2f} GiB): {remote_path}")
        uploaded = [deployer.upload_file(local_ffpkg, remote_path, blocksize=1024 * 1024)]
    return DeployResult(uploaded=uploaded, skipped=[], dirs=[remote_dir], dry_run=False)


def _sanitize_mod_name(mod_name: str) -> str:
    clean = (mod_name or "").strip()
    if (
        not clean
        or clean in (".", "..")
        or "/" in clean
        or "\\" in clean
        or "\x00" in clean
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean)
    ):
        raise ValueError(f"Unsafe or empty mod directory name: {mod_name!r}")
    return clean


def _mods_root(storage_root: str) -> str:
    _, data_root = storage_paths(storage_root)
    return _assert_writable_remote(f"{data_root}/mods")


def _parse_ftp_list_entries(lines: list[str]) -> list[tuple[str, bool]]:
    entries: list[tuple[str, bool]] = []
    for line in lines:
        cols = line.split(None, 8)
        if len(cols) < 9:
            continue
        name = cols[8].strip()
        if name in (".", "..") or not name:
            continue
        is_dir = line.lstrip().startswith("d")
        entries.append((name, is_dir))
    return entries


def list_remote_mods(
    host: str,
    port: int = 2121,
    *,
    storage_root: str = "/data",
    ftp_factory: Callable[[], Any] | None = None,
) -> list[dict[str, Any]]:
    """List installed mod entries inside ``<data_root>/mods/`` over passive FTP."""
    mods_root = _mods_root(storage_root)
    results: list[dict[str, Any]] = []
    with PortFullFtpDeployer(host=host.strip(), port=port, ftp_factory=ftp_factory) as deployer:
        ftp = deployer._require_ftp()
        try:
            if hasattr(ftp, "mlsd"):
                try:
                    for name, facts in ftp.mlsd(mods_root):
                        if name in (".", "..") or not name:
                            continue
                        ftype = str(facts.get("type", "")).lower()
                        if ftype in ("cdir", "pdir"):
                            continue
                        results.append(
                            {
                                "name": name,
                                "remote_path": _assert_writable_remote(f"{mods_root}/{name}"),
                                "is_dir": ftype == "dir",
                            }
                        )
                    return sorted(results, key=lambda item: item["name"].lower())
                except ftplib.error_perm:
                    pass
            lines: list[str] = []
            ftp.retrlines(f"LIST {mods_root}", lines.append)
            for name, is_dir in _parse_ftp_list_entries(lines):
                results.append(
                    {
                        "name": name,
                        "remote_path": _assert_writable_remote(f"{mods_root}/{name}"),
                        "is_dir": is_dir,
                    }
                )
        except ftplib.error_perm:
            return []
    return sorted(results, key=lambda item: item["name"].lower())


def upload_mod_folder(
    host: str,
    mod_dir: Path,
    mod_name: str | None = None,
    *,
    port: int = 2121,
    storage_root: str = "/data",
    progress_cb: Callable[[str], None] | None = None,
    ftp_factory: Callable[[], Any] | None = None,
) -> list[str]:
    """Upload a local staged mod directory into ``<data_root>/mods/<mod_name>/``."""
    src_root = Path(mod_dir).resolve()
    if not src_root.is_dir():
        raise FileNotFoundError(f"Mod folder does not exist: {src_root}")
    safe_name = _sanitize_mod_name(mod_name or src_root.name)
    mods_root = _mods_root(storage_root)
    remote_mod_root = _assert_writable_remote(f"{mods_root}/{safe_name}")

    def _log(msg: str) -> None:
        if progress_cb is not None:
            progress_cb(msg)

    extra_dirs, uploads = _collect_tree_uploads(src_root, remote_mod_root)
    if not uploads:
        raise ValueError(f"No mod files found inside {src_root}")

    uploaded: list[str] = []
    with PortFullFtpDeployer(host=host.strip(), port=port, ftp_factory=ftp_factory) as deployer:
        for d in [mods_root, remote_mod_root, *extra_dirs]:
            deployer.mkdir_p(d)
            deployer.chmod_777(d)
        for local_file, remote_file in uploads:
            _log(f"upload mod file -> {remote_file}")
            uploaded.append(deployer.upload_file(local_file, remote_file, blocksize=512 * 1024))
    return uploaded


def _delete_ftp_tree(ftp: Any, target_dir: str, *, required_prefix: str) -> int:
    safe_dir = _assert_writable_remote(target_dir)
    if safe_dir != required_prefix and not safe_dir.startswith(required_prefix + "/"):
        raise ValueError(f"Refusing FTP delete outside mod directory {required_prefix!r}: {safe_dir!r}")
    removed = 0
    lines: list[str] = []
    try:
        ftp.retrlines(f"LIST {safe_dir}", lines.append)
    except ftplib.error_perm:
        return 0
    for name, is_dir in _parse_ftp_list_entries(lines):
        if "/" in name or "\\" in name or name in (".", ".."):
            continue
        child = _assert_writable_remote(f"{safe_dir}/{name}")
        if is_dir:
            removed += _delete_ftp_tree(ftp, child, required_prefix=required_prefix)
            try:
                ftp.rmd(child)
                removed += 1
            except ftplib.error_perm:
                pass
        else:
            ftp.delete(child)
            removed += 1
    return removed


def delete_remote_mod(
    host: str,
    mod_name: str,
    *,
    port: int = 2121,
    storage_root: str = "/data",
    ftp_factory: Callable[[], Any] | None = None,
) -> int:
    """Recursively remove ``<data_root>/mods/<mod_name>`` over passive FTP."""
    safe_name = _sanitize_mod_name(mod_name)
    mods_root = _mods_root(storage_root)
    target = _assert_writable_remote(f"{mods_root}/{safe_name}")
    removed = 0
    with PortFullFtpDeployer(host=host.strip(), port=port, ftp_factory=ftp_factory) as deployer:
        ftp = deployer._require_ftp()
        removed += _delete_ftp_tree(ftp, target, required_prefix=target)
        try:
            ftp.rmd(target)
            removed += 1
        except ftplib.error_perm:
            try:
                ftp.delete(target)
                removed += 1
            except ftplib.error_perm:
                pass
    return removed
