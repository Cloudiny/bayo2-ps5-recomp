/* Host helper that lowers NVN2 seed-nvn2.bin (DKBN2SD1) shaders and pre-translates
 * them into the PS5 shader-cache directory with exact PS5 Vulkan caps.
 *
 * Built on demand by scripts/prepare_ps5_shaders.py using host cc/c++ against
 * vendored third_party/upstream/runtime/.
 */
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cfg.h"
#include "gfx.h"
#include "host.h"
#include "platform/platform.h"

/* Minimal stubs for runtime symbols referenced by host.c / cfg.c / gfx_shader.c. */
void rt_fatal(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fprintf(stderr, "[ps5_shader_prep] FATAL: ");
    vfprintf(stderr, fmt, ap);
    fprintf(stderr, "\n");
    va_end(ap);
    exit(2);
}

void rt_log(const char *fmt, ...) {
    static volatile int n = 0;
    if (__atomic_fetch_add(&n, 1, __ATOMIC_RELAXED) >= 12) return;
    va_list ap;
    va_start(ap, fmt);
    fprintf(stderr, "[rt] ");
    vfprintf(stderr, fmt, ap);
    fprintf(stderr, "\n");
    va_end(ap);
}

extern void sha256(const void *p, size_t n, uint8_t out[32]);
void rt_sha256(const void *p, size_t n, uint8_t out[32]) { sha256(p, n, out); }

void plat_once(PlatOnce *o, void (*fn)(void *arg), void *arg) {
    static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
    if (__atomic_load_n(&o->state, __ATOMIC_ACQUIRE) == 2) return;
    pthread_mutex_lock(&mu);
    if (o->state != 2) {
        fn(arg);
        __atomic_store_n(&o->state, 2, __ATOMIC_RELEASE);
    }
    pthread_mutex_unlock(&mu);
}

int kern_core_away(void) { return 0; }
void kern_core_back(int *away) { (void)away; }
uint64_t perf_begin(void) { return 0; }
void perf_end(int kind, uint64_t t0) { (void)kind; (void)t0; }
int SDL_SetClipboardText(const char *t) { (void)t; return 0; }

typedef struct {
    uint32_t stage;
    const uint8_t *ctl;
    uint32_t ctl_len;
    const uint8_t *code;
    uint32_t code_len;
} SeedStage;

typedef struct {
    uint8_t code_hash[32];
    uint8_t tex_type[32];
    uint8_t img_type[32];
    uint8_t img_format[32];
    uint8_t attr_type[32];
    uint8_t frag_out_type[8];
} VariantRec;

static SeedStage *g_stages;
static size_t g_n_stages;
static VariantRec *g_variants;
static size_t g_n_variants;
static size_t g_next_idx;
static size_t g_ok_count;
static size_t g_fail_count;
static size_t g_var_count;

static void compute_code_hash(int stage, const uint8_t *ctl, const uint8_t *code, uint32_t length, uint8_t out[32]) {
    uint32_t c1_off = 0;
    memcpy(&c1_off, ctl + 0x700, 4);
    uint32_t c1_len = (c1_off <= length) ? (length - c1_off) : 0;
    const uint8_t *c1 = code + c1_off;
    uint64_t len64 = (uint64_t)length;
    size_t total = 4u + 0x880u + 8u + (size_t)length + 4u + (size_t)c1_len;
    uint8_t *buf = (uint8_t *)malloc(total);
    if (!buf) {
        memset(out, 0, 32);
        return;
    }
    uint8_t *p = buf;
    uint32_t st32 = (uint32_t)stage;
    memcpy(p, &st32, 4); p += 4;
    memcpy(p, ctl, 0x880u); p += 0x880u;
    memcpy(p, &len64, 8); p += 8;
    memcpy(p, code, length); p += length;
    memcpy(p, &c1_len, 4); p += 4;
    if (c1_len) memcpy(p, c1, c1_len);
    rt_sha256(buf, total, out);
    free(buf);
}

static void *worker_fn(void *arg) {
    (void)arg;
    GfxShaderAnswers def;
    memset(&def, 0, sizeof(def));
    for (int i = 0; i < 32; ++i) {
        def.tex_type[i] = GFX_TEX_2D; /* 2D texture default */
    }
    for (;;) {
        size_t i = __atomic_fetch_add(&g_next_idx, 1, __ATOMIC_RELAXED);
        if (i >= g_n_stages) break;
        const SeedStage *s = &g_stages[i];
        int stage = (int)s->stage;
        const uint8_t *ctl = s->ctl;
        const uint8_t *code = s->code;
        uint32_t code_len = s->code_len;
        if (gfx_shader_is_nvn2(ctl)) {
            const uint8_t *l_ctl = NULL, *l_code = NULL;
            if (!nvn2_lower(ctl, code, &l_ctl, &l_code)) {
                __atomic_fetch_add(&g_fail_count, 1, __ATOMIC_RELAXED);
                continue;
            }
            uint32_t l_len = 0, nvn_stage = 0;
            memcpy(&l_len, l_ctl + 0x704, 4);
            memcpy(&nvn_stage, l_ctl + 0x714, 4);
            if (!l_len) {
                __atomic_fetch_add(&g_fail_count, 1, __ATOMIC_RELAXED);
                continue;
            }
            /* Map NVNstage (0=VS,1=FS,2=GS,3=TCS,4=TES,5=CS) -> GFX_STAGE_* */
            static const int nvn_to_gfx[6] = {
                GFX_STAGE_VS, GFX_STAGE_FS, GFX_STAGE_GS,
                GFX_STAGE_TCS, GFX_STAGE_TES, GFX_STAGE_CS,
            };
            if (nvn_stage < 6u) {
                stage = nvn_to_gfx[nvn_stage];
            }
            code_len = l_len;
            ctl = l_ctl;
            code = l_code;
        }
        GfxShaderAnswers a = def;
        if (stage == GFX_STAGE_CS) {
            memset(&a, 0, sizeof(a));
            for (int k = 0; k < 3; ++k) {
                uint32_t l = 0;
                memcpy(&l, ctl + 0x748 + 4 * k, 4);
                a.local[k] = (uint16_t)(l ? l : 1);
            }
            memset(a.tex_type, GFX_TEX_BUFFER, sizeof(a.tex_type));
        }
        if (stage == GFX_STAGE_GS) {
            int any_ok = 0;
            static const uint8_t gs_inputs[5] = {
                GFX_GEOMETRY_POINTS,
                GFX_GEOMETRY_LINES,
                GFX_GEOMETRY_LINES_ADJACENCY,
                GFX_GEOMETRY_TRIANGLES,
                GFX_GEOMETRY_TRIANGLES_ADJACENCY,
            };
            for (int g = 0; g < 5; ++g) {
                GfxShaderAnswers ga = a;
                ga.geometry_input = gs_inputs[g];
                if (gfx_shader_get(stage, ctl, code, code_len, NULL, &ga)) {
                    any_ok = 1;
                }
            }
            if (any_ok) {
                __atomic_fetch_add(&g_ok_count, 1, __ATOMIC_RELAXED);
            } else {
                __atomic_fetch_add(&g_fail_count, 1, __ATOMIC_RELAXED);
            }
            continue;
        }
        const GfxShader *res = gfx_shader_get(stage, ctl, code, code_len, NULL, &a);
        if (res) {
            __atomic_fetch_add(&g_ok_count, 1, __ATOMIC_RELAXED);
        } else {
            __atomic_fetch_add(&g_fail_count, 1, __ATOMIC_RELAXED);
        }
        if (g_n_variants > 0) {
            uint8_t ch[32];
            compute_code_hash(stage, ctl, code, code_len, ch);
            for (size_t v = 0; v < g_n_variants; ++v) {
                if (memcmp(g_variants[v].code_hash, ch, 32) == 0) {
                    GfxShaderAnswers va = a;
                    memcpy(va.tex_type, g_variants[v].tex_type, 32);
                    memcpy(va.img_type, g_variants[v].img_type, 32);
                    memcpy(va.img_format, g_variants[v].img_format, 32);
                    memcpy(va.attr_type, g_variants[v].attr_type, 32);
                    memcpy(va.frag_out_type, g_variants[v].frag_out_type, 8);
                    if (gfx_shader_get(stage, ctl, code, code_len, NULL, &va)) {
                        __atomic_fetch_add(&g_var_count, 1, __ATOMIC_RELAXED);
                    }
                }
            }
        }
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: %s <seed-dir> [threads] [procs]\n", argv[0]);
        return 1;
    }
    const char *seed_dir = argv[1];
    int threads = (argc >= 3) ? atoi(argv[2]) : 8;
    int procs = (argc >= 4) ? atoi(argv[3]) : 4;
    if (threads < 1) threads = 1;
    if (threads > 32) threads = 32;
    if (procs < 1) procs = 1;

    char proc_env[16];
    snprintf(proc_env, sizeof(proc_env), "%d", procs);
    setenv("TOTK_XLATE_PROCS", proc_env, 1);

    cfg_init();
    /* Exact PS5 RADV NAVI21 Vulkan capabilities (mirrors docs/ps5_vk_caps.json). */
    const uint32_t sg[3] = {64u, 32u, 32u};
    gfx_shader_set_host(1, 0u, sg, 8u);
    gfx_shader_set_geometry_host(64u);

    char seed_path[1024];
    snprintf(seed_path, sizeof(seed_path), "%s/seed-nvn2.bin", seed_dir);
    FILE *fp = fopen(seed_path, "rb");
    if (!fp) {
        fprintf(stderr, "[ps5_shader_prep] cannot open %s\n", seed_path);
        return 1;
    }
    fseek(fp, 0, SEEK_END);
    long fsz = ftell(fp);
    fseek(fp, 0, SEEK_SET);
    uint8_t *buf = (uint8_t *)malloc((size_t)fsz);
    if (!buf || (long)fread(buf, 1, (size_t)fsz, fp) != fsz) {
        fprintf(stderr, "[ps5_shader_prep] read failed\n");
        fclose(fp);
        free(buf);
        return 1;
    }
    fclose(fp);

    if (fsz < 12 || memcmp(buf, "DKBN2SD1", 8) != 0) {
        fprintf(stderr, "[ps5_shader_prep] invalid seed-nvn2.bin header\n");
        free(buf);
        return 1;
    }
    uint32_t count = 0;
    memcpy(&count, buf + 8, 4);
    g_stages = (SeedStage *)calloc(count ? count : 1, sizeof(SeedStage));
    size_t pos = 12;
    for (uint32_t i = 0; i < count && pos + 12 <= (size_t)fsz; ++i) {
        uint32_t st = 0, clen = 0, dlen = 0;
        memcpy(&st, buf + pos, 4);
        memcpy(&clen, buf + pos + 4, 4);
        memcpy(&dlen, buf + pos + 8, 4);
        pos += 12;
        size_t cpad = (clen + 3u) & ~3u;
        size_t dpad = (dlen + 3u) & ~3u;
        if (pos + cpad + dpad > (size_t)fsz) break;
        g_stages[g_n_stages++] = (SeedStage){st, buf + pos, clen, buf + pos + cpad, dlen};
        pos += cpad + dpad;
    }

    if (argc >= 5 && argv[4][0]) {
        FILE *vfp = fopen(argv[4], "rb");
        if (vfp) {
            uint32_t vcnt = 0;
            if (fread(&vcnt, 4, 1, vfp) == 1 && vcnt > 0 && vcnt < 100000u) {
                g_variants = (VariantRec *)calloc(vcnt, sizeof(VariantRec));
                if (g_variants) {
                    size_t got = fread(g_variants, sizeof(VariantRec), vcnt, vfp);
                    g_n_variants = got;
                    printf("[ps5_shader_prep] Loaded %zu shader answer variants from %s\n", g_n_variants, argv[4]);
                }
            }
            fclose(vfp);
        }
    }

    printf("[ps5_shader_prep] Translating %zu NVN2 stages (%d threads, %d xlate procs)...\n",
           g_n_stages, threads, procs);
    fflush(stdout);

    pthread_t *tids = (pthread_t *)calloc((size_t)threads, sizeof(pthread_t));
    for (int t = 0; t < threads; ++t) {
        pthread_create(&tids[t], NULL, worker_fn, NULL);
    }
    for (int t = 0; t < threads; ++t) {
        pthread_join(tids[t], NULL);
    }
    free(tids);
    free(g_variants);
    free(g_stages);
    free(buf);

    printf("[ps5_shader_prep] Done: %zu translated (+%zu variants), %zu failed.\n", g_ok_count, g_var_count, g_fail_count);
    return (g_ok_count > 0) ? 0 : 1;
}
