// SwitchRecomp - Copyright 2026 MZ Labs
// Licensed under the GNU Affero General Public License v3.0, see LICENSE.txt and NOTICE.txt.
// In place of ooz's stdafx.h (Windows and MSVC only) for the decoder part of kraken.cpp that nxs_kraken.py compiles with GCC or Clang on
// the desktop host. Supply its integer types, bit operations, and SIMD intrinsics.
#pragma once
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <assert.h>
#if defined(__AARCH64EL__)
#include <arm_neon.h>

// The pinned decoder uses byte vectors for unaligned copies, Huffman table
// interleaving and literal addition. Keep unaligned accesses byte-addressed.
typedef uint8x16_t __m128i;
typedef uint8x8_t __m64;
static inline __m128i _mm_loadu_si128(const __m128i *p) {
    return vld1q_u8((const uint8_t *)p);
}
static inline __m128i _mm_loadl_epi64(const __m128i *p) {
    return vcombine_u8(vld1_u8((const uint8_t *)p), vdup_n_u8(0));
}
static inline void _mm_storeu_si128(__m128i *p, __m128i v) {
    vst1q_u8((uint8_t *)p, v);
}
static inline void _mm_storel_epi64(__m128i *p, __m128i v) {
    vst1_u8((uint8_t *)p, vget_low_u8(v));
}
static inline void _mm_storeh_pi(__m64 *p, float32x4_t v) {
    vst1_u8((uint8_t *)p, vget_high_u8(vreinterpretq_u8_f32(v)));
}
#define _mm_castsi128_ps vreinterpretq_f32_u8
#define _mm_unpacklo_epi8 vzip1q_u8
#define _mm_unpackhi_epi8 vzip2q_u8
#define _mm_add_epi8 vaddq_u8
#define _mm_sub_epi8 vsubq_u8
#define _mm_xor_si128 veorq_u8
#define _mm_and_si128 vandq_u8
#define _mm_max_epu8 vmaxq_u8
#define _mm_cmpeq_epi8 vceqq_u8
#define _mm_set1_epi8(v) vdupq_n_u8((uint8_t)(v))
#define _mm_set1_epi32(v) vreinterpretq_u8_u32(vdupq_n_u32((uint32_t)(v)))
#define _mm_srli_epi16(v, n) vreinterpretq_u8_u16(vshrq_n_u16(vreinterpretq_u16_u8(v), n))
#define _mm_slli_si128(v, n) vextq_u8(vdupq_n_u8(0), v, 16 - (n))
template <int order>
static inline __m128i ooz_shuffle_epi32(__m128i v) {
    uint32x4_t lanes = vreinterpretq_u32_u8(v);
    uint32x4_t result = {lanes[order & 3], lanes[(order >> 2) & 3],
                         lanes[(order >> 4) & 3], lanes[(order >> 6) & 3]};
    return vreinterpretq_u8_u32(result);
}
#define _mm_shuffle_epi32(v, order) ooz_shuffle_epi32<order>(v)
static inline int _mm_movemask_epi8(__m128i v) {
    unsigned mask = 0;
    for (unsigned i = 0; i < 16; ++i)
        mask |= (unsigned)(v[i] >> 7) << i;
    return (int)mask;
}
#define _MM_HINT_T0 3
#define _mm_prefetch(p, hint) __builtin_prefetch(p, 0, hint)
#elif defined(__x86_64__) || defined(__i386__)
#include <emmintrin.h>
#include <smmintrin.h>
#else
#error "The bundled decoder supports x86 and little-endian AArch64"
#endif

typedef unsigned char byte;
typedef unsigned char uint8;
typedef unsigned int uint32;
typedef unsigned long long uint64;
typedef signed long long int64;
typedef signed int int32;
typedef unsigned short uint16;
typedef signed short int16;
typedef unsigned int uint;

#ifndef __forceinline
#define __forceinline inline __attribute__((always_inline))
#endif

static inline unsigned char _BitScanReverse(unsigned long *index, unsigned long mask) {   // MSVC: on the low 32 bits
    uint32_t m = (uint32_t)mask;
    if (!m) return 0;
    *index = 31u - (unsigned)__builtin_clz(m);
    return 1;
}
static inline unsigned char _BitScanForward(unsigned long *index, unsigned long mask) {
    uint32_t m = (uint32_t)mask;
    if (!m) return 0;
    *index = (unsigned)__builtin_ctz(m);
    return 1;
}
#define _byteswap_ushort(x) __builtin_bswap16((uint16_t)(x))
#define _byteswap_ulong(x) __builtin_bswap32((uint32_t)(x))
#define _byteswap_uint64(x) __builtin_bswap64((uint64_t)(x))
#if !defined(_WIN32) || !defined(_rotl)
static inline uint32_t ooz_rotl(uint32_t x, int s) { s &= 31; return s ? (x << s) | (x >> (32 - s)) : x; }
#undef _rotl
#define _rotl(x, s) ooz_rotl((uint32_t)(x), (int)(s))
#endif
