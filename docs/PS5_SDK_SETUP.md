# PS5 SDK (`third_party/ps5-sdk`) — Setup, Extraction & Open-Source Build Guide

> **ES:** Guía exacta de qué dependencias conforman el `ps5-sdk` (`ps5-kit`), de qué proyectos open-source se extrae o compila desde cero, y cómo descargarlo o empaquetarlo automáticamente sin meter binarios de 500+ MiB en Git.  
> **EN:** Exact breakdown of what makes up `third_party/ps5-sdk` (`ps5-kit`), which open-source projects it is built/extracted from, and how to auto-download or package it cleanly without bloating Git history.

---

## 1. Descarga Automática Verificada / Automatic SHA-256 Download

Cualquier port generado desde `ps5-switch-recomp-template` trae [`scripts/setup_ps5_sdk.py`](../scripts/setup_ps5_sdk.py) listo para descargar y verificar un paquete limpio sin archivos de juego (`~123 MiB` comprimido en `.tar.zst`, `~512 MiB` extraído):

```bash
python3 scripts/setup_ps5_sdk.py --download
```

Variables de entorno soportadas (si alojas tu propio espejo en Gitea/GitHub Releases):
- `PS5_SDK_URL` / `<ENV_PREFIX>_PS5_SDK_URL`: URL al archivo `ps5-kit-v1.tar.zst` (por defecto apunta a `releases/download/ps5-kit-v1/ps5-kit-v1.tar.zst`).
- `PS5_SDK_SHA256` / `<ENV_PREFIX>_PS5_SDK_SHA256`: checksum esperado (por defecto `57f1c2a98b915eae28435387452bb91979a6b14847ffc9cc42a94903a4596081`).
- `PS5_SDK_SRC` / `<ENV_PREFIX>_PS5_SDK_SRC`: ruta local existente para enlazar con `setup_ps5_sdk.py --sdk-src <ruta>` en lugar de descargar.

Para generar/re-empaquetar un tarball limpio sin portadas de ejemplo (`kit/title/sce_sys/*.png`, `*.dds`) y publicar en Gitea Releases:

```bash
python3 scripts/setup_ps5_sdk.py --sdk-src /ruta/a/ps5-kit --package-out out/ps5-kit-v1.tar.zst
```

---

## 2. Composición Open-Source del Kit (`kit/` + `tools/`)

El kit se construye íntegramente a partir de componentes open-source (verificado contra `kit/NOTICE.md`, **cero binarios o SDK propietarios de Sony**):

| Carpeta / Archivos en `ps5-sdk/` | Proyecto Upstream | Licencia | Función en el Port PS5 |
|---|---|---|---|
| `tools/bin/clang`, `lld`, `llvm-nm`, `tools/lib/` | **LLVM / Clang (`x86_64-sie-ps5`)** | `Apache-2.0 WITH LLVM-exception` | Compilador cruzado Zen 2 y enlazador PIE con TLS emulado (`-mllvm -emulated-tls`) |
| `tools/bin/ps5-native-tool` | **PS5 Payload SDK / OpenOrbis** | `GPL-3.0` / Open Source | Conversor ELF → `eboot.elf` + firma `FSELF` (`self --sign --magic 0x1D3D154F`) |
| `kit/sdk/`, `kit/link/`, `kit/obj/app_crt.o`, `kit/title/sce_module/libc.prx` | **`ps5-payload-sdk`** + capa plataforma PS5 | `GPL-3.0` | CRT de arranque, `libps5platform.a`, stubs `libkernel*.so`, `exported.txt`, script `ps5-pie.ld` |
| `kit/lib/libvulkan_radeon.ps5.a` + `kit/lib/stubs/libSceAgc*.so` | **Mesa RADV (`NAVI21`)** (`PS5_Mesa` / `PS5_Vulkan`) | `MIT` | Driver Vulkan 1.4 estático para GPU AMD RDNA 2 de PS5 (`VK_KHR_display` + `ext_mem_host`) |
| `kit/lib/libavcodec.a`, `libavutil.a`, `libswscale.a`, `libdav1d.a`, `libzstd.a`, `kit/obj/opus_*.o` | **FFmpeg**, **dav1d**, **zstd**, **libopus 1.5.2** | `LGPL-2.1+` / `BSD-2/3` | Decodificación estática VP9/H264, Zstandard y audio Opus sin librerías dinámicas |

---

## 3. Cómo Extraer o Reconstruir el SDK desde Cero (Si No Usas Tarball)

Si necesitas reconstruir tu propio `ps5-kit` desde las fuentes open-source:

1. **Clonar e instalar `ps5-payload-sdk`** (provee `x86_64-sie-ps5` sysroot, `libc.prx`, `libkernel*.so`, `ps5-native-tool` / `elf2fself`, `ps5-pie.ld`, `app_crt.o`).
2. **Compilar `PS5_Mesa` (`libvulkan_radeon.ps5.a`)** para `x86_64-sie-ps5` con soporte `VK_KHR_display` (`wsi_common_videoout`) y `VK_EXT_external_memory_host`.
3. **Compilar las librerías multimedia estáticas** (`libzstd.a`, `opus`, `dav1d`, `FFmpeg` sin GPL codecs si se distribuye con LGPL, o junto al proyecto GPL-3.0) apuntando al sysroot de `ps5-payload-sdk`.
4. **Generar `kit/kit.json`** con `target_flags` y `link` flags usando `{kit}` como placeholder relocalizable, más la lista `kit/link/exported.txt` de símbolos permitidos por las `.prx` de PS5.
5. Validar la carpeta resultante ejecutando:
   ```bash
   python3 scripts/setup_ps5_sdk.py --sdk-src /ruta/a/tu/ps5-kit
   ```
   El script verifica los 15 archivos críticos, `kit.json` y prueba `--version` / `--help` en `clang`, `ld.lld`, `llvm-nm` y `ps5-native-tool`.

---

## 4. Dependencias del Sistema Linux para Compilar AppImages Reproducibles

Además de `third_party/ps5-sdk/` y el código `third_party/<upstream>/` propio de cada juego, el host Linux necesita:
- `python3` (`>= 3.11`), `pip` / `venv` (`PyQt6`, `Pillow`, `pytest`, `zstandard`, `lz4` en `requirements.txt`)
- `ninja`, `zstd`, `tar`, `squashfs-tools` (`unsquashfs`), `curl`
- Encabezados Vulkan del sistema (`/usr/include/vulkan/vulkan.h`)
- `dotnet` SDK (solo si el juego usa traductor NativeAOT estilo `*_xlate`)
- [`appimagetool`](https://github.com/AppImage/appimagetool) (`x86_64`)

### Comandos de instalación por distribución

- **Arch Linux / EndeavourOS / SteamOS:**
  ```bash
  sudo pacman -S --needed base-devel git python python-pip ninja zstd opus tar squashfs-tools curl vulkan-headers dotnet-sdk
  ```
- **Ubuntu 24.04+ / Debian / Linux Mint:**
  ```bash
  sudo apt update
  sudo apt install -y build-essential git python3 python3-venv python3-pip ninja-build zstd libzstd-dev libopus-dev tar squashfs-tools curl libvulkan-dev libxcb-cursor0 libegl1 libxkbcommon-x11-0
  # .NET SDK (8.0 o 10.0) si el port usa traductor NativeAOT *_xlate:
  sudo apt install -y dotnet-sdk-8.0 || true
  # O con el instalador oficial Microsoft para .NET 10.0 / Ubuntu 22.04:
  # curl -fsSL https://dot.net/v1/dotnet-install.sh | bash -s -- --channel 10.0
  ```

### Fuentes oficiales upstream / Official upstream sources

Todos los componentes del `ps5-sdk` provienen exclusivamente de sus proyectos oficiales (sin depender de builds o forks de otros juegos):
1. **[`ps5-payload-dev/sdk`](https://github.com/ps5-payload-dev/sdk/releases):** Sysroot base PS5 (`crt1.o`, `libc.a`, `libc++.a`, stubs `libkernel*.so` / `libSce*.so`, `prospero-*` wrappers).
2. **[`ps5-payload-dev/pacbrew-repo`](https://github.com/ps5-payload-dev/pacbrew-repo/releases):** Librerías estáticas oficiales compiladas para PS5 (`ffmpeg`, `dav1d`, `zstd`, `opus`).
3. **[`mihawk-99/PS5_PayloadSDK`](https://github.com/mihawk-99/PS5_PayloadSDK):** Capa plataforma `libps5platform.a` montada sobre `ps5-payload-dev/sdk`.
4. **[`mihawk-99/PS5_Vulkan`](https://github.com/mihawk-99/PS5_Vulkan) + [`mihawk-99/PS5_Mesa`](https://github.com/mihawk-99/PS5_Mesa):** Driver Vulkan RADV 1.4 estático (`libvulkan_radeon.ps5.a`), `app_crt.cpp`, `ps5-pie.ld`, `app-symbols.map` y herramienta FSELF nativa (`tooling/native/`).

Ejecuta [`scripts/build_reproducible_appimage.sh`](../scripts/build_reproducible_appimage.sh) para automatizar descarga del SDK, `.venv` (`PyQt6`/`Pillow`/`pytest`), `appimagetool`, tests y empaquetado:
- `./scripts/build_reproducible_appimage.sh`: genera un AppImage ligero que resuelve `third_party/ps5-sdk/` junto a la carpeta del proyecto.
- **`./scripts/build_reproducible_appimage.sh --bundle-sdk`**: embebe también `third_party/ps5-sdk/` dentro del AppImage para que sea **100% portable** incluso si mueves el binario o borras el clon del código después.
