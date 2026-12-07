# Optional PS5 RADV Patches (Reference: `elmonomalvad0/PortWorld-PS5`)

Source repository: <https://github.com/elmonomalvad0/PortWorld-PS5> (`ps5/patches/`, GPL-3.0-or-later).  
Target file in `PS5_Mesa`: `src/amd/vulkan/winsys/ps5/radv_ps5_platform.c`.

Apply these patches **only** when rebuilding `libvulkan_radeon.ps5.a` from `PS5_Mesa` for titles that hit PS5 direct-memory mapping limits or long-session fragmentation:

| Patch | When to Apply | When NOT to Apply |
|---|---|---|
| `radv-ps5-zero-block-64mib.patch` | Title keeps >10 GiB of sparse images (~13,000+ 2 MiB zero mappings), hitting PS5's ~17,000 direct-memory mapping entry limit (observed in *Mario Kart World* / `PortWorld-PS5`). | Titles with `sparse_images = 0` or small sparse footprint (<2 GiB), where 2 MiB zero blocks never approach the mapping cap. |
| `radv-ps5-sparse-unbound-reserved.patch` & `radv-ps5-sparse-zerofill-max.patch` | Title allocates multi-GiB sparse terrain/image arrays (>1 GiB each) whose zero-fill exhausts PS5's ~32 GiB mapped-memory cap, and the runtime clips copies to bound tiles (`RADV_PS5_SPARSE_ZEROFILL_MAX_MB=1024`). | Titles whose shaders read unbound sparse tiles expecting zeros without clipping (leaving them unmapped triggers `GPU_FAULT_PAGE_FAULT_ASYNC`). |
| `radv-ps5-device-memory-pieces.patch` | Long sessions (>15–30 min) with thousands of 1–2 MiB texture alloc/free cycles fragmenting PS5 direct memory into ~1 MiB holes so contiguous `VkDeviceMemory` allocations fail despite ~1 GiB free (`RADV_PS5_UNIT_BACKING=1`). Zero overhead when a contiguous run succeeds. | Short/static-pool titles that never observe contiguous allocation failures under fragmentation. |
