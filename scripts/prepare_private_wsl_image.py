#!/usr/bin/env python3
# ps5-switch-recomp-template — Parameterized private WSL2 Ubuntu 24.04 factory image builder.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Developer-only: build a clean private WSL2 image for an offline Windows release.

Never exports, modifies, or unregisters any personal WSL distribution.
Run on x64 Windows with Python 3.13+ and working WSL2; internet is needed here only.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from builder import APP_NAME, PORT_SLUG  # noqa: E402

FACTORY = f"{APP_NAME}-Factory-v1"
DOCKER_BASE_IMAGE = "ubuntu:24.04"
WSL_USER = re.sub(r"[^a-z0-9_-]", "", PORT_SLUG.lower()) or "ps5builder"
BASE = "https://cdimages.ubuntu.com/ubuntu-wsl/noble/daily-live/current/"
BASE_FILE = "noble-wsl-amd64.wsl"
ROOTFS = "wsl-rootfs.tar"
FACTORY_MARKER = f"{WSL_USER}-builder-factory-v1"
IMAGE_MARKER = f"{WSL_USER}-builder-image-v2"
DOCKER_STRIP_PATHS: frozenset[str] = frozenset(
    {".dockerenv", "etc/hosts", "etc/resolv.conf", "etc/hostname"}
)


def build_factory_setup(user: str = WSL_USER) -> str:
    return f"""set -eu
export DEBIAN_FRONTEND=noninteractive
export LC_ALL=C.UTF-8
printf '%s\\n' '{user}-builder-factory-v1' > /etc/{user}-builder-factory
apt-get update
apt-get install -y --no-install-recommends build-essential python3 python3-pil python3-pip python3-pytest python3-pyqt6 libvulkan-dev libx11-dev glslang-tools spirv-tools zstd libzstd-dev dotnet-runtime-10.0 ca-certificates curl git file pkg-config unzip
wheel=backports_zstd-1.8.0-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl
curl -fL --retry 3 "https://files.pythonhosted.org/packages/3f/08/a9d59fb9e20215ede0c8ea4d729373dc0592aee45776cdd86c92c3c6242c/$wheel" -o "/tmp/$wheel"
printf '%s  %s\\n' f9e9aa28a44db1897fb637f037175566f3b75890d4bae6cae7ba34f1df1e0804 "/tmp/$wheel" | sha256sum -c -
python3 -m pip install --break-system-packages --no-deps --no-index "/tmp/$wheel"
rm -f "/tmp/$wheel"
if ! id '{user}' >/dev/null 2>&1; then useradd -m -s /bin/bash '{user}'; fi
printf '[boot]\\nsystemd=false\\n[automount]\\nenabled=true\\n[user]\\ndefault={user}\\n' > /etc/wsl.conf
printf '%s\\n' '{user}-builder-image-v2' > /etc/{user}-builder-image
for tool in gcc g++ tar zstd glslangValidator spirv-val spirv-opt dotnet; do command -v "$tool"; done
vk_version=v1.4.321
vk_commit=2cd90f9d20df57eac214c148f3aed885372ddcfe
vk_checkout=$(mktemp -d /tmp/ps5-vulkan.XXXXXX)
git clone --depth 1 --branch "$vk_version" https://github.com/KhronosGroup/Vulkan-Headers.git "$vk_checkout"
[ "$(git -C "$vk_checkout" rev-parse HEAD)" = "$vk_commit" ]
mkdir -p /usr/local/include
cp -a "$vk_checkout/include/vulkan" /usr/local/include/
cp -a "$vk_checkout/include/vk_video" /usr/local/include/
vk_docs=/usr/local/share/doc/ps5-vulkan-headers
mkdir -p "$vk_docs"
for item in LICENSE.md LICENSE LICENSE.txt LICENSES; do
    if [ -e "$vk_checkout/$item" ]; then cp -a "$vk_checkout/$item" "$vk_docs/"; fi
done
printf '%s\\n%s\\n' "$vk_version" "$vk_commit" > "$vk_docs/VERSION"
rm -rf "$vk_checkout"
cc -Werror -fsyntax-only -x c -I/usr/local/include - <<'VULKAN_TEST'
#define VK_USE_PLATFORM_XLIB_KHR 1
#include <vulkan/vulkan.h>
int main(void) {{
    VkPhysicalDeviceLineRasterizationFeaturesKHR line = {{
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_LINE_RASTERIZATION_FEATURES_KHR
    }};
    VkPhysicalDeviceIndexTypeUint8FeaturesKHR index = {{
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_INDEX_TYPE_UINT8_FEATURES_KHR
    }};
    const char *ext = VK_KHR_LINE_RASTERIZATION_EXTENSION_NAME;
    (void)line; (void)index; (void)ext;
    return 0;
}}
VULKAN_TEST
python3 -c 'from PIL import Image; from backports import zstd; print("Python Pillow and Zstandard OK")'
dotnet --list-runtimes | grep '^Microsoft.NETCore.App 10\\.'
glslangValidator --version
apt-get clean
rm -rf /var/lib/apt/lists/*
"""


def decode(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace").replace("\x00", "").strip()
    if raw and raw.count(b"\x00") > len(raw) / 5:
        enc = "utf-16-le" if raw[1::2].count(0) >= raw[::2].count(0) else "utf-16-be"
        return raw.decode(enc, errors="replace").replace("\x00", "").strip()
    return raw.decode("utf-8", errors="replace").strip()


def sha(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def cmd(*args: object, capture: bool = False, data: bytes | None = None) -> str | None:
    str_args = list(map(str, args))
    print(">", subprocess.list2cmdline(str_args), flush=True)
    p = subprocess.run(
        str_args,
        input=data,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )
    if p.returncode:
        if capture:
            print(decode(p.stdout), decode(p.stderr), sep="\n")
        raise RuntimeError(f"Command failed (exit {p.returncode}): {str_args[0]} {str_args[1]}")
    return decode(p.stdout) if capture else None


def download(url: str, dest: Path, expected: str) -> None:
    if dest.exists() and sha(dest) == expected:
        return
    temp = dest.with_suffix(dest.suffix + ".partial")
    print("Downloading", url, flush=True)
    with urllib.request.urlopen(url, timeout=120) as r, temp.open("wb") as f:
        shutil.copyfileobj(r, f, 1024 * 1024)
    if sha(temp) != expected:
        raise RuntimeError("Ubuntu image checksum mismatch; do not import.")
    temp.replace(dest)


def _strip_docker_export(raw_tar: Path, clean_tar: Path) -> None:
    """Copy Docker export tar while stripping container-specific files cleanly."""
    clean_tar.parent.mkdir(parents=True, exist_ok=True)
    tmp_tar = clean_tar.with_suffix(".tar.tmp")
    with tarfile.open(raw_tar, "r:") as src, tarfile.open(tmp_tar, "w:") as dst:
        for member in src.getmembers():
            norm = member.name.lstrip("/")
            while norm.startswith("./"):
                norm = norm[2:]
            if norm in DOCKER_STRIP_PATHS:
                continue
            member.name = norm
            if member.isreg():
                extracted = src.extractfile(member)
                dst.addfile(member, extracted)
            else:
                dst.addfile(member)
    tmp_tar.replace(clean_tar)


def build_via_docker(*, out_dir: Path, work_dir: Path | None = None) -> tuple[Path, Path, Path]:
    """Provision an isolated Ubuntu 24.04 rootfs via Docker container export (Linux/WSL2)."""
    if not shutil.which("docker"):
        raise RuntimeError("docker CLI not found on PATH.")
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=f"{WSL_USER}_wsl_work_") as td:
        wdir = (work_dir or Path(td)).resolve()
        wdir.mkdir(parents=True, exist_ok=True)
        cname = f"{WSL_USER}_wsl_factory_{os.getpid()}"
        raw_tar = wdir / "docker-raw-export.tar"
        clean_tar = out_dir / ROOTFS
        sum_path = out_dir / f"{ROOTFS}.sha256"
        manifest_path = out_dir / "wsl-rootfs-packages.txt"

        try:
            subprocess.run(
                ["docker", "run", "-d", "--name", cname, DOCKER_BASE_IMAGE, "sleep", "infinity"],
                check=True,
            )
            setup_script = wdir / "provision.sh"
            setup_body = build_factory_setup(WSL_USER) + (
                "\ndpkg-query -W -f='${Package}\\t${Version}\\n' | sort > /tmp/wsl-rootfs-packages.txt\n"
                f"truncate -s 0 /etc/machine-id\n"
                f"rm -f /etc/hostname /etc/hosts /etc/resolv.conf /root/.bash_history /home/{WSL_USER}/.bash_history\n"
            )
            setup_script.write_text(setup_body, encoding="utf-8", newline="\n")
            subprocess.run(["docker", "cp", str(setup_script), f"{cname}:/tmp/provision.sh"], check=True)
            subprocess.run(["docker", "exec", cname, "bash", "/tmp/provision.sh"], check=True)
            subprocess.run(["docker", "cp", f"{cname}:/tmp/wsl-rootfs-packages.txt", str(manifest_path)], check=True)
            subprocess.run(["docker", "exec", cname, "rm", "-f", "/tmp/provision.sh", "/tmp/wsl-rootfs-packages.txt"], check=True)

            with raw_tar.open("wb") as fp:
                subprocess.run(["docker", "export", cname], stdout=fp, check=True)

            _strip_docker_export(raw_tar, clean_tar)
            raw_tar.unlink(missing_ok=True)
            digest = sha(clean_tar)
            sum_path.write_text(f"{digest}  {clean_tar.name}\n", encoding="ascii")
            return clean_tar, sum_path, manifest_path
        finally:
            subprocess.run(["docker", "rm", "-f", cname], capture_output=True, text=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, type=Path, help="Output directory for rootfs and checksum.")
    ap.add_argument("--work", required=False, type=Path, default=None, help="New local work folder for VHD / staging.")
    ap.add_argument(
        "--docker",
        action="store_true",
        default=(os.name != "nt"),
        help="Build via isolated ubuntu:24.04 Docker export (default on Linux).",
    )
    ap.add_argument(
        "--resume-factory",
        action="store_true",
        help="Resume only a factory previously created by this script and bearing its marker.",
    )
    args = ap.parse_args(argv)
    if args.docker:
        build_via_docker(out_dir=args.out, work_dir=args.work)
        return 0
    if args.work is None:
        ap.error("--work is required for native Windows WSL factory mode")
    if os.name != "nt" or platform.machine().lower() not in ("amd64", "x86_64"):
        raise RuntimeError("This developer tool requires x64 Windows (or pass --docker on Linux).")

    project = args.out.resolve()
    work = args.work.resolve()
    project.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    cmd("wsl.exe", "--status")
    listing = cmd("wsl.exe", "--list", "--quiet", capture=True) or ""
    names = {x.strip().casefold() for x in listing.splitlines()}
    image = project / ROOTFS
    checksum = project / (ROOTFS + ".sha256")
    if image.exists() and checksum.exists() and sha(image) == checksum.read_text(encoding="ascii").split()[0]:
        print("Existing exported image verified.")
        return 0
    if image.exists() or checksum.exists():
        raise RuntimeError("Partial or mismatched exported image exists. Inspect it before retrying.")

    marker_file = f"/etc/{WSL_USER}-builder-factory"
    if FACTORY.casefold() in names:
        if not args.resume_factory:
            raise RuntimeError(
                f"{FACTORY} already exists. Use --resume-factory only if you created it with this script."
            )
        marker = cmd("wsl.exe", "-d", FACTORY, "-u", "root", "--cd", "/", "--exec", "/bin/cat", marker_file, capture=True)
        if marker != FACTORY_MARKER:
            raise RuntimeError("Factory marker mismatch; refusing to modify it.")
    else:
        with urllib.request.urlopen(BASE + "SHA256SUMS", timeout=60) as r:
            sums = r.read().decode("ascii")
        expected = None
        for line in sums.splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[1].lstrip("*") == BASE_FILE:
                expected = fields[0].lower()
                break
        if not expected or not re.fullmatch("[a-f0-9]{64}", expected):
            raise RuntimeError("Cannot find official image SHA-256.")
        source = work / "noble-wsl-amd64.tar.gz"
        download(BASE + BASE_FILE, source, expected)
        (work / "ubuntu-image.sha256").write_text(expected + "\n", encoding="ascii")
        dest = work / "factory-vhd"
        if dest.exists() and any(dest.iterdir()):
            raise RuntimeError(f"Factory directory not empty: {dest}")
        dest.mkdir(exist_ok=True)
        cmd("wsl.exe", "--import", FACTORY, dest, source, "--version", "2")
        cmd("wsl.exe", "-d", FACTORY, "-u", "root", "--cd", "/", "--exec", "/bin/sh", "-c",
            f"printf '%s\\n' '{FACTORY_MARKER}' > '{marker_file}'")

    cmd("wsl.exe", "-d", FACTORY, "-u", "root", "--cd", "/", "--exec", "/bin/bash", "-s",
        data=build_factory_setup(WSL_USER).encode("utf-8"))
    cmd("wsl.exe", "-d", FACTORY, "-u", WSL_USER, "--cd", "/", "--exec", "/usr/bin/python3", "-c",
        'from PIL import Image; from backports import zstd; print("Unprivileged Python OK")')
    packages = (cmd("wsl.exe", "-d", FACTORY, "-u", "root", "--cd", "/", "--exec", "dpkg-query", "-W", capture=True) or "")
    packages += "\n# Additional non-APT dependency: Khronos Vulkan-Headers v1.4.321"
    packages += "\n# Commit: 2cd90f9d20df57eac214c148f3aed885372ddcfe"
    (work / "factory-packages.txt").write_text(packages + "\n", encoding="utf-8")
    cmd("wsl.exe", "-d", FACTORY, "-u", "root", "--cd", "/", "--exec", "/bin/sh", "-c",
        f"truncate -s 0 /etc/machine-id; rm -f /etc/hostname /etc/hosts /etc/resolv.conf; rm -f /root/.bash_history /home/{WSL_USER}/.bash_history")
    cmd("wsl.exe", "--terminate", FACTORY)
    temp = work / "wsl-rootfs-export.tar"
    if temp.exists():
        raise RuntimeError(f"Previous export exists: {temp}; inspect it before retrying.")
    cmd("wsl.exe", "--export", FACTORY, temp)
    digest = sha(temp)
    shutil.copy2(temp, image)
    checksum.write_text(digest + "\n", encoding="ascii")
    shutil.copy2(work / "factory-packages.txt", project / "wsl-rootfs-packages.txt")
    print("\nSUCCESS: prepared private image.\nImage:", image, "\nSHA256:", digest, "\nFactory left registered:", FACTORY)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        print("ERROR:", e, file=sys.stderr)
        raise SystemExit(1)
