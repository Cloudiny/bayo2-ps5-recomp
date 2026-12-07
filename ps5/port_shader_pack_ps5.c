/*
 * ps5-switch-recomp-template — Read-only single-file SPIR-V shader pack loader for PS5.
 * Loads <port_ps5_data_root()>/shader-cache/shader-cache.pack once on first lookup
 * and serves pre-compiled SPIR-V binaries in O(log N) via thread-safe pread().
 *
 * Pack format ("EOWS" v1, little-endian — generic 64-bit hash -> SPIR-V pack):
 *   Header (16 B): char magic[4]="EOWS"; uint32_t version=1; uint32_t count; uint32_t reserved=0;
 *   Index  (count * 24 B, sorted ascending by hash):
 *     uint64_t hash; uint64_t offset; uint32_t size; uint32_t reserved;
 *   Payload: concatenated raw SPIR-V binaries.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

extern const char *port_ps5_data_root(void);

typedef struct {
    uint64_t hash;
    uint64_t offset;
    uint32_t size;
    uint32_t reserved;
} PortSpvPackEntry;

typedef struct {
    char magic[4];
    uint32_t version;
    uint32_t count;
    uint32_t reserved;
} PortSpvPackHeader;

static pthread_once_t g_pack_once = PTHREAD_ONCE_INIT;
static int g_pack_fd = -1;
static PortSpvPackEntry *g_pack_idx = NULL;
static uint32_t g_pack_count = 0;
static uint64_t g_pack_file_size = 0;

static void port_pack_init_once(void) {
    char path[384];
    snprintf(path, sizeof(path), "%s/shader-cache/shader-cache.pack", port_ps5_data_root());
    int fd = open(path, O_RDONLY);
    if (fd < 0) return;

    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size < (off_t)sizeof(PortSpvPackHeader)) {
        close(fd);
        return;
    }

    PortSpvPackHeader hdr;
    if (pread(fd, &hdr, sizeof(hdr), 0) != (ssize_t)sizeof(hdr) ||
        memcmp(hdr.magic, "EOWS", 4) != 0 || hdr.version != 1 || hdr.count == 0) {
        close(fd);
        return;
    }

    uint64_t idx_bytes = (uint64_t)hdr.count * sizeof(PortSpvPackEntry);
    if (sizeof(hdr) + idx_bytes > (uint64_t)st.st_size) {
        close(fd);
        return;
    }

    PortSpvPackEntry *idx = (PortSpvPackEntry *)malloc((size_t)idx_bytes);
    if (!idx) {
        close(fd);
        return;
    }

    size_t done = 0;
    while (done < (size_t)idx_bytes) {
        ssize_t n = pread(fd, (uint8_t *)idx + done, (size_t)idx_bytes - done,
                          (off_t)(sizeof(hdr) + done));
        if (n <= 0) {
            free(idx);
            close(fd);
            return;
        }
        done += (size_t)n;
    }

    g_pack_fd = fd;
    g_pack_idx = idx;
    g_pack_count = hdr.count;
    g_pack_file_size = (uint64_t)st.st_size;
    fprintf(stderr, "[shader-pack] loaded %u pre-compiled SPIR-V shaders from %s (%.1f MiB)\n",
            g_pack_count, path, (double)g_pack_file_size / (1024.0 * 1024.0));
}

uint32_t *port_ps5_shader_pack_load(uint64_t hash, size_t *nwords) {
    pthread_once(&g_pack_once, port_pack_init_once);
    if (g_pack_fd < 0 || !g_pack_idx || g_pack_count == 0) return NULL;

    uint32_t lo = 0, hi = g_pack_count;
    while (lo < hi) {
        uint32_t mid = lo + (hi - lo) / 2;
        uint64_t mh = g_pack_idx[mid].hash;
        if (mh < hash) lo = mid + 1;
        else if (mh > hash) hi = mid;
        else {
            const PortSpvPackEntry *e = &g_pack_idx[mid];
            if (e->size < 20 || (e->size & 3u) != 0 ||
                e->offset + e->size > g_pack_file_size) {
                return NULL;
            }
            uint32_t *buf = (uint32_t *)malloc(e->size);
            if (!buf) return NULL;
            size_t done = 0;
            while (done < e->size) {
                ssize_t n = pread(g_pack_fd, (uint8_t *)buf + done, e->size - done,
                                  (off_t)(e->offset + done));
                if (n <= 0) {
                    free(buf);
                    return NULL;
                }
                done += (size_t)n;
            }
            if (buf[0] != 0x07230203u) {
                free(buf);
                return NULL;
            }
            *nwords = e->size / 4;
            return buf;
        }
    }
    return NULL;
}
