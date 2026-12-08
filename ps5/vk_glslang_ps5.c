/*
 * bayo2-ps5-recomp — PS5 offline SPIR-V shader-pack loader (B2SPACK1).
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Replaces live runtime glslang compilation on PS5: exports ssbu_glsl_to_spirv()
 * and ssbu_spirv_free() backed by O(log N) pread() binary search over
 * shader-cache.pack (B2SPACK1 format, sorted by (FNV-1a 64-bit hash, stage)).
 *
 * Pack lookup probe order:
 *   1. <port_ps5_data_root()>/shader-cache/shader-cache.pack
 *   2. /app0/shader-cache/shader-cache.pack
 */
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef PORT_DATA_SLUG
#define PORT_DATA_SLUG "bayo2-ps5"
#endif

extern const char *port_ps5_data_root(void) __attribute__((weak));

enum {
    B2SPACK_STAGE_VERTEX = 0,
    B2SPACK_STAGE_FRAGMENT = 1,
    B2SPACK_STAGE_COMPUTE = 5,
    B2SPACK_SPIRV_MAGIC = 0x07230203u
};

typedef struct {
    char magic[8];
    uint32_t count;
    uint32_t flags;
} B2SPackHeader;

typedef struct {
    uint64_t hash64;
    uint32_t stage;
    uint32_t spv_size;
    uint64_t spv_offset;
} B2SPackEntry;

#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
_Static_assert(sizeof(B2SPackHeader) == 16, "B2SPACK1 header must be 16 bytes");
_Static_assert(sizeof(B2SPackEntry) == 24, "B2SPACK1 entry must be 24 bytes");
#endif

static pthread_once_t g_pack_once = PTHREAD_ONCE_INIT;
static int g_pack_fd = -1;
static B2SPackEntry *g_pack_idx = NULL;
static uint32_t g_pack_count = 0;
static uint64_t g_pack_file_size = 0;
static uint64_t g_pack_data_start = 0;

static uint64_t b2spack_fnv1a_64(const char *src, size_t len) {
    uint64_t h = 0xcbf29ce484222325ULL;
    for (size_t i = 0; i < len; ++i) {
        h ^= (uint8_t)src[i];
        h *= 0x100000001b3ULL;
    }
    return h;
}

static int b2spack_cmp_key(uint64_t ah, uint32_t as, uint64_t bh, uint32_t bs) {
    if (ah < bh) {
        return -1;
    }
    if (ah > bh) {
        return 1;
    }
    if (as < bs) {
        return -1;
    }
    if (as > bs) {
        return 1;
    }
    return 0;
}

static int b2spack_pread_exact(int fd, void *buf, size_t n, off_t off) {
    uint8_t *dst = (uint8_t *)buf;
    size_t done = 0;
    while (done < n) {
        ssize_t got = pread(fd, dst + done, n - done, off + (off_t)done);
        if (got < 0) {
            if (errno == EINTR) {
                continue;
            }
            return 0;
        }
        if (got == 0) {
            return 0;
        }
        done += (size_t)got;
    }
    return 1;
}

static int b2spack_try_open(const char *path) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) {
        return 0;
    }

    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size < (off_t)sizeof(B2SPackHeader)) {
        close(fd);
        return 0;
    }

    const uint64_t file_size = (uint64_t)st.st_size;
    B2SPackHeader hdr;
    if (!b2spack_pread_exact(fd, &hdr, sizeof(hdr), 0) ||
        memcmp(hdr.magic, "B2SPACK1", 8) != 0 ||
        hdr.flags != 0 ||
        hdr.count == 0) {
        close(fd);
        return 0;
    }

    if (hdr.count > (file_size - sizeof(hdr)) / sizeof(B2SPackEntry)) {
        close(fd);
        return 0;
    }

    const uint64_t idx_bytes = (uint64_t)hdr.count * sizeof(B2SPackEntry);
    B2SPackEntry *idx = (B2SPackEntry *)malloc((size_t)idx_bytes);
    if (!idx) {
        close(fd);
        return 0;
    }

    if (!b2spack_pread_exact(fd, idx, (size_t)idx_bytes, (off_t)sizeof(hdr))) {
        free(idx);
        close(fd);
        return 0;
    }

    for (uint32_t i = 1; i < hdr.count; ++i) {
        if (b2spack_cmp_key(idx[i - 1].hash64, idx[i - 1].stage,
                            idx[i].hash64, idx[i].stage) >= 0) {
            free(idx);
            close(fd);
            return 0;
        }
    }

    g_pack_fd = fd;
    g_pack_idx = idx;
    g_pack_count = hdr.count;
    g_pack_file_size = file_size;
    g_pack_data_start = sizeof(hdr) + idx_bytes;
    return 1;
}

static void b2spack_init_once(void) {
    const char *root = (port_ps5_data_root != NULL) ? port_ps5_data_root() : NULL;
    if (root == NULL || root[0] == '\0') {
        root = "/data/" PORT_DATA_SLUG;
    }

    char path[512];
    int n = snprintf(path, sizeof(path), "%s/shader-cache/shader-cache.pack", root);
    if (n > 0 && (size_t)n < sizeof(path) && b2spack_try_open(path)) {
        return;
    }

    (void)b2spack_try_open("/app0/shader-cache/shader-cache.pack");
}

__attribute__((visibility("default")))
void ssbu_spirv_free(uint32_t *words) {
    free(words);
}

__attribute__((visibility("default")))
int ssbu_glsl_to_spirv(int stage, const char *src, uint32_t **words, size_t *count,
                       char *log, size_t log_size) {
    if (log != NULL && log_size > 0) {
        log[0] = '\0';
    }
    if (words == NULL || count == NULL) {
        if (log != NULL && log_size > 0) {
            snprintf(log, log_size, "B2SPACK1: null output pointer");
        }
        return 0;
    }
    *words = NULL;
    *count = 0;

    if (stage != B2SPACK_STAGE_VERTEX &&
        stage != B2SPACK_STAGE_FRAGMENT &&
        stage != B2SPACK_STAGE_COMPUTE) {
        if (log != NULL && log_size > 0) {
            snprintf(log, log_size,
                     "stage %d is not vertex (0), fragment (1) or compute (5)", stage);
        }
        return 0;
    }

    if (src == NULL) {
        if (log != NULL && log_size > 0) {
            snprintf(log, log_size, "B2SPACK1: null GLSL source");
        }
        return 0;
    }

    pthread_once(&g_pack_once, b2spack_init_once);
    if (g_pack_fd < 0 || g_pack_idx == NULL || g_pack_count == 0) {
        if (log != NULL && log_size > 0) {
            snprintf(log, log_size, "B2SPACK1: shader-cache.pack not loaded");
        }
        return 0;
    }

    const uint64_t hash64 = b2spack_fnv1a_64(src, strlen(src));
    const uint32_t target_stage = (uint32_t)stage;

    uint32_t lo = 0;
    uint32_t hi = g_pack_count;
    while (lo < hi) {
        const uint32_t mid = lo + (hi - lo) / 2u;
        const int cmp = b2spack_cmp_key(g_pack_idx[mid].hash64, g_pack_idx[mid].stage,
                                        hash64, target_stage);
        if (cmp < 0) {
            lo = mid + 1u;
        } else if (cmp > 0) {
            hi = mid;
        } else {
            const B2SPackEntry *e = &g_pack_idx[mid];
            if (e->spv_size < 20u || (e->spv_size & 3u) != 0u ||
                e->spv_offset < g_pack_data_start ||
                e->spv_offset > g_pack_file_size ||
                (uint64_t)e->spv_size > g_pack_file_size - e->spv_offset) {
                if (log != NULL && log_size > 0) {
                    snprintf(log, log_size,
                             "B2SPACK1: corrupt index entry (hash=0x%016llx stage=%d)",
                             (unsigned long long)hash64, stage);
                }
                return 0;
            }

            uint32_t *buf = (uint32_t *)malloc(e->spv_size);
            if (buf == NULL) {
                if (log != NULL && log_size > 0) {
                    snprintf(log, log_size, "B2SPACK1: out of memory (%u bytes)", e->spv_size);
                }
                return 0;
            }

            if (!b2spack_pread_exact(g_pack_fd, buf, e->spv_size, (off_t)e->spv_offset)) {
                free(buf);
                if (log != NULL && log_size > 0) {
                    snprintf(log, log_size, "B2SPACK1: pread failed at offset %llu",
                             (unsigned long long)e->spv_offset);
                }
                return 0;
            }

            if (buf[0] != B2SPACK_SPIRV_MAGIC) {
                free(buf);
                if (log != NULL && log_size > 0) {
                    snprintf(log, log_size, "B2SPACK1: invalid SPIR-V magic");
                }
                return 0;
            }

            *words = buf;
            *count = (size_t)(e->spv_size / 4u);
            return 1;
        }
    }

    if (log != NULL && log_size > 0) {
        snprintf(log, log_size,
                 "B2SPACK1: shader miss (hash=0x%016llx stage=%d)",
                 (unsigned long long)hash64, stage);
    }
    {
        static pthread_mutex_t s_miss_mu = PTHREAD_MUTEX_INITIALIZER;
        static uint32_t s_miss_logged = 0;
        pthread_mutex_lock(&s_miss_mu);
        if (s_miss_logged < 128u) {
            const char *root = (port_ps5_data_root != NULL) ? port_ps5_data_root() : "/data/" PORT_DATA_SLUG;
            char mpath[512];
            snprintf(mpath, sizeof(mpath), "%s/logs/shader_misses.log", root);
            FILE *mf = fopen(mpath, s_miss_logged == 0u ? "w" : "a");
            if (mf) {
                fprintf(mf, "=== MISS #%u stage=%d hash=0x%016llx len=%zu ===\n",
                        s_miss_logged, stage, (unsigned long long)hash64, strlen(src));
                /* Log layout(location=...) lines to identify int_attrs / force_out immediately */
                const char *p = src;
                while ((p = strstr(p, "layout(location")) != NULL) {
                    const char *eol = strchr(p, '\n');
                    size_t ln = eol ? (size_t)(eol - p) : strlen(p);
                    if (ln > 160) ln = 160;
                    fwrite(p, 1, ln, mf);
                    fputc('\n', mf);
                    p += ln;
                }
                fclose(mf);
            }
            ++s_miss_logged;
        }
        pthread_mutex_unlock(&s_miss_mu);
    }
    return 0;
}
