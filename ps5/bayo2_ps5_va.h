/*
 * bayo2-ps5-recomp — PS5 39-bit Guest Virtual Address Map (Title ID: PPSA99205)
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * PS5 sceKernelReserveVirtualRange rejects contiguous reservations > 16 GiB (0x80ff0101),
 * and OS/RADV occupy [2 GiB, 64 GiB) and [80 GiB, 144 GiB).
 * Primary upstream guest base is 0x71_0000_0000 (452 GiB); when unavailable on PS5,
 * all Bayo2 guest regions fit inside the verified PS5 W3 window [144 GiB, 256 GiB),
 * strictly within Horizon's 39-bit application space (< 0x80_0000_0000) and <= 16 GiB per region.
 */
#ifndef BAYO2_PS5_VA_H
#define BAYO2_PS5_VA_H

#include <stdint.h>

/* Primary upstream guest image base (probed first on PS5) */
#define BAYO2_PS5_GUEST_BASE_PRIMARY 0x0000007100000000ULL /* 452 GiB */
#define BAYO2_PS5_GUEST_SIZE         0x0000000020000000ULL /* 512 MiB */

/* Verified PS5 W3 reservation window [144 GiB, 256 GiB) */
#define BAYO2_PS5_W3_LO              0x0000002400000000ULL /* 144 GiB */
#define BAYO2_PS5_W3_HI              0x0000004000000000ULL /* 256 GiB */
#define BAYO2_PS5_MAX_RESERVE_CHUNK  0x0000000400000000ULL /* 16 GiB */

/* Guest DMEM allocation type: PS5_KERNEL_DIRECT_TYPE_CPU (12, NEVER 3) */
#define BAYO2_PS5_DIRECT_MEM_TYPE    12

/* W3 fallback layout: every region is 64 KiB aligned, <= 16 GiB, and inside [144 GiB, 256 GiB) */
#define BAYO2_PS5_GUEST_BASE_W3      0x0000002400000000ULL /* 144 GiB */
#define BAYO2_PS5_GUEST_SIZE_W3      0x0000000020000000ULL /* 512 MiB (main + subsdk0) */

#define BAYO2_PS5_HEAP_BASE_W3       0x0000002500000000ULL /* 148 GiB */
#define BAYO2_PS5_HEAP_SIZE_W3       0x0000000180000000ULL /* 6 GiB guest heap */

#define BAYO2_PS5_SDK_BASE_W3        0x0000002700000000ULL /* 156 GiB */
#define BAYO2_PS5_SDK_SIZE_W3        0x0000000020000000ULL /* 512 MiB lifted SDK image */

#define BAYO2_PS5_ALIAS_BASE_W3      0x0000002800000000ULL /* 160 GiB */
#define BAYO2_PS5_ALIAS_SIZE_W3      0x0000000400000000ULL /* 16 GiB alias region */

#define BAYO2_PS5_IMPORT_BASE_W3     0x0000002C00000000ULL /* 176 GiB */
#define BAYO2_PS5_IMPORT_SIZE_W3     0x0000000010000000ULL /* 256 MiB import slots */

#define BAYO2_PS5_HOSTFN_BASE_W3     0x0000002E00000000ULL /* 184 GiB */
#define BAYO2_PS5_HOSTFN_SIZE_W3     0x0000000010000000ULL /* 256 MiB hostfn slots */

#define BAYO2_PS5_STACK_BASE_W3      0x0000002F00000000ULL /* 188 GiB */
#define BAYO2_PS5_STACK_SIZE_W3      0x0000000100000000ULL /* 4 GiB thread stacks / TLS */

#endif /* BAYO2_PS5_VA_H */
