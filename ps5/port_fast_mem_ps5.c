/*
 * bayo2-ps5-recomp — Hidden 32-byte AVX2 memcmp / bcmp override for PS5 Zen 2.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * PS5's system libc memcmp operates byte-at-a-time; overriding memcmp/bcmp with
 * hidden visibility accelerates both lifted game code and static Mesa RADV
 * shader/state comparisons without affecting dynamic .prx symbol resolution.
 */
#include <stddef.h>
#include <stdint.h>

#if defined(__AVX2__)
#include <immintrin.h>
#endif

#if defined(PORT_FAST_MEM_HOST_TEST)
#define PORT_MEMCMP_NAME port_ps5_fast_memcmp
#define PORT_BCMP_NAME port_ps5_fast_bcmp
#define PORT_MEM_VIS
#else
#define PORT_MEMCMP_NAME memcmp
#define PORT_BCMP_NAME bcmp
#define PORT_MEM_VIS __attribute__((visibility("hidden")))
#endif

static inline int port_diff_tail(const uint8_t *a, const uint8_t *b, size_t n) {
    size_t i = 0;
    while (i + 8 <= n) {
        uint64_t va;
        uint64_t vb;
        __builtin_memcpy(&va, a + i, 8);
        __builtin_memcpy(&vb, b + i, 8);
        uint64_t x = va ^ vb;
        if (x != 0) {
            unsigned bit = (unsigned)__builtin_ctzll(x);
            size_t idx = i + (size_t)(bit >> 3);
            return (int)a[idx] - (int)b[idx];
        }
        i += 8;
    }
    while (i < n) {
        if (a[i] != b[i]) {
            return (int)a[i] - (int)b[i];
        }
        ++i;
    }
    return 0;
}

#if defined(__AVX2__)
static inline int port_cmp32(const uint8_t *a, const uint8_t *b) {
    __m256i va = _mm256_loadu_si256((const __m256i *)(const void *)a);
    __m256i vb = _mm256_loadu_si256((const __m256i *)(const void *)b);
    uint32_t eq = (uint32_t)_mm256_movemask_epi8(_mm256_cmpeq_epi8(va, vb));
    if (eq == 0xFFFFFFFFu) {
        return 0;
    }
    unsigned idx = (unsigned)__builtin_ctz(~eq);
    return (int)a[idx] - (int)b[idx];
}
#endif

PORT_MEM_VIS int PORT_MEMCMP_NAME(const void *lhs, const void *rhs, size_t n) {
    if (n == 0 || lhs == rhs) {
        return 0;
    }
    const uint8_t *a = (const uint8_t *)lhs;
    const uint8_t *b = (const uint8_t *)rhs;

#if defined(__AVX2__)
    if (n >= 32) {
        size_t i = 0;
        while (i + 128 <= n) {
            __m256i eq0 = _mm256_cmpeq_epi8(
                _mm256_loadu_si256((const __m256i *)(const void *)(a + i)),
                _mm256_loadu_si256((const __m256i *)(const void *)(b + i)));
            __m256i eq1 = _mm256_cmpeq_epi8(
                _mm256_loadu_si256((const __m256i *)(const void *)(a + i + 32)),
                _mm256_loadu_si256((const __m256i *)(const void *)(b + i + 32)));
            __m256i eq2 = _mm256_cmpeq_epi8(
                _mm256_loadu_si256((const __m256i *)(const void *)(a + i + 64)),
                _mm256_loadu_si256((const __m256i *)(const void *)(b + i + 64)));
            __m256i eq3 = _mm256_cmpeq_epi8(
                _mm256_loadu_si256((const __m256i *)(const void *)(a + i + 96)),
                _mm256_loadu_si256((const __m256i *)(const void *)(b + i + 96)));
            __m256i all = _mm256_and_si256(_mm256_and_si256(eq0, eq1), _mm256_and_si256(eq2, eq3));
            if ((uint32_t)_mm256_movemask_epi8(all) != 0xFFFFFFFFu) {
                int r = port_cmp32(a + i, b + i);
                if (r != 0) return r;
                r = port_cmp32(a + i + 32, b + i + 32);
                if (r != 0) return r;
                r = port_cmp32(a + i + 64, b + i + 64);
                if (r != 0) return r;
                return port_cmp32(a + i + 96, b + i + 96);
            }
            i += 128;
        }
        while (i + 32 <= n) {
            int r = port_cmp32(a + i, b + i);
            if (r != 0) {
                return r;
            }
            i += 32;
        }
        if (i < n) {
            return port_cmp32(a + n - 32, b + n - 32);
        }
        return 0;
    }
    if (n >= 16) {
        __m128i va0 = _mm_loadu_si128((const __m128i *)(const void *)a);
        __m128i vb0 = _mm_loadu_si128((const __m128i *)(const void *)b);
        uint32_t eq0 = (uint32_t)_mm_movemask_epi8(_mm_cmpeq_epi8(va0, vb0));
        if (eq0 != 0xFFFFu) {
            unsigned idx = (unsigned)__builtin_ctz(~eq0 & 0xFFFFu);
            return (int)a[idx] - (int)b[idx];
        }
        if (n > 16) {
            size_t off = n - 16;
            __m128i va1 = _mm_loadu_si128((const __m128i *)(const void *)(a + off));
            __m128i vb1 = _mm_loadu_si128((const __m128i *)(const void *)(b + off));
            uint32_t eq1 = (uint32_t)_mm_movemask_epi8(_mm_cmpeq_epi8(va1, vb1));
            if (eq1 != 0xFFFFu) {
                unsigned idx = (unsigned)__builtin_ctz(~eq1 & 0xFFFFu);
                return (int)a[off + idx] - (int)b[off + idx];
            }
        }
        return 0;
    }
#endif

    return port_diff_tail(a, b, n);
}

PORT_MEM_VIS int PORT_BCMP_NAME(const void *lhs, const void *rhs, size_t n) {
    return PORT_MEMCMP_NAME(lhs, rhs, n);
}
