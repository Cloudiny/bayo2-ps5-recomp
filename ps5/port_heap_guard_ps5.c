/*
 * bayo2-ps5-recomp — RADV 2 MiB linear slab cap & Piecewise-DM large-alloc fallback.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * 1. __wrap_linear_context_with_opts caps Mesa RADV's linear_context min_buffer_size
 *    to 2 MiB so large SPIR-V/ACO compiles never demand 42-144 MiB contiguous slabs.
 * 2. __wrap_ps5_heap_* routes >= 512 KiB allocations (and >= 64 KiB fallbacks when
 *    dlmalloc fails under DMEM fragmentation) through a piecewise Direct Memory
 *    allocator that maps non-contiguous 64 KiB..8 MiB physical chunks into one
 *    contiguous virtual address range, returning all DMEM immediately on free().
 */
#include <pthread.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define PORT_HG_RADV_SLAB_CAP (2u * 1024u * 1024u)
#define PORT_HG_DIRECT_THRESHOLD ((size_t)512u * 1024u)
#define PORT_HG_FALLBACK_MIN ((size_t)64u * 1024u)
#define PORT_HG_UNIT_BYTES ((size_t)64u * 1024u)
#define PORT_HG_MAX_CHUNK_BYTES ((size_t)8u * 1024u * 1024u)
#define PORT_HG_TABLE_CAP 2048u /* power of 2, open-addressed hash table */
#define PORT_HG_MAX_LIVE 1024u
#define PORT_HG_CHUNK_POOL_CAP 8192u

struct port_mesa_linear_opts {
    unsigned int min_buffer_size;
};

#if defined(PORT_HEAP_GUARD_HOST_TEST)
extern void *port_test_real_linear_context_with_opts(void *ctx, const struct port_mesa_linear_opts *opts);
extern void *port_test_real_ps5_heap_malloc(size_t bytes);
extern void *port_test_real_ps5_heap_calloc(size_t count, size_t bytes);
extern void *port_test_real_ps5_heap_memalign(size_t alignment, size_t bytes);
extern void *port_test_real_ps5_heap_realloc(void *ptr, size_t bytes);
extern void port_test_real_ps5_heap_free(void *ptr);
extern size_t port_test_real_ps5_heap_usable_size(const void *ptr);
extern bool port_test_real_ps5_heap_owns(const void *ptr);

extern int32_t port_test_sys_reserve_va(void **va, size_t length, size_t align);
extern int32_t port_test_sys_alloc_dm(size_t length, size_t align, int64_t *phys_out);
extern int32_t port_test_sys_map_dm(void *va, size_t length, int64_t phys);
extern int32_t port_test_sys_unmap(void *va, size_t length);
extern int32_t port_test_sys_release_dm(int64_t phys, size_t length);

#define REAL_LINEAR_CTX port_test_real_linear_context_with_opts
#define REAL_HEAP_MALLOC port_test_real_ps5_heap_malloc
#define REAL_HEAP_CALLOC port_test_real_ps5_heap_calloc
#define REAL_HEAP_MEMALIGN port_test_real_ps5_heap_memalign
#define REAL_HEAP_REALLOC port_test_real_ps5_heap_realloc
#define REAL_HEAP_FREE port_test_real_ps5_heap_free
#define REAL_HEAP_USABLE port_test_real_ps5_heap_usable_size
#define REAL_HEAP_OWNS port_test_real_ps5_heap_owns

#define WRAP_LINEAR_CTX port_hg_wrap_linear_context_with_opts
#define WRAP_HEAP_MALLOC port_hg_wrap_ps5_heap_malloc
#define WRAP_HEAP_CALLOC port_hg_wrap_ps5_heap_calloc
#define WRAP_HEAP_MEMALIGN port_hg_wrap_ps5_heap_memalign
#define WRAP_HEAP_REALLOC port_hg_wrap_ps5_heap_realloc
#define WRAP_HEAP_FREE port_hg_wrap_ps5_heap_free
#define WRAP_HEAP_USABLE port_hg_wrap_ps5_heap_usable_size
#define WRAP_HEAP_OWNS port_hg_wrap_ps5_heap_owns
#else
#include <ps5platform/heap.h>
#include <ps5platform/kernel.h>

extern void *__real_linear_context_with_opts(void *ctx, const struct port_mesa_linear_opts *opts)
    __attribute__((weak));
extern void *__real_ps5_heap_malloc(size_t bytes);
extern void *__real_ps5_heap_calloc(size_t count, size_t bytes);
extern void *__real_ps5_heap_memalign(size_t alignment, size_t bytes);
extern void *__real_ps5_heap_realloc(void *ptr, size_t bytes);
extern void __real_ps5_heap_free(void *ptr);
extern size_t __real_ps5_heap_usable_size(const void *ptr);
extern bool __real_ps5_heap_owns(const void *ptr);

#define REAL_LINEAR_CTX __real_linear_context_with_opts
#define REAL_HEAP_MALLOC __real_ps5_heap_malloc
#define REAL_HEAP_CALLOC __real_ps5_heap_calloc
#define REAL_HEAP_MEMALIGN __real_ps5_heap_memalign
#define REAL_HEAP_REALLOC __real_ps5_heap_realloc
#define REAL_HEAP_FREE __real_ps5_heap_free
#define REAL_HEAP_USABLE __real_ps5_heap_usable_size
#define REAL_HEAP_OWNS __real_ps5_heap_owns

#define WRAP_LINEAR_CTX __wrap_linear_context_with_opts
#define WRAP_HEAP_MALLOC __wrap_ps5_heap_malloc
#define WRAP_HEAP_CALLOC __wrap_ps5_heap_calloc
#define WRAP_HEAP_MEMALIGN __wrap_ps5_heap_memalign
#define WRAP_HEAP_REALLOC __wrap_ps5_heap_realloc
#define WRAP_HEAP_FREE __wrap_ps5_heap_free
#define WRAP_HEAP_USABLE __wrap_ps5_heap_usable_size
#define WRAP_HEAP_OWNS __wrap_ps5_heap_owns

static int32_t port_ps5_sys_reserve_va(void **va, size_t length, size_t align) {
    *va = NULL;
    return sceKernelReserveVirtualRange(va, length, 0, align);
}

static int32_t port_ps5_sys_alloc_dm(size_t length, size_t align, int64_t *phys_out) {
    int64_t total = sceKernelGetDirectMemorySize();
    if (total <= 0) {
        return -1;
    }
    return sceKernelAllocateDirectMemory(0, total, length, align, PS5_KERNEL_DIRECT_TYPE_CPU, phys_out);
}

static int32_t port_ps5_sys_map_dm(void *va, size_t length, int64_t phys) {
    void *addr = va;
    return sceKernelMapDirectMemory(
        &addr,
        length,
        PS5_KERNEL_PROT_CPU_READ | PS5_KERNEL_PROT_CPU_WRITE,
        PS5_KERNEL_MAP_FIXED,
        phys,
        PORT_HG_UNIT_BYTES
    );
}

static int32_t port_ps5_sys_unmap(void *va, size_t length) {
    return sceKernelMunmap(va, length);
}

static int32_t port_ps5_sys_release_dm(int64_t phys, size_t length) {
    return sceKernelReleaseDirectMemory(phys, length);
}

#define port_test_sys_reserve_va port_ps5_sys_reserve_va
#define port_test_sys_alloc_dm port_ps5_sys_alloc_dm
#define port_test_sys_map_dm port_ps5_sys_map_dm
#define port_test_sys_unmap port_ps5_sys_unmap
#define port_test_sys_release_dm port_ps5_sys_release_dm
#endif

/* ---- 1. RADV 2 MiB linear slab cap ---- */

void *WRAP_LINEAR_CTX(void *ralloc_ctx, const struct port_mesa_linear_opts *opts) {
    if (REAL_LINEAR_CTX == NULL) {
        return NULL;
    }
    if (opts != NULL && opts->min_buffer_size > PORT_HG_RADV_SLAB_CAP) {
        struct port_mesa_linear_opts capped = *opts;
        capped.min_buffer_size = PORT_HG_RADV_SLAB_CAP;
        return REAL_LINEAR_CTX(ralloc_ctx, &capped);
    }
    return REAL_LINEAR_CTX(ralloc_ctx, opts);
}

/* ---- 2. Piecewise Direct Memory large-allocation store ---- */

typedef struct {
    int64_t phys;
    uint32_t length;
    int32_t next; /* intrusive index in g_chunk_pool, -1 = end */
} HgChunk;

typedef struct {
    uintptr_t va; /* 0 = empty, 1 = tombstone */
    size_t requested_bytes;
    size_t mapped_bytes;
    int32_t chunk_head;
} HgSlot;

static pthread_mutex_t g_hg_mu = PTHREAD_MUTEX_INITIALIZER;
static HgSlot g_hg_slots[PORT_HG_TABLE_CAP];
static HgChunk g_hg_chunks[PORT_HG_CHUNK_POOL_CAP];
static int32_t g_hg_chunk_free_head = -1;
static int g_hg_pool_inited = 0;

static uint32_t g_hg_live_count = 0;
static uintptr_t g_hg_min_va = ~(uintptr_t)0;
static uintptr_t g_hg_max_va = 0;

#if defined(PORT_HEAP_GUARD_HOST_TEST)
void port_hg_reset_for_test(void) {
    pthread_mutex_lock(&g_hg_mu);
    memset(g_hg_slots, 0, sizeof(g_hg_slots));
    memset(g_hg_chunks, 0, sizeof(g_hg_chunks));
    g_hg_chunk_free_head = -1;
    g_hg_pool_inited = 0;
    __atomic_store_n(&g_hg_live_count, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&g_hg_min_va, ~(uintptr_t)0, __ATOMIC_RELEASE);
    __atomic_store_n(&g_hg_max_va, (uintptr_t)0, __ATOMIC_RELEASE);
    pthread_mutex_unlock(&g_hg_mu);
}
#endif

static void hg_pool_init_locked(void) {
    if (g_hg_pool_inited) {
        return;
    }
    for (uint32_t i = 0; i < PORT_HG_CHUNK_POOL_CAP; ++i) {
        g_hg_chunks[i].next = (i + 1u < PORT_HG_CHUNK_POOL_CAP) ? (int32_t)(i + 1u) : -1;
    }
    g_hg_chunk_free_head = 0;
    g_hg_pool_inited = 1;
}

static int32_t hg_chunk_alloc_locked(int64_t phys, uint32_t length, int32_t next) {
    hg_pool_init_locked();
    if (g_hg_chunk_free_head < 0) {
        return -1;
    }
    int32_t idx = g_hg_chunk_free_head;
    g_hg_chunk_free_head = g_hg_chunks[idx].next;
    g_hg_chunks[idx].phys = phys;
    g_hg_chunks[idx].length = length;
    g_hg_chunks[idx].next = next;
    return idx;
}

static void hg_chunk_free_list_locked(int32_t head) {
    while (head >= 0) {
        int32_t nxt = g_hg_chunks[head].next;
        g_hg_chunks[head].next = g_hg_chunk_free_head;
        g_hg_chunk_free_head = head;
        head = nxt;
    }
}

static uint32_t hg_hash_va(uintptr_t va) {
    uint64_t x = (uint64_t)(va >> 16);
    x ^= x >> 33;
    x *= 0xff51afd7ed558ccdULL;
    x ^= x >> 33;
    return (uint32_t)x & (PORT_HG_TABLE_CAP - 1u);
}

static int32_t hg_find_slot_locked(uintptr_t va) {
    if (va < 2u) {
        return -1;
    }
    uint32_t idx = hg_hash_va(va);
    for (uint32_t probe = 0; probe < PORT_HG_TABLE_CAP; ++probe) {
        uintptr_t cur = g_hg_slots[idx].va;
        if (cur == va) {
            return (int32_t)idx;
        }
        if (cur == 0u) {
            return -1;
        }
        idx = (idx + 1u) & (PORT_HG_TABLE_CAP - 1u);
    }
    return -1;
}

static int32_t hg_insert_slot_locked(uintptr_t va, size_t req, size_t mapped, int32_t chunk_head) {
    uint32_t idx = hg_hash_va(va);
    int32_t tomb = -1;
    for (uint32_t probe = 0; probe < PORT_HG_TABLE_CAP; ++probe) {
        uintptr_t cur = g_hg_slots[idx].va;
        if (cur == 0u) {
            int32_t dst = (tomb >= 0) ? tomb : (int32_t)idx;
            g_hg_slots[dst].va = va;
            g_hg_slots[dst].requested_bytes = req;
            g_hg_slots[dst].mapped_bytes = mapped;
            g_hg_slots[dst].chunk_head = chunk_head;
            return dst;
        }
        if (cur == 1u && tomb < 0) {
            tomb = (int32_t)idx;
        }
        idx = (idx + 1u) & (PORT_HG_TABLE_CAP - 1u);
    }
    if (tomb >= 0) {
        g_hg_slots[tomb].va = va;
        g_hg_slots[tomb].requested_bytes = req;
        g_hg_slots[tomb].mapped_bytes = mapped;
        g_hg_slots[tomb].chunk_head = chunk_head;
        return tomb;
    }
    return -1;
}

static inline int hg_maybe_owned_fast(const void *ptr) {
    if (ptr == NULL) {
        return 0;
    }
    if (__atomic_load_n(&g_hg_live_count, __ATOMIC_ACQUIRE) == 0u) {
        return 0;
    }
    uintptr_t va = (uintptr_t)ptr;
    if ((va & (PORT_HG_UNIT_BYTES - 1u)) != 0u) {
        return 0;
    }
    uintptr_t lo = __atomic_load_n(&g_hg_min_va, __ATOMIC_ACQUIRE);
    uintptr_t hi = __atomic_load_n(&g_hg_max_va, __ATOMIC_ACQUIRE);
    return (va >= lo && va < hi);
}

static size_t hg_round_up_unit(size_t n) {
    if (n > SIZE_MAX - (PORT_HG_UNIT_BYTES - 1u)) {
        return 0;
    }
    size_t r = (n + (PORT_HG_UNIT_BYTES - 1u)) & ~(PORT_HG_UNIT_BYTES - 1u);
    return r ? r : PORT_HG_UNIT_BYTES;
}

static size_t hg_largest_pow2_le(size_t n) {
    size_t p = PORT_HG_MAX_CHUNK_BYTES;
    while (p > n && p > PORT_HG_UNIT_BYTES) {
        p >>= 1;
    }
    return p;
}

typedef struct {
    int64_t phys;
    uint32_t length;
} HgTempChunk;

static void *hg_alloc_piecewise(size_t bytes, size_t alignment, int zero_fill) {
    if (bytes == 0) {
        return NULL;
    }
    if (__atomic_load_n(&g_hg_live_count, __ATOMIC_ACQUIRE) >= PORT_HG_MAX_LIVE) {
        return NULL;
    }
    size_t mapped = hg_round_up_unit(bytes);
    if (mapped == 0) {
        return NULL;
    }
    size_t va_align = PORT_HG_UNIT_BYTES;
    if (alignment > va_align) {
        if ((alignment & (alignment - 1u)) != 0u) {
            return NULL;
        }
        va_align = alignment;
    }

    void *va_ptr = NULL;
    if (port_test_sys_reserve_va(&va_ptr, mapped, va_align) != 0 || va_ptr == NULL) {
        return NULL;
    }

    /* Allocate and map physical DM chunks (no mutex held during syscalls/memset). */
    HgTempChunk stack_chunks[256];
    uint32_t n_chunks = 0;
    size_t off = 0;
    size_t max_step = (mapped <= PORT_HG_MAX_CHUNK_BYTES) ? mapped : PORT_HG_MAX_CHUNK_BYTES;

    while (off < mapped) {
        if (n_chunks >= (uint32_t)(sizeof(stack_chunks) / sizeof(stack_chunks[0]))) {
            goto fail;
        }
        size_t rem = mapped - off;
        size_t step = (rem <= max_step) ? rem : hg_largest_pow2_le(max_step);
        int64_t phys = -1;
        int ok = 0;

        for (;;) {
            if (port_test_sys_alloc_dm(step, PORT_HG_UNIT_BYTES, &phys) == 0 && phys >= 0) {
                ok = 1;
                break;
            }
            if (step <= PORT_HG_UNIT_BYTES) {
                break;
            }
            /* Step down: if step wasn't a power of 2, drop to largest pow2 < step; else halve. */
            if ((step & (step - 1u)) != 0u) {
                step = hg_largest_pow2_le(step);
            } else {
                step >>= 1;
            }
            if (step < PORT_HG_UNIT_BYTES) {
                step = PORT_HG_UNIT_BYTES;
            }
        }
        if (!ok) {
            goto fail;
        }
        if (step < max_step) {
            max_step = step;
        }
        if (port_test_sys_map_dm((uint8_t *)va_ptr + off, step, phys) != 0) {
            (void)port_test_sys_release_dm(phys, step);
            goto fail;
        }
        stack_chunks[n_chunks].phys = phys;
        stack_chunks[n_chunks].length = (uint32_t)step;
        ++n_chunks;
        off += step;
    }

    if (zero_fill) {
        memset(va_ptr, 0, mapped);
    }

    pthread_mutex_lock(&g_hg_mu);
    if (g_hg_live_count >= PORT_HG_MAX_LIVE) {
        pthread_mutex_unlock(&g_hg_mu);
        goto fail;
    }
    int32_t head = -1;
    for (uint32_t i = 0; i < n_chunks; ++i) {
        int32_t cidx = hg_chunk_alloc_locked(stack_chunks[i].phys, stack_chunks[i].length, head);
        if (cidx < 0) {
            hg_chunk_free_list_locked(head);
            pthread_mutex_unlock(&g_hg_mu);
            goto fail;
        }
        head = cidx;
    }
    uintptr_t va = (uintptr_t)va_ptr;
    if (hg_insert_slot_locked(va, bytes, mapped, head) < 0) {
        hg_chunk_free_list_locked(head);
        pthread_mutex_unlock(&g_hg_mu);
        goto fail;
    }
    uintptr_t cur_lo = __atomic_load_n(&g_hg_min_va, __ATOMIC_ACQUIRE);
    uintptr_t cur_hi = __atomic_load_n(&g_hg_max_va, __ATOMIC_ACQUIRE);
    if (va < cur_lo) {
        __atomic_store_n(&g_hg_min_va, va, __ATOMIC_RELEASE);
    }
    if (va + mapped > cur_hi) {
        __atomic_store_n(&g_hg_max_va, va + mapped, __ATOMIC_RELEASE);
    }
    __atomic_store_n(&g_hg_live_count, g_hg_live_count + 1u, __ATOMIC_RELEASE);
    pthread_mutex_unlock(&g_hg_mu);
    return va_ptr;

fail:
    (void)port_test_sys_unmap(va_ptr, mapped);
    for (uint32_t i = 0; i < n_chunks; ++i) {
        (void)port_test_sys_release_dm(stack_chunks[i].phys, stack_chunks[i].length);
    }
    return NULL;
}

static int hg_try_free(void *ptr) {
    if (!hg_maybe_owned_fast(ptr)) {
        return 0;
    }
    uintptr_t va = (uintptr_t)ptr;
    HgTempChunk to_release[256];
    uint32_t n_rel = 0;
    size_t mapped = 0;

    pthread_mutex_lock(&g_hg_mu);
    int32_t slot = hg_find_slot_locked(va);
    if (slot < 0) {
        pthread_mutex_unlock(&g_hg_mu);
        return 0;
    }
    mapped = g_hg_slots[slot].mapped_bytes;
    int32_t head = g_hg_slots[slot].chunk_head;
    g_hg_slots[slot].va = 1u; /* tombstone */
    g_hg_slots[slot].requested_bytes = 0;
    g_hg_slots[slot].mapped_bytes = 0;
    g_hg_slots[slot].chunk_head = -1;
    if (g_hg_live_count > 0u) {
        __atomic_store_n(&g_hg_live_count, g_hg_live_count - 1u, __ATOMIC_RELEASE);
    }

    int32_t cur = head;
    while (cur >= 0) {
        if (n_rel < (uint32_t)(sizeof(to_release) / sizeof(to_release[0]))) {
            to_release[n_rel].phys = g_hg_chunks[cur].phys;
            to_release[n_rel].length = g_hg_chunks[cur].length;
            ++n_rel;
        }
        cur = g_hg_chunks[cur].next;
    }
    hg_chunk_free_list_locked(head);
    pthread_mutex_unlock(&g_hg_mu);

    (void)port_test_sys_unmap(ptr, mapped);
    for (uint32_t i = 0; i < n_rel; ++i) {
        (void)port_test_sys_release_dm(to_release[i].phys, to_release[i].length);
    }
    return 1;
}

static int hg_query_sizes(const void *ptr, size_t *out_req, size_t *out_mapped) {
    if (!hg_maybe_owned_fast(ptr)) {
        return 0;
    }
    pthread_mutex_lock(&g_hg_mu);
    int32_t slot = hg_find_slot_locked((uintptr_t)ptr);
    if (slot < 0) {
        pthread_mutex_unlock(&g_hg_mu);
        return 0;
    }
    if (out_req != NULL) {
        *out_req = g_hg_slots[slot].requested_bytes;
    }
    if (out_mapped != NULL) {
        *out_mapped = g_hg_slots[slot].mapped_bytes;
    }
    pthread_mutex_unlock(&g_hg_mu);
    return 1;
}

/* ---- 3. Wrapped ps5_heap_* entrypoints ---- */

void WRAP_HEAP_FREE(void *ptr);

void *WRAP_HEAP_MALLOC(size_t bytes) {
    if (bytes >= PORT_HG_DIRECT_THRESHOLD) {
        void *p = hg_alloc_piecewise(bytes, PORT_HG_UNIT_BYTES, 0);
        if (p != NULL) {
            return p;
        }
    }
    void *p = REAL_HEAP_MALLOC(bytes);
    if (p == NULL && bytes >= PORT_HG_FALLBACK_MIN) {
        p = hg_alloc_piecewise(bytes, PORT_HG_UNIT_BYTES, 0);
    }
    return p;
}

void *WRAP_HEAP_CALLOC(size_t count, size_t bytes) {
    if (count != 0 && bytes > SIZE_MAX / count) {
        return NULL;
    }
    size_t total = count * bytes;
    if (total >= PORT_HG_DIRECT_THRESHOLD) {
        void *p = hg_alloc_piecewise(total, PORT_HG_UNIT_BYTES, 1);
        if (p != NULL) {
            return p;
        }
    }
    void *p = REAL_HEAP_CALLOC(count, bytes);
    if (p == NULL && total >= PORT_HG_FALLBACK_MIN) {
        p = hg_alloc_piecewise(total, PORT_HG_UNIT_BYTES, 1);
    }
    return p;
}

void *WRAP_HEAP_MEMALIGN(size_t alignment, size_t bytes) {
    if (bytes >= PORT_HG_DIRECT_THRESHOLD) {
        void *p = hg_alloc_piecewise(bytes, alignment, 0);
        if (p != NULL) {
            return p;
        }
    }
    void *p = REAL_HEAP_MEMALIGN(alignment, bytes);
    if (p == NULL && bytes >= PORT_HG_FALLBACK_MIN) {
        p = hg_alloc_piecewise(bytes, alignment, 0);
    }
    return p;
}

void *WRAP_HEAP_REALLOC(void *ptr, size_t bytes) {
    if (ptr == NULL) {
        return WRAP_HEAP_MALLOC(bytes);
    }
    if (bytes == 0) {
        WRAP_HEAP_FREE(ptr);
        return NULL;
    }

    size_t old_req = 0;
    size_t old_mapped = 0;
    if (hg_query_sizes(ptr, &old_req, &old_mapped)) {
        if (bytes <= old_mapped && bytes >= (old_mapped >> 1)) {
            pthread_mutex_lock(&g_hg_mu);
            int32_t slot = hg_find_slot_locked((uintptr_t)ptr);
            if (slot >= 0) {
                g_hg_slots[slot].requested_bytes = bytes;
            }
            pthread_mutex_unlock(&g_hg_mu);
            return ptr;
        }
        void *dst = WRAP_HEAP_MALLOC(bytes);
        if (dst == NULL) {
            return NULL;
        }
        size_t copy_n = (old_req < bytes) ? old_req : bytes;
        if (copy_n > 0) {
            memcpy(dst, ptr, copy_n);
        }
        (void)hg_try_free(ptr);
        return dst;
    }

    if (bytes >= PORT_HG_DIRECT_THRESHOLD) {
        void *dst = hg_alloc_piecewise(bytes, PORT_HG_UNIT_BYTES, 0);
        if (dst != NULL) {
            size_t old_u = REAL_HEAP_USABLE(ptr);
            size_t copy_n = (old_u < bytes) ? old_u : bytes;
            if (copy_n > 0) {
                memcpy(dst, ptr, copy_n);
            }
            REAL_HEAP_FREE(ptr);
            return dst;
        }
    }

    void *p = REAL_HEAP_REALLOC(ptr, bytes);
    if (p == NULL && bytes >= PORT_HG_FALLBACK_MIN) {
        void *dst = hg_alloc_piecewise(bytes, PORT_HG_UNIT_BYTES, 0);
        if (dst != NULL) {
            size_t old_u = REAL_HEAP_USABLE(ptr);
            size_t copy_n = (old_u < bytes) ? old_u : bytes;
            if (copy_n > 0) {
                memcpy(dst, ptr, copy_n);
            }
            REAL_HEAP_FREE(ptr);
            return dst;
        }
    }
    return p;
}

void WRAP_HEAP_FREE(void *ptr) {
    if (ptr == NULL) {
        return;
    }
    if (hg_try_free(ptr)) {
        return;
    }
    REAL_HEAP_FREE(ptr);
}

size_t WRAP_HEAP_USABLE(const void *ptr) {
    size_t mapped = 0;
    if (hg_query_sizes(ptr, NULL, &mapped)) {
        return mapped;
    }
    return REAL_HEAP_USABLE(ptr);
}

bool WRAP_HEAP_OWNS(const void *ptr) {
    if (hg_query_sizes(ptr, NULL, NULL)) {
        return true;
    }
    return REAL_HEAP_OWNS(ptr);
}
