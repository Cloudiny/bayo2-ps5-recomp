# Switch AArch64 → C++20 Static Lifter → x86-64 → PS5 Engineering Guide

> **Reference Implementations:** [`aoxzh/bayo3-recomp`](https://github.com/aoxzh/bayo3-recomp) (`SuperMarioWonderRecomp` + `Witch-Time` lineage) and `bayo3-ps5-recomp` (`PPSA99204`).

This guide documents **how modern Switch-to-x86-64 C++20 static recompilation frameworks work** and how to port them **directly to PlayStation 5 (`x86_64-sie-ps5`) in days instead of months**.

---

## 1. Architecture Comparison: 3 Switch-to-PS5 Families

| Dimension | `SwitchRecomp` (C) *(TOTK, DKB, Orbitals, HWAoI)* | `EoWRecomp` (C) *(Echoes of Wisdom)* | C++20 Static Lifter *(SMW / Bayonetta 3)* |
|---|---|---|---|
| **Codegen Output** | C functions + AArch64 fallback interpreter (`swr_interp`) | C functions + Maxwell→GLSL→SPIR-V | **100% static C++20** (`void sub_XXXXXXXX(nx::CPU& c)`), **zero interpreter** |
| **Module Relocation** | Single `CODE_BASE=0x40000000` + `ent_table.bin` | Fixed module base | **`NX_BASE`-relative multi-NSO** (`main +0`, `subsdk0 +0x0800_0000`, `sdk +0x1000_0000`) |
| **Host OS Seam** | `plat_*.c` C functions | `plat_*.c` + SDL3 shim | Single C++20 header **`runtime/src/platform.h` (`nx::plat::*`, ~45 functions)** |
| **GPU Backend** | Custom NVN1/NVN2 → Vulkan C runtime | Maxwell → GLSL → `libshaderc` | `runtime/src/nvn/` C++20 Vulkan 1.3 + `VK_EXT_external_memory_host` + RADV ASTC |
| **Shader Pipeline** | External C# `*_xlate` + `shader-cache.pack` (`TKSPACK1`) | 2-pass BNSH census + `libshaderc` (`EOWS`) | Offline `PKZ`/`DAT` Maxwell extraction → SPIR-V validation → `shader-cache.pack` |

---

## 2. How Switch AArch64 → C++20 → x86-64 Works Under the Hood

1. **NSO Parsing & Discovery (`recomp/nso.py`, `analysis.py`, `ehframe.py`):**
   - Decompresses `.text`/`.rodata`/`.data` from Switch `NSO0` binaries (`main`, `subsdk0`, `sdk`), reads `.eh_frame` FDEs + `.dynsym` + branch targets to recover every function start.
   - Verifies exact game version via SHA-256 + `build_id` manifests (`config/<game>.json`) so version-specific hooks (`b3_hooks.py`) never patch the wrong binary.
2. **Instruction Lifting (`recomp/emit*.py`):**
   - Emits portable C++20 functions `void sub_XXXXXXXX(nx::CPU& c)` taking a register struct (`x[32]`, `V128 v[32]`, `nf/zf/cf/vf`, `fpcr/fpsr`, `tpidr/tpidrro`, `excl_addr/excl_val`).
   - Intra-function branches become `goto`, jump tables become `switch`, direct calls become C++ calls, indirect calls go through `nx::call(c, target)` (table lookup `text_offset / 4`), and unimplemented instructions hit `nx::unimpl(...)`.
   - Because all addresses are emitted as **`NX_BASE + offset`**, the exact same lifted C++20 tree compiles cleanly for Windows x86-64, Linux x86-64, Android ARM64, and **PS5 `x86_64-sie-ps5`**!
3. **Guest-Equals-Host Virtual Memory:**
   - Guest pointers ARE host pointers (`kModuleBase = NX_BASE`, `kHeapBase`, `kAliasBase`, `kStackBase`, `kKernelBase`, `kThunkBase`). Little-endian loads/stores compile directly to native x86-64 memory instructions.

---

## 3. Direct-to-PS5 Porting Playbook (Save Months of Work)

### Step 1: Never Mutate `third_party/upstream/` — Stage Header Overrides
- Vendor the minimal open-source subset (`recomp/`, `runtime/`, `games/<game>/`, `config/`, `tools/`, `LICENSE*`, `NOTICE`) into `third_party/upstream/`.
- To inject PS5's VA layout into `runtime/include/nx/runtime.h` without editing upstream, stage a patched copy into `<work_root>/ps5_stage_inc/nx/runtime.h` and pass `-I <work_root>/ps5_stage_inc` BEFORE `-I third_party/upstream/runtime/include`.

### Step 2: Respect PS5 FW 13.59 `<= 16 GiB` VA Reservations (`ps5/<slug>_ps5_va.h`)
- PC/Linux builds commonly reserve `kAliasSize = 64 GiB` (`0x10_0000_0000`) in one `mmap()`.
- On PS5 FW 13.59, **`sceKernelReserveVirtualRange` fails with `0x80ff0101` for any single reservation `> 16 GiB`**, and OS/RADV occupy `[2, 64) GiB` and `[80, 144) GiB`.
- **Proven PS5 Layout inside `W3 [144 GiB, 256 GiB)` (all strictly `< 512 GiB` 39-bit Horizon space):**
  - `NX_BASE` (`modules`, 512 MiB): `0x24_0000_0000`
  - `kHeapBase` (6 GiB): `0x25_0000_0000`
  - `kAliasBase` (16 GiB): `0x28_0000_0000`
  - `kStackBase` (4 GiB): `0x2C_0000_0000`
  - `kKernelBase` (4 GiB): `0x2E_0000_0000`
  - `kThunkBase` (1 MiB, unmapped): `0x2F_8000_0000`
- **Always probe all 5 reservations in `smoke/ps5_smoke.c` on Day 0** before compiling 500+ lifted `.cpp` files!

### Step 3: Cross-Compile C++20 Correctly with `ps5-kit` `clang`
- Use `clang -x c++ -std=c++20 -target x86_64-sie-ps5 -isysroot <sdk>/kit/sdk -I <sdk>/kit/sdk/target/include/c++/v1 -I <sdk>/kit/sdk/target/include -fno-exceptions -fno-asynchronous-unwind-tables -fno-unwind-tables -DNDEBUG`.
- **CRITICAL TRAP:** **NEVER pass `-I /usr/include`** to `x86_64-sie-ps5`! It pulls Linux glibc `/usr/include/stdlib.h` and `/usr/include/pthread.h` ahead of the PS5 FreeBSD sysroot, causing `__float128` / `PTHREAD_MUTEX_RECURSIVE` / `pread` failures. Instead, symlink ONLY `/usr/include/vulkan` and `/usr/include/vk_video` into `<work_root>/ps5_stage_inc/`.

### Step 4: Implement the 4-File PS5 Host Bridge (`ps5/`)
1. `ps5/platform_ps5.cpp` — Implements `nx::plat::*` over `port_mem_ps5.c` (lazy 64 KiB DMEM + private-VA zeroing), `sceKernelReadTsc()` monotonic clock, `port_ps5_mem_back_range()` before every `pread()`, `libScePad` DualSense, `libSceAudioOut` (prio 600 + 5333 µs error pacing), `port_ps5_data_root()` multi-drive discovery, `LoadExec("exit")`, and silent `stderr` unless `verbose.flag`.
2. `ps5/vk_wsi_ps5.cpp` — `VK_KHR_display` surface creation with `(rate_mhz + 500u) / 1000u` refresh-rate rounding (60 Hz / 119.88 Hz) and `vk_icdGetInstanceProcAddr`.
3. `ps5/memguard_ps5.cpp` — DMEM/FMEM monitor via `port_mem_query_arena()` (replaces Linux `/proc/self/statm`).
4. `ps5/movie_ps5.cpp` — Bridges cutscene decoding to statically linked `port_video_ps5.c` (`libavcodec` VP9/H.264) instead of Linux `fork(ffmpeg)`.

### Step 5: Offline Shaders & Packaging
- Extract game shader archives (e.g., PlatinumGames `root_000.pkz` `pkzl` v0x20000 + `DAT\0`), translate offline to SPIR-V, validate every `.spv` (`0x07230203` magic + word alignment + balanced `OpFunction..OpFunctionEnd`), and pack into `shader-cache.pack`.
- Package read-only title + assets into UFS2 `<TITLE_ID>.ffpkg` via `tools/ufs2tool/UFS2Tool.dll` + `fsck_ufs -nf`.
