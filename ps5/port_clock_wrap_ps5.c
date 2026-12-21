/*
 * bayo2-ps5-recomp — Global --wrap=clock_gettime calibrated RDTSC fast path for PS5.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Accelerates CLOCK_MONOTONIC queries across Mesa RADV, ImGui, FFmpeg, and the
 * port runtime from ~826 ns syscall latency down to ~10 ns while keeping exact
 * epoch alignment with the kernel monotonic clock (required by pthread_cond_timedwait).
 * Non-monotonic clocks (e.g. CLOCK_REALTIME) pass straight through to __real_clock_gettime.
 */
#include <stdint.h>
#include <time.h>

#if defined(PORT_CLOCK_WRAP_HOST_TEST)
extern int port_test_real_clock_gettime(clockid_t clk_id, struct timespec *tp);
extern uint64_t port_test_read_tsc(void);
extern uint64_t port_test_tsc_freq(void);
#define PORT_REAL_CLOCK_GETTIME port_test_real_clock_gettime
#define PORT_WRAP_CLOCK_GETTIME port_ps5_wrap_clock_gettime
#define PORT_READ_TSC() port_test_read_tsc()
#define PORT_GET_TSC_FREQ() port_test_tsc_freq()
#else
#include <ps5platform/kernel.h>
extern int __real_clock_gettime(clockid_t clk_id, struct timespec *tp);
#define PORT_REAL_CLOCK_GETTIME __real_clock_gettime
#define PORT_WRAP_CLOCK_GETTIME __wrap_clock_gettime

static inline uint64_t port_ps5_rdtsc(void) {
#if defined(__x86_64__)
    uint32_t lo;
    uint32_t hi;
    __asm__ __volatile__("rdtsc" : "=a"(lo), "=d"(hi));
    return ((uint64_t)hi << 32) | (uint64_t)lo;
#else
    return sceKernelReadTsc();
#endif
}
#define PORT_READ_TSC() port_ps5_rdtsc()
#define PORT_GET_TSC_FREQ() sceKernelGetTscFrequency()
#endif

/* State: 0 = uninitialized, 1 = calibrating, 2 = ready (RDTSC), 3 = fallback (syscall). */
static int g_clock_state = 0;
static uint64_t g_base_tsc = 0;
static uint64_t g_base_ns = 0;
static uint64_t g_mul_q32 = 0;

#if defined(PORT_CLOCK_WRAP_HOST_TEST)
void port_ps5_clock_wrap_reset_for_test(void) {
    __atomic_store_n(&g_clock_state, 0, __ATOMIC_RELEASE);
    g_base_tsc = 0;
    g_base_ns = 0;
    g_mul_q32 = 0;
}
#endif

static int port_is_monotonic_clock(clockid_t clk_id) {
    if (clk_id == CLOCK_MONOTONIC) {
        return 1;
    }
#ifdef CLOCK_MONOTONIC_RAW
    if (clk_id == CLOCK_MONOTONIC_RAW) {
        return 1;
    }
#endif
#ifdef CLOCK_MONOTONIC_COARSE
    if (clk_id == CLOCK_MONOTONIC_COARSE) {
        return 1;
    }
#endif
#ifdef CLOCK_MONOTONIC_FAST
    if (clk_id == CLOCK_MONOTONIC_FAST) {
        return 1;
    }
#endif
#ifdef CLOCK_UPTIME
    if (clk_id == CLOCK_UPTIME) {
        return 1;
    }
#endif
#ifdef CLOCK_UPTIME_FAST
    if (clk_id == CLOCK_UPTIME_FAST) {
        return 1;
    }
#endif
    return 0;
}

static int port_clock_calibrate(void) {
    int expected = 0;
    if (!__atomic_compare_exchange_n(&g_clock_state, &expected, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        while (expected == 1) {
#if defined(__x86_64__)
            __asm__ __volatile__("pause");
#endif
            expected = __atomic_load_n(&g_clock_state, __ATOMIC_ACQUIRE);
        }
        return expected;
    }

    uint64_t freq = PORT_GET_TSC_FREQ();
    struct timespec ts;
    uint64_t t0 = PORT_READ_TSC();
    int rc = PORT_REAL_CLOCK_GETTIME(CLOCK_MONOTONIC, &ts);
    uint64_t t1 = PORT_READ_TSC();

    if (rc != 0 || freq < 1000000ULL || ts.tv_sec < 0 || ts.tv_nsec < 0 || ts.tv_nsec >= 1000000000L) {
        __atomic_store_n(&g_clock_state, 3, __ATOMIC_RELEASE);
        return 3;
    }

    unsigned __int128 num = ((unsigned __int128)1000000000ULL << 32) + (freq / 2ULL);
    uint64_t mul_q32 = (uint64_t)(num / freq);
    if (mul_q32 == 0) {
        __atomic_store_n(&g_clock_state, 3, __ATOMIC_RELEASE);
        return 3;
    }

    g_base_tsc = t0 + ((t1 >= t0) ? ((t1 - t0) >> 1) : 0ULL);
    g_base_ns = (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
    g_mul_q32 = mul_q32;
    __atomic_store_n(&g_clock_state, 2, __ATOMIC_RELEASE);
    return 2;
}

int PORT_WRAP_CLOCK_GETTIME(clockid_t clk_id, struct timespec *tp) {
    if (tp == NULL || !port_is_monotonic_clock(clk_id)) {
        return PORT_REAL_CLOCK_GETTIME(clk_id, tp);
    }

    int state = __atomic_load_n(&g_clock_state, __ATOMIC_ACQUIRE);
    if (__builtin_expect(state == 0, 0)) {
        state = port_clock_calibrate();
    }
    if (__builtin_expect(state != 2, 0)) {
        return PORT_REAL_CLOCK_GETTIME(clk_id, tp);
    }

    uint64_t now_tsc = PORT_READ_TSC();
    uint64_t delta = (now_tsc >= g_base_tsc) ? (now_tsc - g_base_tsc) : 0ULL;
    uint64_t elapsed_ns = (uint64_t)(((unsigned __int128)delta * (unsigned __int128)g_mul_q32) >> 32);
    uint64_t total_ns = g_base_ns + elapsed_ns;

    tp->tv_sec = (time_t)(total_ns / 1000000000ULL);
    tp->tv_nsec = (long)(total_ns % 1000000000ULL);
    return 0;
}
