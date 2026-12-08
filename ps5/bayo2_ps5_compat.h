/*
 * bayo2-ps5-recomp — PS5 FreeBSD compatibility header force-included for upstream C/C++ runtime TUs.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Keeps third_party/upstream/ 100% immutable while providing minimal POSIX/BSD shims
 * missing or stubbed on PS5 console libc (timegm, tmpfile, readlink, gettid).
 */
#ifndef BAYO2_PS5_COMPAT_H
#define BAYO2_PS5_COMPAT_H

#ifdef __PROSPERO__

#include <limits.h>
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>
#include <ps5platform/libc.h>

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

#ifdef __cplusplus
extern "C" {
#endif

static inline time_t bayo2_ps5_timegm(struct tm *t) {
    long long y = (long long)t->tm_year + 1900LL;
    long long m = (long long)t->tm_mon;
    y += m / 12LL;
    m %= 12LL;
    if (m < 0LL) {
        m += 12LL;
        --y;
    }
    y -= (m < 2LL) ? 1LL : 0LL;
    const long long era = (y >= 0LL ? y : y - 399LL) / 400LL;
    const long long yoe = y - era * 400LL;
    const long long doy = (153LL * (m + (m > 1LL ? -2LL : 10LL)) + 2LL) / 5LL + (long long)t->tm_mday - 1LL;
    const long long doe = yoe * 365LL + yoe / 4LL - yoe / 100LL + doy;
    const long long days = era * 146097LL + doe - 719468LL;
    return (time_t)(days * 86400LL + (long long)t->tm_hour * 3600LL + (long long)t->tm_min * 60LL +
                    (long long)t->tm_sec);
}

static inline FILE *bayo2_ps5_tmpfile(void) {
    return ps5_tmpfile();
}

static inline ssize_t bayo2_ps5_readlink(const char *path, char *buf, size_t bufsiz) {
    return ps5_readlink(path, buf, bufsiz);
}

static inline long bayo2_ps5_gettid(void) {
    return (long)(uintptr_t)pthread_self();
}

#ifdef __cplusplus
}
#endif

#ifndef timegm
#define timegm bayo2_ps5_timegm
#endif

#ifndef tmpfile
#define tmpfile bayo2_ps5_tmpfile
#endif

#ifndef readlink
#define readlink bayo2_ps5_readlink
#endif

#ifndef gettid
#define gettid bayo2_ps5_gettid
#endif

#endif /* __PROSPERO__ */

#endif /* BAYO2_PS5_COMPAT_H */
