# ps5-switch-recomp-template — Bilingual ES/EN CLI for PS5PortBuilder.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Parameterized ES/EN command-line interface (check, layout, build, artwork, and safe FTP deploy)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from builder import (
    APP_NAME,
    APP_TITLE,
    DATA_SLUG,
    DEFAULT_FPS_CAP,
    DEFAULT_HUD_POS,
    DEFAULT_PS_PROMPTS_MOD,
    DEFAULT_RES,
    ENV_PREFIX,
    INI_NAME,
    PORT_SLUG,
    PROJECT_ROOT,
    RUNTIME_LIB_NAME,
    TITLE_ID,
    UPSTREAM_REPO_NAME,
    XLATE_BIN_NAME,
    __version__,
    env_get,
)
from builder.artwork import ArtworkOptions, generate_port_artwork
from builder.bc7_dds import generate_ps5_home_dds
from builder.ffpkg import build_ffpkg
from builder.ftp_deploy import (
    DATA_ROOT_MARKER_NAME,
    DEFAULT_PROMPTS_DIR,
    DEFAULT_SHADER_CACHE_DIR,
    DEFAULT_TITLE_DIR,
    SUPPORTED_STORAGE_ROOTS,
    default_prompts_dir,
    deploy_full_title,
    normalize_storage_root,
    prompts_dir_name_for_layout,
    storage_paths,
)
from builder.game_source import resolve_game_source
from builder.gamebanana import ensure_default_ps_prompts_mod

UPSTREAM_ROOT = PROJECT_ROOT.parent / UPSTREAM_REPO_NAME
SDK_DIR = PROJECT_ROOT / "third_party" / "ps5-sdk"
HEADERS_DIR = PROJECT_ROOT / "build" / "ps5-headers"
CAPS_PATH = PROJECT_ROOT / "docs" / "ps5_vk_caps.json"
RUNTIME_ARCHIVE = PROJECT_ROOT / "build" / RUNTIME_LIB_NAME
XLATE_BIN = PROJECT_ROOT / "build" / "xlate" / XLATE_BIN_NAME
VULKAN_EBOOT = PROJECT_ROOT / "out" / f"{TITLE_ID}-vulkan" / "eboot.bin"


def is_appimage_mode() -> bool:
    """Return True when running inside the packaged AppImage."""
    return bool(env_get("APPIMAGE_ROOT"))


def writable_work_root() -> Path:
    """Return a guaranteed writable workspace root (outside read-only SquashFS in AppImage mode)."""
    if is_appimage_mode():
        cwd = Path.cwd()
        if str(cwd).startswith("/tmp/.mount_") or not os.access(cwd, os.W_OK):
            return Path.home() / f"{APP_NAME}-out"
        if cwd == Path.home():
            appimage_bin = os.environ.get("APPIMAGE", "").strip()
            if appimage_bin:
                for parent in Path(appimage_bin).resolve().parents:
                    if (parent / "third_party" / "ps5-sdk").is_dir() and os.access(parent, os.W_OK):
                        return parent
            return Path.home() / f"{APP_NAME}-out"
        if cwd.name == "out" and os.access(cwd.parent, os.W_OK):
            return cwd.parent
        return cwd
    return PROJECT_ROOT


def default_title_dir() -> Path:
    """Return mutable default output bundle directory."""
    if is_appimage_mode():
        return writable_work_root() / "out" / f"{TITLE_ID}-vulkan"
    return DEFAULT_TITLE_DIR


def default_cli_prompts_dir(layout: str = "western") -> Path:
    """Return mutable default PlayStation prompt overlay directory."""
    if is_appimage_mode():
        return writable_work_root() / "build" / prompts_dir_name_for_layout(layout)
    return default_prompts_dir(layout)


def default_shaders_dir() -> Path:
    """Return mutable default PS5 shader cache directory."""
    if is_appimage_mode():
        return writable_work_root() / "build" / "shader-cache"
    return DEFAULT_SHADER_CACHE_DIR


def _is_valid_sdk(sdk_dir: Path) -> bool:
    return all(
        (sdk_dir / rel).is_file()
        for rel in (
            "kit/kit.json",
            "tools/bin/clang",
            "tools/bin/ld.lld",
            "tools/bin/ps5-native-tool",
        )
    )


def _is_valid_upstream(upstream_root: Path) -> bool:
    return (upstream_root / "runtime").is_dir() or (upstream_root / "src").is_dir()


def _appimage_search_roots() -> list[Path]:
    """Return candidate directories near cwd or the launching $APPIMAGE binary."""
    roots: list[Path] = []
    cwd = Path.cwd()
    for base in (cwd, cwd.parent, writable_work_root()):
        if base not in roots:
            roots.append(base)
    appimage_bin = os.environ.get("APPIMAGE", "").strip()
    if appimage_bin:
        for parent in Path(appimage_bin).resolve().parents:
            if parent not in roots:
                roots.append(parent)
            if len(roots) >= 10:
                break
    return roots


def resolve_sdk_dir() -> Path:
    """Resolve PS5 SDK directory via env var, bundled path, or AppImage ancestor dirs."""
    env_sdk = env_get("PS5_SDK_SRC")
    if env_sdk:
        return Path(env_sdk).expanduser()
    if SDK_DIR.exists():
        return SDK_DIR
    if is_appimage_mode():
        for root in _appimage_search_roots():
            cand = root / "third_party" / "ps5-sdk"
            if _is_valid_sdk(cand) or cand.exists():
                return cand
    return SDK_DIR


def resolve_upstream_root() -> Path:
    """Resolve upstream PC recomp repo via env var, sibling path, or AppImage ancestor dirs."""
    env_upstream = env_get("UPSTREAM_SRC")
    if env_upstream:
        return Path(env_upstream).expanduser()
    if UPSTREAM_ROOT.exists():
        return UPSTREAM_ROOT
    if is_appimage_mode():
        for root in _appimage_search_roots():
            for cand in (root / UPSTREAM_REPO_NAME, root.parent / UPSTREAM_REPO_NAME):
                if _is_valid_upstream(cand) or cand.exists():
                    return cand
    return UPSTREAM_ROOT


MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "check_header": f"{APP_NAME} v{__version__} ({TITLE_ID}) — Readiness Check",
        "sdk": "PS5 SDK (third_party/ps5-sdk)",
        "headers": "Isolated PS5 headers (build/ps5-headers)",
        "upstream": f"Upstream recomp repo ({UPSTREAM_REPO_NAME})",
        "caps": "Locked Vulkan caps (docs/ps5_vk_caps.json)",
        "runtime": f"Static PS5 runtime (build/{RUNTIME_LIB_NAME})",
        "xlate": f"Shader translator (build/xlate/{XLATE_BIN_NAME})",
        "eboot": f"Signed FSELF (out/{TITLE_ID}-vulkan/eboot.bin)",
        "dotnet": ".NET SDK (shader translator)",
        "pyqt6": "PyQt6 (desktop GUI)",
        "ready": "READY",
        "missing": "MISSING",
        "external": "EXTERNAL",
        "built": "BUILT",
        "not_built": "NOT BUILT",
        "available": "AVAILABLE",
        "layout_header": f"PS5 Target Layout ({TITLE_ID}):",
        "need_game_dir": f"ERROR: --game-dir (or {ENV_PREFIX}_GAME_DIR env var) is required for --build.",
        "need_sdk_env": (
            f"ERROR: Valid PS5 SDK not found at {{path}}. "
            f"Set {ENV_PREFIX}_PS5_SDK_SRC=/path/to/ps5-sdk before running --build."
        ),
        "need_upstream_env": (
            f"ERROR: Valid upstream {UPSTREAM_REPO_NAME} repo not found at {{path}}. "
            f"Set {ENV_PREFIX}_UPSTREAM_SRC=/path/to/{UPSTREAM_REPO_NAME} before running --build."
        ),
        "build_done": f"Build + artwork + {INI_NAME} completed:",
        "deploy_done": "Deploy summary",
        "no_action": "Specify --check, --show-layout, --build, or --deploy-ftp <IP>. Use --help for options.",
    },
    "es": {
        "check_header": f"{APP_NAME} v{__version__} ({TITLE_ID}) — Verificación de Entorno",
        "sdk": "SDK de PS5 (third_party/ps5-sdk)",
        "headers": "Cabeceras PS5 aisladas (build/ps5-headers)",
        "upstream": f"Repositorio upstream ({UPSTREAM_REPO_NAME})",
        "caps": "Capacidades Vulkan bloqueadas (docs/ps5_vk_caps.json)",
        "runtime": f"Runtime estático PS5 (build/{RUNTIME_LIB_NAME})",
        "xlate": f"Traductor de shaders (build/xlate/{XLATE_BIN_NAME})",
        "eboot": f"FSELF firmado (out/{TITLE_ID}-vulkan/eboot.bin)",
        "dotnet": ".NET SDK (traductor de shaders)",
        "pyqt6": "PyQt6 (interfaz gráfica)",
        "ready": "LISTO",
        "missing": "FALTANTE",
        "external": "EXTERNO",
        "built": "COMPILADO",
        "not_built": "NO COMPILADO",
        "available": "DISPONIBLE",
        "layout_header": f"Estructura de Rutas en PS5 ({TITLE_ID}):",
        "need_game_dir": f"ERROR: --game-dir (o {ENV_PREFIX}_GAME_DIR) es obligatorio para --build.",
        "need_sdk_env": (
            f"ERROR: No se encontró un SDK de PS5 válido en {{path}}. "
            f"Define {ENV_PREFIX}_PS5_SDK_SRC=/ruta/al/ps5-sdk antes de ejecutar --build."
        ),
        "need_upstream_env": (
            f"ERROR: No se encontró un repositorio {UPSTREAM_REPO_NAME} válido en {{path}}. "
            f"Define {ENV_PREFIX}_UPSTREAM_SRC=/ruta/al/{UPSTREAM_REPO_NAME} antes de ejecutar --build."
        ),
        "build_done": f"Compilación + arte + {INI_NAME} completados:",
        "deploy_done": "Resumen de despliegue",
        "no_action": "Indica --check, --show-layout, --build o --deploy-ftp <IP>. Usa --help para ver opciones.",
    },
}


def collect_readiness() -> dict[str, Any]:
    """Probe local PS5 toolchain, isolated headers, upstream repo, and built artifacts."""
    appimage_mode = is_appimage_mode()
    sdk_dir = resolve_sdk_dir()
    upstream_root = resolve_upstream_root()

    sdk_ok = _is_valid_sdk(sdk_dir)
    headers_bundled = HEADERS_DIR.exists()
    headers_ok = (HEADERS_DIR / "vma" / "vk_mem_alloc.h").is_file() and (HEADERS_DIR / "zstd.h").is_file()
    upstream_ok = _is_valid_upstream(upstream_root)

    caps_ok = CAPS_PATH.is_file()
    caps_summary = ""
    if caps_ok:
        try:
            caps = json.loads(CAPS_PATH.read_text(encoding="utf-8"))
            caps_summary = (
                f"{caps.get('gpu', 'RADV NAVI21')} | Vulkan {caps.get('vulkan_api', '?')} | "
                f"ext_mem_host={caps.get('ext_mem_host', {}).get('status', '?')}"
            )
        except (OSError, ValueError):
            caps_ok = False

    runtime_ok = RUNTIME_ARCHIVE.is_file()
    runtime_size = RUNTIME_ARCHIVE.stat().st_size if runtime_ok else 0

    xlate_ok = XLATE_BIN.is_file()
    xlate_size = XLATE_BIN.stat().st_size if xlate_ok else 0

    eboot_path = default_title_dir() / "eboot.bin"
    eboot_ok = eboot_path.is_file()
    eboot_size = eboot_path.stat().st_size if eboot_ok else 0

    dotnet_bin = shutil.which("dotnet")
    dotnet_version = ""
    if dotnet_bin:
        proc = subprocess.run([dotnet_bin, "--version"], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            dotnet_version = proc.stdout.strip()

    pyqt6_ok = importlib.util.find_spec("PyQt6") is not None

    return {
        "appimage_mode": appimage_mode,
        "sdk_dir": str(sdk_dir),
        "sdk_ok": sdk_ok,
        "headers_bundled": headers_bundled,
        "headers_ok": headers_ok,
        "upstream_root": str(upstream_root),
        "upstream_ok": upstream_ok,
        "caps_ok": caps_ok,
        "caps_summary": caps_summary,
        "runtime_ok": runtime_ok,
        "runtime_size": runtime_size,
        "xlate_ok": xlate_ok,
        "xlate_size": xlate_size,
        "eboot_path": str(eboot_path),
        "eboot_ok": eboot_ok,
        "eboot_size": eboot_size,
        "dotnet_ok": bool(dotnet_version),
        "dotnet_version": dotnet_version,
        "pyqt6_ok": pyqt6_ok,
    }


def format_check_report(info: dict[str, Any], lang: str = "en") -> tuple[str, int]:
    """Format bilingual readiness report and return ``(text, exit_code)``."""
    t = MESSAGES.get(lang, MESSAGES["en"])
    appimage_mode = bool(info.get("appimage_mode", False))
    lines = [t["check_header"], "=" * len(t["check_header"])]

    def _row(label: str, ok: bool, ok_txt: str, fail_txt: str, detail: str = "") -> None:
        tag = f"[{ok_txt}]" if ok else f"[{fail_txt}]"
        suffix = f" — {detail}" if detail else ""
        lines.append(f"  {tag:<14} {label}{suffix}")

    ext_fail_txt = t["external"] if appimage_mode else t["missing"]
    _row(t["sdk"], info["sdk_ok"], t["ready"], ext_fail_txt, info.get("sdk_dir", str(SDK_DIR)))
    _row(t["headers"], info["headers_ok"], t["ready"], t["missing"], str(HEADERS_DIR))
    _row(t["upstream"], info["upstream_ok"], t["ready"], ext_fail_txt, info.get("upstream_root", str(UPSTREAM_ROOT)))
    _row(t["caps"], info["caps_ok"], t["ready"], t["missing"], info["caps_summary"])
    _row(
        t["runtime"],
        info["runtime_ok"],
        t["built"],
        t["not_built"],
        f"{info['runtime_size']:,} B ({info['runtime_size'] / (1024 * 1024):.2f} MiB)"
        if info["runtime_ok"]
        else str(RUNTIME_ARCHIVE),
    )
    if appimage_mode or info.get("xlate_ok"):
        xlate_size = int(info.get("xlate_size", 0))
        _row(
            t["xlate"],
            bool(info.get("xlate_ok")),
            t["built"],
            t["not_built"],
            f"{xlate_size:,} B ({xlate_size / (1024 * 1024):.2f} MiB)"
            if info.get("xlate_ok")
            else str(XLATE_BIN),
        )
    _row(
        t["eboot"],
        info["eboot_ok"],
        t["built"],
        t["not_built"],
        f"{info['eboot_size']:,} B ({info['eboot_size'] / (1024 * 1024):.2f} MiB)"
        if info["eboot_ok"]
        else info.get("eboot_path", str(VULKAN_EBOOT)),
    )
    _row(t["dotnet"], info["dotnet_ok"], t["available"], t["missing"], info["dotnet_version"] or "dotnet")
    _row(t["pyqt6"], info["pyqt6_ok"], t["available"], t["missing"])

    if appimage_mode:
        headers_required = bool(info.get("headers_bundled", False))
        core_ok = bool(info["caps_ok"]) and (bool(info["headers_ok"]) if headers_required else True)
    else:
        core_ok = info["sdk_ok"] and info["headers_ok"] and info["upstream_ok"] and info["caps_ok"]
    return "\n".join(lines), (0 if core_ok else 1)


def format_layout(lang: str = "en", storage_root: str = "/data") -> str:
    """Render target PS5 installation tree under ``<storage>/homebrew/<TITLE_ID>/`` and ``<storage>/<DATA_SLUG>/``."""
    t = MESSAGES.get(lang, MESSAGES["en"])
    title_root, data_root = storage_paths(storage_root)
    return "\n".join(
        [
            t["layout_header"],
            f"{title_root}/",
            "├── eboot.bin",
            f"├── {DATA_ROOT_MARKER_NAME}",
            "├── sce_module/libc.prx",
            "├── sce_sys/icon0.png              (512x512)",
            "├── sce_sys/pic0.dds               (3840x2160 4K BC7_UNORM; pic0.png fallback)",
            "├── sce_sys/pic1.dds               (3840x2160 4K BC7_UNORM; pic1.png fallback)",
            "└── sce_sys/param.json             (uploaded strictly LAST)",
            "",
            f"{data_root}/",
            f"├── {INI_NAME}",
            "├── romfs-index.bin",
            "├── aoc-0/aoc-index.bin",
            "├── aoc-0/romfs.bin",
            "├── romfs-patches-ps/              (western layout: Cross Confirm)",
            "├── romfs-patches-ps-nintendo/     (nintendo layout: Circle Confirm)",
            "├── shader-cache/",
            "│   ├── shader-cache.pack",
            "│   ├── nvn2-origins.bin",
            f"│   └── {XLATE_BIN_NAME}.id",
            "├── mesa-cache/",
            "├── logs/",
            "├── saves/                         (PROTECTED: never overwritten/deleted)",
            "└── game/                          (staged ExeFS + packed merged romfs.bin)",
            "    ├── exefs/{main,sdk,rtld,main.npdm}",
            "    └── romfs/romfs.bin",
        ]
    )


def _run_logged(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log_cb=None,
) -> None:
    """Execute *cmd* streaming stdout/stderr live to *log_cb* (never buffering silently)."""
    tail: list[str] = []
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip("\r\n")
        if line:
            tail.append(line)
            if len(tail) > 15:
                tail.pop(0)
            if log_cb is not None:
                log_cb(line)
            else:
                print(line)
    rc = proc.wait()
    if rc != 0:
        detail = "\n".join(tail[-10:]) if tail else f"exit status {rc}"
        raise RuntimeError(f"{Path(cmd[1]).name if len(cmd) > 1 else cmd[0]} failed (rc={rc}):\n{detail}")


def _has_exefs(game_dir: Path) -> bool:
    if (game_dir / "exefs").is_dir():
        return True
    updates = game_dir / "updates"
    if updates.is_dir():
        return any((d / "exefs").is_dir() for d in updates.iterdir() if d.is_dir())
    return False


def _sync_tree_incremental(src: Path, dst: Path) -> int:
    """Stage *src* into *dst* using hardlinks when on the same FS, skipping size-matching files."""
    if not src.is_dir():
        return 0
    try:
        if src.resolve() == dst.resolve():
            return 0
    except OSError:
        pass
    staged = 0
    for root, _dirs, files in os.walk(src):
        rel = Path(root).relative_to(src)
        out_dir = dst / rel
        out_dir.mkdir(parents=True, exist_ok=True)
        for fname in files:
            src_f = Path(root) / fname
            dst_f = out_dir / fname
            src_size = src_f.stat().st_size
            if dst_f.is_file() and dst_f.stat().st_size == src_size:
                continue
            if dst_f.exists() or dst_f.is_symlink():
                dst_f.unlink()
            try:
                os.link(src_f, dst_f)
            except OSError:
                shutil.copy2(src_f, dst_f)
            staged += 1
    return staged


def run_build_pipeline(
    *,
    game_dir: Path,
    title_dir: Path,
    res: str = DEFAULT_RES,
    hz: int = DEFAULT_FPS_CAP,
    frame_gen: str = "off",
    fps_hud: bool = True,
    fps_hud_pos: str = DEFAULT_HUD_POS,
    storage_root: str = "/data",
    include_prompts: bool = True,
    prompts_layout: str = "western",
    prompts_dir: Path | None = None,
    include_shaders: bool = True,
    shaders_dir: Path | None = None,
    jobs: int | None = None,
    artwork_options: ArtworkOptions | None = None,
    keys_path: Path | None = None,
    build_ffpkg_out: Path | None = None,
    eboot_only: bool = False,
    log_cb=None,
) -> Path:
    """Build full PS5 FSELF, offline shader cache, INI config, 4K BC7 artwork, and PS prompts."""
    def _log(msg: str) -> None:
        if log_cb is not None:
            log_cb(msg)

    using_custom_title = title_dir.resolve() != default_title_dir().resolve()
    sub_cwd = (title_dir / ".work") if using_custom_title else writable_work_root()
    sub_cwd.mkdir(parents=True, exist_ok=True)
    resolved_prompts_dir = (
        prompts_dir
        if prompts_dir is not None
        else (
            (title_dir / prompts_dir_name_for_layout(prompts_layout))
            if using_custom_title
            else default_cli_prompts_dir(prompts_layout)
        )
    )
    resolved_shaders_dir = (
        shaders_dir
        if shaders_dir is not None
        else ((title_dir / "shader-cache") if using_custom_title else default_shaders_dir())
    )
    upstream_root = resolve_upstream_root()
    sdk_dir = resolve_sdk_dir()

    env = os.environ.copy()
    env[f"{ENV_PREFIX}_PS5_SDK_SRC"] = str(sdk_dir)
    env[f"{ENV_PREFIX}_UPSTREAM_SRC"] = str(upstream_root)
    env["PS5_SDK_SRC"] = str(sdk_dir)
    env["PS5_UPSTREAM_SRC"] = str(upstream_root)
    if using_custom_title:
        env[f"{ENV_PREFIX}_WORK_ROOT"] = str(sub_cwd)
        env["PORT_WORK_ROOT"] = str(sub_cwd)

    effective_game_dir = game_dir
    if game_dir.is_file() or not _has_exefs(game_dir):
        extract_work = (sub_cwd / "extracted-dumps") if using_custom_title else (title_dir.parent / "extracted-dumps")
        effective_game_dir = resolve_game_source(
            game_dir,
            work_dir=extract_work,
            upstream_root=upstream_root,
            keys_path=keys_path,
            log_cb=log_cb,
        )

    norm_storage = normalize_storage_root(storage_root)
    _, remote_data_root = storage_paths(norm_storage)
    exefs_dir = effective_game_dir / "exefs"
    romfs_dir = effective_game_dir / "romfs"
    if not exefs_dir.is_dir():
        exefs_dir = effective_game_dir
    if not romfs_dir.is_dir():
        romfs_dir = effective_game_dir

    work_root = title_dir / ".work"
    effective_include_shaders = bool(include_shaders) and not eboot_only
    effective_include_prompts = bool(include_prompts) and not eboot_only
    effective_ffpkg_out = None if eboot_only else build_ffpkg_out
    if effective_include_shaders and romfs_dir.is_dir():
        _log("Checking host shader prewarm backend (glslang / shaderc / glslangValidator)...")
        if str(PROJECT_ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
        import prepare_bayo2_shaders

        prepare_bayo2_shaders.compile_prewarm_tool(work_root / "shader-prewarm")

    build_script = PROJECT_ROOT / "scripts" / "build_bayo2_ps5.py"
    build_cmd = [
        sys.executable,
        str(build_script),
        "--game-dir",
        str(effective_game_dir),
        "--out-dir",
        str(title_dir),
        "--sdk-dir",
        str(sdk_dir),
        "--storage",
        norm_storage,
        "--skip-shaders",
    ]
    if jobs:
        build_cmd.extend(["--jobs", str(jobs)])
    _run_logged(build_cmd, cwd=sub_cwd, env=env, log_cb=log_cb)

    # Stage runtime ELF/NPDM payloads and open-source fallback font into title_dir
    work_root = title_dir / ".work"
    for elf_name in ("main.elf", "sdk.elf"):
        for cand in (
            work_root / "upstream_work" / "targets" / "exefs" / elf_name,
            work_root / elf_name,
            work_root / "upstream_work" / "runtime" / elf_name,
        ):
            if cand.is_file():
                dst = title_dir / elf_name
                if not dst.is_file() or dst.stat().st_size != cand.stat().st_size:
                    shutil.copy2(cand, dst)
                break
    npdm_src = exefs_dir / "main.npdm"
    if npdm_src.is_file():
        shutil.copy2(npdm_src, title_dir / "main.npdm")
    # Stage all 7 Switch shared font names expected by nnpl.c (types 0..6, including
    # nintendo_udsg-r_std_003.ttf and nintendo_ext_003.ttf) so nn::pl::RequestSharedFontLoad
    # never triggers report_and_exit(7) -> SIGSYS for any console language or font type.
    fonts_dir = title_dir / "sysdata" / "fonts"
    font_names = (
        "nintendo_udsg-r_std_003.ttf",
        "nintendo_udsg-r_org_zh-cn_003.ttf",
        "nintendo_udsg-r_ext_zh-cn_003.ttf",
        "nintendo_udjxh-db_zh-tw_003.ttf",
        "nintendo_udsg-r_ko_003.ttf",
        "nintendo_ext_003.ttf",
        "nintendo_ext2_003.ttf",
    )
    font_src: Path | None = None
    for font_cand in (
        PROJECT_ROOT / "builder" / "assets" / "DejaVuSans.ttf",
        Path("/usr/share/fonts/noto/NotoSans-Regular.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"),
        Path("/usr/share/fonts/TTF/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ):
        if font_cand.is_file():
            font_src = font_cand
            break
    if font_src is None:
        raise FileNotFoundError(
            "Missing fallback TrueType font for PS5 sysdata/fonts; "
            "expected bundled builder/assets/DejaVuSans.ttf."
        )
    fonts_dir.mkdir(parents=True, exist_ok=True)
    for fname in font_names:
        fdst = fonts_dir / fname
        if not fdst.is_file():
            shutil.copy2(font_src, fdst)

    xlate_id_hex: str | None = None
    if effective_include_shaders and romfs_dir.is_dir():
        # Stage intermediate loose spv/*.spv files inside .work/ (Rule 12b) and publish
        # only shader-cache.pack (and optional .id) into title_dir/shader-cache/.
        shader_stage_dir = work_root / "shader-cache-stage"
        _log(f"Preparing offline Bayonetta 2 SPIR-V shader cache in {shader_stage_dir}...")
        shader_cmd = [
            sys.executable,
            str(PROJECT_ROOT / "scripts" / "prepare_bayo2_shaders.py"),
            "--romfs",
            str(romfs_dir),
            "--exefs",
            str(exefs_dir),
            "--out",
            str(shader_stage_dir),
            "--build-dir",
            str(work_root / "shader-prewarm"),
        ]
        _run_logged(shader_cmd, cwd=sub_cwd, env=env, log_cb=log_cb)
        pack_src = shader_stage_dir / "shader-cache.pack"
        for target_dir in (title_dir / "shader-cache", resolved_shaders_dir):
            if pack_src.is_file():
                pack_dst = target_dir / "shader-cache.pack"
                if pack_src.resolve() != pack_dst.resolve():
                    pack_dst.parent.mkdir(parents=True, exist_ok=True)
                    if not pack_dst.is_file() or pack_dst.stat().st_size != pack_src.stat().st_size:
                        shutil.copy2(pack_src, pack_dst)
            id_src = shader_stage_dir / f"{XLATE_BIN_NAME}.id"
            if id_src.is_file():
                id_dst = target_dir / id_src.name
                if id_src.resolve() != id_dst.resolve():
                    id_dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(id_src, id_dst)

    (title_dir / DATA_ROOT_MARKER_NAME).write_text(f"{remote_data_root}\n", encoding="utf-8", newline="\n")

    for id_cand in (
        resolved_shaders_dir / f"{XLATE_BIN_NAME}.id",
        XLATE_BIN.with_suffix(".id"),
        sub_cwd / "build" / "xlate" / f"{XLATE_BIN_NAME}.id",
    ):
        if id_cand.is_file():
            raw_id = id_cand.read_text(encoding="ascii", errors="ignore").strip().lower()
            if len(raw_id) == 64:
                xlate_id_hex = raw_id
                break

    ini_out = title_dir / INI_NAME
    ini_cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "gen_ps5_ini.py"),
        "--res",
        res,
        "--hz",
        str(hz),
        "--frame-gen",
        frame_gen,
        "--fps-hud" if (fps_hud and fps_hud_pos != "off") else "--no-fps-hud",
        "--fps-hud-pos",
        fps_hud_pos,
        "--storage",
        norm_storage,
        "--packed-romfs",
        "--out",
        str(ini_out),
    ]
    if xlate_id_hex:
        ini_cmd.extend(["--xlate-id", xlate_id_hex])
    _run_logged(ini_cmd, cwd=sub_cwd, env=env, log_cb=log_cb)

    generate_port_artwork(title_dir / "sce_sys", options=artwork_options)
    generate_ps5_home_dds(title_dir / "sce_sys", options=artwork_options)

    if effective_include_prompts and DEFAULT_PS_PROMPTS_MOD is not None:
        ensure_default_ps_prompts_mod(
            title_dir / "mods",
            spec=DEFAULT_PS_PROMPTS_MOD,
            progress_cb=lambda _pct, msg: _log(msg),
        )

    # Rule 12b: Full Loose-Files builds (pack_ffpkg=False, eboot_only=False) must stage a
    # complete self-contained PS5 payload including game/exefs and game/romfs.
    if not eboot_only and effective_ffpkg_out is None:
        staged_exefs_n = _sync_tree_incremental(exefs_dir, title_dir / "game" / "exefs")
        staged_romfs_n = _sync_tree_incremental(romfs_dir, title_dir / "game" / "romfs")
        _log(
            f"[stage] Complete loose-files game payload ready in {title_dir / 'game'} "
            f"(exefs +{staged_exefs_n}, romfs +{staged_romfs_n})"
        )

    eboot_path = title_dir / "eboot.bin"
    if effective_ffpkg_out is not None:
        build_ffpkg(
            title_dir,
            game_dir=effective_game_dir,
            shader_cache_dir=(title_dir / "shader-cache") if effective_include_shaders else None,
            out_ffpkg=effective_ffpkg_out,
            progress_cb=log_cb,
        )
    return eboot_path


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m builder.cli",
        description=f"{APP_NAME} — Bilingual ES/EN CLI for {APP_TITLE} ({TITLE_ID}).",
    )
    parser.add_argument("--lang", choices=("en", "es"), default="en", help="UI language (en|es).")
    parser.add_argument("--check", action="store_true", help="Verify SDK, headers, upstream, caps, and artifacts.")
    parser.add_argument("--show-layout", action="store_true", help=f"Print <storage>/homebrew/{TITLE_ID}/ and <storage>/{DATA_SLUG}/ tree.")
    parser.add_argument("--build", action="store_true", help=f"Run full PS5 Vulkan build, {INI_NAME}, and artwork.")
    parser.add_argument("--deploy-ftp", metavar="IP", default=None, help="Deploy bundle to PS5 IP over passive FTP.")
    parser.add_argument("--port", type=int, default=2121, help="PS5 ftpsrv port (default: 2121).")
    parser.add_argument("--dry-run", action="store_true", help="Plan FTP deploy without opening any connection.")
    parser.add_argument("--force", action="store_true", help="Re-upload files even if remote SIZE matches.")
    parser.add_argument("--include-shaders", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--include-game", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--include-prompts", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--prompts-layout", choices=("western", "nintendo"), default="western")
    parser.add_argument("--game-dir", type=Path, default=None, help="Game dump folder or container/archive file.")
    parser.add_argument("--game-file", type=Path, default=None, help="Alias for --game-dir when passing a file.")
    parser.add_argument("--keys", type=Path, default=None, help="Optional prod.keys path (for encrypted .xci/.nsp).")
    parser.add_argument("--title-dir", type=Path, default=None, help=f"Staged {TITLE_ID} output directory.")
    parser.add_argument("--prompts-dir", type=Path, default=None, help="PlayStation prompt overlay directory.")
    parser.add_argument("--shaders-dir", type=Path, default=None, help="Prepared PS5 shader cache directory.")
    parser.add_argument("--res", choices=("1920x1080", "2560x1440", "3840x2160"), default=DEFAULT_RES)
    parser.add_argument("--hz", type=int, choices=(30, 60, 120), default=DEFAULT_FPS_CAP)
    parser.add_argument("--frame-gen", choices=("off", "fsr3"), default="off")
    parser.add_argument("--fps-hud", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument(
        "--fps-hud-pos",
        choices=("top_right", "top_center", "top_left", "bottom_left", "bottom_right", "off"),
        default=DEFAULT_HUD_POS,
    )
    parser.add_argument("--storage", choices=SUPPORTED_STORAGE_ROOTS, default="/data")
    parser.add_argument("--jobs", type=int, default=None, help="Parallel compile jobs for --build.")
    parser.add_argument(
        "--eboot-only",
        action="store_true",
        help="Fast Update: compile and sign eboot.bin (+ INI & artwork) only, skipping RomFS/shaders/.ffpkg.",
    )
    parser.add_argument("--cover-image", type=Path, default=None, help="Optional user-supplied cover image.")
    parser.add_argument("--logo-image", type=Path, default=None, help="Optional user-supplied transparent logo image.")
    parser.add_argument("--generate-artwork", action="store_true", help="Generate/update sce_sys artwork without rebuilding eboot.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    t = MESSAGES[args.lang]

    title_dir = args.title_dir if args.title_dir is not None else default_title_dir()
    using_custom_title = title_dir.resolve() != default_title_dir().resolve()
    prompts_dir = (
        args.prompts_dir
        if args.prompts_dir is not None
        else ((title_dir / prompts_dir_name_for_layout(args.prompts_layout)) if using_custom_title else default_cli_prompts_dir(args.prompts_layout))
    )
    shaders_dir = (
        args.shaders_dir
        if args.shaders_dir is not None
        else ((title_dir / "shader-cache") if using_custom_title else default_shaders_dir())
    )

    artwork_opts: ArtworkOptions | None = None
    if args.cover_image is not None or args.logo_image is not None:
        artwork_opts = ArtworkOptions(cover_image=args.cover_image, logo_image=args.logo_image)

    ran_action = False
    if args.generate_artwork:
        ran_action = True
        written = generate_port_artwork(title_dir / "sce_sys", options=artwork_opts)
        dds_written = generate_ps5_home_dds(title_dir / "sce_sys", options=artwork_opts)
        all_names = sorted(list(written.keys()) + list(dds_written.keys()))
        print(f"Artwork written to {title_dir / 'sce_sys'}: {', '.join(all_names)}")

    if args.check:
        ran_action = True
        report, rc = format_check_report(collect_readiness(), lang=args.lang)
        print(report)
        if rc != 0 and not (args.show_layout or args.build or args.deploy_ftp is not None):
            return rc

    if args.show_layout:
        ran_action = True
        print(format_layout(lang=args.lang, storage_root=args.storage))

    if args.build:
        ran_action = True
        env_game = env_get("GAME_DIR")
        game_dir = args.game_file or args.game_dir or (Path(env_game) if env_game else None)
        if game_dir is None:
            print(t["need_game_dir"], file=sys.stderr)
            return 2
        if is_appimage_mode():
            missing_env = False
            sdk_dir = resolve_sdk_dir()
            upstream_root = resolve_upstream_root()
            if not _is_valid_sdk(sdk_dir):
                print(t["need_sdk_env"].format(path=sdk_dir), file=sys.stderr)
                missing_env = True
            if not _is_valid_upstream(upstream_root):
                print(t["need_upstream_env"].format(path=upstream_root), file=sys.stderr)
                missing_env = True
            if missing_env:
                return 2
        eboot = run_build_pipeline(
            game_dir=game_dir,
            title_dir=title_dir,
            res=args.res,
            hz=args.hz,
            frame_gen=args.frame_gen,
            fps_hud=args.fps_hud,
            fps_hud_pos=args.fps_hud_pos,
            storage_root=args.storage,
            include_prompts=args.include_prompts,
            prompts_layout=args.prompts_layout,
            prompts_dir=prompts_dir,
            include_shaders=args.include_shaders,
            shaders_dir=shaders_dir,
            jobs=args.jobs,
            artwork_options=artwork_opts,
            keys_path=args.keys,
            eboot_only=args.eboot_only,
            log_cb=print,
        )
        print(f"{t['build_done']} {eboot}")

    if args.deploy_ftp is not None or args.dry_run:
        ran_action = True
        result = deploy_full_title(
            host=args.deploy_ftp or "",
            port=args.port,
            title_dir=title_dir,
            storage_root=args.storage,
            prompts_dir=prompts_dir,
            prompts_layout=args.prompts_layout,
            shader_cache_dir=shaders_dir,
            include_shaders=args.include_shaders,
            include_prompts=args.include_prompts,
            include_game=args.include_game,
            force=args.force,
            dry_run=args.dry_run,
            progress_cb=print,
        )
        print(
            f"{t['deploy_done']}: dry_run={result.dry_run}, "
            f"uploaded={len(result.uploaded)}, skipped={len(result.skipped)}"
        )

    if not ran_action:
        print(t["no_action"], file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
