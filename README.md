# Bayonetta 2 PS5 Recomp (`bayo2-ps5-recomp`)

[![License: GPL-3.0-or-later](https://img.shields.io/badge/License-GPL--3.0--or--later-blue.svg)](LICENSE)
[![Upstream: K0NL/B2recomp](https://img.shields.io/badge/Upstream-K0NL%2FB2recomp-2585ff.svg)](https://github.com/K0NL/B2recomp)
[![Target: PlayStation 5 (RADV NAVI21)](https://img.shields.io/badge/Target-PS5%20Fat%2FSlim%2FPro%20(RADV%20NAVI21)-00439C.svg)](docs/ps5_vk_caps.json)
[![Title ID: PPSA99205](https://img.shields.io/badge/PS5%20Title%20ID-PPSA99205-5cc8ff.svg)](port_config.json)
[![Cloudiny PS5 Recomp Hub](https://img.shields.io/badge/More%20PS5%20Ports-cloudiny.github.io-f5c542.svg)](https://cloudiny.github.io)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-optional-FFDD00?logo=buy-me-a-coffee&logoColor=black)](https://buymeacoffee.com/Cloudiny)

Native PlayStation 5 (Fat / Slim / Pro) static recompilation port and cross-platform Desktop Builder (**Linux `.AppImage` & Windows 10/11 via [`PS5RecompHub`](https://github.com/Cloudiny/ps5-recomp-windows)**) for **Bayonetta 2 (Nintendo Switch v1.2 / `v131072`)**, built on [`K0NL/B2recomp`](https://github.com/K0NL/B2recomp).

> **Legal Notice:** This repository contains **zero** copyrighted game files, NSO binaries, RomFS archives, encryption keys (`prod.keys` / `title.keys`), pre-compiled shaders, `eboot.bin`, or copyrighted artwork. You must supply your own legally obtained, **decrypted** Bayonetta 2 v1.2 (`exefs/` + `romfs/`) dump.

---

## Release v0.1.0 Highlights

- **100% Self-Contained Pipeline:** Fresh clones bundle `third_party/upstream/` (`K0NL/B2recomp`), offline Maxwell-to-GLSL-to-SPIR-V shader prewarm (`scripts/prepare_bayo2_shaders.py`, `B2SPACK1` `shader-cache.pack`), `tools/ufs2tool/`, `tools/nxshader/`, `tools/nup/`, and procedural 4K `BC7_UNORM` artwork generation. Only the open-source `ps5-kit-v1` SDK (`ps5-kit-v1.tar.zst`) is shipped separately in the `ps5-kit-v1` release.
- **Native 1440p–4K @ 60 FPS (No FrameGen Needed):**
  - **`1440p` (`2560x1440`) Standard (Default)**, **`1080p` (`1920x1080`) Minimum**, and **`4K` (`3840x2160`)**, selectable live in the in-game Sapphire & Moonlit Gold PS5 Control Deck (`Touchpad + Options`) with cutscene-safe native pause and audio mute.
  - **26,299 Offline Prewarmed SPIR-V Shaders:** Auto-expands `int_dep` skinned vertex variants and cross-BNSH `force_out` combinations for zero shader-compile stalls across Prologue, Chapter 1 Noatun, and beyond.
  - **Configurable 6-Position + OFF FPS HUD (`L3 + R3`):** Defaults to **Top-Right** (`top_right`), switchable live to Top-Left, Top-Center, Top-Right, Bottom-Left, Bottom-Right, or OFF (`bayo2.ini` `fps_hud` / `fps_hud_pos`).
  - **1 GiB Flexible Memory & Non-Mutating Build:** Lifts and compiles `third_party/upstream/` cleanly inside `<work_root>` without modifying vendored upstream sources (`scripts/build_bayo2_ps5.py`).
- **4-Page Sapphire & Moonlit Gold Builder (`△ / □ / ○ / ✕`):**
  - `△` **Build & Shaders:** Decrypted-only dump selector, resolution/FPS/HUD presets, offline `B2SPACK1` SPIR-V shader pack (`shader-cache.pack`), and all-in-one ShadowMountPlus `.ffpkg` packer (dynamic UFS2 `-i` inodes).
  - `□` **PS5 Layout & Art:** Custom cover/logo 4K `BC7_UNORM` DDS generator (`pic0.dds` / `pic1.dds` + `icon0.png`) and live `/app0` / `/data` folder tree preview.
  - `○` **Mods (GameBanana ID 6745 + Local RomFS):** Browse & install GameBanana mods directly (including auto-staged Timo654 DualShock 4 button prompts) or stage local RomFS mod packs.
  - `✕` **Deploy to PS5:** Passive FTP upload across `/mnt/ext1`, `/data`, `/mnt/ext0`, and `/mnt/usb0` with strict save protection locking `user/save*`, `users.txt`, and `saves/`.

---

## Disk Space Requirements

| Component | Location | Approximate Size |
|---|---|---|
| Decrypted Bayonetta 2 v1.2 dump (`exefs/` + `romfs/`) | Host PC (user-supplied) | ~13–14 GB |
| Recompiled C sources + PS5 objects (`<work_root>`) | Host PC (temporary build work dir) | ~6–10 GB |
| Loose PS5 title output (`out/PPSA99205/`) | Host PC | ~14 GB |
| Optional all-in-one UFS2 `PPSA99205.ffpkg` | Host PC (if ShadowMountPlus `.ffpkg` enabled) | ~14 GB |
| Installed game + `shader-cache.pack` + saves | PS5 (`/mnt/ext1`, `/mnt/ext0`, `/mnt/usb0`, or `/data`) | ~15 GB |

---

## Install & Configure the PS5 Homebrew SDK (`ps5-kit-v1`)

Only the open-source **PS5 Homebrew SDK (`ps5-kit-v1`)** is external — no proprietary Sony SDK is required or supported.

### 1. Install Linux Host Dependencies

- **Arch Linux / CachyOS / SteamOS / EndeavourOS:**
  ```bash
  sudo pacman -S --needed base-devel git python python-pip ninja zstd opus tar squashfs-tools curl vulkan-headers spirv-tools dotnet-sdk 7zip
  ```
- **Ubuntu 24.04+ / Debian / Linux Mint:**
  ```bash
  sudo apt update
  sudo apt install -y build-essential clang lld git python3 python3-venv python3-pip ninja-build zstd libzstd-dev libopus-dev tar squashfs-tools curl libvulkan-dev spirv-tools p7zip-full libxcb-cursor0 libegl1 libxkbcommon-x11-0
  # Install .NET 10 SDK (via apt if available or official dotnet-install.sh --channel 10.0)
  ```
- **Fedora:**
  ```bash
  sudo dnf install -y @development-tools clang lld git python3 python3-pip ninja-build zstd libzstd-dev opus-devel tar squashfs-tools curl vulkan-headers spirv-tools p7zip-plugins dotnet-sdk-10.0
  ```

### 2. Download & Extract `ps5-kit-v1` (Preserve Archive Layout)

Download `ps5-kit-v1.tar.zst` and its `.sha256` sidecar from the **`bayo2-ps5-recomp` `ps5-kit-v1` release** and extract directly into `~/ps5-kit` without stripping top-level directories:

```bash
mkdir -p ~/ps5-kit
curl -L -o ps5-kit-v1.tar.zst "https://github.com/Cloudiny/bayo2-ps5-recomp/releases/download/ps5-kit-v1/ps5-kit-v1.tar.zst"
curl -L -o ps5-kit-v1.tar.zst.sha256 "https://github.com/Cloudiny/bayo2-ps5-recomp/releases/download/ps5-kit-v1/ps5-kit-v1.tar.zst.sha256"
sha256sum -c ps5-kit-v1.tar.zst.sha256
tar --zstd -xf ps5-kit-v1.tar.zst -C ~/ps5-kit
export BAYO2_PS5_SDK_SRC=~/ps5-kit
```

Or run the automatic downloader:

```bash
python3 scripts/setup_ps5_sdk.py --download
```

---

## Quickstart (From a Clean Clone)

### 1. Clone, Create Python Virtual Environment & Build the Linux AppImage

Make sure `ps5-kit-v1` is extracted to `~/ps5-kit` first (step 2 above — verify `~/ps5-kit/kit/kit.json` and `~/ps5-kit/tools/bin/clang` exist):

```bash
git clone https://github.com/Cloudiny/bayo2-ps5-recomp.git
cd bayo2-ps5-recomp

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Build the Linux AppImage (out/PS5Bayo2Builder-v0.1.0-linux-x64.AppImage)
.venv/bin/python scripts/make_appimage.py

# Launch PS5Bayo2Builder (auto-detects ~/ps5-kit, or override via BAYO2_PS5_SDK_SRC)
BAYO2_PS5_SDK_SRC=~/ps5-kit ./out/PS5Bayo2Builder-v0.1.0-linux-x64.AppImage
```

> **Note:** On Arch/CachyOS/Ubuntu, `scripts/make_appimage.py` requires `appimagetool` on `PATH` (or `~/.local/bin/appimagetool`). You can also launch the GUI directly without packaging via `.venv/bin/python -m builder.gui`.

### 2. Optional: CLI Preflight & PS5 Static Build

```bash
.venv/bin/python scripts/bayo2_preflight_audit.py /path/to/bayo2_v1.2_decrypted
.venv/bin/python scripts/build_bayo2_ps5.py --game-dir /path/to/bayo2_v1.2_decrypted --storage /mnt/ext1 --ffpkg
```

### 3. Desktop Builder (Linux `.AppImage` & Windows 10/11 via `PS5RecompHub`)

This port ships **one lightweight Linux `.AppImage`** (`~3.8 MB`) that powers **both Linux and Windows 10/11** with 100% feature parity:

- **Windows 10 / 11 (Recommended Universal Hub):** Use the single shared offline hub **[`Cloudiny/ps5-recomp-windows`](https://github.com/Cloudiny/ps5-recomp-windows)** (`PS5RecompHub`). Enable WSL2 once (`wsl --install --no-distribution` in elevated PowerShell), extract `PS5RecompHub-v0.1.0-windows-x64.zip` once (bundles one shared isolated `PS5RecompHub-v2` WSL2 distro + verified `ps5-kit-v1` + embedded Python/PyQt6), select **`PPSA99205` — Bayonetta 2**, and click **Launch →**. It automatically downloads and SHA-256-verifies this repository's `.AppImage` and opens the native PS5 Builder GUI.
- **Linux (`x86_64`):** Download `PS5Bayo2Builder-v0.1.0-linux-x64.AppImage` directly from [Releases](https://github.com/Cloudiny/bayo2-ps5-recomp/releases) (or launch it from [`PS5RecompHub`](https://github.com/Cloudiny/ps5-recomp-windows/releases) for Linux).
- **ES:** En **Windows 10/11** ya no se distribuye un ZIP pesado por juego: usa el hub universal **[`Cloudiny/ps5-recomp-windows`](https://github.com/Cloudiny/ps5-recomp-windows)** (`PS5RecompHub`), selecciona **`PPSA99205` — Bayonetta 2** y presiona **Launch →** (descarga y verifica automáticamente el `.AppImage` de este repo). En **Linux**, ejecuta el `.AppImage` directamente o desde el mismo hub.

*(Per-game Windows builder ZIPs are deprecated in favor of the single shared [`Cloudiny/ps5-recomp-windows`](https://github.com/Cloudiny/ps5-recomp-windows) hub so every update to this `.AppImage` works on both Linux and Windows 10/11 automatically without duplicating WSL2/SDK bundles.)*

---

## Licensing & Attribution

- PS5 platform layer, Sapphire Control Deck, Desktop Builder, and packaging scripts are licensed under **GPL-3.0-or-later** ([LICENSE](LICENSE)) with **GPLv3 Section 7(b) Author Attribution** ([NOTICE](NOTICE)): the brief PS5 startup boot toast, in-game Control Deck credit (`GITHUB.COM/CLOUDINY`), and Builder repo attribution are designated as *Appropriate Legal Notices* and must be preserved in redistributed or modified builds.
- Vendored upstream components from [`K0NL/B2recomp`](https://github.com/K0NL/B2recomp) preserve their original **GPL-3.0-or-later** notices under `third_party/upstream/LICENSE` and `third_party/upstream/NOTICE.md`; see [CREDITS.md](CREDITS.md) for full third-party attribution.

---

## Support (Optional)

All ports and builders are 100% free and open-source. If you find this work helpful and would like to support ongoing PS5 recompilation development, you can optionally [Buy Me a Coffee](https://buymeacoffee.com/Cloudiny).
