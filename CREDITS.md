# Credits, Third-Party Licenses & Legal Notice

---

## License

`bayo2-ps5-recomp` is distributed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)** — see [LICENSE](LICENSE) and [NOTICE](NOTICE). Vendored upstream notices from [`K0NL/B2recomp`](https://github.com/K0NL/B2recomp) are preserved verbatim under `third_party/upstream/LICENSE` and `third_party/upstream/NOTICE.md`. This project grants **no rights** to any copyrighted game data, executable code, artwork, or trademarks belonging to Nintendo, PlatinumGames, SEGA, Sony Interactive Entertainment, or third-party studios.

---

## Upstream & Engineering Credits

- **[`Cloudiny`](https://github.com/Cloudiny/bayo2-ps5-recomp)** — PlayStation 5 native platform layer (`ps5/`), `B2SPACK1` offline shader prewarm pipeline, Sapphire Blue & Moonlit Silver Control Deck / 5-pos FPS HUD, 4-page Desktop Builder (`PS5Bayo2Builder`), and Linux AppImage / Windows WSL2 packaging.
- **[`K0NL/B2recomp`](https://github.com/K0NL/B2recomp)** — Static AArch64-to-C recompiler, Horizon OS / NVN HLE runtime, and Maxwell shader translation (`third_party/upstream/`, `GPL-3.0-or-later`, building on `ssbu-recomp` and `suyu` per `third_party/upstream/NOTICE.md`).
- **[`ps5-payload-dev/sdk`](https://github.com/ps5-payload-dev/sdk)** & **PS5 Homebrew Community (`ps5-kit`, `ftpsrv`, `shadowmount`)** — Open-source PS5 payload SDK, `x86_64-sie-ps5` toolchain, passive FTP deploy, and ShadowMountPlus `.ffpkg` mounting.
- **[`PS5_Mesa`](https://gitlab.freedesktop.org/mesa/mesa)** (Mesa RADV & NAK for PS5) — Open-source AMD RDNA 2 (`NAVI21`) Vulkan driver (`libvulkan_radeon.ps5.a`, `MIT`).
- **[`UFS2Tool`](https://github.com/PS5Dev)** — BSD-2-Clause `.NET` UFS2 `.ffpkg` image creator (`tools/ufs2tool/`).
- **[glslang](https://github.com/KhronosGroup/glslang), [SPIRV-Tools](https://github.com/KhronosGroup/SPIRV-Tools), [FFmpeg](https://ffmpeg.org/), [libvpx](https://chromium.googlesource.com/webm/libvpx), [zstd](https://github.com/facebook/zstd)** — Offline GLSL-to-SPIR-V shader compilation & validation, VP9 video decoding, and Zstandard decompression (`BSD-3-Clause` / `Apache-2.0` / `LGPL`).
- **[PyQt6](https://riverbankcomputing.com/software/pyqt/), [Pillow](https://python-pillow.org/), [LIEF](https://lief.re/)** — Cross-platform Desktop GUI, 4K `BC7_UNORM` DDS cover encoder, and Windows launcher packaging (`GPL-3.0` / `MIT-CMU` / `Apache-2.0`).

---

## Trademark & Non-Affiliation Disclaimer

`bayo2-ps5-recomp` is an independent, non-commercial engineering project and is **not affiliated with, authorized by, or endorsed by Nintendo, PlatinumGames, SEGA, or Sony Interactive Entertainment**. No copyrighted game assets, ROM dumps, encryption keys, or third-party artwork are included.
