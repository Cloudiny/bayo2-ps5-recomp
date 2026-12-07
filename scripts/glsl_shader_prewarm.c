/*
 * eow-ps5-recomp — Offline host Maxwell -> GLSL -> SPIR-V shader pre-warmer.
 * Links directly against upstream EoWRecomp's nvn/shader_prep.c + nvn/maxwell/translate.c
 * + host libshaderc_shared so any developer building from scratch pre-generates all
 * built-in and shipped-variant SPIR-V binaries into <out_dir>/shader-cache/ before
 * deploying to PS5 (zero TCP bridge needed, zero copyrighted assets in Git).
 *
 * Usage: eow_shader_prewarm <romfs_dir> <out_shader_cache_dir> [jobs]
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include <dirent.h>
#include <pthread.h>
#include <shaderc/shaderc.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "nvn/maxwell/shader.h"
#include "nvn/shader_prep.h"
#include "nxpkg.h"
#include "rt.h"

/* ---- Stubs required by upstream shader_prep.c ---- */
const char *eowrecomp_version(void) { return "eow-ps5-prewarm"; }
bool shader_seen_on(void) { return false; }
void shader_seen_note(const ShaderRec *r) { (void)r; }
char *shader_seen_read(uint64_t *game_id) { if (game_id) *game_id = 0; return NULL; }
void shader_seen_prep_done(uint64_t game_id, const char *keep) { (void)game_id; (void)keep; }
bool shader_seen_shipped(const char *line) { (void)line; return false; }
NxRomfs *nx_romfs_open(const char *path, char *why, size_t why_sz) {
    (void)path;
    if (why && why_sz) snprintf(why, why_sz, "host dir mode");
    return NULL;
}
ssize_t nx_romfs_pread(NxRomfs *r, void *buf, size_t n, uint64_t off) {
    (void)r; (void)buf; (void)n; (void)off;
    return -1;
}
int nx_lz4_decompress(const uint8_t *src, int src_len, uint8_t *dst, int dst_len) {
    const uint8_t *ip = src, *iend = src + src_len;
    uint8_t *op = dst, *oend = dst + dst_len;
    while (ip < iend) {
        unsigned tok = *ip++;
        size_t lit = tok >> 4;
        if (lit == 15) {
            unsigned b;
            do { if (ip >= iend) return -1; b = *ip++; lit += b; } while (b == 255);
        }
        if ((size_t)(iend - ip) < lit || (size_t)(oend - op) < lit) return -1;
        memcpy(op, ip, lit);
        op += lit; ip += lit;
        if (ip >= iend) break;
        if (iend - ip < 2) return -1;
        size_t off = ip[0] | (ip[1] << 8);
        ip += 2;
        size_t ml = tok & 15;
        if (ml == 15) {
            unsigned b;
            do { if (ip >= iend) return -1; b = *ip++; ml += b; } while (b == 255);
        }
        ml += 4;
        if (!off || off > (size_t)(op - dst) || (size_t)(oend - op) < ml) return -1;
        const uint8_t *m = op - off;
        if (off >= ml) { memcpy(op, m, ml); op += ml; }
        else while (ml--) *op++ = *m++;
    }
    return (int)(op - dst);
}

/* ---- Exact FNV-1a src_hash + no_contraction pass from upstream nvn/vulkan/shaders.c ---- */
static uint64_t src_hash(const char *src, int stage) {
    uint64_t h = (0xcbf29ce484222325ull ^ (uint64_t)stage) + 3;
    for (const char *p = src; *p; p++) {
        h ^= (uint8_t)*p;
        h *= 0x100000001B3ull;
    }
    return h;
}

static bool float_arith(const uint32_t *w, uint32_t wc, uint32_t op) {
    switch (op) {
    case 127: case 129: case 131: case 133: case 136:
    case 142: case 143: case 144: case 145: case 146: case 148:
        return true;
    case 12: return wc >= 5 && w[4] == 50;
    default: return false;
    }
}

static uint32_t *no_contraction(uint32_t *spv, size_t *nwords) {
    enum { OP_DECORATE = 71, DEC_NO_CONTRACTION = 42 };
    size_t n = *nwords, insert = 0, count = 0;
    uint32_t bound = spv[3];
    uint8_t *done = calloc(bound, 1);
    for (size_t i = 5; i < n;) {
        uint32_t wc = spv[i] >> 16, op = spv[i] & 0xFFFF;
        if (!wc) break;
        if (!insert && op >= 19 && op <= 39) insert = i;
        if (op == OP_DECORATE && wc >= 3 && spv[i + 2] == DEC_NO_CONTRACTION && spv[i + 1] < bound)
            done[spv[i + 1]] = 1;
        i += wc;
    }
    for (size_t i = 5; i < n;) {
        uint32_t wc = spv[i] >> 16, op = spv[i] & 0xFFFF;
        if (!wc) break;
        if (float_arith(spv + i, wc, op) && spv[i + 2] < bound && !done[spv[i + 2]]) count++;
        i += wc;
    }
    if (!insert || !count) { free(done); return spv; }
    uint32_t *out = malloc((n + count * 3) * 4);
    memcpy(out, spv, insert * 4);
    size_t o = insert;
    for (size_t i = 5; i < n;) {
        uint32_t wc = spv[i] >> 16, op = spv[i] & 0xFFFF;
        if (!wc) break;
        if (float_arith(spv + i, wc, op) && spv[i + 2] < bound && !done[spv[i + 2]]) {
            done[spv[i + 2]] = 1;
            out[o++] = (3u << 16) | OP_DECORATE;
            out[o++] = spv[i + 2];
            out[o++] = DEC_NO_CONTRACTION;
        }
        i += wc;
    }
    memcpy(out + o, spv + insert, (n - insert) * 4);
    *nwords = o + (n - insert);
    free(done);
    free(spv);
    return out;
}

/* ---- Exact attr_kind / rt_kind from upstream nvn/vulkan/exec.c ---- */
static int attr_kind(uint32_t fmt) {
    switch (fmt) {
    case 0x03: case 0x08: case 0x0B: case 0x0F: case 0x14: case 0x17: case 0x1B: case 0x20: case 0x23:
    case 0x27: case 0x2C: case 0x2F: case 0x3E:
        return 2;
    case 0x04: case 0x09: case 0x0C: case 0x10: case 0x15: case 0x18: case 0x1C: case 0x21: case 0x24:
    case 0x28: case 0x2D: case 0x30:
        return 1;
    default: return 0;
    }
}

static int rt_kind(uint32_t f) {
    switch (f) {
    case 0x03: case 0x08: case 0x0B: case 0x0F: case 0x14: case 0x17: case 0x27: case 0x2C: case 0x2F: case 0x3E:
        return 2;
    case 0x04: case 0x09: case 0x0C: case 0x10: case 0x15: case 0x18: case 0x28: case 0x2D: case 0x30:
        return 1;
    default: return 0;
    }
}

/* ---- Deduplicated compile job queue ---- */
typedef struct {
    char *glsl;
    int stage;
    uint64_t hash;
    char name[48];
} CompileJob;

static char g_out_dir[1024];
static CompileJob *g_jobs;
static size_t g_njobs, g_capjobs;
static uint64_t *g_seen_hash;
static size_t g_seen_cap, g_seen_n;
static atomic_size_t g_next_job;
static atomic_int g_compiled, g_cached, g_failed, g_translated;

static bool hash_insert(uint64_t h) {
    if (!h) h = 1;
    if (!g_seen_cap) {
        g_seen_cap = 32768;
        g_seen_hash = calloc(g_seen_cap, sizeof(uint64_t));
    }
    if (g_seen_n * 2 >= g_seen_cap) {
        size_t ncap = g_seen_cap * 2;
        uint64_t *nt = calloc(ncap, sizeof(uint64_t));
        for (size_t i = 0; i < g_seen_cap; i++) {
            uint64_t v = g_seen_hash[i];
            if (!v) continue;
            size_t idx = v & (ncap - 1);
            while (nt[idx]) idx = (idx + 1) & (ncap - 1);
            nt[idx] = v;
        }
        free(g_seen_hash);
        g_seen_hash = nt;
        g_seen_cap = ncap;
    }
    size_t idx = h & (g_seen_cap - 1);
    while (g_seen_hash[idx]) {
        if (g_seen_hash[idx] == h) return false;
        idx = (idx + 1) & (g_seen_cap - 1);
    }
    g_seen_hash[idx] = h;
    g_seen_n++;
    return true;
}

static void enqueue_glsl(const char *src, int stage, const char *name) {
    if (!src || !*src) return;
    uint64_t h = src_hash(src, stage);
    if (!hash_insert(h)) return;
    char path[1200];
    snprintf(path, sizeof(path), "%s/%016llx.spv", g_out_dir, (unsigned long long)h);
    struct stat st;
    if (stat(path, &st) == 0 && st.st_size >= 20) {
        atomic_fetch_add(&g_cached, 1);
        return;
    }
    if (g_njobs == g_capjobs) {
        g_capjobs = g_capjobs ? g_capjobs * 2 : 1024;
        g_jobs = realloc(g_jobs, g_capjobs * sizeof(*g_jobs));
    }
    CompileJob *j = &g_jobs[g_njobs++];
    j->glsl = strdup(src);
    j->stage = stage;
    j->hash = h;
    snprintf(j->name, sizeof(j->name), "%s", name ? name : "shader");
}

static shaderc_shader_kind kind_of(int stage) {
    return stage == STAGE_VERTEX ? shaderc_vertex_shader
         : stage == STAGE_FRAGMENT ? shaderc_fragment_shader
         : shaderc_compute_shader;
}

static void *worker_fn(void *arg) {
    (void)arg;
    shaderc_compiler_t comp = shaderc_compiler_initialize();
    shaderc_compile_options_t opt = shaderc_compile_options_initialize();
    shaderc_compile_options_set_target_env(opt, shaderc_target_env_vulkan, shaderc_env_version_vulkan_1_3);
    shaderc_compile_options_set_optimization_level(opt, shaderc_optimization_level_zero);

    for (;;) {
        size_t i = atomic_fetch_add(&g_next_job, 1);
        if (i >= g_njobs) break;
        CompileJob *j = &g_jobs[i];
        shaderc_compilation_result_t r = shaderc_compile_into_spv(
            comp, j->glsl, strlen(j->glsl), kind_of(j->stage), j->name, "main", opt);
        if (shaderc_result_get_compilation_status(r) == shaderc_compilation_status_success) {
            size_t len = shaderc_result_get_length(r);
            if (len >= 20 && (len % 4) == 0) {
                uint32_t *spv = malloc(len);
                memcpy(spv, shaderc_result_get_bytes(r), len);
                size_t nwords = len / 4;
                if (j->stage == STAGE_VERTEX) spv = no_contraction(spv, &nwords);
                char path[1200], tmp[1240];
                snprintf(path, sizeof(path), "%s/%016llx.spv", g_out_dir, (unsigned long long)j->hash);
                snprintf(tmp, sizeof(tmp), "%s.%zu.tmp", path, i);
                FILE *f = fopen(tmp, "wb");
                if (f) {
                    bool ok = fwrite(spv, 4, nwords, f) == nwords;
                    fclose(f);
                    if (ok && rename(tmp, path) == 0) {
                        int c = atomic_fetch_add(&g_compiled, 1) + 1;
                        if ((c % 1000) == 0) {
                            fprintf(stderr, "[prewarm]   compiled %d / %zu SPIR-V shaders...\n", c, g_njobs);
                        }
                    } else { remove(tmp); atomic_fetch_add(&g_failed, 1); }
                } else {
                    atomic_fetch_add(&g_failed, 1);
                }
                free(spv);
            } else {
                atomic_fetch_add(&g_failed, 1);
            }
        } else {
            int f = atomic_fetch_add(&g_failed, 1);
            if (f < 8) {
                fprintf(stderr, "[prewarm] compile failed %s: %s\n", j->name, shaderc_result_get_error_message(r));
            }
        }
        shaderc_result_release(r);
        free(j->glsl);
        j->glsl = NULL;
    }

    shaderc_compile_options_release(opt);
    shaderc_compiler_release(comp);
    return NULL;
}

/* ---- Built-in shaders (must match upstream nvn/vulkan/shaders.c byte-for-byte) ---- */
static void enqueue_builtins(void) {
    enqueue_glsl(
        "#version 450\n"
        "layout(push_constant) uniform P { vec4 a; vec4 crop; } pc;\n"
        "layout(location = 0) out vec2 uv;\n"
        "void main() {\n"
        "  vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);\n"
        "  vec2 c = p * 2.0 - 1.0;\n"
        "  if (pc.a.y > 0.5) c = pc.a.y < 2.0 ? vec2(-c.y, c.x) : vec2(c.y, -c.x);\n"
        "  gl_Position = vec4(c, 0.0, 1.0);\n"
        "  vec2 u = vec2(p.x, pc.a.x > 0.5 ? 1.0 - p.y : p.y);\n"
        "  uv = pc.crop.xy + u * pc.crop.zw;\n"
        "}\n", STAGE_VERTEX, "present.vert");
    enqueue_glsl(
        "#version 450\n"
        "layout(set = 0, binding = 0) uniform sampler2D t;\n"
        "layout(location = 0) in vec2 uv;\n"
        "layout(location = 0) out vec4 o;\n"
        "void main() { o = vec4(texture(t, uv).rgb, 1.0); }\n",
        STAGE_FRAGMENT, "present.frag");
    enqueue_glsl(
        "#version 450\n"
        "void main() {\n"
        "  vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);\n"
        "  gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);\n"
        "}\n", STAGE_VERTEX, "post.vert");
    enqueue_glsl(
        "#version 450\n"
        "layout(push_constant) uniform P { vec4 c; vec4 d; } pc;\n"
        "void main() {\n"
        "  vec2 p = vec2((gl_VertexIndex << 1) & 2, gl_VertexIndex & 2);\n"
        "  gl_Position = vec4(p * 2.0 - 1.0, pc.d.x, 1.0);\n"
        "}\n", STAGE_VERTEX, "clear.vert");
    enqueue_glsl("#version 450\nvoid main() {}\n", STAGE_FRAGMENT, "clear.frag.none");
    const char kinds[3] = {'f', 'i', 'u'};
    for (int ki = 0; ki < 3; ki++) {
        char k = kinds[ki];
        const char *ty = k == 'i' ? "ivec4" : k == 'u' ? "uvec4" : "vec4";
        const char *cv = k == 'i' ? "floatBitsToInt(pc.c)" : k == 'u' ? "floatBitsToUint(pc.c)" : "pc.c";
        for (int idx = 0; idx < 8; idx++) {
            char buf[512], name[32];
            snprintf(name, sizeof(name), "clear.frag.%c%d", k, idx);
            snprintf(buf, sizeof(buf),
                     "#version 450\n"
                     "layout(push_constant) uniform P { vec4 c; vec4 d; } pc;\n"
                     "layout(location = %d) out %s o;\n"
                     "void main() { o = %s; }\n", idx, ty, cv);
            enqueue_glsl(buf, STAGE_FRAGMENT, name);
        }
    }
}

/* ---- renderer_prepare callbacks invoked by upstream shader_prep_run() ---- */
bool renderer_prepare_begin(void) { return true; }
int renderer_prepare_pending(void) { return 0; }
void renderer_prepare_end(void) {}

bool renderer_prepare(const ShaderRec *r, const ShaderBlob *vsb, const ShaderBlob *fsb) {
    maxwell_gmem_base = HEAP_BASE;
    maxwell_gmem_size = HEAP_MAX;

    if (r->kind == 'C') {
        ShaderKey k = {0};
        k.glsl = 1;
        ShaderInfo *si = maxwell_translate(vsb->code, vsb->const_offset ? vsb->const_offset : 0x10000, STAGE_COMPUTE, &k);
        if (si && si->msl) {
            char name[48];
            snprintf(name, sizeof(name), "cs_%016llx", (unsigned long long)r->vs);
            enqueue_glsl(si->msl, STAGE_COMPUTE, name);
            atomic_fetch_add(&g_translated, 1);
            maxwell_free(si);
            return true;
        }
        if (si) maxwell_free(si);
        return false;
    }

    ShaderKey vkey = {0}, fkey = {0};
    vkey.glsl = fkey.glsl = 1;
    vkey.flip_y = fkey.flip_y = (r->flags & SR_FLIP_Y) != 0;
    vkey.depth_minus_one = (r->flags & SR_DEPTH_MINUS_ONE) != 0;
    vkey.flip_x = fkey.flip_x = (r->flags & SR_FLIP_X) != 0;
    vkey.stencil_tex = r->vs_stencil;
    fkey.stencil_tex = r->fs_stencil;
    for (int i = 0; i < r->nattrib; i++) vkey.attr_kind[i] = (uint8_t)attr_kind(r->attrib[i] & 0xFF);
    for (int i = 0; i < r->ncolor && i < 8; i++) if (r->color[i]) fkey.rt_kind[i] = (uint8_t)rt_kind(r->color[i]);

    ShaderInfo *vi = maxwell_translate(vsb->code, vsb->const_offset ? vsb->const_offset : 0x10000, STAGE_VERTEX, &vkey);
    if (!vi || !vi->msl) {
        if (vi) maxwell_free(vi);
        return false;
    }
    fkey.vs_out_mask = vi->out_mask;
    ShaderInfo *fi = maxwell_translate(fsb->code, fsb->const_offset ? fsb->const_offset : 0x10000, STAGE_FRAGMENT, &fkey);
    if (!fi || !fi->msl) {
        maxwell_free(vi);
        if (fi) maxwell_free(fi);
        return false;
    }

    char vname[48], fname[48];
    snprintf(vname, sizeof(vname), "vs_%016llx", (unsigned long long)r->vs);
    snprintf(fname, sizeof(fname), "fs_%016llx", (unsigned long long)r->fs);
    enqueue_glsl(vi->msl, STAGE_VERTEX, vname);
    enqueue_glsl(fi->msl, STAGE_FRAGMENT, fname);
    atomic_fetch_add(&g_translated, 1);

    maxwell_free(vi);
    maxwell_free(fi);
    return true;
}

/* ---- Pass 2: Full BNSH census across all romfs + exefs/main shaders ---- */
static uint32_t pw_rd32(const uint8_t *d, size_t o) { uint32_t v; memcpy(&v, d + o, 4); return v; }
static uint64_t pw_rd64(const uint8_t *d, size_t o) { uint64_t v; memcpy(&v, d + o, 8); return v; }

static atomic_int g_bnsh_programs;

typedef struct {
    uint64_t key;
    uint32_t out_mask;
    uint8_t used;
} VsCacheEnt;

static VsCacheEnt *g_vs_cache;
static size_t g_vs_cache_cap, g_vs_cache_n;

static uint64_t *g_pair_seen;
static size_t g_pair_cap, g_pair_n;

static bool pair_seen_insert(uint64_t a, uint64_t b) {
    uint64_t h = (a * 0x9E3779B97F4A7C15ull) ^ (b * 0xBF58476D1CE4E5B9ull);
    if (!h) h = 1;
    if (!g_pair_cap) {
        g_pair_cap = 16384;
        g_pair_seen = calloc(g_pair_cap, sizeof(uint64_t));
    }
    if (g_pair_n * 2 >= g_pair_cap) {
        size_t ncap = g_pair_cap * 2;
        uint64_t *nt = calloc(ncap, sizeof(uint64_t));
        for (size_t i = 0; i < g_pair_cap; i++) {
            uint64_t v = g_pair_seen[i];
            if (!v) continue;
            size_t idx = v & (ncap - 1);
            while (nt[idx]) idx = (idx + 1) & (ncap - 1);
            nt[idx] = v;
        }
        free(g_pair_seen);
        g_pair_seen = nt;
        g_pair_cap = ncap;
    }
    size_t idx = h & (g_pair_cap - 1);
    while (g_pair_seen[idx]) {
        if (g_pair_seen[idx] == h) return false;
        idx = (idx + 1) & (g_pair_cap - 1);
    }
    g_pair_seen[idx] = h;
    g_pair_n++;
    return true;
}

static bool vs_cache_get(uint64_t vs_hash, int flip_y, uint32_t *out_mask) {
    if (!g_vs_cache_cap) return false;
    uint64_t k = (vs_hash ^ ((uint64_t)flip_y << 63)) | 1ull;
    size_t idx = k & (g_vs_cache_cap - 1);
    while (g_vs_cache[idx].used) {
        if (g_vs_cache[idx].key == k) {
            *out_mask = g_vs_cache[idx].out_mask;
            return true;
        }
        idx = (idx + 1) & (g_vs_cache_cap - 1);
    }
    return false;
}

static void vs_cache_put(uint64_t vs_hash, int flip_y, uint32_t out_mask) {
    uint64_t k = (vs_hash ^ ((uint64_t)flip_y << 63)) | 1ull;
    if (!g_vs_cache_cap) {
        g_vs_cache_cap = 16384;
        g_vs_cache = calloc(g_vs_cache_cap, sizeof(*g_vs_cache));
    }
    if (g_vs_cache_n * 2 >= g_vs_cache_cap) {
        size_t ncap = g_vs_cache_cap * 2;
        VsCacheEnt *nt = calloc(ncap, sizeof(*nt));
        for (size_t i = 0; i < g_vs_cache_cap; i++) {
            if (!g_vs_cache[i].used) continue;
            size_t idx = g_vs_cache[i].key & (ncap - 1);
            while (nt[idx].used) idx = (idx + 1) & (ncap - 1);
            nt[idx] = g_vs_cache[i];
        }
        free(g_vs_cache);
        g_vs_cache = nt;
        g_vs_cache_cap = ncap;
    }
    size_t idx = k & (g_vs_cache_cap - 1);
    while (g_vs_cache[idx].used) {
        if (g_vs_cache[idx].key == k) return;
        idx = (idx + 1) & (g_vs_cache_cap - 1);
    }
    g_vs_cache[idx] = (VsCacheEnt){k, out_mask, 1};
    g_vs_cache_n++;
}

typedef struct {
    const uint8_t *code;
    uint32_t len;
    uint32_t coff;
    uint64_t hash;
} BnshStage;

static bool bnsh_read_stage(const uint8_t *d, size_t fsz, size_t b, uint64_t pbin, int s, BnshStage *out) {
    uint64_t pc = pw_rd64(d, b + pbin + 8 + 8 * (uint64_t)s);
    if (!pc || pc + 0x20 > fsz) return false;
    uint64_t pctl = pw_rd64(d, b + pc + 8), pcode = pw_rd64(d, b + pc + 0x10);
    uint32_t csz = pw_rd32(d, b + pc + 0x18);
    if (pctl + 0x750 > fsz || pcode >= fsz || csz > fsz - pcode) return false;
    uint32_t coff = pw_rd32(d, b + pctl + 0x700), cs = pw_rd32(d, b + pctl + 0x6FC);
    if (!coff || coff > csz || cs > csz - coff) return false;
    out->code = d + b + pcode;
    out->len = coff + cs;
    out->coff = coff;
    out->hash = shader_code_hash(out->code, out->len);
    return true;
}

static void translate_bnsh_stage_pair(const BnshStage *vs, const BnshStage *fs) {
    if (!pair_seen_insert(vs->hash, fs ? fs->hash : 0)) return;
    maxwell_gmem_base = HEAP_BASE;
    maxwell_gmem_size = HEAP_MAX;

    const int flips[2] = {1, 0};
    for (int fi_idx = 0; fi_idx < 2; fi_idx++) {
        uint32_t out_mask = 0;
        if (!vs_cache_get(vs->hash, flips[fi_idx], &out_mask)) {
            ShaderKey vkey = {0};
            vkey.glsl = 1;
            vkey.flip_y = (uint8_t)flips[fi_idx];
            uint8_t *vbuf = calloc(1, (size_t)vs->len + 0x100);
            memcpy(vbuf, vs->code, vs->len);
            ShaderInfo *vi = maxwell_translate(vbuf, vs->coff ? vs->coff : 0x10000, STAGE_VERTEX, &vkey);
            free(vbuf);
            if (!vi || !vi->msl) {
                if (vi) maxwell_free(vi);
                vs_cache_put(vs->hash, flips[fi_idx], 0xFFFFFFFFu);
                continue;
            }
            out_mask = vi->out_mask;
            vs_cache_put(vs->hash, flips[fi_idx], out_mask);
            char vname[48];
            snprintf(vname, sizeof(vname), "bnsh_vs_%016llx", (unsigned long long)vs->hash);
            enqueue_glsl(vi->msl, STAGE_VERTEX, vname);
            maxwell_free(vi);
        }
        if (out_mask == 0xFFFFFFFFu) continue;

        if (fs) {
            uint64_t fs_key = fs->hash ^ ((uint64_t)out_mask << 1) ^ ((uint64_t)flips[fi_idx] << 62);
            if (!pair_seen_insert(fs_key, 0xF5F5F5F5ull)) continue;
            uint8_t *fbuf = calloc(1, (size_t)fs->len + 0x100);
            memcpy(fbuf, fs->code, fs->len);
            const uint32_t stencils[2] = {0, 0x8000};
            for (int si_idx = 0; si_idx < 2; si_idx++) {
                ShaderKey fkey = {0};
                fkey.glsl = 1;
                fkey.flip_y = (uint8_t)flips[fi_idx];
                fkey.vs_out_mask = out_mask;
                fkey.stencil_tex = stencils[si_idx];
                ShaderInfo *fi = maxwell_translate(fbuf, fs->coff ? fs->coff : 0x10000, STAGE_FRAGMENT, &fkey);
                if (fi && fi->msl) {
                    char fname[48];
                    snprintf(fname, sizeof(fname), "bnsh_fs_%016llx", (unsigned long long)fs->hash);
                    enqueue_glsl(fi->msl, STAGE_FRAGMENT, fname);
                }
                if (fi) maxwell_free(fi);
            }
            free(fbuf);
        }
    }
    int n = atomic_fetch_add(&g_bnsh_programs, 1) + 1;
    if ((n % 2000) == 0) {
        fprintf(stderr, "[prewarm]   scanned %d unique BNSH pairs (%zu GLSL queued)...\n", n, g_njobs);
    }
}

static void scan_bnsh_block(const uint8_t *d, size_t n, size_t b) {
    if (b + 0x20 > n || memcmp(d + b + 0xC, "\xff\xfe", 2)) return;
    size_t fsz = pw_rd32(d, b + 0x1C);
    if (fsz < 0x40 || b + fsz > n) return;
    size_t first = (size_t)d[b + 0x16] | ((size_t)d[b + 0x17] << 8);
    if (first + 0x28 > fsz || memcmp(d + b + first, "grsc", 4)) return;
    size_t c = first + 0x10;
    uint32_t nvar = pw_rd32(d, b + c + 0xC);
    uint64_t pvar = pw_rd64(d, b + c + 0x10);
    if (pvar >= fsz || nvar > (fsz - pvar) / 0x40) return;

    for (uint32_t v = 0; v < nvar; v++) {
        uint64_t pbin = pw_rd64(d, b + pvar + (uint64_t)v * 0x40 + 0x10);
        if (!pbin || pbin + 0x38 > fsz) continue;

        BnshStage vs, fs, cs;
        bool has_vs = bnsh_read_stage(d, fsz, b, pbin, 0, &vs);
        bool has_fs = bnsh_read_stage(d, fsz, b, pbin, 4, &fs);
        bool has_cs = bnsh_read_stage(d, fsz, b, pbin, 5, &cs);

        if (has_cs && pair_seen_insert(cs.hash, 0xC5C5C5C5ull)) {
            maxwell_gmem_base = HEAP_BASE;
            maxwell_gmem_size = HEAP_MAX;
            uint8_t *cbuf = calloc(1, (size_t)cs.len + 0x100);
            memcpy(cbuf, cs.code, cs.len);
            ShaderKey k = {0};
            k.glsl = 1;
            ShaderInfo *ci = maxwell_translate(cbuf, cs.coff ? cs.coff : 0x10000, STAGE_COMPUTE, &k);
            free(cbuf);
            if (ci && ci->msl) {
                char cname[48];
                snprintf(cname, sizeof(cname), "bnsh_cs_%016llx", (unsigned long long)cs.hash);
                enqueue_glsl(ci->msl, STAGE_COMPUTE, cname);
            }
            if (ci) maxwell_free(ci);
            atomic_fetch_add(&g_bnsh_programs, 1);
        }
        if (has_vs) {
            translate_bnsh_stage_pair(&vs, has_fs ? &fs : NULL);
        }
    }
}

static void scan_bnsh_buf(const uint8_t *d, size_t n) {
    for (size_t i = 0; i + 8 <= n; i += 8) {
        if (!memcmp(d + i, "BNSH\0\0\0\0", 8)) scan_bnsh_block(d, n, i);
    }
}

static bool pw_is_shader_ext(const char *name, size_t l) {
    if (l >= 5 && (!strcmp(name + l - 5, ".fsha") || !strcmp(name + l - 5, "bfsha") ||
                   !strcmp(name + l - 5, ".ptcl") || !strcmp(name + l - 5, ".sarc"))) return true;
    if (l >= 4 && !strcmp(name + l - 4, ".arc")) return true;
    return false;
}

static void scan_bnsh_dir(const char *dir, int depth) {
    DIR *dd = depth < 8 ? opendir(dir) : NULL;
    if (!dd) return;
    struct dirent *e;
    while ((e = readdir(dd))) {
        if (e->d_name[0] == '.') continue;
        char p[1024];
        snprintf(p, sizeof(p), "%s/%s", dir, e->d_name);
        size_t l = strlen(e->d_name);
        if (pw_is_shader_ext(e->d_name, l)) {
            FILE *f = fopen(p, "rb");
            if (!f) continue;
            fseek(f, 0, SEEK_END);
            long n = ftell(f);
            fseek(f, 0, SEEK_SET);
            uint8_t *d = n > 0 && n < 0x7FFFFFFF ? malloc((size_t)n) : NULL;
            if (d && fread(d, 1, (size_t)n, f) == (size_t)n) scan_bnsh_buf(d, (size_t)n);
            free(d);
            fclose(f);
        } else {
            struct stat sb;
            if (stat(p, &sb) == 0 && S_ISDIR(sb.st_mode)) scan_bnsh_dir(p, depth + 1);
        }
    }
    closedir(dd);
}

static void scan_bnsh_nso(const char *path) {
    FILE *f = fopen(path, "rb");
    if (!f) return;
    fseek(f, 0, SEEK_END);
    long n = ftell(f);
    fseek(f, 0, SEEK_SET);
    uint8_t *raw = n > 0x100 && n < 0x7FFFFFFF ? malloc((size_t)n) : NULL;
    if (raw && fread(raw, 1, (size_t)n, f) == (size_t)n && !memcmp(raw, "NSO0", 4)) {
        uint32_t flags = pw_rd32(raw, 0xC);
        for (int sg = 1; sg < 3; sg++) {
            uint32_t foff = pw_rd32(raw, 0x10 + 16 * sg), size = pw_rd32(raw, 0x18 + 16 * sg), csize = pw_rd32(raw, 0x60 + 4 * sg);
            uint8_t *seg = size && size < (256u << 20) ? malloc(size) : NULL;
            bool ok = seg && (uint64_t)foff + csize <= (uint64_t)n;
            if (ok && (flags & (1u << sg))) ok = nx_lz4_decompress(raw + foff, (int)csize, seg, (int)size) == (int)size;
            else if (ok) ok = csize >= size, memcpy(seg, raw + foff, ok ? size : 0);
            if (ok) scan_bnsh_buf(seg, size);
            free(seg);
        }
    }
    free(raw);
    fclose(f);
}

int main(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "Usage: %s <romfs_dir> <out_shader_cache_dir> [jobs]\n", argv[0]);
        return 2;
    }
    const char *romfs_dir = argv[1];
    snprintf(g_out_dir, sizeof(g_out_dir), "%s", argv[2]);
    mkdir(g_out_dir, 0755);

    int jobs = (argc >= 4) ? atoi(argv[3]) : 8;
    if (jobs < 1) jobs = 1;
    if (jobs > 32) jobs = 32;

    enqueue_builtins();
    shader_prep_run(romfs_dir, NULL, NULL);
    fprintf(stderr, "[prewarm] pass 1 (shipped variants): %zu unique GLSL queued (%d cached)\n",
            g_njobs, atomic_load(&g_cached));

    scan_bnsh_dir(romfs_dir, 0);
    char main_nso[1100];
    snprintf(main_nso, sizeof(main_nso), "%s/../exefs/main", romfs_dir);
    scan_bnsh_nso(main_nso);
    fprintf(stderr, "[prewarm] pass 2 (full BNSH census: %d programs): total %zu unique GLSL to compile (%d already cached), using %d threads...\n",
            atomic_load(&g_bnsh_programs), g_njobs, atomic_load(&g_cached), jobs);

    if (g_njobs > 0) {
        pthread_t *th = calloc((size_t)jobs, sizeof(pthread_t));
        for (int i = 0; i < jobs; i++) pthread_create(&th[i], NULL, worker_fn, NULL);
        for (int i = 0; i < jobs; i++) pthread_join(th[i], NULL);
        free(th);
    }

    fprintf(stderr, "[prewarm] done: compiled=%d cached=%d failed=%d out=%s\n",
            atomic_load(&g_compiled), atomic_load(&g_cached), atomic_load(&g_failed), g_out_dir);
    return 0;
}
