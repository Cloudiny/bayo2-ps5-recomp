# `ps5-switch-recomp-template`

[![License: GPL-3.0-or-later](https://img.shields.io/badge/License-GPL--3.0--or--later-blue.svg)](LICENSE)
[![Target: PlayStation 5 (RADV NAVI21)](https://img.shields.io/badge/Target-PS5%20Fat%2FSlim%2FPro%20(RADV%20NAVI21)-00439C.svg)](docs/ps5_vk_caps.json)

> **ES:** Esqueleto universal, **100% autocontenido (Linux)** y parametrizable por `port_config.json` para portear juegos de **Nintendo Switch 1 y Switch 2 → PlayStation 5 (Fat / Slim / Pro)**. Consolida todas las lecciones probadas en hardware real de **TOTK (`totk-ps5-recomp`)**, **OOT (`oot-ps5-recomp`)**, **DK Bananza (`dkb-ps5-recomp`)** y **Orbitals (`orbitals-ps5-recomp`)** — incluyendo FSR 3.1 FrameGen 2x sobre FIFO, salida `119.88 Hz`, multi-almacenamiento (`/data`, `/mnt/ext1`, `/mnt/ext0`, `/mnt/usb0`), herramientas Python puras sin dependencias externas ni fallo AppImage `PYTHONSAFEPATH=1`, y cero archivos temporales en `$HOME`.  
> **EN:** Universal, **100% self-contained (Linux)**, `port_config.json`-driven starter template for **Nintendo Switch 1 & Switch 2 → PlayStation 5 (Fat / Slim / Pro)** static recompilation ports. Consolidates every real-console engineering breakthrough from **TOTK**, **OOT**, **DK Bananza**, and **Orbitals** — including 2x FSR 3.1 FrameGen over FIFO, `119.88 Hz` HDMI output, multi-storage support (`/data`, `/mnt/ext1`, `/mnt/ext0`, `/mnt/usb0`), bundled pure-Python tools immune to AppImage `PYTHONSAFEPATH=1`, and zero `$HOME` clutter.

---

## Contenido del Esqueleto / Template Contents

| Ruta / Path | Descripción (ES) | Description (EN) |
|---|---|---|
| [port_config.json](port_config.json) | Identidad parametrizada del port (`slug`, `title`, `title_id`, `data_slug`, `env_prefix`, `flexible_memory_bytes`, `scenario`) | Parameterized port metadata (`slug`, `title`, `title_id`, `data_slug`, `env_prefix`, `flexible_memory_bytes`, `scenario`) |
| [docs/GOLDEN_RULE.es.md](docs/GOLDEN_RULE.es.md) · [docs/GOLDEN_RULE.md](docs/GOLDEN_RULE.md) | Regla de Oro bilingüe completa (TOTK + OOT + DKB + Orbitals + AppImage) | Complete bilingual Golden Rule playbook (TOTK + OOT + DKB + Orbitals + AppImage) |
| [docs/PS5_SDK_SETUP.md](docs/PS5_SDK_SETUP.md) | Guía de descarga automática, extracción y compilación abierta del `ps5-sdk` (`ps5-kit`) | Automatic download, extraction, and open-source build guide for `ps5-sdk` (`ps5-kit`) |
| [docs/ps5_vk_caps.json](docs/ps5_vk_caps.json) | Capacidades Vulkan reales verificadas en PS5 (`RADV NAVI21`, `UMA_ZERO_COPY_OK`, `16 KiB` align) | Hardware-verified PS5 Vulkan caps (`RADV NAVI21`, `UMA_ZERO_COPY_OK`, `16 KiB` alignment) |
| `ps5/` | Capa nativa PS5 genérica (`port_*.c`, `port_*.h`, `ps5-port.ld`): DMEM zeroing en VA privada, `SHADOW=0`, `port_ps5_data_root()` multi-disco, DualSense, AudioOut `240↔256`, VP9, `VK_KHR_display` 60/120 Hz, `port_fg_bridge` FSR 3.1 + watchdog + salida limpia `LoadExec("exit")` | Parameterized PS5 native layer (`port_*.c`, `port_*.h`, `ps5-port.ld`): private-VA DMEM zeroing, `SHADOW=0`, multi-drive `port_ps5_data_root()`, DualSense, `240↔256` AudioOut, VP9, `VK_KHR_display` 60/120 Hz, `port_fg_bridge` FSR 3.1 + watchdog + clean `LoadExec("exit")` |
| `builder/` | GUI PyQt6 Obsidian & Gold + CLI (`cli.py`, `gui.py`), extractor autocontenido `.nup`/`.nx`/`.xci`/`.nsp`/`.zip` (`game_source.py`, `romfs_index.py`, `nx_unpack.py`, `nup_unpack.py`), generador 4K `DX10 BC7_UNORM` auto-fit (`artwork.py`, `bc7_dds.py`), despliegue FTP atómico/save-safe + detector de unidades PS5 (`ftp_deploy.py`) | Obsidian & Gold PyQt6 GUI + CLI, self-contained `.nup`/`.nx`/`.xci`/`.nsp`/`.zip` extractor, auto-fit 4K `DX10 BC7_UNORM` cover encoder, atomic save-safe FTP deployer + PS5 drive detector |
| [scripts/init_new_port.py](scripts/init_new_port.py) | Clona e inicializa un repositorio nuevo listo para compilar con su `slug`, `TITLE_ID` y escenario | Clones & customizes a brand-new ready-to-build repo with its own `slug`, `TITLE_ID`, and scenario |
| [scripts/preflight_audit.py](scripts/preflight_audit.py) | Auditoría de viabilidad (`.nup`/`.nx`/`.xci`/`.nsp`/carpeta → escenario A/B/C, NVN1/NVN2, UE4/UE5, NSO0 `.text` vs `FMEM`) | Viability preflight auditor (`.nup`/`.nx`/`.xci`/`.nsp`/folder → Scenario A/B/C, NVN1/NVN2, UE4/UE5, NSO0 `.text` vs `FMEM`) |
| `scripts/` (`build_port_ps5.py`, `build_runtime_ps5.py`, `build_smoke_ps5.py`, `make_appimage.py`, `prepare_ps5_shaders.py`, `shader_census.py`, `pack_shader_cache.py`, `ps_prompts.py`, `gen_ps5_ini.py`, `gen_vk_dispatch.py`, `ps5_test_harness.py`) | Pipeline completo Linux: lift, cross-compile `clang`/`ld.lld`/`ps5-native-tool`, empaquetado `.work` aislado, AppImage libre de `PYTHONSAFEPATH`, shaders `TKSPACK1`, INI 2x FSR3, prompts PlayStation y arnés FTP/OrbitPlay/ShadowMount+ | Full Linux build, shader prep, AppImage bundler (safe against `PYTHONSAFEPATH`), PlayStation prompt patcher, FSR3 INI generator, and atomic FTP/OrbitPlay/ShadowMount+ harness |

---

## Uso Rápido / Quickstart

1. **Auditar un juego / Audit game viability:**
   ```bash
   python3 scripts/preflight_audit.py /path/to/game_dump_or_file
   ```
2. **Crear un nuevo port aislado / Bootstrap a new isolated port repo:**
   ```bash
   python3 scripts/init_new_port.py \
     --slug mygame \
     --title "My Game" \
     --title-id PPSA99210 \
     --scenario monolithic_platform \
     --out ../mygame-ps5-recomp \
     --git-init
   ```
3. **Compilar Smoke o Port completo (sin escribir en `$HOME`) / Build Smoke or Full Port:**
   ```bash
   python3 scripts/build_smoke_ps5.py
   python3 scripts/build_port_ps5.py --game-dir /path/to/game --mode vulkan --pack-romfs --storage /mnt/ext1 --out-dir /mnt/Games/mygame/Out-PS5
   ```
4. **Empaquetar AppImage Linux y ejecutar pruebas en PS5 / Package AppImage & Run PS5 Harness:**
   ```bash
   ./scripts/build_reproducible_appimage.sh               # AppImage ligero (~11 MiB); usa third_party/ps5-sdk/ junto a out/
   ./scripts/build_reproducible_appimage.sh --bundle-sdk  # Embebe third_party/ps5-sdk/ dentro del AppImage (100% portable aunque borres el repo)
   python3 scripts/ps5_test_harness.py --host <PS5_IP> --data-root /mnt/ext1/mygame-ps5 --exit --shadowmount-remount --launch PPSA99210 --wake --input "CROSS 250" --snap snap.png --logs ./logs
   ```

### Requisitos del Sistema Linux (Arch / Ubuntu)
- **Arch Linux / EndeavourOS:**
  ```bash
  sudo pacman -S --needed base-devel git python python-pip ninja zstd opus tar squashfs-tools curl vulkan-headers dotnet-sdk
  ```
- **Ubuntu 24.04+ / Debian / Linux Mint:**
  ```bash
  sudo apt update
  sudo apt install -y build-essential git python3 python3-venv python3-pip ninja-build zstd libzstd-dev libopus-dev tar squashfs-tools curl libvulkan-dev libxcb-cursor0 libegl1 libxkbcommon-x11-0 dotnet-sdk-8.0
  ```
  *(Consulta [docs/PS5_SDK_SETUP.md](docs/PS5_SDK_SETUP.md) para detalle de `.NET 10.0` y extracción del `ps5-sdk`.)*

---

## Licencia y Higiene Legal / License & Legal Hygiene

- Licenciado bajo **`GPL-3.0-or-later`** ([LICENSE](LICENSE) · [CREDITS.md](CREDITS.md)).
- **Cero** archivos con derechos de autor, ROMs, claves, shaders compilados ni rutas personales hardcodeadas.
- Compatible 100% con flujo nativo Linux (`x86_64`).
