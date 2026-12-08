/*
 * bayo2-ps5-recomp — Offline host Maxwell -> GLSL -> SPIR-V shader pre-warmer.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Links against third_party/upstream/runtime/mx_translate.c and host glslang
 * C API (with optional libshaderc or glslangValidator fallback) to translate
 * Maxwell shader blobs and BNSH containers into validated SPIR-V 1.6 binaries
 * keyed by (FNV-1a 64-bit(GLSL), stage) for B2SPACK1 packing.
 */
#define _POSIX_C_SOURCE 200809L

#include <dirent.h>
#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "mx_translate.h"

#if defined(BAYO2_USE_SHADERC)
#include <shaderc/shaderc.h>
#elif defined(BAYO2_USE_GLSLANG_CLI)
/* Uses glslangValidator subprocess fallback */
#else
#include <glslang/Include/glslang_c_interface.h>
#include <glslang/Public/resource_limits_c.h>
#endif

static uint64_t b2_fnv1a_64(const void *data, size_t len) {
    const uint8_t *p = (const uint8_t *)data;
    uint64_t h = 0xcbf29ce484222325ULL;
    for (size_t i = 0; i < len; ++i) {
        h ^= p[i];
        h *= 0x100000001b3ULL;
    }
    return h;
}

static uint32_t rd32(const uint8_t *p) {
    uint32_t v;
    memcpy(&v, p, 4);
    return v;
}

static uint64_t rd64(const uint8_t *p) {
    uint64_t v;
    memcpy(&v, p, 8);
    return v;
}

static int validate_spirv_words(const uint32_t *w, size_t nwords) {
    if (!w || nwords <= 5) {
        return 0;
    }
    if (w[0] != 0x07230203u) {
        return 0;
    }
    uint32_t bound = w[3];
    uint32_t schema = w[4];
    if (bound == 0 || bound >= (1u << 22) || schema != 0) {
        return 0;
    }

    uint32_t *ep_ids = NULL;
    size_t n_ep = 0, cap_ep = 0;
    uint8_t *finished = (uint8_t *)calloc(bound, 1);
    if (!finished) {
        return 0;
    }

    int ok = 1;
    int in_func = 0;
    uint32_t cur_func = 0;
    size_t i = 5;
    while (i < nwords) {
        uint32_t word = w[i];
        uint32_t wc = word >> 16;
        uint32_t op = word & 0xFFFFu;
        if (wc == 0 || i + wc > nwords) {
            ok = 0;
            break;
        }
        if (op == 15u) { /* OpEntryPoint */
            if (wc < 4) {
                ok = 0;
                break;
            }
            if (n_ep == cap_ep) {
                size_t ncap = cap_ep ? cap_ep * 2 : 8;
                uint32_t *tmp = (uint32_t *)realloc(ep_ids, ncap * sizeof(uint32_t));
                if (!tmp) {
                    ok = 0;
                    break;
                }
                ep_ids = tmp;
                cap_ep = ncap;
            }
            ep_ids[n_ep++] = w[i + 2];
        } else if (op == 54u) { /* OpFunction */
            if (wc != 5 || in_func) {
                ok = 0;
                break;
            }
            in_func = 1;
            cur_func = w[i + 2];
        } else if (op == 56u) { /* OpFunctionEnd */
            if (wc != 1 || !in_func) {
                ok = 0;
                break;
            }
            if (cur_func < bound) {
                finished[cur_func] = 1;
            }
            in_func = 0;
            cur_func = 0;
        }
        i += wc;
    }

    if (ok && (in_func || n_ep == 0)) {
        ok = 0;
    }
    if (ok) {
        for (size_t k = 0; k < n_ep; ++k) {
            if (ep_ids[k] >= bound || !finished[ep_ids[k]]) {
                ok = 0;
                break;
            }
        }
    }

    free(ep_ids);
    free(finished);
    return ok;
}

#if !defined(BAYO2_USE_SHADERC) && !defined(BAYO2_USE_GLSLANG_CLI)
static pthread_once_t g_glslang_once = PTHREAD_ONCE_INIT;
static int g_glslang_ok = 0;
static void init_glslang_once(void) {
    g_glslang_ok = (glslang_initialize_process() != 0);
}
#endif

static int compile_glsl_to_spirv(int stage, const char *src, uint32_t **out_words,
                                 size_t *out_nwords, char *err, size_t err_sz) {
    *out_words = NULL;
    *out_nwords = 0;
    if (err && err_sz) {
        err[0] = '\0';
    }
    if (stage != MX_VERTEX && stage != MX_FRAGMENT && stage != MX_COMPUTE) {
        if (err && err_sz) {
            snprintf(err, err_sz, "unsupported stage %d", stage);
        }
        return 0;
    }

#if defined(BAYO2_USE_SHADERC)
    shaderc_compiler_t comp = shaderc_compiler_initialize();
    shaderc_compile_options_t opts = shaderc_compile_options_initialize();
    if (!comp || !opts) {
        if (opts) shaderc_compile_options_release(opts);
        if (comp) shaderc_compiler_release(comp);
        if (err && err_sz) snprintf(err, err_sz, "shaderc init failed");
        return 0;
    }
    shaderc_compile_options_set_target_env(opts, shaderc_target_env_vulkan, shaderc_env_version_vulkan_1_3);
    shaderc_compile_options_set_target_spirv(opts, shaderc_spirv_version_1_6);
    shaderc_shader_kind kind = (stage == MX_VERTEX) ? shaderc_vertex_shader
                             : (stage == MX_FRAGMENT) ? shaderc_fragment_shader
                             : shaderc_compute_shader;
    shaderc_compilation_result_t res = shaderc_compile_into_spv(
        comp, src, strlen(src), kind, "bayo2_mx.glsl", "main", opts);
    int ok = 0;
    if (res && shaderc_result_get_compilation_status(res) == shaderc_compilation_status_success) {
        size_t nbytes = shaderc_result_get_length(res);
        if (nbytes >= 20 && (nbytes & 3u) == 0) {
            uint32_t *w = (uint32_t *)malloc(nbytes);
            if (w) {
                memcpy(w, shaderc_result_get_bytes(res), nbytes);
                *out_words = w;
                *out_nwords = nbytes / 4;
                ok = 1;
            }
        }
    } else if (err && err_sz) {
        snprintf(err, err_sz, "%s", res ? shaderc_result_get_error_message(res) : "shaderc null result");
    }
    if (res) shaderc_result_release(res);
    shaderc_compile_options_release(opts);
    shaderc_compiler_release(comp);
    return ok;

#elif defined(BAYO2_USE_GLSLANG_CLI)
    const char *ext = (stage == MX_VERTEX) ? "vert" : (stage == MX_FRAGMENT) ? "frag" : "comp";
    char in_path[128], out_path[128], cmd[384];
    int pid = (int)getpid();
    uint64_t h = b2_fnv1a_64(src, strlen(src));
    snprintf(in_path, sizeof(in_path), "/tmp/b2pw_%d_%016llx.%s", pid, (unsigned long long)h, ext);
    snprintf(out_path, sizeof(out_path), "/tmp/b2pw_%d_%016llx.spv", pid, (unsigned long long)h);
    FILE *fin = fopen(in_path, "wb");
    if (!fin) {
        if (err && err_sz) snprintf(err, err_sz, "cannot write temp glsl");
        return 0;
    }
    fwrite(src, 1, strlen(src), fin);
    fclose(fin);
    snprintf(cmd, sizeof(cmd), "glslangValidator -V --target-env vulkan1.3 -o \"%s\" \"%s\" >/dev/null 2>&1",
             out_path, in_path);
    int rc = system(cmd);
    unlink(in_path);
    if (rc != 0) {
        unlink(out_path);
        if (err && err_sz) snprintf(err, err_sz, "glslangValidator failed (rc=%d)", rc);
        return 0;
    }
    FILE *fout = fopen(out_path, "rb");
    int ok = 0;
    if (fout) {
        fseek(fout, 0, SEEK_END);
        long sz = ftell(fout);
        fseek(fout, 0, SEEK_SET);
        if (sz >= 20 && (sz & 3) == 0) {
            uint32_t *w = (uint32_t *)malloc((size_t)sz);
            if (w && fread(w, 1, (size_t)sz, fout) == (size_t)sz) {
                *out_words = w;
                *out_nwords = (size_t)sz / 4;
                ok = 1;
            } else {
                free(w);
            }
        }
        fclose(fout);
    }
    unlink(out_path);
    return ok;

#else
    pthread_once(&g_glslang_once, init_glslang_once);
    if (!g_glslang_ok) {
        if (err && err_sz) snprintf(err, err_sz, "glslang_initialize_process failed");
        return 0;
    }
    glslang_input_t in;
    memset(&in, 0, sizeof(in));
    in.language = GLSLANG_SOURCE_GLSL;
    in.stage = (stage == MX_VERTEX) ? GLSLANG_STAGE_VERTEX
             : (stage == MX_FRAGMENT) ? GLSLANG_STAGE_FRAGMENT
             : GLSLANG_STAGE_COMPUTE;
    in.client = GLSLANG_CLIENT_VULKAN;
    in.client_version = GLSLANG_TARGET_VULKAN_1_3;
    in.target_language = GLSLANG_TARGET_SPV;
    in.target_language_version = GLSLANG_TARGET_SPV_1_6;
    in.code = src;
    in.default_version = 460;
    in.default_profile = GLSLANG_NO_PROFILE;
    in.messages = GLSLANG_MSG_DEFAULT_BIT | GLSLANG_MSG_SPV_RULES_BIT | GLSLANG_MSG_VULKAN_RULES_BIT;
    in.resource = glslang_default_resource();

    glslang_shader_t *sh = glslang_shader_create(&in);
    glslang_program_t *pr = NULL;
    int ok = 0;
    if (!sh) {
        if (err && err_sz) snprintf(err, err_sz, "glslang_shader_create failed");
        return 0;
    }
    if (!glslang_shader_preprocess(sh, &in) || !glslang_shader_parse(sh, &in)) {
        if (err && err_sz) {
            snprintf(err, err_sz, "%s%s",
                     glslang_shader_get_info_log(sh),
                     glslang_shader_get_info_debug_log(sh));
        }
        goto done;
    }
    pr = glslang_program_create();
    if (!pr) {
        goto done;
    }
    glslang_program_add_shader(pr, sh);
    if (!glslang_program_link(pr, in.messages)) {
        if (err && err_sz) {
            snprintf(err, err_sz, "%s%s",
                     glslang_program_get_info_log(pr),
                     glslang_program_get_info_debug_log(pr));
        }
        goto done;
    }
    glslang_program_SPIRV_generate(pr, in.stage);
    {
        size_t n = glslang_program_SPIRV_get_size(pr);
        if (n > 5) {
            uint32_t *w = (uint32_t *)malloc(n * sizeof(uint32_t));
            if (w) {
                glslang_program_SPIRV_get(pr, w);
                *out_words = w;
                *out_nwords = n;
                ok = 1;
            }
        }
    }
done:
    if (pr) glslang_program_delete(pr);
    glslang_shader_delete(sh);
    return ok;
#endif
}

/* ---- Thread-safe seen-set for (glsl_hash64, stage) ---- */
typedef struct {
    uint64_t hash64;
    uint32_t stage;
    uint8_t used;
} SeenKey;

static pthread_mutex_t g_seen_mu = PTHREAD_MUTEX_INITIALIZER;
static SeenKey *g_seen_tbl = NULL;
static size_t g_seen_cap = 0;
static size_t g_seen_cnt = 0;

static int seen_insert(uint64_t hash64, uint32_t stage) {
    pthread_mutex_lock(&g_seen_mu);
    if (g_seen_cnt * 2 >= g_seen_cap) {
        size_t ncap = g_seen_cap ? g_seen_cap * 2 : 4096;
        SeenKey *ntbl = (SeenKey *)calloc(ncap, sizeof(SeenKey));
        if (!ntbl) {
            pthread_mutex_unlock(&g_seen_mu);
            return 1;
        }
        for (size_t i = 0; i < g_seen_cap; ++i) {
            if (!g_seen_tbl[i].used) continue;
            size_t idx = (size_t)(g_seen_tbl[i].hash64 ^ g_seen_tbl[i].stage) & (ncap - 1);
            while (ntbl[idx].used) idx = (idx + 1) & (ncap - 1);
            ntbl[idx] = g_seen_tbl[i];
        }
        free(g_seen_tbl);
        g_seen_tbl = ntbl;
        g_seen_cap = ncap;
    }
    size_t idx = (size_t)(hash64 ^ stage) & (g_seen_cap - 1);
    while (g_seen_tbl[idx].used) {
        if (g_seen_tbl[idx].hash64 == hash64 && g_seen_tbl[idx].stage == stage) {
            pthread_mutex_unlock(&g_seen_mu);
            return 0;
        }
        idx = (idx + 1) & (g_seen_cap - 1);
    }
    g_seen_tbl[idx].hash64 = hash64;
    g_seen_tbl[idx].stage = stage;
    g_seen_tbl[idx].used = 1;
    g_seen_cnt++;
    pthread_mutex_unlock(&g_seen_mu);
    return 1;
}

typedef struct {
    int stage;
    uint8_t *code;
    uint32_t code_len;
    uint8_t *cdata;
    uint32_t cdata_size;
    uint32_t int_attrs;
    uint32_t sint_attrs;
    uint32_t int_tex;
    uint32_t sint_tex;
    uint32_t force_out;
    int screen_scale;
    uint32_t local_size[3];
    uint32_t smem_bytes;
    uint32_t lmem_bytes;
} PrewarmJob;

static PrewarmJob *g_jobs = NULL;
static size_t g_njobs = 0;
static size_t g_capjobs = 0;
static atomic_size_t g_next_job = 0;
static atomic_size_t g_compiled = 0;
static atomic_size_t g_skipped = 0;
static atomic_size_t g_failed = 0;
static _Atomic uint64_t g_tmp_seq = 0;
static char g_out_dir[1024] = ".";
static int g_dump_glsl = 0;

static int atomic_write_file(const char *path, const void *buf, size_t len) {
    char tmp[1152];
    uint64_t seq = atomic_fetch_add(&g_tmp_seq, 1);
    snprintf(tmp, sizeof(tmp), "%s/.tmp_%d_%llu", g_out_dir, (int)getpid(), (unsigned long long)seq);
    FILE *fp = fopen(tmp, "wb");
    if (!fp) {
        return 0;
    }
    size_t w = fwrite(buf, 1, len, fp);
    int rc = fclose(fp);
    if (w != len || rc != 0) {
        unlink(tmp);
        return 0;
    }
    if (rename(tmp, path) != 0) {
        unlink(tmp);
        return 0;
    }
    return 1;
}

static int run_one_job_ex(const PrewarmJob *j, int expand_variants) {
    MxIn in;
    MxOut out;
    memset(&in, 0, sizeof(in));
    memset(&out, 0, sizeof(out));

    in.stage = j->stage;
    in.code = j->code;
    in.code_len = (int)j->code_len;
    in.cdata = j->cdata;
    in.cdata_size = j->cdata_size;
    in.int_attrs = j->int_attrs;
    in.sint_attrs = j->sint_attrs;
    in.int_tex = j->int_tex;
    in.sint_tex = j->sint_tex;
    in.force_out = j->force_out;
    in.screen_scale = j->screen_scale;
    in.target = 1;
    in.binding_base = 40u * (unsigned)j->stage;
    in.ssbo_base = 40u * (unsigned)j->stage + 20u;
    in.tex_base = 40u * (unsigned)j->stage;
    in.image_base = 40u * (unsigned)j->stage + 32u;
    in.wmask_binding = 40u * (unsigned)j->stage + 38u;
    if (j->stage == MX_COMPUTE) {
        in.binding_base = 0;
        in.ssbo_base = 20;
        in.tex_base = 0;
        in.image_base = 32;
        in.wmask_binding = 38;
        in.track_writes = 1;
        memcpy(in.local_size, j->local_size, sizeof(in.local_size));
        in.smem_bytes = j->smem_bytes;
        in.lmem_bytes = j->lmem_bytes;
    }

    if (!mx_translate(&in, &out) || !out.glsl) {
        fprintf(stderr, "[prewarm] mx_translate failed (stage=%d): %s\n", j->stage, out.why);
        free(out.glsl);
        atomic_fetch_add(&g_failed, 1);
        return 0;
    }

    const uint32_t int_dep = out.int_dep;
    const size_t glsl_len = strlen(out.glsl);
    const uint64_t hash64 = b2_fnv1a_64(out.glsl, glsl_len);
    int compiled_base = 0;
    if (!seen_insert(hash64, (uint32_t)j->stage)) {
        free(out.glsl);
        atomic_fetch_add(&g_skipped, 1);
        compiled_base = 1;
    } else {
        if (g_dump_glsl) {
            char gpath[1152];
            snprintf(gpath, sizeof(gpath), "%s/%016llx_%d.glsl", g_out_dir, (unsigned long long)hash64, j->stage);
            (void)atomic_write_file(gpath, out.glsl, glsl_len);
        }

        uint32_t *words = NULL;
        size_t nwords = 0;
        char err[512];
        int ok = compile_glsl_to_spirv(j->stage, out.glsl, &words, &nwords, err, sizeof(err));
        free(out.glsl);
        if (!ok || !words || !validate_spirv_words(words, nwords)) {
            fprintf(stderr, "[prewarm] spirv compile/validate failed (hash=%016llx stage=%d): %s\n",
                    (unsigned long long)hash64, j->stage, err);
            free(words);
            atomic_fetch_add(&g_failed, 1);
            return 0;
        }

        char spath[1152];
        snprintf(spath, sizeof(spath), "%s/%016llx_%d.spv", g_out_dir, (unsigned long long)hash64, j->stage);
        int wrote = atomic_write_file(spath, words, nwords * sizeof(uint32_t));
        free(words);
        if (!wrote) {
            fprintf(stderr, "[prewarm] failed writing %s\n", spath);
            atomic_fetch_add(&g_failed, 1);
            return 0;
        }
        atomic_fetch_add(&g_compiled, 1);
        compiled_base = 1;
    }

    /* Automatically expand integer attribute/texture specialization variants (e.g. skinned
     * character bone indices uvec4/ivec4) and fragment screen_scale=1 variants. */
    if (expand_variants && compiled_base &&
        j->int_attrs == 0 && j->sint_attrs == 0 &&
        j->int_tex == 0 && j->sint_tex == 0 &&
        j->screen_scale == 0) {
        if (j->force_out != 0) {
            if (j->stage == MX_VERTEX && int_dep != 0) {
                PrewarmJob vj = *j;
                vj.int_attrs = int_dep;
                vj.sint_attrs = 0;
                (void)run_one_job_ex(&vj, 0);
            }
            return 1;
        }
        if ((j->stage == MX_VERTEX || j->stage == MX_FRAGMENT) && int_dep != 0) {
            uint32_t bits[32];
            int nbits = 0;
            for (int b = 0; b < 32; ++b) {
                if (int_dep & (1u << b)) {
                    bits[nbits++] = (1u << b);
                }
            }
            if (nbits <= 3) {
                int total = 1;
                for (int k = 0; k < nbits; ++k) total *= 3;
                for (int comb = 1; comb < total; ++comb) {
                    uint32_t imask = 0, smask = 0;
                    int tmp = comb;
                    for (int k = 0; k < nbits; ++k) {
                        int d = tmp % 3;
                        tmp /= 3;
                        if (d == 1) {
                            imask |= bits[k];
                        } else if (d == 2) {
                            imask |= bits[k];
                            smask |= bits[k];
                        }
                    }
                    PrewarmJob vj = *j;
                    if (j->stage == MX_VERTEX) {
                        vj.int_attrs = imask;
                        vj.sint_attrs = smask;
                    } else {
                        vj.int_tex = imask;
                        vj.sint_tex = smask;
                    }
                    (void)run_one_job_ex(&vj, 0);
                }
            } else {
                PrewarmJob vj = *j;
                if (j->stage == MX_VERTEX) {
                    vj.int_attrs = int_dep; vj.sint_attrs = 0;
                    (void)run_one_job_ex(&vj, 0);
                    vj.int_attrs = int_dep; vj.sint_attrs = int_dep;
                    (void)run_one_job_ex(&vj, 0);
                    for (int k = 0; k < nbits; ++k) {
                        vj.int_attrs = bits[k]; vj.sint_attrs = 0;
                        (void)run_one_job_ex(&vj, 0);
                        vj.int_attrs = bits[k]; vj.sint_attrs = bits[k];
                        (void)run_one_job_ex(&vj, 0);
                    }
                } else {
                    vj.int_tex = int_dep; vj.sint_tex = 0;
                    (void)run_one_job_ex(&vj, 0);
                    vj.int_tex = int_dep; vj.sint_tex = int_dep;
                    (void)run_one_job_ex(&vj, 0);
                }
            }
        }
        if (j->stage == MX_FRAGMENT) {
            PrewarmJob vj = *j;
            vj.screen_scale = 1;
            (void)run_one_job_ex(&vj, 0);
        }
    }
    return 1;
}

static int run_one_job(const PrewarmJob *j) {
    return run_one_job_ex(j, 1);
}

static void enqueue_job(const PrewarmJob *src) {
    if (g_njobs == g_capjobs) {
        size_t ncap = g_capjobs ? g_capjobs * 2 : 256;
        PrewarmJob *tmp = (PrewarmJob *)realloc(g_jobs, ncap * sizeof(PrewarmJob));
        if (!tmp) {
            return;
        }
        g_jobs = tmp;
        g_capjobs = ncap;
    }
    PrewarmJob dst = *src;
    dst.code = (uint8_t *)malloc(src->code_len);
    if (!dst.code) {
        return;
    }
    memcpy(dst.code, src->code, src->code_len);
    if (src->cdata && src->cdata_size > 0) {
        dst.cdata = (uint8_t *)malloc(src->cdata_size);
        if (!dst.cdata) {
            free(dst.code);
            return;
        }
        memcpy(dst.cdata, src->cdata, src->cdata_size);
    } else {
        dst.cdata = NULL;
        dst.cdata_size = 0;
    }
    g_jobs[g_njobs++] = dst;
}

static void *worker_main(void *arg) {
    (void)arg;
    for (;;) {
        size_t idx = atomic_fetch_add(&g_next_job, 1);
        if (idx >= g_njobs) {
            break;
        }
        (void)run_one_job(&g_jobs[idx]);
    }
    return NULL;
}

/* ---- BNSH container scanner (matches third_party/upstream/runtime/nvn_vk_m4.c) ---- */
static void scan_bnsh_block(const uint8_t *base, size_t max_len) {
    if (max_len < 0x40 || memcmp(base, "BNSH", 4) != 0 || base[0xC] != 0xFF || base[0xD] != 0xFE) {
        return;
    }
    size_t fsz = rd32(base + 0x1C);
    if (fsz < 0x40 || fsz > max_len) {
        return;
    }
    size_t blk_off = rd32(base + 0x14) >> 16;
    if (blk_off + 0x28 > fsz || memcmp(base + blk_off, "grsc", 4) != 0) {
        return;
    }
    const uint8_t *blk = base + blk_off;
    uint32_t nvar = rd32(blk + 0x1C);
    uint64_t vars_off = rd64(blk + 0x20);
    if (nvar == 0 || nvar > 200000 || vars_off >= fsz || (uint64_t)nvar * 0x40 > fsz - vars_off) {
        return;
    }
    const uint8_t *vars = base + vars_off;
    static const uint32_t voff[3] = {0, 8, 0x10};
    static const uint32_t soff[6] = {8, 0x10, 0x18, 0x20, 0x28, 0x30};
    static const int8_t stage_of_type[16] = {-1, 0, 3, 4, 2, 1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1};

    for (uint32_t v = 0; v < nvar; ++v) {
        for (int pi = 2; pi >= 0; --pi) {
            uint64_t prog_off = rd64(vars + (uint64_t)v * 0x40 + voff[pi]);
            if (prog_off == 0 || prog_off + 0x70 > fsz) {
                continue;
            }
            const uint8_t *prog = base + prog_off;
            PrewarmJob pair_vs, pair_fs;
            int has_pair_vs = 0, has_pair_fs = 0;
            for (int st = 0; st < 6; ++st) {
                uint64_t code_off = rd64(prog + soff[st]);
                if (code_off == 0 || code_off + 0x40 > fsz) {
                    continue;
                }
                const uint8_t *code_s = base + code_off;
                uint64_t ctl_off = rd64(code_s + 8);
                uint64_t dat_off = rd64(code_s + 16);
                if (ctl_off == 0 || ctl_off + 0x760 > fsz || rd32(base + ctl_off) != 0x98761234u) {
                    continue;
                }
                if (dat_off == 0 || dat_off + 0x40 > fsz) {
                    continue;
                }
                const uint8_t *ctl = base + ctl_off;
                const uint8_t *dat = base + dat_off;
                uint32_t code_len = rd32(ctl + 0x6F8);
                uint32_t cdata_size = rd32(ctl + 0x6FC);
                uint32_t cdata_off = rd32(ctl + 0x700);
                if (code_len == 0 || code_len > (4u << 20)) {
                    continue;
                }

                PrewarmJob job;
                memset(&job, 0, sizeof(job));
                if (rd32(ctl + 0x714) == 5) {
                    if (dat_off + code_len > fsz) continue;
                    job.stage = MX_COMPUTE;
                    job.code = (uint8_t *)(uintptr_t)dat;
                    job.code_len = code_len;
                    for (int k = 0; k < 3; ++k) {
                        job.local_size[k] = rd32(ctl + 0x748 + (size_t)k * 4);
                    }
                    job.smem_bytes = rd32(ctl + 0x754);
                    job.lmem_bytes = rd32(ctl + 0x758);
                    if (cdata_size > 0 && cdata_off > 0 && dat_off + cdata_off + cdata_size <= fsz) {
                        job.cdata = (uint8_t *)(uintptr_t)(dat + cdata_off);
                        job.cdata_size = cdata_size;
                    }
                } else {
                    if (rd32(dat) != 0x12345678u || dat_off + 0x30 + code_len > fsz) continue;
                    int s = stage_of_type[(rd32(dat + 0x30) >> 10) & 15];
                    if (s != MX_VERTEX && s != MX_FRAGMENT) continue;
                    job.stage = s;
                    job.code = (uint8_t *)(uintptr_t)(dat + 0x30);
                    job.code_len = code_len;
                    if (cdata_size > 0 && cdata_off > 0 && dat_off + cdata_off + cdata_size <= fsz) {
                        job.cdata = (uint8_t *)(uintptr_t)(dat + cdata_off);
                        job.cdata_size = cdata_size;
                    }
                    if (s == MX_VERTEX) { pair_vs = job; has_pair_vs = 1; }
                    else if (s == MX_FRAGMENT) { pair_fs = job; has_pair_fs = 1; }
                }
                enqueue_job(&job);
            }
            /* If this BNSH program pairs VS + FS where FS reads attributes VS omits,
             * prewarm the force_out = fs.in_attr & ~vs.out_attr vertex variant too. */
            if (has_pair_vs && has_pair_fs) {
                MxIn vin, fin;
                MxOut vout, fout;
                memset(&vin, 0, sizeof(vin)); memset(&vout, 0, sizeof(vout));
                memset(&fin, 0, sizeof(fin)); memset(&fout, 0, sizeof(fout));
                vin.stage = MX_VERTEX; vin.code = pair_vs.code; vin.code_len = (int)pair_vs.code_len;
                vin.cdata = pair_vs.cdata; vin.cdata_size = pair_vs.cdata_size; vin.target = 1;
                fin.stage = MX_FRAGMENT; fin.code = pair_fs.code; fin.code_len = (int)pair_fs.code_len;
                fin.cdata = pair_fs.cdata; fin.cdata_size = pair_fs.cdata_size; fin.target = 1;
                fin.binding_base = 40; fin.ssbo_base = 60; fin.tex_base = 40; fin.image_base = 72; fin.wmask_binding = 78;
                if (mx_translate(&vin, &vout) && mx_translate(&fin, &fout)) {
                    uint32_t need = fout.in_attr & ~vout.out_attr;
                    if (need != 0) {
                        PrewarmJob fjob = pair_vs;
                        fjob.force_out = need;
                        enqueue_job(&fjob);
                    }
                }
                free(vout.glsl);
                free(fout.glsl);
            }
            break;
        }
    }
}

static void scan_buffer_for_bnsh(const uint8_t *buf, size_t len) {
    for (size_t i = 0; i + 0x40 <= len; i += 4) {
        if (buf[i] == 'B' && buf[i + 1] == 'N' && buf[i + 2] == 'S' && buf[i + 3] == 'H') {
            scan_bnsh_block(buf + i, len - i);
        }
    }
}

static uint8_t *read_whole_file(const char *path, size_t *out_len) {
    *out_len = 0;
    FILE *fp = fopen(path, "rb");
    if (!fp) {
        return NULL;
    }
    if (fseek(fp, 0, SEEK_END) != 0) {
        fclose(fp);
        return NULL;
    }
    long sz = ftell(fp);
    if (sz <= 0 || sz > (512L << 20)) {
        fclose(fp);
        return NULL;
    }
    fseek(fp, 0, SEEK_SET);
    uint8_t *buf = (uint8_t *)malloc((size_t)sz);
    if (!buf || fread(buf, 1, (size_t)sz, fp) != (size_t)sz) {
        free(buf);
        fclose(fp);
        return NULL;
    }
    fclose(fp);
    *out_len = (size_t)sz;
    return buf;
}

static void scan_path_recursive(const char *path, int depth) {
    struct stat st;
    if (depth > 8 || stat(path, &st) != 0) {
        return;
    }
    if (S_ISREG(st.st_mode)) {
        size_t n = 0;
        uint8_t *buf = read_whole_file(path, &n);
        if (buf) {
            scan_buffer_for_bnsh(buf, n);
            free(buf);
        }
        return;
    }
    if (S_ISDIR(st.st_mode)) {
        DIR *dd = opendir(path);
        if (!dd) return;
        struct dirent *e;
        while ((e = readdir(dd)) != NULL) {
            if (e->d_name[0] == '.') continue;
            char child[1024];
            snprintf(child, sizeof(child), "%s/%s", path, e->d_name);
            scan_path_recursive(child, depth + 1);
        }
        closedir(dd);
    }
}

static int load_batch_tsv(const char *tsv_path) {
    FILE *fp = fopen(tsv_path, "rb");
    if (!fp) {
        fprintf(stderr, "[prewarm] cannot open batch TSV: %s\n", tsv_path);
        return 0;
    }
    char line[4096];
    while (fgets(line, sizeof(line), fp)) {
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) {
            line[--len] = '\0';
        }
        if (len == 0 || line[0] == '#') continue;
        if (strncmp(line, "kind\t", 5) == 0) continue;

        char *cols[15] = {0};
        int ncols = 0;
        char *p = line;
        while (ncols < 15) {
            cols[ncols++] = p;
            char *tab = strchr(p, '\t');
            if (!tab) break;
            *tab = '\0';
            p = tab + 1;
        }
        if (ncols < 3) continue;

        if (strcmp(cols[0], "bnsh") == 0) {
            scan_path_recursive(cols[2], 0);
            continue;
        }
        if (strcmp(cols[0], "raw") != 0) {
            continue;
        }

        PrewarmJob j;
        memset(&j, 0, sizeof(j));
        j.stage = atoi(cols[1]);
        size_t code_len = 0;
        uint8_t *code = read_whole_file(cols[2], &code_len);
        if (!code || code_len > (4u << 20)) {
            free(code);
            continue;
        }
        j.code = code;
        j.code_len = (uint32_t)code_len;
        if (ncols > 3 && cols[3][0] && strcmp(cols[3], "-") != 0) {
            size_t cd_len = 0;
            j.cdata = read_whole_file(cols[3], &cd_len);
            j.cdata_size = (uint32_t)cd_len;
        }
        if (ncols > 4 && cols[4][0]) j.int_attrs = (uint32_t)strtoul(cols[4], NULL, 0);
        if (ncols > 5 && cols[5][0]) j.sint_attrs = (uint32_t)strtoul(cols[5], NULL, 0);
        if (ncols > 6 && cols[6][0]) j.int_tex = (uint32_t)strtoul(cols[6], NULL, 0);
        if (ncols > 7 && cols[7][0]) j.sint_tex = (uint32_t)strtoul(cols[7], NULL, 0);
        if (ncols > 8 && cols[8][0]) j.force_out = (uint32_t)strtoul(cols[8], NULL, 0);
        if (ncols > 9 && cols[9][0]) j.screen_scale = atoi(cols[9]);
        if (ncols > 10 && cols[10][0]) j.local_size[0] = (uint32_t)strtoul(cols[10], NULL, 0);
        if (ncols > 11 && cols[11][0]) j.local_size[1] = (uint32_t)strtoul(cols[11], NULL, 0);
        if (ncols > 12 && cols[12][0]) j.local_size[2] = (uint32_t)strtoul(cols[12], NULL, 0);
        if (ncols > 13 && cols[13][0]) j.smem_bytes = (uint32_t)strtoul(cols[13], NULL, 0);
        if (ncols > 14 && cols[14][0]) j.lmem_bytes = (uint32_t)strtoul(cols[14], NULL, 0);

        enqueue_job(&j);
        free(code);
        free(j.cdata);
    }
    fclose(fp);
    return 1;
}

static void mkdir_p(const char *dir) {
    char tmp[1024];
    snprintf(tmp, sizeof(tmp), "%s", dir);
    for (char *p = tmp + 1; *p; ++p) {
        if (*p == '/') {
            *p = '\0';
            mkdir(tmp, 0755);
            *p = '/';
        }
    }
    mkdir(tmp, 0755);
}

/* Collect all unique fragment in_attr masks across separate BNSH containers and
 * enqueue cross-BNSH vertex force_out variants (1-bit and 2-bit superset matches). */
static void expand_cross_bnsh_force_out(void) {
    uint32_t fs_masks[256];
    int nfs = 0;
    const size_t base_njobs = g_njobs;
    for (size_t i = 0; i < base_njobs; ++i) {
        if (g_jobs[i].stage != MX_FRAGMENT) continue;
        MxIn fin;
        MxOut fout;
        memset(&fin, 0, sizeof(fin));
        memset(&fout, 0, sizeof(fout));
        fin.stage = MX_FRAGMENT;
        fin.code = g_jobs[i].code;
        fin.code_len = (int)g_jobs[i].code_len;
        fin.cdata = g_jobs[i].cdata;
        fin.cdata_size = g_jobs[i].cdata_size;
        fin.target = 1;
        fin.binding_base = 40;
        fin.ssbo_base = 60;
        fin.tex_base = 40;
        fin.image_base = 72;
        fin.wmask_binding = 78;
        if (mx_translate(&fin, &fout)) {
            int seen = 0;
            for (int k = 0; k < nfs; ++k) {
                if (fs_masks[k] == fout.in_attr) { seen = 1; break; }
            }
            if (!seen && nfs < 256) {
                fs_masks[nfs++] = fout.in_attr;
            }
            free(fout.glsl);
        }
    }
    if (nfs == 0) return;

    for (size_t i = 0; i < base_njobs; ++i) {
        if (g_jobs[i].stage != MX_VERTEX || g_jobs[i].force_out != 0) continue;
        MxIn vin;
        MxOut vout;
        memset(&vin, 0, sizeof(vin));
        memset(&vout, 0, sizeof(vout));
        vin.stage = MX_VERTEX;
        vin.code = g_jobs[i].code;
        vin.code_len = (int)g_jobs[i].code_len;
        vin.cdata = g_jobs[i].cdata;
        vin.cdata_size = g_jobs[i].cdata_size;
        vin.target = 1;
        if (!mx_translate(&vin, &vout)) continue;
        uint32_t vs_out = vout.out_attr;
        free(vout.glsl);

        uint32_t seen_fo[256];
        int nfo = 0;
        for (int j = 0; j < nfs; ++j) {
            uint32_t fo = fs_masks[j] & ~vs_out;
            if (!fo) continue;
            int pc = __builtin_popcount(fo);
            if (!(pc == 1 || (pc <= 2 && (vs_out & fs_masks[j]) == vs_out))) continue;
            int dup = 0;
            for (int k = 0; k < nfo; ++k) {
                if (seen_fo[k] == fo) { dup = 1; break; }
            }
            if (!dup && nfo < 256) {
                seen_fo[nfo++] = fo;
                PrewarmJob fjob = g_jobs[i];
                fjob.force_out = fo;
                enqueue_job(&fjob);
            }
        }
    }
}

int main(int argc, char **argv) {
    const char *scan_path = NULL;
    const char *batch_path = NULL;
    const char *code_path = NULL;
    const char *cdata_path = NULL;
    int stage = -1;
    int jobs = 4;
    PrewarmJob single;
    memset(&single, 0, sizeof(single));
    single.local_size[0] = 1;
    single.local_size[1] = 1;
    single.local_size[2] = 1;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--stage") == 0 && i + 1 < argc) {
            stage = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--code") == 0 && i + 1 < argc) {
            code_path = argv[++i];
        } else if (strcmp(argv[i], "--cdata") == 0 && i + 1 < argc) {
            cdata_path = argv[++i];
        } else if (strcmp(argv[i], "--int-attrs") == 0 && i + 1 < argc) {
            single.int_attrs = (uint32_t)strtoul(argv[++i], NULL, 0);
        } else if (strcmp(argv[i], "--sint-attrs") == 0 && i + 1 < argc) {
            single.sint_attrs = (uint32_t)strtoul(argv[++i], NULL, 0);
        } else if (strcmp(argv[i], "--int-tex") == 0 && i + 1 < argc) {
            single.int_tex = (uint32_t)strtoul(argv[++i], NULL, 0);
        } else if (strcmp(argv[i], "--sint-tex") == 0 && i + 1 < argc) {
            single.sint_tex = (uint32_t)strtoul(argv[++i], NULL, 0);
        } else if (strcmp(argv[i], "--force-out") == 0 && i + 1 < argc) {
            single.force_out = (uint32_t)strtoul(argv[++i], NULL, 0);
        } else if (strcmp(argv[i], "--screen-scale") == 0 && i + 1 < argc) {
            single.screen_scale = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--local") == 0 && i + 1 < argc) {
            sscanf(argv[++i], "%u,%u,%u", &single.local_size[0], &single.local_size[1], &single.local_size[2]);
        } else if (strcmp(argv[i], "--smem") == 0 && i + 1 < argc) {
            single.smem_bytes = (uint32_t)strtoul(argv[++i], NULL, 0);
        } else if (strcmp(argv[i], "--lmem") == 0 && i + 1 < argc) {
            single.lmem_bytes = (uint32_t)strtoul(argv[++i], NULL, 0);
        } else if (strcmp(argv[i], "--batch") == 0 && i + 1 < argc) {
            batch_path = argv[++i];
        } else if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) {
            snprintf(g_out_dir, sizeof(g_out_dir), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--jobs") == 0 && i + 1 < argc) {
            jobs = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--dump-glsl") == 0) {
            g_dump_glsl = 1;
        } else if (!scan_path) {
            scan_path = argv[i];
        } else {
            snprintf(g_out_dir, sizeof(g_out_dir), "%s", argv[i]);
        }
    }

    if (jobs < 1) jobs = 1;
    if (jobs > 32) jobs = 32;
    mkdir_p(g_out_dir);

    if (code_path) {
        if (stage != MX_VERTEX && stage != MX_FRAGMENT && stage != MX_COMPUTE) {
            fprintf(stderr, "Usage: %s --stage <0|1|5> --code <file> --out <dir>\n", argv[0]);
            return 2;
        }
        size_t code_len = 0;
        uint8_t *code = read_whole_file(code_path, &code_len);
        if (!code) {
            fprintf(stderr, "[prewarm] failed reading %s\n", code_path);
            return 1;
        }
        single.stage = stage;
        single.code = code;
        single.code_len = (uint32_t)code_len;
        if (cdata_path) {
            size_t cd_len = 0;
            single.cdata = read_whole_file(cdata_path, &cd_len);
            single.cdata_size = (uint32_t)cd_len;
        }
        int ok = run_one_job(&single);
        free(code);
        free(single.cdata);
        return ok ? 0 : 1;
    }

    if (batch_path) {
        if (!load_batch_tsv(batch_path)) {
            return 1;
        }
    } else if (scan_path) {
        scan_path_recursive(scan_path, 0);
        expand_cross_bnsh_force_out();
    } else {
        fprintf(stderr,
                "Usage: %s [--jobs N] [--dump-glsl] [--batch jobs.tsv | <scan_dir>] --out <out_dir>\n",
                argv[0]);
        return 2;
    }

    if (g_njobs > 0) {
        int nthreads = (g_njobs < (size_t)jobs) ? (int)g_njobs : jobs;
        if (nthreads <= 1) {
            worker_main(NULL);
        } else {
            pthread_t *th = (pthread_t *)calloc((size_t)nthreads, sizeof(pthread_t));
            for (int i = 0; i < nthreads; ++i) {
                pthread_create(&th[i], NULL, worker_main, NULL);
            }
            for (int i = 0; i < nthreads; ++i) {
                pthread_join(th[i], NULL);
            }
            free(th);
        }
    }

    for (size_t i = 0; i < g_njobs; ++i) {
        free(g_jobs[i].code);
        free(g_jobs[i].cdata);
    }
    free(g_jobs);
    free(g_seen_tbl);

    fprintf(stderr, "[prewarm] compiled=%zu skipped=%zu failed=%zu out=%s\n",
            atomic_load(&g_compiled), atomic_load(&g_skipped), atomic_load(&g_failed), g_out_dir);
    return atomic_load(&g_failed) == 0 ? 0 : 1;
}
