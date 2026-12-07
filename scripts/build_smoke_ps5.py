#!/usr/bin/env python3
# ps5-switch-recomp-template — Build and sign Phase 0 PS5 RADV hardware smoke FSELF.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build and sign the Phase 0 PS5 RADV smoke FSELF (out/<TITLE_ID>/eboot.bin)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder import (  # noqa: E402
    APP_NAME,
    APP_TITLE,
    DATA_SLUG,
    ENV_PREFIX,
    FLEXIBLE_MEMORY_BYTES,
    INI_NAME,
    PORT_SLUG,
    TITLE_ID,
    env_get,
)

SDK_ROOT = Path(env_get("PS5_SDK_SRC") or str(PROJECT_ROOT / "third_party" / "ps5-sdk")).expanduser().resolve()
BUILD_DIR = PROJECT_ROOT / "build" / "smoke"
OUT_DIR = PROJECT_ROOT / "out" / TITLE_ID


def run_cmd(cmd: list[str], what: str) -> subprocess.CompletedProcess[str]:
    print(f"[build] {what}: {' '.join(cmd[:6])}{' ...' if len(cmd) > 6 else ''}")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(f"ERROR during {what} (rc={res.returncode}):", file=sys.stderr)
        if res.stdout:
            print(res.stdout[-2000:], file=sys.stderr)
        if res.stderr:
            print(res.stderr[-2000:], file=sys.stderr)
        raise SystemExit(res.returncode)
    return res


def write_rsp(path: Path, args: list[str]) -> str:
    lines = []
    for arg in args:
        escaped = arg.replace("\\", "/").replace('"', '\\"')
        lines.append(f'"{escaped}"\n')
    path.write_text("".join(lines), encoding="utf-8")
    return f"@{path}"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def write_port_placeholder_icon(path: Path, width: int = 512, height: int = 512) -> None:
    """Write a clean 512x512 RGB PNG (obsidian navy & PlayStation cyan bands) without external artwork."""
    navy_border = bytes((10, 16, 30))
    slate_bg = bytes((18, 28, 48))
    ps_blue = bytes((0, 92, 198))
    ps_cyan = bytes((56, 189, 248))

    rows: list[bytes] = []
    border = max(8, width // 32)
    for y in range(height):
        if y < border or y >= height - border:
            color = navy_border
        elif (height * 3) // 10 <= y < (height * 4) // 10:
            color = ps_blue
        elif (height * 4) // 10 <= y < (height * 6) // 10:
            color = ps_cyan
        elif (height * 6) // 10 <= y < (height * 7) // 10:
            color = ps_blue
        else:
            color = slate_bg

        inner_width = max(0, width - 2 * border)
        row_pixels = (navy_border * border) + (color * inner_width) + (navy_border * border)
        rows.append(b"\x00" + row_pixels[: width * 3])

    raw_data = b"".join(rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw_data, level=6))
        + _png_chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes)


def stage_vulkan_headers(include_dir: Path) -> Path:
    """Stage isolated Vulkan headers under *include_dir* without exposing host /usr/include."""
    sys_vulkan = Path("/usr/include/vulkan")
    if not (sys_vulkan / "vulkan.h").is_file():
        raise FileNotFoundError(
            f"Missing Vulkan header: {sys_vulkan / 'vulkan.h'}. "
            "Install system Vulkan headers before building."
        )

    include_dir.mkdir(parents=True, exist_ok=True)
    links: list[tuple[str, Path]] = [("vulkan", sys_vulkan)]
    sys_vk_video = Path("/usr/include/vk_video")
    if sys_vk_video.is_dir():
        links.append(("vk_video", sys_vk_video))

    for name, target in links:
        dst = include_dir / name
        if dst.is_symlink():
            if dst.readlink() == target:
                continue
            dst.unlink()
        elif dst.exists():
            if dst.is_dir():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        dst.symlink_to(target)

    return include_dir


def port_c_defines() -> list[str]:
    """Return preprocessor -D flags binding C sources to port_config.json."""
    def _c_str(val: str) -> str:
        esc = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{esc}"'

    return [
        f"-DPORT_SLUG={_c_str(PORT_SLUG)}",
        f"-DPORT_TITLE={_c_str(APP_TITLE)}",
        f"-DPORT_TITLE_ID={_c_str(TITLE_ID)}",
        f"-DPORT_DATA_SLUG={_c_str(DATA_SLUG)}",
        f"-DPORT_INI_NAME={_c_str(INI_NAME)}",
        f"-DPORT_ENV_PREFIX={_c_str(ENV_PREFIX)}",
    ]


def build_smoke() -> Path:
    kit = SDK_ROOT / "kit"
    tools = SDK_ROOT / "tools" / "bin"
    kit_json_path = kit / "kit.json"
    if not kit_json_path.is_file():
        raise FileNotFoundError(
            f"PS5 SDK not found at {kit}. Run scripts/setup_ps5_sdk.py first."
        )

    info = json.loads(kit_json_path.read_text(encoding="utf-8"))
    place = lambda s: s.replace("{kit}", str(kit))

    clang = str(tools / "clang")
    lld = str(tools / "ld.lld")
    nm = str(tools / "llvm-nm")
    native_tool = str(tools / "ps5-native-tool")

    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    include_dir = stage_vulkan_headers(BUILD_DIR / "include")

    c_sources = [
        PROJECT_ROOT / "smoke" / "ps5_smoke.c",
        PROJECT_ROOT / "ps5" / "port_mem_ps5.c",
        PROJECT_ROOT / "ps5" / "port_display_ps5.c",
        PROJECT_ROOT / "ps5" / "port_input_ps5.c",
        PROJECT_ROOT / "ps5" / "port_audio_ps5.c",
    ]
    base_cflags = (
        [place(f) for f in info["target_flags"]]
        + port_c_defines()
        + [
            "-march=znver2",
            "-ffp-contract=off",
            "-O2",
            "-ffunction-sections",
            "-fdata-sections",
            "-Wall",
            "-Wextra",
            "-Werror",
            f"-I{PROJECT_ROOT / 'ps5'}",
            "-isystem",
            str(include_dir),
        ]
    )

    objs: list[str] = []
    for src in c_sources:
        obj = BUILD_DIR / f"{src.stem}.o"
        run_cmd([clang, *base_cflags, "-c", str(src), "-o", str(obj)], f"compile {src.name}")
        objs.append(str(obj))

    lk = info["link"]
    sdk_lib = kit / "sdk" / "target" / "lib"
    stubs = [str(kit / "lib" / "stubs" / n) for n in ("libSceAgc.so", "libSceAgcDriver.so")]
    elf = BUILD_DIR / "llvm-pie.elf"
    link_map = BUILD_DIR / "smoke.map"
    linker_script = PROJECT_ROOT / "ps5" / "ps5-port.ld"

    link_args = (
        [
            "-m",
            "elf_x86_64",
            "-pie",
            "--eh-frame-hdr",
            "-z",
            "max-page-size=0x4000",
            "-mllvm",
            "-emulated-tls",
            "-T",
            str(linker_script),
            "-L",
            str(kit / "link" / "native"),
        ]
        + [place(a) for a in lk["flags"]]
        + [
            "--version-script",
            str(kit / "link" / "native" / "app-symbols.map"),
            "--exclude-libs=ALL",
            "--gc-sections",
            "-e",
            "_start",
            f"-Map={link_map}",
            "-o",
            str(elf),
            str(kit / "obj" / "app_crt.o"),
            *objs,
        ]
        + stubs
        + [place(a) for a in lk["inputs"]]
        + ["--as-needed"]
        + sorted(str(sdk_lib / f) for f in os.listdir(sdk_lib) if f.endswith(".so"))
        + ["--hash-style=gnu"]
    )

    rsp_path = BUILD_DIR / "link.rsp"
    run_cmd([lld, write_rsp(rsp_path, link_args)], "link llvm-pie.elf")

    exported = set((kit / "link" / "exported.txt").read_text(encoding="utf-8").split())

    def undefined(kinds: tuple[str, ...]) -> list[str]:
        out = run_cmd([nm, "-D", "--undefined-only", str(elf)], "inspect dynamic imports").stdout
        syms: set[str] = set()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in kinds:
                syms.add(parts[1].split("@")[0])
        return sorted(syms)

    weak_unexported = [s for s in undefined(("w", "v")) if s not in exported]
    if weak_unexported:
        link_args_weak = link_args + [f"--defsym={s}=0" for s in weak_unexported]
        run_cmd([lld, write_rsp(rsp_path, link_args_weak)], "re-link resolving weak symbols")

    unresolved = [s for s in undefined(("U",)) if s not in exported]
    if unresolved:
        print(
            "ERROR: unresolved imports not in PS5 exported.txt:\n  "
            + "\n  ".join(unresolved[:30]),
            file=sys.stderr,
        )
        raise SystemExit(1)

    eboot_elf = BUILD_DIR / "eboot.elf.new"
    eboot_bin = OUT_DIR / "eboot.bin"
    run_cmd(
        [
            native_tool,
            "link",
            "--in",
            str(elf),
            "--out",
            str(eboot_elf),
            "--stub-dir",
            str(sdk_lib),
            "--stub",
            str(kit / "lib" / "stubs" / "libSceAgc.so"),
            "--stub",
            str(kit / "lib" / "stubs" / "libSceAgcDriver.so"),
            "--module-sdk",
            "0x02000009",
            "--companion-sdk",
            "0x08050001",
            "--file-name",
            "eboot.elf",
        ],
        "ps5-native-tool link",
    )
    run_cmd(
        [
            native_tool,
            "self",
            "--sign",
            "--in",
            str(eboot_elf),
            "--out",
            str(eboot_bin),
            "--magic",
            "0x1D3D154F",
        ],
        "ps5-native-tool self --sign",
    )
    inspect = run_cmd(
        [native_tool, "self", "--inspect", "--file", str(eboot_bin)],
        "ps5-native-tool self --inspect",
    )
    inspect_text = (inspect.stdout + "\n" + inspect.stderr).strip()
    print(inspect_text)
    if not re.search(r"\bvalid\b", inspect_text, re.IGNORECASE) or re.search(
        r"\binvalid\b", inspect_text, re.IGNORECASE
    ):
        raise RuntimeError(f"Signed FSELF failed inspection:\n{inspect_text}")

    sce_mod_out = OUT_DIR / "sce_module"
    sce_sys_out = OUT_DIR / "sce_sys"
    sce_mod_out.mkdir(parents=True, exist_ok=True)
    sce_sys_out.mkdir(parents=True, exist_ok=True)

    shutil.copy2(kit / "title" / "sce_module" / "libc.prx", sce_mod_out / "libc.prx")

    concept_digits = "".join(ch for ch in TITLE_ID if ch.isdigit()) or "99299"
    clean_tag = re.sub(r"[^A-Z0-9]", "", PORT_SLUG.upper())[:12].ljust(4, "X")
    param = json.loads((kit / "title" / "sce_sys" / "param.json").read_text(encoding="utf-8-sig"))
    param["titleId"] = TITLE_ID
    param["conceptId"] = concept_digits[-5:]
    param["contentId"] = f"UP9000-{TITLE_ID}_00-PS5{clean_tag}0000001"[:36]
    param["attribute3"] = 0x140040
    param.setdefault("kernel", {})["flexibleMemorySize"] = FLEXIBLE_MEMORY_BYTES
    param["localizedParameters"] = {
        "defaultLanguage": "en-US",
        "en-US": {"titleName": f"{APP_TITLE} PS5 (Phase 0 Smoke)"},
        "es-MX": {"titleName": f"{APP_TITLE} PS5 (Prueba Fase 0)"},
    }
    (sce_sys_out / "param.json").write_text(json.dumps(param, indent=2) + "\n", encoding="utf-8")

    write_port_placeholder_icon(sce_sys_out / "icon0.png", width=512, height=512)

    size_mb = eboot_bin.stat().st_size / (1024 * 1024)
    print(f"[ok] Built signed PS5 FSELF ({APP_NAME}): {eboot_bin} ({size_mb:.2f} MiB)")
    return eboot_bin


def main() -> int:
    parser = argparse.ArgumentParser(description=f"Build Phase 0 PS5 RADV smoke FSELF ({TITLE_ID})")
    parser.parse_args()
    build_smoke()
    return 0


if __name__ == "__main__":
    sys.exit(main())
