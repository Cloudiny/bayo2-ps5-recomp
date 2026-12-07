# Windows Desktop Builder & Offline WSL2 Release Guide

This guide explains how to build and run a self-contained portable Windows x64 Desktop Builder (`<APP_NAME>-v<VER>-windows-x64.zip` + `.sha256`) generated from `ps5-switch-recomp-template`.

---

## Included Offline Components

A complete Windows release ZIP contains everything required to compile `eboot.bin`, pre-translate offline SPIR-V shaders, generate 4K BC7 artwork, and pack ShadowMountPlus `.ffpkg` images without cloning any external repositories:

- `<APP_NAME>.exe` — Portable CPython 3.14 + PyQt6 + Pillow desktop launcher branded with `builder/assets/builder-icon.png`.
- `runtime/` — Embedded CPython 3.14 + PyQt6 + Pillow runtime wheels.
- `project/` — Complete port source tree, `tools/ufs2tool/` (BSD-2-Clause `.ffpkg` creator), and any bundled shader translator.
- `project/wsl-rootfs.tar` (+ `.sha256` & `wsl-rootfs-packages.txt`) — Private isolated Ubuntu 24.04 WSL2 filesystem pre-provisioned with compilers, `.NET 10`, `spirv-tools`, Zstandard, and Khronos `Vulkan-Headers v1.4.321`.
- `project/ps5-kit-v1.tar.zst` (+ `.sha256`) — Open-source PS5 Homebrew SDK (`SHA-256: 57f1c2a98b915eae28435387452bb91979a6b14847ffc9cc42a94903a4596081`).

---

## Rebuilding the Offline WSL2 Image & Windows ZIP

1. Prepare the isolated Ubuntu 24.04 WSL2 rootfs via Docker (Linux/WSL2) or native Windows factory (`--work` on NTFS):
   ```bash
   python3 scripts/prepare_private_wsl_image.py --docker --out out
   ```
   - Produces `out/wsl-rootfs.tar`, `out/wsl-rootfs.tar.sha256`, and `out/wsl-rootfs-packages.txt`.
   - Strips Docker artifacts (`/.dockerenv`, `/etc/hosts`, `/etc/hostname`, `/etc/resolv.conf`) and never touches personal WSL distros.

2. Package the complete offline Windows x64 ZIP (works on Linux or Windows with `lief==0.17.6` + `Pillow`):
   ```bash
   python3 scripts/make_windows_builder.py \
     --rootfs out/wsl-rootfs.tar \
     --rootfs-sha256 out/wsl-rootfs.tar.sha256 \
     --package-manifest out/wsl-rootfs-packages.txt \
     --sdk-archive out/ps5-kit-v1.tar.zst \
     --out out/<APP_NAME>-v<VER>-windows-x64.zip
   ```

---

## Windows 10 / 11 First-Time User Setup

1. Enable **WSL2** if not already enabled (`wsl --install --no-distribution` in an elevated PowerShell window, then reboot if requested).
2. Extract **all files** from `<APP_NAME>-v<VER>-windows-x64.zip` into a short writable local folder (e.g., `C:\<APP_NAME>\`).
3. Double-click `<APP_NAME>.exe`. On first build, the builder automatically imports its private `<APP_NAME>-v2` WSL2 distro under `%LOCALAPPDATA%\<APP_NAME>\wsl\` without altering any existing WSL distros.

---

## Redistribution & Release Checklist

- Verify `ps5-kit-v1.tar.zst` matches SHA-256 `57f1c2a98b915eae28435387452bb91979a6b14847ffc9cc42a94903a4596081`.
- Preserve `RUNTIME-NOTICES.txt`, `distlib-LICENSE.txt`, `LICENSE`, and `CREDITS.md`.
- Never bundle copyrighted game dumps, `prod.keys`, `eboot.bin`, or generated `.spv`/`.ffpkg` artifacts.
