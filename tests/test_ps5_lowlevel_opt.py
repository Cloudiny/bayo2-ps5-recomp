# bayo2-ps5-recomp — Host C & contract tests for PS5 low-level runtime optimizations.
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PS5_DIR = PROJECT_ROOT / "ps5"


def _host_cc() -> str:
    cc = shutil.which("clang") or shutil.which("gcc")
    if not cc:
        pytest.skip("No host C compiler (clang/gcc) available")
    return cc


def test_fast_mem_avx2_memcmp_and_bcmp_exact_parity(tmp_path: Path) -> None:
    cc = _host_cc()
    harness = tmp_path / "test_fast_mem.c"
    harness.write_text(
        r"""
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

extern int port_ps5_fast_memcmp(const void *lhs, const void *rhs, size_t n);
extern int port_ps5_fast_bcmp(const void *lhs, const void *rhs, size_t n);

static int sgn(int v) { return (v > 0) - (v < 0); }

int main(void) {
    uint8_t a[600];
    uint8_t b[600];
    for (size_t i = 0; i < sizeof(a); ++i) {
        a[i] = (uint8_t)((i * 37u + 13u) & 0xFFu);
        b[i] = a[i];
    }

    assert(port_ps5_fast_memcmp(a, b, 0) == 0);
    assert(port_ps5_fast_memcmp(a, a, 512) == 0);
    assert(port_ps5_fast_bcmp(a, b, 512) == 0);

    size_t lengths[] = {1, 2, 3, 4, 7, 8, 9, 15, 16, 17, 24, 31, 32, 33, 48, 63, 64, 65, 95, 96, 127, 128, 129, 255, 256, 257, 384, 511};
    for (size_t li = 0; li < sizeof(lengths) / sizeof(lengths[0]); ++li) {
        size_t len = lengths[li];
        for (size_t off = 0; off < 32; off += 7) {
            assert(port_ps5_fast_memcmp(a + off, b + off, len) == 0);
            assert(port_ps5_fast_bcmp(a + off, b + off, len) == 0);

            /* Test diff at start, mid, end, and unsigned high-bit sign (0x00 vs 0xFF). */
            size_t pos_list[4] = {0, len / 2, len > 1 ? len - 1 : 0, len > 33 ? 32 : 0};
            for (int pi = 0; pi < 4; ++pi) {
                size_t p = pos_list[pi];
                uint8_t orig = b[off + p];

                b[off + p] = (uint8_t)(orig ^ 0x81u);
                int want = memcmp(a + off, b + off, len);
                int got = port_ps5_fast_memcmp(a + off, b + off, len);
                assert(sgn(got) == sgn(want));
                assert((port_ps5_fast_bcmp(a + off, b + off, len) != 0) == (want != 0));

                a[off + p] = 0x00u;
                b[off + p] = 0xFFu;
                assert(port_ps5_fast_memcmp(a + off, b + off, len) < 0);
                assert(port_ps5_fast_memcmp(b + off, a + off, len) > 0);

                a[off + p] = orig;
                b[off + p] = orig;
            }
        }
    }
    puts("FAST_MEM_OK");
    return 0;
}
""",
        encoding="utf-8",
    )
    exe = tmp_path / "test_fast_mem"
    subprocess.run(
        [
            cc,
            "-O2",
            "-mavx2",
            "-fno-builtin-memcmp",
            "-fno-builtin-bcmp",
            "-DPORT_FAST_MEM_HOST_TEST=1",
            str(PS5_DIR / "port_fast_mem_ps5.c"),
            str(harness),
            "-o",
            str(exe),
        ],
        check=True,
    )
    res = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
    assert "FAST_MEM_OK" in res.stdout


def test_clock_wrap_rdtsc_calibration_and_passthrough(tmp_path: Path) -> None:
    cc = _host_cc()
    harness = tmp_path / "test_clock_wrap.c"
    harness.write_text(
        r"""
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>

extern int port_ps5_wrap_clock_gettime(clockid_t clk_id, struct timespec *tp);
extern void port_ps5_clock_wrap_reset_for_test(void);

static uint64_t g_tsc = 10000000000ULL;
static uint64_t g_freq = 3500000000ULL; /* 3.5 GHz */
static int g_real_calls = 0;

uint64_t port_test_read_tsc(void) { return g_tsc; }
uint64_t port_test_tsc_freq(void) { return g_freq; }

int port_test_real_clock_gettime(clockid_t clk_id, struct timespec *tp) {
    ++g_real_calls;
    if (tp == NULL) return -1;
    if (clk_id == CLOCK_REALTIME) {
        tp->tv_sec = 1700000000;
        tp->tv_nsec = 123456789;
        return 0;
    }
    tp->tv_sec = 42;
    tp->tv_nsec = 500000000;
    return 0;
}

int main(void) {
    port_ps5_clock_wrap_reset_for_test();
    struct timespec ts;

    /* 1. CLOCK_REALTIME must always pass through without calibrating. */
    assert(port_ps5_wrap_clock_gettime(CLOCK_REALTIME, &ts) == 0);
    assert(ts.tv_sec == 1700000000 && ts.tv_nsec == 123456789);
    assert(g_real_calls == 1);

    /* 2. First CLOCK_MONOTONIC calibrates once against real clock_gettime. */
    assert(port_ps5_wrap_clock_gettime(CLOCK_MONOTONIC, &ts) == 0);
    assert(g_real_calls == 2);
    assert(ts.tv_sec == 42 && ts.tv_nsec == 500000000);

    /* 3. Subsequent calls advance via RDTSC with zero extra syscalls. */
    g_tsc += 3500000000ULL; /* +1.0 s */
    assert(port_ps5_wrap_clock_gettime(CLOCK_MONOTONIC, &ts) == 0);
    assert(g_real_calls == 2);
    assert(ts.tv_sec == 43);
    assert(ts.tv_nsec >= 499999900 && ts.tv_nsec <= 500000100);

    /* 4. Zero frequency falls back safely to real clock_gettime. */
    port_ps5_clock_wrap_reset_for_test();
    g_freq = 0;
    assert(port_ps5_wrap_clock_gettime(CLOCK_MONOTONIC, &ts) == 0);
    assert(g_real_calls == 4); /* 1 calibrate + 1 fallback */
    assert(ts.tv_sec == 42 && ts.tv_nsec == 500000000);

    puts("CLOCK_WRAP_OK");
    return 0;
}
""",
        encoding="utf-8",
    )
    exe = tmp_path / "test_clock_wrap"
    subprocess.run(
        [
            cc,
            "-O2",
            "-DPORT_CLOCK_WRAP_HOST_TEST=1",
            str(PS5_DIR / "port_clock_wrap_ps5.c"),
            str(harness),
            "-o",
            str(exe),
        ],
        check=True,
    )
    res = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
    assert "CLOCK_WRAP_OK" in res.stdout


def test_heap_guard_slab_cap_and_piecewise_dm_fallback(tmp_path: Path) -> None:
    cc = _host_cc()
    harness = tmp_path / "test_heap_guard.c"
    harness.write_text(
        r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>

struct port_mesa_linear_opts {
    unsigned int min_buffer_size;
};

extern void *port_hg_wrap_linear_context_with_opts(void *ctx, const struct port_mesa_linear_opts *opts);
extern void *port_hg_wrap_ps5_heap_malloc(size_t bytes);
extern void *port_hg_wrap_ps5_heap_calloc(size_t count, size_t bytes);
extern void *port_hg_wrap_ps5_heap_memalign(size_t alignment, size_t bytes);
extern void *port_hg_wrap_ps5_heap_realloc(void *ptr, size_t bytes);
extern void port_hg_wrap_ps5_heap_free(void *ptr);
extern size_t port_hg_wrap_ps5_heap_usable_size(const void *ptr);
extern bool port_hg_wrap_ps5_heap_owns(const void *ptr);
extern void port_hg_reset_for_test(void);

static unsigned int g_last_min_buf = 0;
void *port_test_real_linear_context_with_opts(void *ctx, const struct port_mesa_linear_opts *opts) {
    g_last_min_buf = opts ? opts->min_buffer_size : 0u;
    return ctx;
}

static int g_real_heap_fail = 0;
void *port_test_real_ps5_heap_malloc(size_t bytes) { return g_real_heap_fail ? NULL : malloc(bytes); }
void *port_test_real_ps5_heap_calloc(size_t c, size_t b) { return g_real_heap_fail ? NULL : calloc(c, b); }
void *port_test_real_ps5_heap_memalign(size_t a, size_t b) {
    if (g_real_heap_fail) return NULL;
    void *p = NULL;
    return (posix_memalign(&p, a < sizeof(void *) ? sizeof(void *) : a, b) == 0) ? p : NULL;
}
void *port_test_real_ps5_heap_realloc(void *ptr, size_t b) { return g_real_heap_fail ? NULL : realloc(ptr, b); }
void port_test_real_ps5_heap_free(void *ptr) { free(ptr); }
size_t port_test_real_ps5_heap_usable_size(const void *ptr) { (void)ptr; return 1024; }
bool port_test_real_ps5_heap_owns(const void *ptr) { return ptr != NULL; }

/* Simulated fragmented Direct Memory */
static size_t g_max_contig_dm = 128u * 1024u;
static size_t g_dm_budget = 8u * 1024u * 1024u;
static size_t g_dm_live_bytes = 0;
static int g_dm_live_chunks = 0;
static int64_t g_next_phys = 0x100000;

int32_t port_test_sys_reserve_va(void **va, size_t length, size_t align) {
    (void)align;
    /* Allocate slightly extra to guarantee 64 KiB alignment in host mmap. */
    size_t pad = 65536u;
    void *raw = mmap(NULL, length + pad, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (raw == MAP_FAILED) return -1;
    uintptr_t p = ((uintptr_t)raw + 65535u) & ~(uintptr_t)65535u;
    *va = (void *)p;
    return 0;
}

int32_t port_test_sys_alloc_dm(size_t length, size_t align, int64_t *phys_out) {
    (void)align;
    if (length > g_max_contig_dm || g_dm_live_bytes + length > g_dm_budget) {
        return -1;
    }
    *phys_out = g_next_phys;
    g_next_phys += (int64_t)length;
    g_dm_live_bytes += length;
    ++g_dm_live_chunks;
    return 0;
}

int32_t port_test_sys_map_dm(void *va, size_t length, int64_t phys) {
    (void)phys;
    /* Dirty bytes to verify calloc explicitly zeroes fresh DM. */
    memset(va, 0xA5, length);
    return 0;
}

int32_t port_test_sys_unmap(void *va, size_t length) {
    (void)va;
    (void)length;
    return 0;
}

int32_t port_test_sys_release_dm(int64_t phys, size_t length) {
    (void)phys;
    assert(g_dm_live_bytes >= length);
    g_dm_live_bytes -= length;
    --g_dm_live_chunks;
    return 0;
}

int main(void) {
    port_hg_reset_for_test();

    /* 1. RADV linear_context_with_opts 2 MiB slab cap */
    struct port_mesa_linear_opts big = { 64u * 1024u * 1024u };
    struct port_mesa_linear_opts small = { 256u * 1024u };
    int dummy = 1;
    assert(port_hg_wrap_linear_context_with_opts(&dummy, &big) == &dummy);
    assert(g_last_min_buf == 2u * 1024u * 1024u);
    assert(port_hg_wrap_linear_context_with_opts(&dummy, &small) == &dummy);
    assert(g_last_min_buf == 256u * 1024u);

    /* 2. Fragmented 2 MiB calloc (max contiguous = 128 KiB -> 16 piecewise chunks) */
    uint8_t *buf = (uint8_t *)port_hg_wrap_ps5_heap_calloc(1, 2u * 1024u * 1024u);
    assert(buf != NULL);
    assert(port_hg_wrap_ps5_heap_owns(buf));
    assert(port_hg_wrap_ps5_heap_usable_size(buf) == 2u * 1024u * 1024u);
    assert(g_dm_live_chunks == 16);
    assert(g_dm_live_bytes == 2u * 1024u * 1024u);
    for (size_t i = 0; i < 2u * 1024u * 1024u; i += 4096) {
        assert(buf[i] == 0);
    }

    /* 3. Realloc grow preserves data and frees old chunks */
    buf[0] = 0x5Au;
    buf[1024 * 1024] = 0x3Cu;
    uint8_t *buf2 = (uint8_t *)port_hg_wrap_ps5_heap_realloc(buf, 3u * 1024u * 1024u);
    assert(buf2 != NULL);
    assert(buf2[0] == 0x5Au && buf2[1024 * 1024] == 0x3Cu);
    assert(g_dm_live_bytes == 3u * 1024u * 1024u);
    port_hg_wrap_ps5_heap_free(buf2);
    assert(g_dm_live_bytes == 0 && g_dm_live_chunks == 0);

    /* 4. OOM rollback releases 100% of partial chunks */
    g_real_heap_fail = 1;
    g_dm_budget = 512u * 1024u;
    void *oom = port_hg_wrap_ps5_heap_malloc(1024u * 1024u);
    assert(oom == NULL);
    assert(g_dm_live_bytes == 0 && g_dm_live_chunks == 0);

    /* 5. Real heap failure on 128 KiB triggers piecewise fallback */
    g_dm_budget = 8u * 1024u * 1024u;
    g_real_heap_fail = 1;
    void *fb = port_hg_wrap_ps5_heap_malloc(128u * 1024u);
    assert(fb != NULL);
    assert(port_hg_wrap_ps5_heap_owns(fb));
    port_hg_wrap_ps5_heap_free(fb);
    assert(g_dm_live_bytes == 0 && g_dm_live_chunks == 0);

    puts("HEAP_GUARD_OK");
    return 0;
}
""",
        encoding="utf-8",
    )
    exe = tmp_path / "test_heap_guard"
    subprocess.run(
        [
            cc,
            "-O2",
            "-pthread",
            "-DPORT_HEAP_GUARD_HOST_TEST=1",
            str(PS5_DIR / "port_heap_guard_ps5.c"),
            str(harness),
            "-o",
            str(exe),
        ],
        check=True,
    )
    res = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
    assert "HEAP_GUARD_OK" in res.stdout


def test_ps5_lowlevel_wrap_flags_and_param_json_page_tables() -> None:
    import sys

    scripts_dir = str(PROJECT_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import build_bayo2_ps5

    for flag in (
        "--wrap=clock_gettime",
        "--wrap=linear_context_with_opts",
        "--wrap=ps5_heap_malloc",
        "--wrap=ps5_heap_calloc",
        "--wrap=ps5_heap_memalign",
        "--wrap=ps5_heap_realloc",
        "--wrap=ps5_heap_free",
        "--wrap=ps5_heap_usable_size",
        "--wrap=ps5_heap_owns",
    ):
        assert flag in build_bayo2_ps5.PS5_LOWLEVEL_WRAP_FLAGS

    for rel in (
        "ps5/port_fast_mem_ps5.c",
        "ps5/port_clock_wrap_ps5.c",
        "ps5/port_heap_guard_ps5.c",
    ):
        assert rel in build_bayo2_ps5.PS5_REQUIRED_C_SOURCES

    fast_mem_args = build_bayo2_ps5.build_ps5_cc_args(
        Path("/fake/sdk"),
        Path("/fake/stage"),
        tu_kind="ps5_c",
        src_path=PS5_DIR / "port_fast_mem_ps5.c",
    )
    assert "-fno-builtin-memcmp" in fast_mem_args
    assert "-fno-builtin-bcmp" in fast_mem_args

    build_text = (PROJECT_ROOT / "scripts" / "build_bayo2_ps5.py").read_text(encoding="utf-8")
    assert "PS5_LOWLEVEL_WRAP_FLAGS" in build_text
    assert 'kernel_cfg["cpuPageTableSize"] = 134217728' in build_text
    assert 'kernel_cfg["gpuPageTableSize"] = 67108864' in build_text

    disp_text = (PS5_DIR / "vk_wsi_ps5.c").read_text(encoding="utf-8")
    assert "wsi_videoout_set_flip_rate" in disp_text
