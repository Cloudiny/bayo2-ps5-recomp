/*
 * ps5-switch-recomp-template — PS5 HLE movie:: player with pure-C WebM/EBML demuxer + FFmpeg VP9 decoder.
 *
 * Uses ps5/port_video_ps5.c (libvpx API backed by PS5 SDK kit's multi-threaded
 * libavcodec.a ff_vp9_decoder) and uploads decoded RGBA frames straight into the
 * game's NVN video textures via renderer_upload_rgba().
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>

#include <vpx/vp8dx.h>
#include <vpx/vpx_decoder.h>

#include "hle.h"

#define MOVIE_EOS 4u

typedef struct NvnTexture NvnTexture;
extern void renderer_upload_rgba(NvnTexture *t, const void *rgba, uint32_t w, uint32_t h, uint32_t stride);
extern bool fs_rom_file(const char *rel, uint64_t *size);
extern ssize_t fs_rom_read(const char *rel, void *dst, size_t n, uint64_t off);

/* ---- MediaData (8-byte host pointer handle stored in guest object) ---- */
typedef struct {
    char *key;
    char *sval;
    int64_t ival;
    bool is_str;
} MdEntry;

typedef struct {
    MdEntry e[32];
    int n;
    int width;
    int height;
} MediaData;

static MediaData *md(uint64_t guest) {
    MediaData **p = (MediaData **)(uintptr_t)guest;
    if (!*p) *p = (MediaData *)calloc(1, sizeof(MediaData));
    return *p;
}

static void md_clear(MediaData *m) {
    for (int i = 0; i < m->n; i++) {
        free(m->e[i].key);
        free(m->e[i].sval);
    }
    m->n = 0;
}

static MdEntry *md_slot(MediaData *m, const char *k) {
    for (int i = 0; i < m->n; i++) {
        if (!strcmp(m->e[i].key, k)) return &m->e[i];
    }
    if (m->n >= 32) return NULL;
    MdEntry *e = &m->e[m->n++];
    memset(e, 0, sizeof *e);
    e->key = strdup(k);
    return e;
}

static void md_set_int(MediaData *m, const char *k, int64_t v) {
    MdEntry *e = md_slot(m, k);
    if (e) { e->ival = v; e->is_str = false; }
}

static void md_set_str(MediaData *m, const char *k, const char *v) {
    MdEntry *e = md_slot(m, k);
    if (e) { free(e->sval); e->sval = strdup(v); e->is_str = true; }
}

HLE_FUNC("_ZN5movie9MediaDataC1Ev", md_ctor) {
    *(uint64_t *)(uintptr_t)c->x[0] = (uint64_t)(uintptr_t)calloc(1, sizeof(MediaData));
}

HLE_FUNC("_ZN5movie9MediaDataC1ERKS0_", md_copy) {
    MediaData *src = md(c->x[1]);
    MediaData *dst = (MediaData *)calloc(1, sizeof(MediaData));
    for (int i = 0; i < src->n; i++) {
        dst->e[i].key = strdup(src->e[i].key);
        dst->e[i].sval = src->e[i].sval ? strdup(src->e[i].sval) : NULL;
        dst->e[i].ival = src->e[i].ival;
        dst->e[i].is_str = src->e[i].is_str;
    }
    dst->n = src->n;
    dst->width = src->width;
    dst->height = src->height;
    *(uint64_t *)(uintptr_t)c->x[0] = (uint64_t)(uintptr_t)dst;
}

HLE_FUNC("_ZN5movie9MediaDataD1Ev", md_dtor) {
    MediaData *m = *(MediaData **)(uintptr_t)c->x[0];
    if (m) { md_clear(m); free(m); }
    *(uint64_t *)(uintptr_t)c->x[0] = 0;
}

HLE_FUNC("_ZN5movie9MediaData5ClearEv", md_clear_hle) { md_clear(md(c->x[0])); }

HLE_FUNC("_ZNK5movie9MediaData9FindInt32EPKcPi", md_find_int32) {
    MediaData *m = md(c->x[0]);
    const char *k = (const char *)(uintptr_t)c->x[1];
    for (int i = 0; i < m->n; i++) {
        if (!m->e[i].is_str && !strcmp(m->e[i].key, k)) {
            *(int32_t *)(uintptr_t)c->x[2] = (int32_t)m->e[i].ival;
            c->x[0] = 1;
            return;
        }
    }
    c->x[0] = 0;
}

HLE_FUNC("_ZNK5movie9MediaData10FindStringEPKcPS2_", md_find_string) {
    MediaData *m = md(c->x[0]);
    const char *k = (const char *)(uintptr_t)c->x[1];
    for (int i = 0; i < m->n; i++) {
        if (m->e[i].is_str && !strcmp(m->e[i].key, k)) {
            *(uint64_t *)(uintptr_t)c->x[2] = (uint64_t)(uintptr_t)m->e[i].sval;
            c->x[0] = 1;
            return;
        }
    }
    c->x[0] = 0;
}

/* ---- Buffer ---- */
typedef struct {
    uint64_t base;
    uint64_t capacity;
    int32_t offset;
    int32_t size;
    int64_t i64;
    uint32_t u32;
    int32_t i32;
} MBuffer;

#define BUF(addr) ((MBuffer *)(uintptr_t)(addr))

HLE_FUNC("_ZN5movie6BufferC1Ev", buf_ctor) { memset(BUF(c->x[0]), 0, sizeof(MBuffer)); }
HLE_FUNC("_ZN5movie6BufferC1EPvm", buf_ctor_ext) {
    MBuffer *b = BUF(c->x[0]);
    memset(b, 0, sizeof *b);
    b->base = c->x[1];
    b->capacity = c->x[2];
    b->size = (int32_t)c->x[2];
}
HLE_FUNC("_ZN5movie6BufferC1Em", buf_ctor_alloc) {
    MBuffer *b = BUF(c->x[0]);
    memset(b, 0, sizeof *b);
    b->base = (uint64_t)(uintptr_t)calloc(1, (size_t)c->x[1] + 64u);
    b->capacity = c->x[1];
    b->size = (int32_t)c->x[1];
}
HLE_FUNC("_ZN5movie6BufferC1ERKS0_", buf_copy) { *BUF(c->x[0]) = *BUF(c->x[1]); }
HLE_FUNC("_ZN5movie6BufferaSERKS0_", buf_assign) { *BUF(c->x[0]) = *BUF(c->x[1]); }
HLE_FUNC("_ZN5movie6BufferD1Ev", buf_dtor) { (void)c; }
HLE_FUNC("_ZNK5movie6Buffer4BaseEv", buf_base) { c->x[0] = BUF(c->x[0])->base; }
HLE_FUNC("_ZNK5movie6Buffer4SizeEv", buf_size) { c->x[0] = (uint32_t)BUF(c->x[0])->size; }
HLE_FUNC("_ZNK5movie6Buffer6OffsetEv", buf_offset) { c->x[0] = (uint32_t)BUF(c->x[0])->offset; }
HLE_FUNC("_ZNK5movie6Buffer8CapacityEv", buf_capacity) { c->x[0] = BUF(c->x[0])->capacity; }
HLE_FUNC("_ZN5movie6Buffer8SetRangeEii", buf_set_range) {
    BUF(c->x[0])->offset = (int32_t)c->x[1];
    BUF(c->x[0])->size = (int32_t)c->x[2];
}
HLE_FUNC("_ZN5movie6Buffer18SetDataAndCapacityEPvm", buf_set_data) {
    MBuffer *b = BUF(c->x[0]);
    b->base = c->x[1];
    b->capacity = c->x[2];
}
HLE_FUNC("_ZN5movie6Buffer12SetInt64DataEl", buf_set_i64) { BUF(c->x[0])->i64 = (int64_t)c->x[1]; }
HLE_FUNC("_ZNK5movie6Buffer12GetInt64DataEv", buf_get_i64) { c->x[0] = (uint64_t)BUF(c->x[0])->i64; }
HLE_FUNC("_ZN5movie6Buffer13SetUint32DataEj", buf_set_u32) { BUF(c->x[0])->u32 = (uint32_t)c->x[1]; }
HLE_FUNC("_ZNK5movie6Buffer13GetUint32DataEv", buf_get_u32) { c->x[0] = BUF(c->x[0])->u32; }
HLE_FUNC("_ZN5movie6Buffer12SetInt32DataEi", buf_set_i32) { BUF(c->x[0])->i32 = (int32_t)c->x[1]; }

HLE_FUNC("_ZN5movie12SetAllocatorEPFPvmmS0_EPFvS0_S0_EPFS0_S0_mS0_ES0_", movie_set_allocator) { (void)c; }
HLE_FUNC("_ZN5movie17SetThreadPriorityEi", movie_set_thread_priority) { (void)c; }
HLE_FUNC("_ZN5movie17GetThreadPriorityEv", movie_get_thread_priority) { c->x[0] = 16; }

/* ---- Guest event helpers ---- */
static void signal_guest_event(Cpu *c, uint64_t event) {
    if (!event) return;
    static uint64_t sym = 0;
    if (!sym) sym = guest_sym("_ZN2nn2os11SignalEventEPNS0_9EventTypeE");
    if (!sym) return;
    uint64_t saved[8];
    memcpy(saved, c->x, sizeof saved);
    c->x[0] = event;
    guest_call(c, sym);
    memcpy(c->x, saved, sizeof saved);
}

static void clear_guest_event(Cpu *c, uint64_t event) {
    if (!event) return;
    static uint64_t sym = 0;
    if (!sym) sym = guest_sym("_ZN2nn2os10ClearEventEPNS0_9EventTypeE");
    if (!sym) return;
    uint64_t saved[8];
    memcpy(saved, c->x, sizeof saved);
    c->x[0] = event;
    guest_call(c, sym);
    memcpy(c->x, saved, sizeof saved);
}

static uint64_t g_ex_vt = 0;
static uint64_t g_dec_vt = 0;
static pthread_mutex_t g_ex_lock = PTHREAD_MUTEX_INITIALIZER;

static void *self_state(Cpu *c) { return (void *)(uintptr_t)((uint64_t *)(uintptr_t)c->x[0])[1]; }
static void movie_stub_ok(Cpu *c) { c->x[0] = 0; }

static uint64_t make_stub_vtable(const HostFn *fns, int n, HostFn fallback, const char *prefix) {
    uint64_t *t = (uint64_t *)hle_alloc(64 * sizeof(uint64_t));
    char name[96];
    for (int i = 0; i < 64; i++) {
        snprintf(name, sizeof(name), "<%s slot %d>", prefix, i);
        HostFn fn = (i < n && fns[i]) ? fns[i] : fallback;
        t[i] = hle_register(name, fn);
    }
    return (uint64_t)(uintptr_t)t;
}

/* ---- Pure-C Buffered WebM / EBML Demuxer ---- */
#define WEBM_BUF_SZ (256u * 1024u)

typedef struct {
    FILE *fp;
    bool use_rom;
    char rom_rel[512];
    uint64_t file_size;
    uint64_t pos;

    uint8_t *rbuf;
    uint64_t rbuf_off;
    size_t rbuf_len;

    uint64_t tc_scale;          /* ns per tick (default 1,000,000 = 1 ms) */
    int64_t duration_us;
    int video_track;            /* Matroska TrackNumber (default 1) */
    int width;
    int height;
    uint64_t first_cluster_off;
    uint64_t cluster_tc;
    uint64_t cluster_end;       /* UINT64_MAX if unknown size */

    uint8_t *pkt_buf;
    size_t pkt_cap;
    size_t pkt_len;
    int64_t pkt_pts_us;
    bool have_pkt;
    bool eof;
} Ps5Extractor;

static void webm_close_io(Ps5Extractor *e) {
    if (e->fp) { fclose(e->fp); e->fp = NULL; }
    free(e->rbuf); e->rbuf = NULL;
    free(e->pkt_buf); e->pkt_buf = NULL;
    e->pkt_cap = e->pkt_len = 0;
    e->rbuf_len = 0;
    e->use_rom = false;
}

static bool webm_read_at(Ps5Extractor *e, uint64_t off, void *dst, size_t n) {
    if (off + n > e->file_size) return false;
    uint8_t *out = (uint8_t *)dst;
    while (n > 0) {
        if (off >= e->rbuf_off && off < e->rbuf_off + e->rbuf_len) {
            size_t avail = (size_t)(e->rbuf_off + e->rbuf_len - off);
            size_t take = n < avail ? n : avail;
            memcpy(out, e->rbuf + (off - e->rbuf_off), take);
            out += take;
            off += take;
            n -= take;
            continue;
        }
        size_t to_read = WEBM_BUF_SZ;
        if (off + to_read > e->file_size) to_read = (size_t)(e->file_size - off);
        ssize_t got = -1;
        if (e->fp) {
            if (fseeko(e->fp, (off_t)off, SEEK_SET) == 0) {
                got = (ssize_t)fread(e->rbuf, 1, to_read, e->fp);
            }
        } else if (e->use_rom) {
            got = fs_rom_read(e->rom_rel, e->rbuf, to_read, off);
        }
        if (got <= 0) return false;
        e->rbuf_off = off;
        e->rbuf_len = (size_t)got;
    }
    return true;
}

static bool webm_read(Ps5Extractor *e, void *dst, size_t n) {
    if (!webm_read_at(e, e->pos, dst, n)) return false;
    e->pos += n;
    return true;
}

static bool webm_read_u8(Ps5Extractor *e, uint8_t *out) {
    return webm_read(e, out, 1);
}

static bool webm_read_id(Ps5Extractor *e, uint32_t *out_id) {
    uint8_t b0 = 0;
    if (!webm_read_u8(e, &b0) || b0 == 0) return false;
    int len = 1;
    uint8_t mask = 0x80;
    while (len <= 4 && !(b0 & mask)) { len++; mask >>= 1; }
    if (len > 4) return false;
    uint32_t id = b0;
    for (int i = 1; i < len; i++) {
        uint8_t b = 0;
        if (!webm_read_u8(e, &b)) return false;
        id = (id << 8) | b;
    }
    *out_id = id;
    return true;
}

static bool webm_read_vint(Ps5Extractor *e, uint64_t *out_val, bool *out_unknown) {
    uint8_t b0 = 0;
    if (!webm_read_u8(e, &b0) || b0 == 0) return false;
    int len = 1;
    uint8_t mask = 0x80;
    while (len <= 8 && !(b0 & mask)) { len++; mask >>= 1; }
    if (len > 8) return false;
    uint64_t val = b0 & (mask - 1u);
    uint64_t all_ones = (uint64_t)(mask - 1u);
    for (int i = 1; i < len; i++) {
        uint8_t b = 0;
        if (!webm_read_u8(e, &b)) return false;
        val = (val << 8) | b;
        all_ones = (all_ones << 8) | 0xFFu;
    }
    *out_val = val;
    if (out_unknown) *out_unknown = (val == all_ones);
    return true;
}

static bool webm_read_uint(Ps5Extractor *e, uint64_t sz, uint64_t *out) {
    if (sz > 8) return false;
    uint64_t v = 0;
    for (uint64_t i = 0; i < sz; i++) {
        uint8_t b = 0;
        if (!webm_read_u8(e, &b)) return false;
        v = (v << 8) | b;
    }
    *out = v;
    return true;
}

static bool webm_read_float(Ps5Extractor *e, uint64_t sz, double *out) {
    if (sz == 4) {
        uint64_t u = 0;
        if (!webm_read_uint(e, 4, &u)) return false;
        uint32_t u32 = (uint32_t)u;
        float f = 0.0f;
        memcpy(&f, &u32, 4);
        *out = (double)f;
        return true;
    }
    if (sz == 8) {
        uint64_t u = 0;
        if (!webm_read_uint(e, 8, &u)) return false;
        double d = 0.0;
        memcpy(&d, &u, 8);
        *out = d;
        return true;
    }
    e->pos += sz;
    *out = 0.0;
    return true;
}

static void webm_parse_headers(Ps5Extractor *e) {
    e->tc_scale = 1000000ull;
    e->duration_us = 0;
    e->video_track = 1;
    e->width = 1920;
    e->height = 1080;
    e->first_cluster_off = 0;
    e->pos = 0;

    while (e->pos < e->file_size) {
        uint64_t elem_start = e->pos;
        uint32_t id = 0;
        uint64_t sz = 0;
        bool unk = false;
        if (!webm_read_id(e, &id) || !webm_read_vint(e, &sz, &unk)) break;
        uint64_t body_end = unk ? e->file_size : (e->pos + sz);

        if (id == 0x1A45DFA3u) { /* EBML header */
            e->pos = body_end;
        } else if (id == 0x18538067u) { /* Segment: enter */
            continue;
        } else if (id == 0x1549A966u) { /* Info */
            while (e->pos < body_end) {
                uint32_t cid = 0; uint64_t csz = 0;
                if (!webm_read_id(e, &cid) || !webm_read_vint(e, &csz, NULL)) break;
                if (cid == 0x2AD7B1u) {
                    (void)webm_read_uint(e, csz, &e->tc_scale);
                } else if (cid == 0x4489u) {
                    double dur = 0.0;
                    if (webm_read_float(e, csz, &dur) && dur > 0.0) {
                        e->duration_us = (int64_t)(dur * (double)e->tc_scale / 1000.0);
                    }
                } else {
                    e->pos += csz;
                }
            }
            e->pos = body_end;
        } else if (id == 0x1654AE6Bu) { /* Tracks */
            while (e->pos < body_end) {
                uint32_t tid = 0; uint64_t tsz = 0;
                if (!webm_read_id(e, &tid) || !webm_read_vint(e, &tsz, NULL)) break;
                uint64_t tend = e->pos + tsz;
                if (tid == 0xAEu) { /* TrackEntry */
                    uint64_t tnum = 0, ttype = 0, pw = 0, ph = 0;
                    while (e->pos < tend) {
                        uint32_t fid = 0; uint64_t fsz = 0;
                        if (!webm_read_id(e, &fid) || !webm_read_vint(e, &fsz, NULL)) break;
                        uint64_t fend = e->pos + fsz;
                        if (fid == 0xD7u) (void)webm_read_uint(e, fsz, &tnum);
                        else if (fid == 0x83u) (void)webm_read_uint(e, fsz, &ttype);
                        else if (fid == 0xE0u) { /* Video */
                            while (e->pos < fend) {
                                uint32_t vid = 0; uint64_t vsz = 0;
                                if (!webm_read_id(e, &vid) || !webm_read_vint(e, &vsz, NULL)) break;
                                if (vid == 0xB0u) (void)webm_read_uint(e, vsz, &pw);
                                else if (vid == 0xBAu) (void)webm_read_uint(e, vsz, &ph);
                                else e->pos += vsz;
                            }
                        }
                        e->pos = fend;
                    }
                    if (ttype == 1) {
                        if (tnum > 0) e->video_track = (int)tnum;
                        if (pw > 0 && ph > 0) { e->width = (int)pw; e->height = (int)ph; }
                    }
                }
                e->pos = tend;
            }
            e->pos = body_end;
        } else if (id == 0x1F43B675u) { /* First Cluster! */
            e->first_cluster_off = elem_start;
            e->pos = elem_start;
            break;
        } else {
            e->pos = body_end;
        }
    }
    e->cluster_end = 0;
    e->cluster_tc = 0;
}

static bool webm_read_block_payload(Ps5Extractor *e, uint64_t block_end) {
    uint64_t track = 0;
    if (!webm_read_vint(e, &track, NULL)) { e->pos = block_end; return false; }
    uint8_t hdr[3];
    if (e->pos + 3 > block_end || !webm_read(e, hdr, 3)) { e->pos = block_end; return false; }
    int16_t rel_tc = (int16_t)(((uint16_t)hdr[0] << 8) | hdr[1]);
    if ((int)track != e->video_track) {
        e->pos = block_end;
        return false;
    }
    size_t pay_len = (size_t)(block_end - e->pos);
    if (pay_len == 0) { e->pos = block_end; return false; }
    if (pay_len > e->pkt_cap) {
        size_t ncap = (pay_len + 65535u) & ~65535u;
        uint8_t *nb = (uint8_t *)realloc(e->pkt_buf, ncap);
        if (!nb) { e->pos = block_end; return false; }
        e->pkt_buf = nb;
        e->pkt_cap = ncap;
    }
    if (!webm_read(e, e->pkt_buf, pay_len)) { e->pos = block_end; return false; }
    int64_t tc_ticks = (int64_t)e->cluster_tc + (int64_t)rel_tc;
    if (tc_ticks < 0) tc_ticks = 0;
    e->pkt_len = pay_len;
    e->pkt_pts_us = (tc_ticks * (int64_t)(e->tc_scale / 1000ull));
    e->have_pkt = true;
    return true;
}

static void webm_fill(Ps5Extractor *e) {
    if (e->have_pkt || e->eof) return;
    if (e->first_cluster_off == 0) { e->eof = true; return; }

    while (e->pos < e->file_size) {
        uint32_t id = 0;
        uint64_t sz = 0;
        bool unk = false;
        if (!webm_read_id(e, &id) || !webm_read_vint(e, &sz, &unk)) {
            e->eof = true;
            return;
        }
        uint64_t body_end = unk ? e->file_size : (e->pos + sz);
        if (body_end > e->file_size) body_end = e->file_size;

        if (id == 0x1F43B675u) { /* Cluster */
            e->cluster_end = body_end;
            e->cluster_tc = 0;
            continue;
        } else if (id == 0xE7u) { /* Cluster Timecode */
            (void)webm_read_uint(e, sz, &e->cluster_tc);
            e->pos = body_end;
        } else if (id == 0xA3u) { /* SimpleBlock */
            if (webm_read_block_payload(e, body_end)) return;
        } else if (id == 0xA0u) { /* BlockGroup */
            bool got = false;
            while (e->pos < body_end) {
                uint32_t bid = 0; uint64_t bsz = 0;
                if (!webm_read_id(e, &bid) || !webm_read_vint(e, &bsz, NULL)) break;
                uint64_t bend = e->pos + bsz;
                if (bend > body_end) bend = body_end;
                if (bid == 0xA1u && !got) {
                    got = webm_read_block_payload(e, bend);
                }
                e->pos = bend;
            }
            e->pos = body_end;
            if (got) return;
        } else {
            e->pos = body_end;
        }
    }
    e->eof = true;
}

/* ---- Extractor virtual methods ---- */
static void ex_set_data_source(Cpu *c) {
    Ps5Extractor *e = (Ps5Extractor *)self_state(c);
    const char *path = (const char *)(uintptr_t)c->x[2];
    const char *rel = (path && strstr(path, ":/")) ? (strstr(path, ":/") + 2) : path;
    webm_close_io(e);
    e->have_pkt = false;
    e->eof = false;
    e->rbuf = (uint8_t *)malloc(WEBM_BUF_SZ);
    if (!e->rbuf) { c->x[0] = 1; return; }

    char host[1024];
    snprintf(host, sizeof host, "%s/%s", g_romfs_dir, rel ? rel : "");
    FILE *fp = fopen(host, "rb");
    if (fp) {
        fseeko(fp, 0, SEEK_END);
        off_t fsz = ftello(fp);
        fseeko(fp, 0, SEEK_SET);
        if (fsz > 0) {
            e->fp = fp;
            e->file_size = (uint64_t)fsz;
        } else {
            fclose(fp);
        }
    }
    if (!e->fp && rel && strlen(rel) < sizeof(e->rom_rel)) {
        uint64_t rsz = 0;
        if (fs_rom_file(rel, &rsz) && rsz > 0) {
            e->use_rom = true;
            strcpy(e->rom_rel, rel);
            e->file_size = rsz;
        }
    }
    if (!e->fp && !e->use_rom) {
        fprintf(stderr, "[movie-ps5] cannot open %s\n", host);
        webm_close_io(e);
        c->x[0] = 1;
        return;
    }
    webm_parse_headers(e);
    fprintf(stderr, "[movie-ps5] open %s (%dx%d, cluster@%llu, size=%llu)\n",
            rel ? rel : "(null)", e->width, e->height,
            (unsigned long long)e->first_cluster_off, (unsigned long long)e->file_size);
    c->x[0] = (e->first_cluster_off > 0) ? 0 : 1;
}

static void ex_get_track_count(Cpu *c) {
    Ps5Extractor *e = (Ps5Extractor *)self_state(c);
    if (c->x[1]) *(int32_t *)(uintptr_t)c->x[1] = (e && e->first_cluster_off > 0) ? 1 : 0;
    c->x[0] = 0;
}

static void ex_get_track_config(Cpu *c) {
    Ps5Extractor *e = (Ps5Extractor *)self_state(c);
    int idx = (int)c->x[1];
    MediaData *m = md(c->x[2]);
    md_clear(m);
    if (!e || idx != 0) { c->x[0] = 1; return; }
    m->width = e->width;
    m->height = e->height;
    md_set_str(m, "mime", "video/x-vnd.on2.vp9");
    md_set_int(m, "width", e->width);
    md_set_int(m, "height", e->height);
    md_set_int(m, "frame-rate", 60);
    if (e->duration_us > 0) md_set_int(m, "durationUs", e->duration_us);
    c->x[0] = 0;
}

static void ex_seek(Cpu *c) {
    Ps5Extractor *e = (Ps5Extractor *)self_state(c);
    if (!e || e->first_cluster_off == 0) { c->x[0] = 1; return; }
    e->pos = e->first_cluster_off;
    e->cluster_tc = 0;
    e->have_pkt = false;
    e->eof = false;
    c->x[0] = 0;
}

static void ex_get_sample_track(Cpu *c) {
    Ps5Extractor *e = (Ps5Extractor *)self_state(c);
    webm_fill(e);
    if (!e->have_pkt) { c->x[0] = 1; return; }
    if (c->x[1]) *(uint64_t *)(uintptr_t)c->x[1] = 0;
    c->x[0] = 0;
}

static void ex_read(Cpu *c) {
    Ps5Extractor *e = (Ps5Extractor *)self_state(c);
    MBuffer *b = BUF(c->x[1]);
    webm_fill(e);
    if (!e->have_pkt) { c->x[0] = 1; return; }
    size_t n = e->pkt_len;
    if (n > b->capacity) n = (size_t)b->capacity;
    if (b->base && n > 0) memcpy((void *)(uintptr_t)b->base, e->pkt_buf, n);
    b->offset = 0;
    b->size = (int32_t)n;
    c->x[0] = 0;
}

static void ex_advance(Cpu *c) {
    Ps5Extractor *e = (Ps5Extractor *)self_state(c);
    e->have_pkt = false;
    c->x[0] = 0;
}

static void ex_get_sample_time(Cpu *c) {
    Ps5Extractor *e = (Ps5Extractor *)self_state(c);
    webm_fill(e);
    if (!e->have_pkt) { c->x[0] = 1; return; }
    if (c->x[1]) *(int64_t *)(uintptr_t)c->x[1] = e->pkt_pts_us;
    c->x[0] = 0;
}

static void ex_cached_duration(Cpu *c) {
    Ps5Extractor *e = (Ps5Extractor *)self_state(c);
    int64_t dur = (e && e->duration_us > 0) ? e->duration_us : (INT64_MAX / 4);
    if (c->x[1]) *(int64_t *)(uintptr_t)c->x[1] = 1;
    if (c->x[2]) *(int64_t *)(uintptr_t)c->x[2] = dur;
    c->x[0] = 0;
}

static void ex_dtor(Cpu *c) {
    Ps5Extractor *e = (Ps5Extractor *)self_state(c);
    if (e) webm_close_io(e);
    c->x[0] = 0;
}

#define EX_LOCKED(fn) \
    static void fn##_l(Cpu *c) { pthread_mutex_lock(&g_ex_lock); fn(c); pthread_mutex_unlock(&g_ex_lock); }
EX_LOCKED(ex_dtor)
EX_LOCKED(ex_get_track_count)
EX_LOCKED(ex_get_track_config)
EX_LOCKED(ex_seek)
EX_LOCKED(ex_get_sample_track)
EX_LOCKED(ex_read)
EX_LOCKED(ex_advance)
EX_LOCKED(ex_get_sample_time)
EX_LOCKED(ex_cached_duration)
EX_LOCKED(ex_set_data_source)

HLE_FUNC("_ZN5movie9ExtractorC1ENS_13ContainerTypeE", movie_extractor_ctor) {
    uint64_t vt = g_ex_vt;
    if (!vt) {
        static const HostFn f[16] = {
            ex_dtor_l,           /* 0: dtor */
            ex_dtor_l,           /* 1: deleting dtor */
            movie_stub_ok,       /* 2 */
            movie_stub_ok,       /* 3 */
            ex_get_track_count_l,/* 4: GetTrackCount */
            ex_get_track_config_l,/* 5: GetTrackConfiguration */
            movie_stub_ok,       /* 6: SelectTrack */
            movie_stub_ok,       /* 7 */
            ex_seek_l,           /* 8: SeekTo */
            ex_get_sample_track_l,/* 9: GetSampleTrackIndex */
            ex_read_l,           /* 10: Read */
            ex_advance_l,        /* 11: Advance */
            ex_get_sample_time_l,/* 12: GetSampleTime */
            movie_stub_ok,       /* 13 */
            ex_cached_duration_l,/* 14: GetCachedDuration */
            ex_set_data_source_l /* 15: SetDataSource */
        };
        vt = g_ex_vt = make_stub_vtable(f, 16, movie_stub_ok, "Extractor");
    }
    uint64_t *self = (uint64_t *)(uintptr_t)c->x[0];
    Ps5Extractor *e = (Ps5Extractor *)calloc(1, sizeof *e);
    self[0] = vt;
    self[1] = (uint64_t)(uintptr_t)e;
}

/* ---- VP9 Decoder (vpx_codec_vp9_dx -> libavcodec.a ff_vp9_decoder) ---- */
#define NIN 4
#define NOUT 4

typedef struct {
    int idx;
    int64_t time;
    uint32_t flags;
} OutReady;

typedef struct {
    pthread_mutex_t lock;
    vpx_codec_ctx_t vpx;
    bool vpx_init;
    int width;
    int height;
    int stride;
    uint64_t events[4];
    bool stopped;

    uint8_t *in_mem[NIN];
    uint32_t in_cap;
    bool in_busy[NIN];

    uint8_t *out_rgba[NOUT];
    bool out_busy[NOUT];
    uint32_t out_size[NOUT];

    OutReady ready[NOUT * 2];
    int nready;
} Ps5Decoder;

/* Pool HLE input buffers so reboots / movie restarts don't leak HLE heap. */
static struct { uint8_t *mem; uint32_t size; } g_buf_pool[32];
static int g_nbuf_pool = 0;
static pthread_mutex_t g_pool_lock = PTHREAD_MUTEX_INITIALIZER;

static uint8_t *buf_get(uint32_t size) {
    pthread_mutex_lock(&g_pool_lock);
    for (int i = 0; i < g_nbuf_pool; i++) {
        if (g_buf_pool[i].size == size) {
            uint8_t *m = g_buf_pool[i].mem;
            g_buf_pool[i] = g_buf_pool[--g_nbuf_pool];
            pthread_mutex_unlock(&g_pool_lock);
            return m;
        }
    }
    pthread_mutex_unlock(&g_pool_lock);
    return (uint8_t *)hle_alloc(size);
}

static void buf_put(uint8_t *m, uint32_t size) {
    if (!m) return;
    pthread_mutex_lock(&g_pool_lock);
    if (g_nbuf_pool < 32) {
        g_buf_pool[g_nbuf_pool].mem = m;
        g_buf_pool[g_nbuf_pool].size = size;
        g_nbuf_pool++;
    }
    pthread_mutex_unlock(&g_pool_lock);
}

RT_ON_RESET(movie_ps5_reset) {
    g_ex_vt = 0;
    g_dec_vt = 0;
    g_nbuf_pool = 0;
}

static inline uint8_t clamp_u8(int v) {
    return (uint8_t)(v < 0 ? 0 : (v > 255 ? 255 : v));
}

/* Fast integer BT.709 I420 -> RGBA8888 conversion */
static void i420_to_rgba(const vpx_image_t *img, uint8_t *dst, int w, int h) {
    const uint8_t *y_plane = img->planes[VPX_PLANE_Y];
    const uint8_t *u_plane = img->planes[VPX_PLANE_U];
    const uint8_t *v_plane = img->planes[VPX_PLANE_V];
    int ys = img->stride[VPX_PLANE_Y];
    int us = img->stride[VPX_PLANE_U];
    int vs = img->stride[VPX_PLANE_V];

    for (int y = 0; y < h; y++) {
        const uint8_t *yr = y_plane + y * ys;
        const uint8_t *ur = u_plane + (y >> 1) * us;
        const uint8_t *vr = v_plane + (y >> 1) * vs;
        uint8_t *out = dst + (size_t)y * (size_t)w * 4u;
        for (int x = 0; x < w; x += 2) {
            int cb = (int)ur[x >> 1] - 128;
            int cr = (int)vr[x >> 1] - 128;
            int r_add = (459 * cr) >> 8;
            int g_add = (-55 * cb - 136 * cr) >> 8;
            int b_add = (541 * cb) >> 8;

            int y0 = ((int)yr[x] - 16) * 298 >> 8;
            out[0] = clamp_u8(y0 + r_add);
            out[1] = clamp_u8(y0 + g_add);
            out[2] = clamp_u8(y0 + b_add);
            out[3] = 255;

            int y1 = ((int)yr[x + 1] - 16) * 298 >> 8;
            out[4] = clamp_u8(y1 + r_add);
            out[5] = clamp_u8(y1 + g_add);
            out[6] = clamp_u8(y1 + b_add);
            out[7] = 255;
            out += 8;
        }
    }
}

static void dec_signal(Cpu *c, Ps5Decoder *d, int i) {
    pthread_mutex_lock(&d->lock);
    bool active = !d->stopped;
    uint64_t ev = d->events[i];
    pthread_mutex_unlock(&d->lock);
    if (active && ev) signal_guest_event(c, ev);
}

static void dec_output_format(Ps5Decoder *d, MediaData *m) {
    md_clear(m);
    int w = d && d->width > 0 ? d->width : 1920;
    int h = d && d->height > 0 ? d->height : 1080;
    int stride = (w + 255) & ~255;
    md_set_str(m, "mime", "video/raw");
    md_set_int(m, "width", w);
    md_set_int(m, "height", h);
    md_set_int(m, "nv12-y-stride", stride);
    md_set_int(m, "nv12-y-offset", 0);
    md_set_int(m, "nv12-uv-offset", stride * ((h + 15) & ~15));
    md_set_int(m, "nv12-colorspace", 0);
}

static void dec_configure(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    MediaData *m = md(c->x[1]);
    d->width = (m && m->width > 0) ? m->width : 1920;
    d->height = (m && m->height > 0) ? m->height : 1080;
    d->stride = (d->width + 255) & ~255;

    vpx_codec_dec_cfg_t cfg = { .threads = 4, .w = (unsigned)d->width, .h = (unsigned)d->height };
    if (vpx_codec_dec_init(&d->vpx, vpx_codec_vp9_dx(), &cfg, 0) != VPX_CODEC_OK) {
        fprintf(stderr, "[movie-ps5] vpx_codec_dec_init failed: %s\n", vpx_codec_error_detail(&d->vpx));
        c->x[0] = 1;
        return;
    }
    d->vpx_init = true;
    d->in_cap = 2u << 20;
    for (int i = 0; i < NIN; i++) d->in_mem[i] = buf_get(d->in_cap);
    size_t rgba_sz = (size_t)d->width * (size_t)d->height * 4u;
    for (int i = 0; i < NOUT; i++) d->out_rgba[i] = (uint8_t *)calloc(1, rgba_sz);
    fprintf(stderr, "[movie-ps5] VP9 decoder configured: %dx%d\n", d->width, d->height);
    c->x[0] = 0;
}

static void dec_register_events(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    if (d && c->x[1]) memcpy(d->events, (void *)(uintptr_t)c->x[1], sizeof d->events);
    c->x[0] = 0;
}

static void dec_get_output_format(Cpu *c) {
    dec_output_format((Ps5Decoder *)self_state(c), md(c->x[1]));
    c->x[0] = 0;
}

static void dec_get_output_buffer_format(Cpu *c) {
    dec_output_format((Ps5Decoder *)self_state(c), md(c->x[2]));
    c->x[0] = 0;
}

static void dec_start(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    if (d) {
        pthread_mutex_lock(&d->lock);
        d->stopped = false;
        d->nready = 0;
        for (int i = 0; i < NIN; i++) d->in_busy[i] = false;
        for (int i = 0; i < NOUT; i++) d->out_busy[i] = false;
        pthread_mutex_unlock(&d->lock);
        dec_signal(c, d, 0);
    }
    c->x[0] = 0;
}

static void dec_stop(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    if (d) {
        pthread_mutex_lock(&d->lock);
        bool was_running = !d->stopped;
        d->stopped = true;
        uint64_t evs[4];
        memcpy(evs, d->events, sizeof evs);
        pthread_mutex_unlock(&d->lock);
        if (was_running) {
            for (int i = 0; i < 4; i++) clear_guest_event(c, evs[i]);
        }
    }
    c->x[0] = 0;
}

static void dec_dtor(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    if (!d) { c->x[0] = 0; return; }
    dec_stop(c);
    pthread_mutex_lock(&d->lock);
    if (d->vpx_init) {
        vpx_codec_destroy(&d->vpx);
        d->vpx_init = false;
    }
    for (int i = 0; i < NIN; i++) {
        buf_put(d->in_mem[i], d->in_cap);
        d->in_mem[i] = NULL;
    }
    for (int i = 0; i < NOUT; i++) {
        free(d->out_rgba[i]);
        d->out_rgba[i] = NULL;
    }
    pthread_mutex_unlock(&d->lock);
    c->x[0] = 0;
}

static void dec_acquire_input(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    if (!d) { c->x[0] = 1; return; }
    pthread_mutex_lock(&d->lock);
    int out_free = 0;
    for (int i = 0; i < NOUT; i++) if (!d->out_busy[i]) out_free++;
    if (out_free < 1) {
        pthread_mutex_unlock(&d->lock);
        c->x[0] = 1;
        return;
    }
    int idx = -1, free_n = 0;
    for (int i = 0; i < NIN; i++) {
        if (!d->in_busy[i]) {
            if (idx < 0) idx = i;
            else free_n++;
        }
    }
    if (idx >= 0) d->in_busy[idx] = true;
    pthread_mutex_unlock(&d->lock);
    if (idx < 0) { c->x[0] = 1; return; }
    if (c->x[1]) *(int32_t *)(uintptr_t)c->x[1] = idx;
    if (c->x[2]) *(int32_t *)(uintptr_t)c->x[2] = free_n;
    c->x[0] = 0;
}

static void dec_get_input_buffer(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    int i = (int)c->x[1];
    MBuffer *b = BUF(c->x[2]);
    if (!d || i < 0 || i >= NIN) { c->x[0] = 1; return; }
    memset(b, 0, sizeof *b);
    b->base = (uint64_t)(uintptr_t)d->in_mem[i];
    b->capacity = d->in_cap;
    c->x[0] = 0;
}

static void dec_send_input(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    int idx = (int)c->x[1];
    int off = (int)c->x[2];
    int size = (int)c->x[3];
    int64_t pts = (int64_t)c->x[4];
    uint32_t flags = (uint32_t)c->x[5];

    bool produced = false;
    pthread_mutex_lock(&d->lock);
    if (d->vpx_init && size > 0 && idx >= 0 && idx < NIN && d->in_mem[idx]) {
        if (vpx_codec_decode(&d->vpx, d->in_mem[idx] + off, (unsigned int)size, NULL, 0) == VPX_CODEC_OK) {
            vpx_codec_iter_t iter = NULL;
            vpx_image_t *img = NULL;
            while ((img = vpx_codec_get_frame(&d->vpx, &iter)) != NULL) {
                int slot = -1;
                for (int s = 0; s < NOUT; s++) if (!d->out_busy[s]) { slot = s; break; }
                if (slot >= 0 && d->out_rgba[slot]) {
                    int w = (int)img->d_w < d->width ? (int)img->d_w : d->width;
                    int h = (int)img->d_h < d->height ? (int)img->d_h : d->height;
                    i420_to_rgba(img, d->out_rgba[slot], w, h);
                    d->out_busy[slot] = true;
                    d->out_size[slot] = (uint32_t)((size_t)w * (size_t)h * 4u);
                    if (d->nready < NOUT * 2) {
                        d->ready[d->nready++] = (OutReady){ slot, pts, 0 };
                        produced = true;
                    }
                }
            }
        }
    }
    if (flags & MOVIE_EOS) {
        int slot = -1;
        for (int s = 0; s < NOUT; s++) if (!d->out_busy[s]) { slot = s; break; }
        if (slot < 0) slot = 0;
        d->out_busy[slot] = true;
        d->out_size[slot] = 0;
        if (d->nready < NOUT * 2) {
            d->ready[d->nready++] = (OutReady){ slot, pts, MOVIE_EOS };
            produced = true;
        }
    }
    if (idx >= 0 && idx < NIN) d->in_busy[idx] = false;
    pthread_mutex_unlock(&d->lock);

    dec_signal(c, d, 0);
    if (produced) dec_signal(c, d, 1);
    c->x[0] = 0;
}

static void dec_acquire_output(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    pthread_mutex_lock(&d->lock);
    if (!d || d->nready <= 0) {
        pthread_mutex_unlock(&d->lock);
        c->x[0] = 1;
        return;
    }
    OutReady r = d->ready[0];
    memmove(d->ready, d->ready + 1, (size_t)(--d->nready) * sizeof(OutReady));
    int remaining = d->nready;
    pthread_mutex_unlock(&d->lock);

    if (c->x[1]) *(int32_t *)(uintptr_t)c->x[1] = r.idx;
    if (c->x[2]) *(int64_t *)(uintptr_t)c->x[2] = r.time;
    if (c->x[3]) *(uint32_t *)(uintptr_t)c->x[3] = r.flags;
    if (c->x[4]) *(int32_t *)(uintptr_t)c->x[4] = remaining;
    c->x[0] = 0;
}

static void dec_get_output_buffer(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    int i = (int)c->x[1];
    MBuffer *b = BUF(c->x[2]);
    if (!d || i < 0 || i >= NOUT) { c->x[0] = 1; return; }
    if (b->base && b->capacity == 8 && d->out_rgba[i] && d->out_size[i] > 0) {
        /* Texture output mode: upload decoded RGBA straight to the game's NVNtexture */
        NvnTexture *t = *(NvnTexture **)(uintptr_t)b->base;
        if (t) {
            renderer_upload_rgba(t, d->out_rgba[i], (uint32_t)d->width, (uint32_t)d->height,
                                 (uint32_t)d->width * 4u);
        }
        c->x[0] = 0;
        return;
    }
    memset(b, 0, sizeof *b);
    b->base = (uint64_t)(uintptr_t)d->out_rgba[i];
    b->capacity = (uint64_t)d->width * (uint64_t)d->height * 4u;
    b->size = (int32_t)d->out_size[i];
    c->x[0] = 0;
}

static void dec_release_output(Cpu *c) {
    Ps5Decoder *d = (Ps5Decoder *)self_state(c);
    int i = (int)c->x[1];
    if (d && i >= 0 && i < NOUT) {
        pthread_mutex_lock(&d->lock);
        d->out_busy[i] = false;
        pthread_mutex_unlock(&d->lock);
        dec_signal(c, d, 0);
    }
    c->x[0] = 0;
}

static void dec_get_counts(Cpu *c) {
    if (c->x[1]) *(int32_t *)(uintptr_t)c->x[1] = 0;
    if (c->x[2]) *(int64_t *)(uintptr_t)c->x[2] = 0;
    c->x[0] = 0;
}

HLE_FUNC("_ZN5movie7DecoderC1ENS_11DecoderTypeENS_19DecoderOutputFormatENS_11DecoderModeEi", movie_decoder_ctor) {
    uint64_t vt = g_dec_vt;
    if (!vt) {
        static const HostFn f[19] = {
            dec_dtor,                    /* 0: dtor */
            dec_dtor,                    /* 1: deleting dtor */
            dec_configure,               /* 2: Configure */
            dec_register_events,         /* 3: RegisterClientEvents */
            dec_get_output_format,       /* 4: GetOutputFormat */
            dec_start,                   /* 5: Start */
            dec_stop,                    /* 6: Stop */
            movie_stub_ok,               /* 7 */
            movie_stub_ok,               /* 8 */
            dec_acquire_input,           /* 9: AcquireInputBufferIndex */
            dec_get_input_buffer,        /* 10: GetInputBuffer */
            dec_send_input,              /* 11: SendInputBufferForDecode */
            dec_acquire_output,          /* 12: AcquireOutputBufferIndex */
            dec_get_output_buffer,       /* 13: GetOutputBuffer */
            dec_get_counts,              /* 14: GetCounts */
            dec_release_output,          /* 15: ReleaseOutputBufferIndex */
            movie_stub_ok,               /* 16 */
            movie_stub_ok,               /* 17 */
            dec_get_output_buffer_format /* 18: GetOutputBufferFormat */
        };
        vt = g_dec_vt = make_stub_vtable(f, 19, movie_stub_ok, "Decoder");
    }
    uint64_t *self = (uint64_t *)(uintptr_t)c->x[0];
    Ps5Decoder *d = (Ps5Decoder *)calloc(1, sizeof *d);
    pthread_mutex_init(&d->lock, NULL);
    self[0] = vt;
    self[1] = (uint64_t)(uintptr_t)d;
}
