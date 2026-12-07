/*
 * ps5-switch-recomp-template — Full PS5 implementation of runtime/platform/platform.h.
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "platform/platform.h"
#include "port_plat_ps5.h"

#include <ps5platform/context.h>
#include <ps5platform/kernel.h>
#include <ps5platform/klog.h>
#include <ps5platform/libc.h>

#include <arpa/inet.h>
#include <cpuid.h>
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <netinet/in.h>
#include <pthread.h>
#include <pthread_np.h>
#include <sched.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/types.h>
#include <sys/umtx.h>
#include <time.h>
#include <ucontext.h>
#include <unistd.h>

/* ---- PS5 libkernel / UserService / SystemService / RADV declarations ---- */
extern int32_t sceKernelUsleep(uint32_t microseconds);
extern int32_t sceKernelClockGettime(clockid_t clock_id, struct timespec *tp);
extern int32_t scePthreadGetprio(pthread_t thread, int *prio);
extern int32_t scePthreadSetprio(pthread_t thread, int prio);
extern int32_t sceSystemServiceHideSplashScreen(void);
extern int32_t sceSystemServiceLoadExec(const char *path, const char *const *argv);
extern int32_t sceSystemServiceParamGetInt(int32_t param_id, int32_t *value);
extern int32_t sceUserServiceInitialize(const void *params);
extern int32_t sceUserServiceGetInitialUser(int32_t *user_id);
extern int32_t sceUserServiceGetUserName(int32_t user_id, char *user_name, size_t size);
extern void *vk_icdGetInstanceProcAddr(void *instance, const char *name) __attribute__((weak));

#define PORT_SCE_SYS_PARAM_ID_LANG 1
#define PORT_PLAT_TIME_MAX 32535215999LL

/* ---- Dynamic PS5 Storage Root (/data, /mnt/ext1 M.2, /mnt/ext0, /mnt/usb0) ---- */
static volatile int32_t g_data_root_state = 0;
static char g_data_root[256] = PORT_PS5_DATA_ROOT;

static int ps5_path_readable(const char *path) {
    struct stat st;
    return stat(path, &st) == 0;
}

const char *port_ps5_data_root(void) {
    if (__builtin_expect(__atomic_load_n(&g_data_root_state, __ATOMIC_ACQUIRE) == 2, 1)) {
        return g_data_root;
    }
    int32_t exp = 0;
    if (!__atomic_compare_exchange_n(&g_data_root_state, &exp, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED)) {
        while (__atomic_load_n(&g_data_root_state, __ATOMIC_ACQUIRE) != 2) {
            plat_pause();
        }
        return g_data_root;
    }

    int resolved = 0;
    /* 1. Explicit storage marker written beside eboot.bin by PS5 builder FTP deployer. */
    FILE *f = fopen(PORT_PS5_DATA_MARKER, "r");
    if (f) {
        char buf[256];
        if (fgets(buf, sizeof(buf), f)) {
            size_t len = strlen(buf);
            while (len > 0 && (buf[len - 1] == '\n' || buf[len - 1] == '\r' ||
                               buf[len - 1] == ' ' || buf[len - 1] == '/')) {
                buf[--len] = '\0';
            }
            if (len > 1 && buf[0] == '/') {
                snprintf(g_data_root, sizeof(g_data_root), "%s", buf);
                resolved = 1;
            }
        }
        fclose(f);
    }

    /* 2. Explicit environment override. */
    if (!resolved) {
        const char *env = getenv(PORT_ENV_PREFIX "_PS5_DATA_ROOT");
        if (env && env[0] == '/') {
            size_t len = strlen(env);
            while (len > 1 && env[len - 1] == '/') {
                --len;
            }
            if (len < sizeof(g_data_root)) {
                memcpy(g_data_root, env, len);
                g_data_root[len] = '\0';
                resolved = 1;
            }
        }
    }

    /* 3. Auto-probe M.2 (/mnt/ext1), extended/USB (/mnt/ext0, /mnt/usb0), then internal (/data). */
    if (!resolved) {
        static const char *const kCandidates[] = {
            "/mnt/ext1/" PORT_DATA_SLUG,
            "/mnt/ext0/" PORT_DATA_SLUG,
            "/mnt/usb0/" PORT_DATA_SLUG,
            "/data/" PORT_DATA_SLUG,
        };
        for (size_t i = 0; i < sizeof(kCandidates) / sizeof(kCandidates[0]); ++i) {
            char probe[320];
            snprintf(probe, sizeof(probe), "%s/" PORT_INI_NAME, kCandidates[i]);
            if (ps5_path_readable(probe)) {
                snprintf(g_data_root, sizeof(g_data_root), "%s", kCandidates[i]);
                resolved = 1;
                break;
            }
            snprintf(probe, sizeof(probe), "%s/romfs-index.bin", kCandidates[i]);
            if (ps5_path_readable(probe)) {
                snprintf(g_data_root, sizeof(g_data_root), "%s", kCandidates[i]);
                resolved = 1;
                break;
            }
            snprintf(probe, sizeof(probe), "%s/game/exefs/main.npdm", kCandidates[i]);
            if (ps5_path_readable(probe)) {
                snprintf(g_data_root, sizeof(g_data_root), "%s", kCandidates[i]);
                resolved = 1;
                break;
            }
        }
    }

    if (!resolved) {
        snprintf(g_data_root, sizeof(g_data_root), "%s", PORT_PS5_DATA_ROOT);
    }
    __atomic_store_n(&g_data_root_state, 2, __ATOMIC_RELEASE);
    return g_data_root;
}

/* ---- Logging (klog + <data_root>/logs/port_ps5.log tee) ---- */
static pthread_mutex_t g_log_mu = PTHREAD_MUTEX_INITIALIZER;
static int g_log_fd = -1;

static void ps5_open_log_file_once(void) {
    pthread_mutex_lock(&g_log_mu);
    if (g_log_fd < 0) {
        const char *root = port_ps5_data_root();
        char logs_dir[320];
        char klog_path[340];
        snprintf(logs_dir, sizeof(logs_dir), "%s/logs", root);
        snprintf(klog_path, sizeof(klog_path), "%s/port_ps5.log", logs_dir);
        (void)mkdir(root, 0777);
        (void)mkdir(logs_dir, 0777);
        g_log_fd = open(klog_path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0666);
    }
    pthread_mutex_unlock(&g_log_mu);
}

void port_ps5_klog(const char *msg) {
    if (!msg || !*msg) {
        return;
    }
    (void)sceKernelDebugOutText(0, msg);
    ps5_open_log_file_once();
    pthread_mutex_lock(&g_log_mu);
    if (g_log_fd >= 0) {
        size_t len = strlen(msg);
        ssize_t w = write(g_log_fd, msg, len);
        (void)w;
    }
    pthread_mutex_unlock(&g_log_mu);
}

void port_ps5_klog_signal_safe(const char *msg) {
    if (!msg || !*msg) {
        return;
    }
    (void)sceKernelDebugOutText(0, msg);
    int fd = __atomic_load_n(&g_log_fd, __ATOMIC_RELAXED);
    if (fd >= 0) {
        size_t len = 0;
        while (msg[len] != '\0') {
            ++len;
        }
        ssize_t w = write(fd, msg, len);
        (void)w;
    }
}

/* ---- TSC clock scaling & CPU topology ---- */
static PlatScale g_tsc_scale = {1, 0};
static uint64_t g_tsc_hz = 1000000000ULL;
static volatile int32_t g_tsc_state = 0;

static void ps5_init_tsc_once(void) {
    if (__builtin_expect(__atomic_load_n(&g_tsc_state, __ATOMIC_ACQUIRE) == 2, 1)) {
        return;
    }
    int32_t exp = 0;
    if (__atomic_compare_exchange_n(&g_tsc_state, &exp, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED)) {
        uint64_t hz = sceKernelGetTscFrequency();
        if (hz == 0) {
            hz = 1000000000ULL;
        }
        g_tsc_hz = hz;
        g_tsc_scale = plat_scale(1000000000ULL, hz);
        __atomic_store_n(&g_tsc_state, 2, __ATOMIC_RELEASE);
    } else {
        while (__atomic_load_n(&g_tsc_state, __ATOMIC_ACQUIRE) != 2) {
            plat_pause();
        }
    }
}

typedef struct PortPhysCore {
    int l3;
    unsigned core;
    uint64_t smt_mask;
} PortPhysCore;

static PortPhysCore g_phys_cores[64];
static int g_phys_core_count = 0;
static uint64_t g_cpu_all = 0;
static uint64_t g_cpu_first = 0;
static uint32_t g_cpu_usable = 0;
static int g_base_prio = 700;
static volatile int32_t g_topo_state = 0;

static void ps5_probe_topology_once(void) {
    if (__builtin_expect(__atomic_load_n(&g_topo_state, __ATOMIC_ACQUIRE) == 2, 1)) {
        return;
    }
    int32_t exp = 0;
    if (!__atomic_compare_exchange_n(&g_topo_state, &exp, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED)) {
        while (__atomic_load_n(&g_topo_state, __ATOMIC_ACQUIRE) != 2) {
            plat_pause();
        }
        return;
    }

    int prio = 0;
    if (scePthreadGetprio(pthread_self(), &prio) == 0 && prio > 0) {
        g_base_prio = prio;
    } else {
        g_base_prio = 700;
    }

    uint64_t mask = 0;
    if (scePthreadGetaffinity(pthread_self(), &mask) != 0 || mask == 0) {
        mask = 0x1FFFULL; /* 13 usable SMT threads on PS5 Zen 2 */
    }
    g_cpu_all = mask;
    g_cpu_usable = (uint32_t)__builtin_popcountll(mask);
    g_cpu_first = 0;
    g_phys_core_count = 0;

    for (int i = 0; i < 64; ++i) {
        if (((mask >> i) & 1ULL) == 0ULL) {
            continue;
        }
        if (scePthreadSetaffinity(pthread_self(), 1ULL << i) != 0) {
            continue;
        }
        sched_yield();

        unsigned a = 0, b = 0, c = 0, d = 0, share = 0;
        __cpuid_count(0x8000001eu, 0u, a, b, c, d);
        unsigned apic = a;
        unsigned core = b & 0xffu;

        __cpuid_count(0x8000001du, 3u, a, b, c, d);
        if ((a & 0x1fu) != 0u && ((a >> 5) & 7u) == 3u) {
            share = ((a >> 14) & 0xfffu) + 1u;
        }
        int l3 = (int)apic;
        if (share > 0u) {
            for (unsigned s = share - 1u; s > 0u; s >>= 1) {
                l3 >>= 1;
            }
        }

        int found = -1;
        for (int k = 0; k < g_phys_core_count; ++k) {
            if (g_phys_cores[k].l3 == l3 && g_phys_cores[k].core == core) {
                found = k;
                break;
            }
        }
        if (found >= 0) {
            g_phys_cores[found].smt_mask |= (1ULL << i);
        } else if (g_phys_core_count < 64) {
            g_phys_cores[g_phys_core_count].l3 = l3;
            g_phys_cores[g_phys_core_count].core = core;
            g_phys_cores[g_phys_core_count].smt_mask = (1ULL << i);
            g_phys_core_count++;
            g_cpu_first |= (1ULL << i);
        }
    }
    (void)scePthreadSetaffinity(pthread_self(), mask);

    if (g_phys_core_count == 0) {
        for (int i = 0; i < 64 && g_phys_core_count < 64; ++i) {
            if (((mask >> i) & 1ULL) == 0ULL) {
                continue;
            }
            g_phys_cores[g_phys_core_count].l3 = 0;
            g_phys_cores[g_phys_core_count].core = (unsigned)i;
            g_phys_cores[g_phys_core_count].smt_mask = (1ULL << i);
            g_phys_core_count++;
            g_cpu_first |= (1ULL << i);
        }
    }

    __atomic_store_n(&g_topo_state, 2, __ATOMIC_RELEASE);
}

/* ---- Per-user PS5 save isolation ---- */
static char g_user_save_dir[PLAT_PATH_MAX];
static volatile int32_t g_user_dir_state = 0;

static void ps5_init_user_save_dir_once(void) {
    if (__builtin_expect(__atomic_load_n(&g_user_dir_state, __ATOMIC_ACQUIRE) == 2, 1)) {
        return;
    }
    int32_t exp = 0;
    if (!__atomic_compare_exchange_n(&g_user_dir_state, &exp, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED)) {
        while (__atomic_load_n(&g_user_dir_state, __ATOMIC_ACQUIRE) != 2) {
            plat_pause();
        }
        return;
    }

    const char *root = port_ps5_data_root();
    char saves_root[320];
    char logs_dir[320];
    char tmp_dir[320];
    char mesa_dir[320];
    char exefs_dir[320];
    char romfs_dir[320];
    char mods_dir[320];
    char idx_path[320];
    char shader_dir[320];
    char pipe_path[320];
    snprintf(saves_root, sizeof(saves_root), "%s/saves", root);
    snprintf(logs_dir, sizeof(logs_dir), "%s/logs", root);
    snprintf(tmp_dir, sizeof(tmp_dir), "%s/tmp", root);
    snprintf(mesa_dir, sizeof(mesa_dir), "%s/mesa-cache", root);
    snprintf(exefs_dir, sizeof(exefs_dir), "%s/game/exefs", root);
    snprintf(romfs_dir, sizeof(romfs_dir), "%s/game/romfs", root);
    snprintf(mods_dir, sizeof(mods_dir), "%s/mods", root);
    snprintf(idx_path, sizeof(idx_path), "%s/romfs-index.bin", root);
    snprintf(shader_dir, sizeof(shader_dir), "%s/shader-cache", root);
    snprintf(pipe_path, sizeof(pipe_path), "%s/pipeline-cache.bin", root);

    (void)mkdir(root, 0777);
    (void)mkdir(saves_root, 0777);
    (void)mkdir(logs_dir, 0777);
    (void)mkdir(tmp_dir, 0777);
    (void)mkdir(mesa_dir, 0777);
    (void)mkdir(mods_dir, 0777);

    /* Ensure all runtime paths follow the resolved storage root (/data, /mnt/ext1, /mnt/ext0, /mnt/usb0). */
    (void)setenv(PORT_ENV_PREFIX "_EXEFS", exefs_dir, 1);
    (void)setenv(PORT_ENV_PREFIX "_ROMFS", romfs_dir, 1);
    (void)setenv(PORT_ENV_PREFIX "_ROMFS_INDEX", idx_path, 1);
    (void)setenv(PORT_ENV_PREFIX "_ROMFS_MODS", mods_dir, 1);
    (void)setenv(PORT_ENV_PREFIX "_SHADER_CACHE", shader_dir, 1);
    (void)setenv(PORT_ENV_PREFIX "_PIPELINE_CACHE", pipe_path, 1);
    (void)setenv("MESA_SHADER_CACHE_DIR", mesa_dir, 1);

    (void)sceUserServiceInitialize(NULL);
    int32_t uid = 0;
    if (sceUserServiceGetInitialUser(&uid) == 0 && uid > 0) {
        snprintf(g_user_save_dir, sizeof(g_user_save_dir), "%s/user_%08x", saves_root, (unsigned)uid);
    } else {
        snprintf(g_user_save_dir, sizeof(g_user_save_dir), "%s/default", saves_root);
    }
    (void)mkdir(g_user_save_dir, 0777);
    (void)setenv(PORT_ENV_PREFIX "_PROFILE_DIR", g_user_save_dir, 1);

    char msg[384];
    snprintf(msg, sizeof(msg), "[" PORT_DATA_SLUG "] storage: root=%s save-dir=%s (uid=0x%08x)\n", root, g_user_save_dir, (unsigned)uid);
    port_ps5_klog(msg);

    __atomic_store_n(&g_user_dir_state, 2, __ATOMIC_RELEASE);
}

int port_ps5_user_save_dir(char *out, size_t cap) {
    ps5_init_user_save_dir_once();
    if (!out || cap == 0) {
        return 0;
    }
    int n = snprintf(out, cap, "%s", g_user_save_dir);
    return (n > 0 && (size_t)n < cap) ? 1 : 0;
}

/* ---- One-time platform initialization ---- */
static uint64_t g_start_ns = 0;
static volatile int32_t g_plat_init_state = 0;
static volatile int32_t g_async_preempt = 0;

void port_ps5_set_async_preempt(int enabled) {
    __atomic_store_n(&g_async_preempt, enabled ? 1 : 0, __ATOMIC_RELEASE);
}

int port_ps5_get_async_preempt(void) {
    return __atomic_load_n(&g_async_preempt, __ATOMIC_ACQUIRE);
}

void port_ps5_init_platform(void) {
    if (__builtin_expect(__atomic_load_n(&g_plat_init_state, __ATOMIC_ACQUIRE) == 2, 1)) {
        return;
    }
    int32_t exp = 0;
    if (__atomic_compare_exchange_n(&g_plat_init_state, &exp, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED)) {
        (void)ps5_klog_capture_stderr("[" PORT_DATA_SLUG "] ");
        ps5_open_log_file_once();
        (void)sceSystemServiceHideSplashScreen();
        ps5_init_tsc_once();
        ps5_probe_topology_once();
        ps5_init_user_save_dir_once();

        const char *ap_env = getenv(PORT_ENV_PREFIX "_PS5_ASYNC_PREEMPT");
        if (ap_env && strcmp(ap_env, "1") == 0) {
            __atomic_store_n(&g_async_preempt, 1, __ATOMIC_RELEASE);
        }

        /* PS5 RADV NAVI21 supports VK_EXT_external_memory_host zero-copy UMA import
         * (UMA_ZERO_COPY_OK). Default PORT_SHADOW=0 unless explicitly overridden to avoid
         * duplicating CPU-visible pools and copying tens of GiB/s in vk_mem_shadow_sync(). */
        (void)setenv(PORT_ENV_PREFIX "_SHADOW", "0", 0);

        uint64_t now = plat_now_ns();
        __atomic_store_n(&g_start_ns, now ? now : 1ULL, __ATOMIC_RELEASE);
        __atomic_store_n(&g_plat_init_state, 2, __ATOMIC_RELEASE);
    } else {
        while (__atomic_load_n(&g_plat_init_state, __ATOMIC_ACQUIRE) != 2) {
            plat_pause();
        }
    }
}

/* ---- Threads ---- */
struct PlatThread {
    pthread_t pt;
    PlatThreadFn fn;
    void *arg;
    pthread_mutex_t mu;
    pthread_cond_t cv;
    int done;
    int detached;
    char name[32];
};

static _Thread_local uint32_t tl_tid = 0;
static volatile uint32_t g_next_tid = 1;

uint32_t plat_thread_id(void) {
    if (!tl_tid) {
        tl_tid = __atomic_fetch_add(&g_next_tid, 1u, __ATOMIC_RELAXED);
        if (!tl_tid) {
            tl_tid = __atomic_fetch_add(&g_next_tid, 1u, __ATOMIC_RELAXED);
        }
    }
    return tl_tid;
}

size_t port_ps5_stack_cap_for_name(const char *name, size_t requested) {
    int is_guest = 0;
    if (name && (strncmp(name, "guest", 5) == 0 ||
                 strncmp(name, "core", 4) == 0 ||
                 strcmp(name, "main") == 0)) {
        is_guest = 1;
    }
    size_t cap = is_guest ? (size_t)PORT_PS5_GUEST_STACK_B : (size_t)PORT_PS5_HOST_STACK_B;
    size_t st = (requested > 0u) ? requested : cap;
    if (st > cap) {
        st = cap;
    }
    if (st < (size_t)PORT_PS5_MIN_STACK_B) {
        st = (size_t)PORT_PS5_MIN_STACK_B;
    }
    return st;
}

static void *ps5_thread_entry(void *p) {
    PlatThread *t = (PlatThread *)p;
    (void)plat_thread_id();
    if (t->name[0]) {
        (void)pthread_set_name_np(pthread_self(), t->name);
    }
    t->fn(t->arg);

    pthread_mutex_lock(&t->mu);
    t->done = 1;
    int det = t->detached;
    pthread_cond_broadcast(&t->cv);
    pthread_mutex_unlock(&t->mu);

    if (det) {
        pthread_mutex_destroy(&t->mu);
        pthread_cond_destroy(&t->cv);
        free(t);
    }
    return NULL;
}

PlatThread *plat_thread_new_ex(PlatThreadFn fn, void *arg, const char *name, size_t stack) {
    if (!fn) {
        return NULL;
    }
    port_ps5_init_platform();
    PlatThread *t = (PlatThread *)calloc(1, sizeof(*t));
    if (!t) {
        return NULL;
    }
    t->fn = fn;
    t->arg = arg;
    if (name && name[0]) {
        snprintf(t->name, sizeof(t->name), "%s", name);
    }
    pthread_mutex_init(&t->mu, NULL);
    pthread_cond_init(&t->cv, NULL);

    pthread_attr_t attr;
    pthread_attr_init(&attr);
    size_t st = port_ps5_stack_cap_for_name(name, stack);
    pthread_attr_setstacksize(&attr, st);

    int rc = pthread_create(&t->pt, &attr, ps5_thread_entry, t);
    if (rc != 0 && st > (512u << 10)) {
        st = (512u << 10);
        pthread_attr_setstacksize(&attr, st);
        rc = pthread_create(&t->pt, &attr, ps5_thread_entry, t);
    }
    pthread_attr_destroy(&attr);

    if (rc != 0) {
        pthread_mutex_destroy(&t->mu);
        pthread_cond_destroy(&t->cv);
        free(t);
        return NULL;
    }
    if (t->name[0]) {
        (void)pthread_set_name_np(t->pt, t->name);
    }
    return t;
}

PlatThread *plat_thread_new(PlatThreadFn fn, void *arg, const char *name) {
    return plat_thread_new_ex(fn, arg, name, 0);
}

int plat_thread_spawn(PlatThreadFn fn, void *arg, const char *name, size_t stack) {
    PlatThread *t = plat_thread_new_ex(fn, arg, name, stack);
    if (!t) {
        return 0;
    }
    plat_thread_detach(t);
    return 1;
}

void plat_thread_join(PlatThread *t) {
    if (!t) {
        return;
    }
    (void)pthread_join(t->pt, NULL);
    pthread_mutex_destroy(&t->mu);
    pthread_cond_destroy(&t->cv);
    free(t);
}

int plat_thread_join_ns(PlatThread *t, uint64_t ns) {
    if (!t) {
        return 1;
    }
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    uint64_t nsec = (uint64_t)ts.tv_nsec + (ns % 1000000000ULL);
    ts.tv_sec += (time_t)(ns / 1000000000ULL + nsec / 1000000000ULL);
    ts.tv_nsec = (long)(nsec % 1000000000ULL);

    pthread_mutex_lock(&t->mu);
    while (!t->done) {
        if (pthread_cond_timedwait(&t->cv, &t->mu, &ts) == ETIMEDOUT) {
            break;
        }
    }
    int ok = t->done;
    pthread_mutex_unlock(&t->mu);
    if (ok) {
        plat_thread_join(t);
        return 1;
    }
    return 0;
}

void plat_thread_detach(PlatThread *t) {
    if (!t) {
        return;
    }
    (void)pthread_detach(t->pt);
    pthread_mutex_lock(&t->mu);
    t->detached = 1;
    int done = t->done;
    pthread_mutex_unlock(&t->mu);
    if (done) {
        pthread_mutex_destroy(&t->mu);
        pthread_cond_destroy(&t->cv);
        free(t);
    }
}

uint64_t plat_thread_affinity(PlatThread *t, uint64_t mask) {
    pthread_t pt = t ? t->pt : pthread_self();
    uint64_t prev = 0;
    if (scePthreadGetaffinity(pt, &prev) != 0) {
        return 0;
    }
    if (mask != 0 && scePthreadSetaffinity(pt, mask) != 0) {
        return 0;
    }
    return prev;
}

uint32_t plat_cpu_count(void) {
    ps5_probe_topology_once();
    return g_cpu_usable ? g_cpu_usable : 13u;
}

uint32_t plat_cpu_usable(void) {
    ps5_probe_topology_once();
    return g_cpu_usable ? g_cpu_usable : 13u;
}

uint64_t plat_thread_cpu_ns(uint32_t tid) {
    if (tid == plat_thread_id()) {
        return plat_self_cpu_ns();
    }
    return 0;
}

int plat_cpu_cores(uint64_t *all, uint64_t *first) {
    ps5_probe_topology_once();
    if (all) *all = g_cpu_all;
    if (first) *first = g_cpu_first;
    return g_phys_core_count;
}

int plat_process_affinity(uint64_t mask) {
    if (!mask) {
        return 0;
    }
    return (scePthreadSetaffinity(pthread_self(), mask) == 0) ? 1 : 0;
}

static int ps5_map_priority(int prio) {
    ps5_probe_topology_once();
    int off = 0;
    if (prio <= PLAT_PRIO_IDLE) off = 60;
    else if (prio <= PLAT_PRIO_LOWEST) off = 30;
    else if (prio == PLAT_PRIO_BELOW_NORMAL) off = 15;
    else if (prio == PLAT_PRIO_NORMAL) off = 0;
    else if (prio == PLAT_PRIO_ABOVE_NORMAL) off = -15;
    else if (prio == PLAT_PRIO_HIGHEST) off = -30;
    else off = -60;

    int p = g_base_prio + off;
    if (p < 256) p = 256;
    if (p > 767) p = 767;
    return p;
}

void plat_thread_priority(int prio) {
    (void)scePthreadSetprio(pthread_self(), ps5_map_priority(prio));
}

void plat_thread_set_priority(PlatThread *t, int prio) {
    (void)scePthreadSetprio(t ? t->pt : pthread_self(), ps5_map_priority(prio));
}

int plat_thread_priority_get(void) {
    ps5_probe_topology_once();
    int cur = g_base_prio;
    if (scePthreadGetprio(pthread_self(), &cur) != 0) {
        return PLAT_PRIO_NORMAL;
    }
    int diff = cur - g_base_prio;
    if (diff >= 50) return PLAT_PRIO_IDLE;
    if (diff >= 25) return PLAT_PRIO_LOWEST;
    if (diff >= 10) return PLAT_PRIO_BELOW_NORMAL;
    if (diff > -10) return PLAT_PRIO_NORMAL;
    if (diff > -25) return PLAT_PRIO_ABOVE_NORMAL;
    if (diff > -50) return PLAT_PRIO_HIGHEST;
    return PLAT_PRIO_TIME_CRITICAL;
}

void plat_yield(void) {
    sched_yield();
}

/* ---- Thread interruption (FreeBSD/PS5 ucontext_t mc_rip / mc_rsp + async_preempt safe toggle) ---- */
enum { PORT_INTR_IDLE = 0, PORT_INTR_REQ = 1, PORT_INTR_STOPPED = 2, PORT_INTR_GO = 3 };
#define PORT_INTR_WAIT_NS 200000ULL

struct PlatIntr {
    pthread_t pt;
    volatile int32_t state;
    uint64_t rip;
    uint64_t rsp;
    uint64_t to;
};

static _Thread_local PlatIntr *tl_intr_me = NULL;
static volatile int32_t g_intr_sig_installed = 0;

static void ps5_intr_handler(int sig, siginfo_t *si, void *uctx) {
    (void)sig;
    (void)si;
    PlatIntr *t = tl_intr_me;
    ucontext_t *uc = (ucontext_t *)uctx;
    if (!t || !uc) {
        return;
    }
    t->rip = (uint64_t)uc->uc_mcontext.mc_rip;
    t->rsp = (uint64_t)uc->uc_mcontext.mc_rsp;
    int32_t req = PORT_INTR_REQ;
    if (!__atomic_compare_exchange_n(&t->state, &req, PORT_INTR_STOPPED, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        return;
    }
    while (__atomic_load_n(&t->state, __ATOMIC_ACQUIRE) != PORT_INTR_GO) {
        plat_pause();
    }
    if (t->to != 0) {
        uc->uc_mcontext.mc_rip = (__register_t)t->to;
    }
    __atomic_store_n(&t->state, PORT_INTR_IDLE, __ATOMIC_RELEASE);
}

static int ps5_install_intr_signal(void) {
    if (__atomic_load_n(&g_intr_sig_installed, __ATOMIC_ACQUIRE) == 2) {
        return 1;
    }
    int32_t exp = 0;
    if (__atomic_compare_exchange_n(&g_intr_sig_installed, &exp, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED)) {
        struct sigaction sa;
        memset(&sa, 0, sizeof(sa));
        sa.sa_sigaction = ps5_intr_handler;
        sa.sa_flags = SA_SIGINFO | SA_RESTART | SA_ONSTACK;
        sigemptyset(&sa.sa_mask);
        int ok = (sigaction(SIGUSR2, &sa, NULL) == 0) ? 2 : -1;
        __atomic_store_n(&g_intr_sig_installed, ok, __ATOMIC_RELEASE);
    } else {
        while (__atomic_load_n(&g_intr_sig_installed, __ATOMIC_ACQUIRE) == 1) {
            plat_pause();
        }
    }
    return __atomic_load_n(&g_intr_sig_installed, __ATOMIC_ACQUIRE) == 2;
}

PlatIntr *plat_intr_self(void) {
    port_ps5_init_platform();
    (void)ps5_install_intr_signal();
    PlatIntr *t = (PlatIntr *)calloc(1, sizeof(*t));
    if (!t) {
        return NULL;
    }
    t->pt = pthread_self();
    tl_intr_me = t;
    return t;
}

void plat_intr_free(PlatIntr *t) {
    if (!t) {
        return;
    }
    if (tl_intr_me == t) {
        tl_intr_me = NULL;
    }
    free(t);
}

int plat_intr_stop(PlatIntr *t, uint64_t *rip, uint64_t *rsp) {
    if (!t || !__atomic_load_n(&g_async_preempt, __ATOMIC_ACQUIRE)) {
        if (rip) *rip = 0;
        if (rsp) *rsp = 0;
        return 0;
    }
    if (__atomic_load_n(&g_intr_sig_installed, __ATOMIC_ACQUIRE) != 2) {
        return 0;
    }
    int32_t idle = PORT_INTR_IDLE;
    if (!__atomic_compare_exchange_n(&t->state, &idle, PORT_INTR_REQ, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        return 0;
    }
    if (pthread_kill(t->pt, SIGUSR2) != 0) {
        __atomic_store_n(&t->state, PORT_INTR_IDLE, __ATOMIC_RELEASE);
        return 0;
    }
    uint64_t end = plat_now_ns() + PORT_INTR_WAIT_NS;
    while (__atomic_load_n(&t->state, __ATOMIC_ACQUIRE) != PORT_INTR_STOPPED) {
        if (plat_now_ns() < end) {
            plat_pause();
            continue;
        }
        int32_t req = PORT_INTR_REQ;
        if (__atomic_compare_exchange_n(&t->state, &req, PORT_INTR_IDLE, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
            return 0;
        }
    }
    if (rip) *rip = t->rip;
    if (rsp) *rsp = t->rsp;
    return 1;
}

int plat_intr_resume(PlatIntr *t, uint64_t to) {
    if (!t) {
        return 0;
    }
    if (__atomic_load_n(&t->state, __ATOMIC_ACQUIRE) != PORT_INTR_STOPPED) {
        return 0;
    }
    t->to = to;
    __atomic_store_n(&t->state, PORT_INTR_GO, __ATOMIC_RELEASE);
    return 1;
}

/* ---- Fibers (x86_64 SysV ABI callee-saved context switch + DMEM-backed guard-paged stacks) ---- */
struct PlatFiber {
    void *sp;
    void *stack_base;
    size_t stack_size;
    int64_t dmem_off;
    int is_self;
};

void port_ps5_fiber_swap(void **save, void *load);
void port_ps5_fiber_entry(void);
__asm__(".text\n"
        ".globl port_ps5_fiber_swap\n"
        ".type port_ps5_fiber_swap, @function\n"
        ".p2align 4\n"
        "port_ps5_fiber_swap:\n"
        "    .cfi_startproc\n"
        "    pushq %rbp\n"
        "    pushq %rbx\n"
        "    pushq %r12\n"
        "    pushq %r13\n"
        "    pushq %r14\n"
        "    pushq %r15\n"
        "    subq $16, %rsp\n"
        "    stmxcsr 8(%rsp)\n"
        "    fnstcw (%rsp)\n"
        "    movq %rsp, (%rdi)\n"
        "    movq %rsi, %rsp\n"
        "    fldcw (%rsp)\n"
        "    ldmxcsr 8(%rsp)\n"
        "    addq $16, %rsp\n"
        "    popq %r15\n"
        "    popq %r14\n"
        "    popq %r13\n"
        "    popq %r12\n"
        "    popq %rbx\n"
        "    popq %rbp\n"
        "    ret\n"
        "    .cfi_endproc\n"
        ".size port_ps5_fiber_swap, .-port_ps5_fiber_swap\n"
        ".globl port_ps5_fiber_entry\n"
        ".type port_ps5_fiber_entry, @function\n"
        ".p2align 4\n"
        "port_ps5_fiber_entry:\n"
        "    movq %r13, %rdi\n"
        "    callq *%r12\n"
        "    ud2\n"
        ".size port_ps5_fiber_entry, .-port_ps5_fiber_entry\n");

static _Thread_local PlatFiber *tl_fiber_cur = NULL;
static _Thread_local PlatFiber tl_fiber_own;

PlatFiber *plat_fiber_self(void) {
    memset(&tl_fiber_own, 0, sizeof(tl_fiber_own));
    tl_fiber_own.dmem_off = -1;
    tl_fiber_own.is_self = 1;
    tl_fiber_cur = &tl_fiber_own;
    return &tl_fiber_own;
}

void plat_fiber_unself(void) {
    tl_fiber_cur = NULL;
}

PlatFiber *plat_fiber_new(size_t stack, void (*fn)(void *arg), void *arg) {
    if (!fn) {
        return NULL;
    }
    PlatFiber *f = (PlatFiber *)calloc(1, sizeof(*f));
    if (!f) {
        return NULL;
    }
    f->dmem_off = -1;

    size_t sz = stack ? stack : (1u << 20);
    if (sz > (size_t)PORT_PS5_GUEST_STACK_B) {
        sz = (size_t)PORT_PS5_GUEST_STACK_B;
    }
    if (sz < (size_t)PORT_PS5_MIN_STACK_B) {
        sz = (size_t)PORT_PS5_MIN_STACK_B;
    }
    sz = (sz + (size_t)PORT_PS5_DIRECT_UNIT - 1u) & ~((size_t)PORT_PS5_DIRECT_UNIT - 1u);

    void *mem = NULL;
    int64_t dmem_limit = sceKernelGetDirectMemorySize();
    if (dmem_limit > 0) {
        int64_t phys = 0;
        if (sceKernelAllocateDirectMemory(0, dmem_limit, sz, (size_t)PORT_PS5_DIRECT_UNIT,
                                          PS5_KERNEL_DIRECT_TYPE_CPU, &phys) == 0) {
            void *va = NULL;
            if (sceKernelMapDirectMemory(&va, sz,
                                         PS5_KERNEL_PROT_CPU_READ | PS5_KERNEL_PROT_CPU_WRITE,
                                         0, phys, (size_t)PORT_PS5_DIRECT_UNIT) == 0 && va != NULL) {
                mem = va;
                f->dmem_off = phys;
                /* Protect the lowest 16 KiB hardware page as an overflow guard. */
                (void)sceKernelMprotect(mem, (size_t)PORT_PS5_PAGE_SIZE, 0);
            } else {
                (void)sceKernelReleaseDirectMemory(phys, sz);
            }
        }
    }

    if (!mem) {
        if (posix_memalign(&mem, (size_t)PORT_PS5_PAGE_SIZE, sz) != 0 || !mem) {
            free(f);
            return NULL;
        }
    }

    f->stack_base = mem;
    f->stack_size = sz;

    uint64_t *top = (uint64_t *)(((uintptr_t)mem + sz) & ~(uintptr_t)15u);
    uint64_t *sp = top - 10;
    sp[0] = 0x037fULL; /* x87 control word default */
    sp[1] = 0x1f80ULL; /* MXCSR default */
    sp[2] = 0;         /* r15 */
    sp[3] = 0;         /* r14 */
    sp[4] = (uint64_t)(uintptr_t)arg; /* r13 */
    sp[5] = (uint64_t)(uintptr_t)fn;  /* r12 */
    sp[6] = 0;         /* rbx */
    sp[7] = 0;         /* rbp */
    sp[8] = (uint64_t)(uintptr_t)&port_ps5_fiber_entry;
    sp[9] = 0;
    f->sp = sp;
    return f;
}

void plat_fiber_switch(PlatFiber *to) {
    PlatFiber *from = tl_fiber_cur;
    if (!from || !to || from == to) {
        return;
    }
    tl_fiber_cur = to;
    port_ps5_fiber_swap(&from->sp, to->sp);
}

void plat_fiber_free(PlatFiber *f) {
    if (!f || f->is_self) {
        return;
    }
    if (f->stack_base) {
        if (f->dmem_off >= 0) {
            (void)sceKernelMunmap(f->stack_base, f->stack_size);
            (void)sceKernelReleaseDirectMemory(f->dmem_off, f->stack_size);
        } else {
            free(f->stack_base);
        }
    }
    free(f);
}

/* ---- Time & sleep ---- */
uint64_t plat_now_ns(void) {
    ps5_init_tsc_once();
    return plat_scaled(g_tsc_scale, sceKernelReadTsc());
}

uint64_t plat_counter(void) {
    return sceKernelReadTsc();
}

uint64_t plat_counter_hz(void) {
    ps5_init_tsc_once();
    return g_tsc_hz;
}

void plat_timer_1ms(void) {}

const char *plat_console_hide(void) {
    return NULL;
}

static void ps5_usleep_chunked(uint64_t ns) {
    if (ns == 0) {
        return;
    }
    if (ns > 60000000000ULL) {
        ns = 60000000000ULL;
    }
    uint64_t us = (ns + 999ULL) / 1000ULL;
    while (us > 1000000ULL) {
        (void)sceKernelUsleep(1000000u);
        us -= 1000000ULL;
    }
    if (us > 0) {
        (void)sceKernelUsleep((uint32_t)us);
    }
}

void plat_sleep_ns(uint64_t ns) {
    if (ns == 0) {
        return;
    }
    if (ns > 60000000000ULL) {
        ns = 60000000000ULL;
    }
    uint64_t deadline = plat_now_ns() + ns;
    for (;;) {
        uint64_t now = plat_now_ns();
        if (now >= deadline) {
            return;
        }
        uint64_t rem = deadline - now;
        if (rem <= 200000ULL) {
            break;
        }
        uint64_t us = (rem - 120000ULL) / 1000ULL;
        if (us > 1000000ULL) {
            us = 1000000ULL;
        }
        if (us > 0) {
            (void)sceKernelUsleep((uint32_t)us);
        }
    }
    while (plat_now_ns() < deadline) {
        plat_pause();
    }
}

void plat_wait_ns(uint64_t ns) {
    ps5_usleep_chunked(ns);
}

void plat_sleep_ms(uint32_t ms) {
    ps5_usleep_chunked((uint64_t)ms * 1000000ULL);
}

/* ---- Locks & condition variables (_umtx_op single-word RW lock & seq/waiter condvar) ---- */
_Static_assert(sizeof(PlatMutex) >= sizeof(uint32_t), "PlatMutex must hold a 32-bit lock word");
_Static_assert(sizeof(PlatCond) >= 2u * sizeof(uint32_t), "PlatCond must hold seq + waiter count");

typedef volatile uint32_t __attribute__((__may_alias__)) port_u32_v;

static inline port_u32_v *mtx_word(PlatMutex *m) {
    return (port_u32_v *)&m->p;
}

static inline port_u32_v *cv_seq(PlatCond *c) {
    return (port_u32_v *)&c->p;
}

static inline port_u32_v *cv_waiters(PlatCond *c) {
    return ((port_u32_v *)&c->p) + 1;
}

#define PORT_LK_W 0x80000000u
#define PORT_LK_S 0x40000000u
#define PORT_LK_R 0x3fffffffu
#define PORT_LK_SPINS 64

static void lk_sleep(port_u32_v *w, uint32_t seen) {
    if ((seen & PORT_LK_S) == 0u &&
        !__atomic_compare_exchange_n(w, &seen, seen | PORT_LK_S, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {
        return;
    }
    (void)_umtx_op((void *)(uintptr_t)w, UMTX_OP_WAIT_UINT_PRIVATE, seen | PORT_LK_S, NULL, NULL);
}

static void lk_wake(port_u32_v *w) {
    __atomic_fetch_and(w, ~PORT_LK_S, __ATOMIC_RELAXED);
    (void)_umtx_op((void *)(uintptr_t)w, UMTX_OP_WAKE_PRIVATE, INT_MAX, NULL, NULL);
}

void plat_mutex_init(PlatMutex *m) {
    m->p = NULL;
    __atomic_store_n(mtx_word(m), 0u, __ATOMIC_RELAXED);
}

int plat_mutex_trylock(PlatMutex *m) {
    port_u32_v *w = mtx_word(m);
    uint32_t s = __atomic_load_n(w, __ATOMIC_RELAXED);
    while ((s & (PORT_LK_W | PORT_LK_R)) == 0u) {
        if (__atomic_compare_exchange_n(w, &s, s | PORT_LK_W, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
            return 1;
        }
    }
    return 0;
}

void plat_mutex_lock(PlatMutex *m) {
    port_u32_v *w = mtx_word(m);
    for (int spin = 0;; ++spin) {
        uint32_t s = __atomic_load_n(w, __ATOMIC_RELAXED);
        if ((s & (PORT_LK_W | PORT_LK_R)) == 0u) {
            if (__atomic_compare_exchange_n(w, &s, s | PORT_LK_W, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
                return;
            }
            continue;
        }
        if (spin < PORT_LK_SPINS) {
            plat_pause();
        } else {
            lk_sleep(w, s);
        }
    }
}

void plat_mutex_unlock(PlatMutex *m) {
    port_u32_v *w = mtx_word(m);
    uint32_t s = __atomic_fetch_and(w, ~PORT_LK_W, __ATOMIC_RELEASE);
    if ((s & PORT_LK_S) != 0u) {
        lk_wake(w);
    }
}

int plat_mutex_trylock_shared(PlatMutex *m) {
    port_u32_v *w = mtx_word(m);
    uint32_t s = __atomic_load_n(w, __ATOMIC_RELAXED);
    while ((s & (PORT_LK_W | PORT_LK_S)) == 0u) {
        if (__atomic_compare_exchange_n(w, &s, s + 1u, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
            return 1;
        }
    }
    return 0;
}

void plat_mutex_lock_shared(PlatMutex *m) {
    port_u32_v *w = mtx_word(m);
    for (int spin = 0;; ++spin) {
        uint32_t s = __atomic_load_n(w, __ATOMIC_RELAXED);
        if ((s & (PORT_LK_W | PORT_LK_S)) == 0u) {
            if (__atomic_compare_exchange_n(w, &s, s + 1u, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
                return;
            }
            continue;
        }
        if (spin < PORT_LK_SPINS) {
            plat_pause();
        } else {
            lk_sleep(w, s);
        }
    }
}

void plat_mutex_unlock_shared(PlatMutex *m) {
    port_u32_v *w = mtx_word(m);
    uint32_t s = __atomic_sub_fetch(w, 1u, __ATOMIC_RELEASE);
    if ((s & PORT_LK_R) == 0u && (s & PORT_LK_S) != 0u) {
        lk_wake(w);
    }
}

void plat_cond_init(PlatCond *c) {
    c->p = NULL;
    __atomic_store_n(cv_seq(c), 0u, __ATOMIC_RELAXED);
    __atomic_store_n(cv_waiters(c), 0u, __ATOMIC_RELAXED);
}

void plat_cond_wait(PlatCond *c, PlatMutex *m) {
    uint32_t seq = __atomic_load_n(cv_seq(c), __ATOMIC_SEQ_CST);
    __atomic_add_fetch(cv_waiters(c), 1u, __ATOMIC_SEQ_CST);
    plat_mutex_unlock(m);
    (void)_umtx_op((void *)(uintptr_t)cv_seq(c), UMTX_OP_WAIT_UINT_PRIVATE, seq, NULL, NULL);
    __atomic_sub_fetch(cv_waiters(c), 1u, __ATOMIC_SEQ_CST);
    plat_mutex_lock(m);
}

int plat_cond_wait_ns(PlatCond *c, PlatMutex *m, uint64_t ns) {
    if (ns == 0) {
        plat_mutex_unlock(m);
        plat_mutex_lock(m);
        return 0;
    }
    const uint64_t max_ns = 31536000ULL * 1000000000ULL;
    if (ns > max_ns) {
        ns = max_ns;
    }
    uint32_t seq = __atomic_load_n(cv_seq(c), __ATOMIC_SEQ_CST);
    struct timespec rel = {
        .tv_sec = (time_t)(ns / 1000000000ULL),
        .tv_nsec = (long)(ns % 1000000000ULL),
    };
    __atomic_add_fetch(cv_waiters(c), 1u, __ATOMIC_SEQ_CST);
    plat_mutex_unlock(m);
    errno = 0;
    int rc = _umtx_op((void *)(uintptr_t)cv_seq(c), UMTX_OP_WAIT_UINT_PRIVATE, seq,
                      (void *)(uintptr_t)sizeof(rel), &rel);
    int timed_out = (rc == ETIMEDOUT || (rc < 0 && errno == ETIMEDOUT));
    __atomic_sub_fetch(cv_waiters(c), 1u, __ATOMIC_SEQ_CST);
    plat_mutex_lock(m);
    return timed_out ? 0 : 1;
}

void plat_cond_signal(PlatCond *c) {
    __atomic_add_fetch(cv_seq(c), 1u, __ATOMIC_SEQ_CST);
    if (__atomic_load_n(cv_waiters(c), __ATOMIC_SEQ_CST) != 0u) {
        (void)_umtx_op((void *)(uintptr_t)cv_seq(c), UMTX_OP_WAKE_PRIVATE, 1, NULL, NULL);
    }
}

void plat_cond_broadcast(PlatCond *c) {
    __atomic_add_fetch(cv_seq(c), 1u, __ATOMIC_SEQ_CST);
    if (__atomic_load_n(cv_waiters(c), __ATOMIC_SEQ_CST) != 0u) {
        (void)_umtx_op((void *)(uintptr_t)cv_seq(c), UMTX_OP_WAKE_PRIVATE, INT_MAX, NULL, NULL);
    }
}

/* ---- Process & wall clocks ---- */
_Noreturn void plat_exit(int code) {
    char msg[64];
    snprintf(msg, sizeof(msg), "[" PORT_DATA_SLUG "] plat_exit(code=%d)\n", code);
    port_ps5_klog_signal_safe(msg);
    fflush(stdout);
    fflush(stderr);
    if (code == 0) {
        /* Clean exit through the PS5 shell so returning to Home never triggers CE-108255-1. */
        (void)sceSystemServiceLoadExec("exit", NULL);
    }
    _exit(code);
}

_Noreturn void plat_reexec(void) {
    port_ps5_klog("[" PORT_DATA_SLUG "] plat_reexec: relaunching /app0/eboot.bin\n");
    fflush(stdout);
    fflush(stderr);
    (void)sceSystemServiceLoadExec("/app0/eboot.bin", NULL);
    _exit(70);
}

int plat_setenv(const char *name, const char *value) {
    if (!name) {
        return 0;
    }
    return ((value ? setenv(name, value, 1) : unsetenv(name)) == 0) ? 1 : 0;
}

uint32_t plat_process_id(void) {
    return (uint32_t)getpid();
}

uint64_t plat_process_cpu_ns(void) {
#ifdef CLOCK_PROCESS_CPUTIME_ID
    struct timespec ts;
    if (sceKernelClockGettime(CLOCK_PROCESS_CPUTIME_ID, &ts) == 0) {
        return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
    }
#endif
    return 0;
}

uint64_t plat_self_cpu_ns(void) {
#ifdef CLOCK_THREAD_CPUTIME_ID
    struct timespec ts;
    if (sceKernelClockGettime(CLOCK_THREAD_CPUTIME_ID, &ts) == 0) {
        return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
    }
#endif
    return 0;
}

uint64_t plat_process_uptime_ns(void) {
    port_ps5_init_platform();
    uint64_t now = plat_now_ns();
    uint64_t start = __atomic_load_n(&g_start_ns, __ATOMIC_ACQUIRE);
    return (now >= start) ? (now - start) : 0ULL;
}

uint64_t plat_unix_time_ns(void) {
    struct timespec ts;
    if (sceKernelClockGettime(CLOCK_REALTIME, &ts) != 0) {
        clock_gettime(CLOCK_REALTIME, &ts);
    }
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

void plat_local_time(struct tm *out) {
    if (!out) {
        return;
    }
    time_t t = (time_t)(plat_unix_time_ns() / 1000000000ULL);
    (void)ps5_localtime_r(&t, out);
}

int plat_localtime(int64_t unix_s, struct tm *out) {
    if (!out || unix_s < 0 || unix_s > PORT_PLAT_TIME_MAX) {
        return 0;
    }
    time_t t = (time_t)unix_s;
    return ps5_localtime_r(&t, out) != NULL ? 1 : 0;
}

int plat_gmtime(int64_t unix_s, struct tm *out) {
    if (!out || unix_s < 0 || unix_s > PORT_PLAT_TIME_MAX) {
        return 0;
    }
    time_t t = (time_t)unix_s;
    return ps5_gmtime_r(&t, out) != NULL ? 1 : 0;
}

long plat_tz_west(void) {
    return 0L;
}

int plat_run_self(const char *env_name, const char *env_value, char *out, size_t cap, uint32_t timeout_ms) {
    (void)env_name;
    (void)env_value;
    (void)timeout_ms;
    if (out && cap > 0) {
        out[0] = '\0';
    }
    return -1;
}

int plat_random(void *out, size_t n) {
    if (!out || n == 0) {
        return 1;
    }
    ps5_arc4random_buf(out, n);
    return 1;
}

/* ---- Files & Host FS ---- */
static void normalize_path(const char *in, char *out, size_t cap) {
    if (!in || !out || cap == 0) {
        return;
    }
    size_t i = 0;
    for (; in[i] && i + 1 < cap; ++i) {
        out[i] = (in[i] == '\\') ? '/' : in[i];
    }
    out[i] = '\0';
}

static int write_all_fd(int fd, const void *data, size_t n) {
    const uint8_t *p = (const uint8_t *)data;
    while (n > 0) {
        ssize_t k = write(fd, p, n);
        if (k < 0 && errno == EINTR) {
            continue;
        }
        if (k <= 0) {
            return 0;
        }
        p += (size_t)k;
        n -= (size_t)k;
    }
    return 1;
}

int plat_file_exists(const char *path) {
    if (!path || !*path) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    struct stat st;
    return (stat(norm, &st) == 0 && !S_ISDIR(st.st_mode)) ? 1 : 0;
}

int plat_dir_exists(const char *path) {
    if (!path || !*path) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    struct stat st;
    return (stat(norm, &st) == 0 && S_ISDIR(st.st_mode)) ? 1 : 0;
}

int plat_full_path(const char *path, char *out, size_t cap) {
    if (!path || !out || cap == 0) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    if (norm[0] == '/') {
        int n = snprintf(out, cap, "%s", norm);
        return (n >= 0 && (size_t)n < cap) ? 1 : 0;
    }
    char cwd[PLAT_PATH_MAX];
    const char *base = ps5_getcwd(cwd, sizeof(cwd));
    if (!base || !*base) {
        base = port_ps5_data_root();
    }
    int n = snprintf(out, cap, "%s/%s", base, norm);
    return (n >= 0 && (size_t)n < cap) ? 1 : 0;
}

void plat_file_mkdir_p(const char *path) {
    if (!path || !*path) {
        return;
    }
    char tmp[PLAT_PATH_MAX];
    normalize_path(path, tmp, sizeof(tmp));
    for (char *p = tmp + 1; *p; ++p) {
        if (*p == '/') {
            *p = '\0';
            (void)mkdir(tmp, 0777);
            *p = '/';
        }
    }
    (void)mkdir(tmp, 0777);
}

uint8_t *plat_file_read(const char *path, uint64_t *size) {
    if (!path || !*path) {
        return NULL;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    int fd = open(norm, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return NULL;
    }
    struct stat st;
    uint8_t *buf = NULL;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_size > 0 && st.st_size < (1LL << 30)) {
        size_t total = (size_t)st.st_size;
        buf = (uint8_t *)malloc(total + 1u);
        size_t got = 0;
        while (buf && got < total) {
            ssize_t k = read(fd, buf + got, total - got);
            if (k < 0 && errno == EINTR) {
                continue;
            }
            if (k <= 0) {
                break;
            }
            got += (size_t)k;
        }
        if (buf && got != total) {
            free(buf);
            buf = NULL;
        }
        if (buf) {
            buf[total] = 0;
            if (size) {
                *size = (uint64_t)total;
            }
        }
    }
    close(fd);
    return buf;
}

int plat_file_write(const char *path, const void *data, size_t n) {
    if (!path || !*path) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    int fd = open(norm, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
    if (fd < 0) {
        return 0;
    }
    int ok = write_all_fd(fd, data, n);
    return (close(fd) == 0 && ok) ? 1 : 0;
}

static void ps5_sync_parent_dir(const char *path) {
    char dir[PLAT_PATH_MAX];
    normalize_path(path, dir, sizeof(dir));
    char *slash = strrchr(dir, '/');
    if (slash == dir) {
        slash[1] = '\0';
    } else if (slash) {
        *slash = '\0';
    } else {
        strcpy(dir, ".");
    }
    int fd = open(dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd >= 0) {
        (void)fsync(fd);
        close(fd);
    }
}

int plat_file_replace(const char *from, const char *to) {
    if (!from || !to) {
        return 0;
    }
    char nf[PLAT_PATH_MAX], nt[PLAT_PATH_MAX];
    normalize_path(from, nf, sizeof(nf));
    normalize_path(to, nt, sizeof(nt));
    if (rename(nf, nt) != 0) {
        return 0;
    }
    ps5_sync_parent_dir(nt);
    return 1;
}

int plat_file_write_atomic(const char *path, const void *data, size_t n) {
    if (!path || !*path) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    if (ps5_access(norm, W_OK) != 0 && errno != ENOENT) {
        return 0;
    }
    char tmp[PLAT_PATH_MAX + 48];
    int len = snprintf(tmp, sizeof(tmp), "%s.%u.%u.tmp", norm, plat_process_id(), plat_thread_id());
    if (len < 0 || (size_t)len >= sizeof(tmp)) {
        return 0;
    }
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
    if (fd < 0) {
        return 0;
    }
    int ok = write_all_fd(fd, data, n) && (fsync(fd) == 0);
    ok = (close(fd) == 0) && ok;
    if (ok && rename(tmp, norm) == 0) {
        ps5_sync_parent_dir(norm);
        return 1;
    }
    (void)unlink(tmp);
    return 0;
}

int plat_file_replace_cache(const char *from, const char *to) {
    if (!from || !to) {
        return 0;
    }
    char nf[PLAT_PATH_MAX], nt[PLAT_PATH_MAX];
    normalize_path(from, nf, sizeof(nf));
    normalize_path(to, nt, sizeof(nt));
    return (rename(nf, nt) == 0) ? 1 : 0;
}

int plat_file_write_cache(const char *path, const void *data, size_t n) {
    if (!path || !*path) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    if (ps5_access(norm, W_OK) != 0 && errno != ENOENT) {
        return 0;
    }
    char tmp[PLAT_PATH_MAX + 48];
    int len = snprintf(tmp, sizeof(tmp), "%s.%u.%u.tmp", norm, plat_process_id(), plat_thread_id());
    if (len < 0 || (size_t)len >= sizeof(tmp)) {
        return 0;
    }
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
    if (fd < 0) {
        return 0;
    }
    int ok = write_all_fd(fd, data, n);
    ok = (close(fd) == 0) && ok;
    if (ok && rename(tmp, norm) == 0) {
        return 1;
    }
    (void)unlink(tmp);
    return 0;
}

int plat_file_flush(const char *path) {
    if (!path || !*path) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    int fd = open(norm, O_WRONLY | O_CLOEXEC);
    if (fd < 0) {
        fd = open(norm, O_RDONLY | O_CLOEXEC);
    }
    if (fd < 0) {
        return 0;
    }
    int ok = (fsync(fd) == 0) ? 1 : 0;
    close(fd);
    return ok;
}

int plat_file_sync(FILE *f) {
    if (!f) {
        return 0;
    }
    return (fflush(f) == 0 && fsync(fileno(f)) == 0) ? 1 : 0;
}

void plat_file_delete(const char *path) {
    if (!path || !*path) {
        return;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    (void)unlink(norm);
}

int plat_file_truncate(const char *path, uint64_t size) {
    if (!path || !*path) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    return (truncate(norm, (off_t)size) == 0) ? 1 : 0;
}

int64_t plat_file_size(const char *path) {
    if (!path || !*path) {
        return -1;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    struct stat st;
    return (stat(norm, &st) == 0) ? (int64_t)st.st_size : -1;
}

int plat_file_set_readonly(const char *path, int on) {
    if (!path || !*path) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    struct stat st;
    if (stat(norm, &st) != 0) {
        return 0;
    }
    mode_t m = on ? (st.st_mode & ~(mode_t)0222) : (st.st_mode | S_IWUSR);
    return (chmod(norm, m & 07777) == 0) ? 1 : 0;
}

struct PlatAppend {
    int fd;
};

PlatAppend *plat_append_open(const char *path) {
    if (!path || !*path) {
        return NULL;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    int fd = open(norm, O_WRONLY | O_CREAT | O_TRUNC | O_APPEND | O_CLOEXEC, 0666);
    if (fd < 0) {
        return NULL;
    }
    PlatAppend *a = (PlatAppend *)malloc(sizeof(*a));
    if (!a) {
        close(fd);
        return NULL;
    }
    a->fd = fd;
    return a;
}

int plat_append_write(PlatAppend *f, const void *data, size_t n) {
    if (!f) {
        return 0;
    }
    ssize_t k;
    do {
        k = write(f->fd, data, n);
    } while (k < 0 && errno == EINTR);
    return (k == (ssize_t)n) ? 1 : 0;
}

int plat_file_list(const char *dir, const char *ext, int (*cb)(const char *name, void *ctx), void *ctx) {
    if (!dir || !cb) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(dir, norm, sizeof(norm));
    DIR *d = ps5_opendir(norm);
    if (!d) {
        return 0;
    }
    size_t el = ext ? strlen(ext) : 0u;
    struct dirent *e;
    while ((e = ps5_readdir(d)) != NULL) {
        if (e->d_name[0] == '.') {
            continue;
        }
        size_t n = strlen(e->d_name);
        if (el > 0 && (n < el || strcmp(e->d_name + n - el, ext) != 0)) {
            continue;
        }
        if (!cb(e->d_name, ctx)) {
            break;
        }
    }
    (void)ps5_closedir(d);
    return 1;
}

struct PlatFile {
    int fd;
    void *mapped;
    size_t mapped_size;
};

PlatFile *plat_file_open(const char *path) {
    if (!path || !*path) {
        return NULL;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    int fd = open(norm, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return NULL;
    }
    PlatFile *f = (PlatFile *)calloc(1, sizeof(*f));
    if (!f) {
        close(fd);
        return NULL;
    }
    f->fd = fd;
    return f;
}

PlatFile *plat_file_open_unbuffered(const char *path) {
    return plat_file_open(path);
}

void plat_file_close(PlatFile *f) {
    if (!f) {
        return;
    }
    if (f->fd >= 0) {
        close(f->fd);
    }
    free(f);
}

int64_t plat_file_pread(PlatFile *f, void *buf, uint32_t n, uint64_t off) {
    if (!f || f->fd < 0) {
        return -1;
    }
    if (n > 0 && (uintptr_t)buf < PORT_PS5_GUEST_VA_LIMIT) {
        if (!port_ps5_mem_back_range((uint64_t)(uintptr_t)buf, (uint64_t)n, 1)) {
            return -2;
        }
    }
    ssize_t k;
    do {
        k = pread(f->fd, buf, (size_t)n, (off_t)off);
    } while (k < 0 && errno == EINTR);
    if (k >= 0) {
        return (int64_t)k;
    }
    return (errno == EFAULT) ? -2 : -1;
}

int plat_file_id(PlatFile *f, PlatFileId *out) {
    if (!f || !out || f->fd < 0) {
        return 0;
    }
    struct stat st;
    if (fstat(f->fd, &st) != 0) {
        return 0;
    }
    out->volume = (uint64_t)st.st_dev;
    out->file_id = (uint64_t)st.st_ino;
    out->size = (uint64_t)st.st_size;
    out->write_time = (uint64_t)st.st_mtim.tv_sec * 1000000000ULL + (uint64_t)st.st_mtim.tv_nsec;
    out->create_time = (uint64_t)st.st_ctim.tv_sec * 1000000000ULL + (uint64_t)st.st_ctim.tv_nsec;
    return 1;
}

const void *plat_file_map(PlatFile *f) {
    if (!f || f->fd < 0) {
        return NULL;
    }
    if (f->mapped) {
        return f->mapped;
    }
    struct stat st;
    if (fstat(f->fd, &st) != 0 || st.st_size <= 0) {
        return NULL;
    }
    void *v = mmap(NULL, (size_t)st.st_size, PROT_READ, MAP_PRIVATE, f->fd, 0);
    if (v == MAP_FAILED) {
        return NULL;
    }
    f->mapped = v;
    f->mapped_size = (size_t)st.st_size;
    return v;
}

static int map_fs_err(int e) {
    switch (e) {
    case 0:
        return PLAT_FS_OK;
    case ENOENT:
    case ENOTDIR:
        return PLAT_FS_NOT_FOUND;
    case EEXIST:
        return PLAT_FS_EXISTS;
    case ENOTEMPTY:
        return PLAT_FS_NOT_EMPTY;
    case EBUSY:
    case ETXTBSY:
        return PLAT_FS_BUSY;
    default:
        return PLAT_FS_ERROR;
    }
}

int plat_fs_kind(const char *path) {
    if (!path || !*path) {
        return PLAT_FS_MISSING;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    struct stat st;
    if (lstat(norm, &st) != 0) {
        /* PS5 libkernel may reject lstat() in sandboxed contexts; fall back to stat(). */
        if (stat(norm, &st) != 0) {
            return PLAT_FS_MISSING;
        }
    }
    if (S_ISLNK(st.st_mode)) return PLAT_FS_LINK;
    if (S_ISDIR(st.st_mode)) return PLAT_FS_DIR;
    return PLAT_FS_FILE;
}

int plat_fs_mkdir(const char *path) {
    if (!path || !*path) {
        return PLAT_FS_ERROR;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    if (mkdir(norm, 0777) == 0) {
        return PLAT_FS_OK;
    }
    int e = errno;
    struct stat st;
    if (stat(norm, &st) == 0) {
        return PLAT_FS_EXISTS;
    }
    return map_fs_err(e);
}

int plat_fs_rmdir(const char *path) {
    if (!path || !*path) {
        return PLAT_FS_ERROR;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    struct stat st;
    if (lstat(norm, &st) == 0 && S_ISLNK(st.st_mode)) {
        return (unlink(norm) == 0) ? PLAT_FS_OK : map_fs_err(errno);
    }
    return (rmdir(norm) == 0) ? PLAT_FS_OK : map_fs_err(errno);
}

int plat_fs_unlink(const char *path) {
    if (!path || !*path) {
        return PLAT_FS_ERROR;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    return (unlink(norm) == 0) ? PLAT_FS_OK : map_fs_err(errno);
}

int plat_fs_rename(const char *from, const char *to, int durable) {
    if (!from || !to) {
        return PLAT_FS_ERROR;
    }
    char nf[PLAT_PATH_MAX], nt[PLAT_PATH_MAX];
    normalize_path(from, nf, sizeof(nf));
    normalize_path(to, nt, sizeof(nt));
    if (plat_fs_kind(nt) != PLAT_FS_MISSING) {
        return PLAT_FS_EXISTS;
    }
    if (rename(nf, nt) != 0) {
        return map_fs_err(errno);
    }
    if (durable) {
        ps5_sync_parent_dir(nf);
        ps5_sync_parent_dir(nt);
    }
    return PLAT_FS_OK;
}

int plat_fs_link(const char *existing, const char *path) {
    /* PS5 libkernel does not support hard links; callers fall back to copy. */
    (void)existing;
    (void)path;
    return PLAT_FS_ERROR;
}

int plat_fs_links(const char *path) {
    if (!path || !*path) {
        return 0;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    struct stat st;
    return (stat(norm, &st) == 0) ? (int)st.st_nlink : 0;
}

void plat_fs_sync_dir(const char *path) {
    if (!path || !*path) {
        return;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    int fd = open(norm, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd >= 0) {
        (void)fsync(fd);
        close(fd);
    }
}

void plat_fs_busy_reason(const char *dir, char *out, size_t cap) {
    (void)dir;
    if (out && cap > 0) {
        out[0] = '\0';
    }
}

int plat_fs_list(const char *dir, int (*cb)(const char *name, int kind, uint64_t size, void *ctx), void *ctx) {
    if (!dir || !cb) {
        return PLAT_FS_ERROR;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(dir, norm, sizeof(norm));
    DIR *d = ps5_opendir(norm);
    if (!d) {
        return map_fs_err(errno);
    }
    struct dirent *e;
    char full[PLAT_PATH_MAX];
    while ((e = ps5_readdir(d)) != NULL) {
        if (strcmp(e->d_name, ".") == 0 || strcmp(e->d_name, "..") == 0) {
            continue;
        }
        int n = snprintf(full, sizeof(full), "%s/%s", norm, e->d_name);
        if (n < 0 || (size_t)n >= sizeof(full)) {
            continue;
        }
        struct stat st;
        if (lstat(full, &st) != 0 && stat(full, &st) != 0) {
            continue;
        }
        int kind = S_ISLNK(st.st_mode) ? PLAT_FS_LINK
                 : S_ISDIR(st.st_mode) ? PLAT_FS_DIR
                                       : PLAT_FS_FILE;
        uint64_t sz = (kind == PLAT_FS_FILE) ? (uint64_t)st.st_size : 0ULL;
        if (!cb(e->d_name, kind, sz, ctx)) {
            break;
        }
    }
    (void)ps5_closedir(d);
    return PLAT_FS_OK;
}

PlatFile *plat_fs_open(const char *path, int write_mode, int *err) {
    if (!path || !*path) {
        if (err) *err = PLAT_FS_ERROR;
        return NULL;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    int fd = open(norm, (write_mode ? O_RDWR : O_RDONLY) | O_CLOEXEC);
    struct stat st;
    if (fd >= 0 && (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode))) {
        close(fd);
        fd = -1;
        errno = ENOENT;
    }
    if (fd < 0) {
        if (err) *err = map_fs_err(errno);
        return NULL;
    }
    PlatFile *f = (PlatFile *)calloc(1, sizeof(*f));
    if (!f) {
        close(fd);
        if (err) *err = PLAT_FS_ERROR;
        return NULL;
    }
    f->fd = fd;
    if (err) *err = PLAT_FS_OK;
    return f;
}

PlatFile *plat_fs_create(const char *path, int *err) {
    if (!path || !*path) {
        if (err) *err = PLAT_FS_ERROR;
        return NULL;
    }
    char norm[PLAT_PATH_MAX];
    normalize_path(path, norm, sizeof(norm));
    int fd = open(norm, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0666);
    if (fd < 0) {
        if (err) *err = map_fs_err(errno);
        return NULL;
    }
    PlatFile *f = (PlatFile *)calloc(1, sizeof(*f));
    if (!f) {
        close(fd);
        if (err) *err = PLAT_FS_ERROR;
        return NULL;
    }
    f->fd = fd;
    if (err) *err = PLAT_FS_OK;
    return f;
}

int64_t plat_file_pwrite(PlatFile *f, const void *buf, uint32_t n, uint64_t off) {
    if (!f || f->fd < 0) {
        return -1;
    }
    if (n > 0 && (uintptr_t)buf < PORT_PS5_GUEST_VA_LIMIT) {
        if (!port_ps5_mem_back_range((uint64_t)(uintptr_t)buf, (uint64_t)n, 0)) {
            return -1;
        }
    }
    ssize_t k;
    do {
        k = pwrite(f->fd, buf, (size_t)n, (off_t)off);
    } while (k < 0 && errno == EINTR);
    return (int64_t)k;
}

int plat_file_set_size(PlatFile *f, uint64_t size) {
    if (!f || f->fd < 0) {
        return PLAT_FS_ERROR;
    }
    return (ftruncate(f->fd, (off_t)size) == 0) ? PLAT_FS_OK : map_fs_err(errno);
}

int plat_file_fsync(PlatFile *f) {
    return (f && f->fd >= 0 && fsync(f->fd) == 0) ? 1 : 0;
}

int plat_temp_dir(char *out, size_t cap) {
    if (!out || cap == 0) {
        return 0;
    }
    char tmp_dir[320];
    snprintf(tmp_dir, sizeof(tmp_dir), "%s/tmp", port_ps5_data_root());
    plat_file_mkdir_p(tmp_dir);
    int n = snprintf(out, cap, "%s", tmp_dir);
    return (n > 0 && (size_t)n < cap) ? 1 : 0;
}

int plat_exe_path(char *out, size_t cap) {
    if (!out || cap == 0) {
        return 0;
    }
    int n = snprintf(out, cap, "%s/eboot.bin", port_ps5_data_root());
    return (n > 0 && (size_t)n < cap) ? 1 : 0;
}

uintptr_t plat_exe_base(void) {
    Dl_info d;
    memset(&d, 0, sizeof(d));
    return ps5_dladdr((const void *)&plat_exe_base, &d) ? (uintptr_t)d.dli_fbase : 0u;
}

int plat_module_of(uintptr_t addr, char *name, size_t cap, uintptr_t *base) {
    Dl_info d;
    memset(&d, 0, sizeof(d));
    if (!ps5_dladdr((const void *)addr, &d) || !d.dli_fname) {
        if (name && cap > 0) name[0] = '\0';
        if (base) *base = 0u;
        return 0;
    }
    const char *slash = strrchr(d.dli_fname, '/');
    if (base) *base = (uintptr_t)d.dli_fbase;
    if (!name || cap == 0) {
        return 1;
    }
    int n = snprintf(name, cap, "%s", slash ? slash + 1 : d.dli_fname);
    return (n >= 0 && (size_t)n < cap) ? 1 : 0;
}

size_t plat_getenv(const char *name, char *out, size_t cap) {
    if (!name || !out || cap == 0) {
        return 0;
    }
    const char *v = getenv(name);
    if (!v || !*v) {
        return 0;
    }
    size_t n = strlen(v);
    if (n >= cap) {
        return 0;
    }
    memcpy(out, v, n + 1u);
    return n;
}

static const char *ps5_system_lang_bcp47(void) {
    static const char *const kLangTable[] = {
        "ja-JP",   /*  0 */
        "en-US",   /*  1 */
        "fr-FR",   /*  2 */
        "es-ES",   /*  3 */
        "de-DE",   /*  4 */
        "it-IT",   /*  5 */
        "nl-NL",   /*  6 */
        "pt-PT",   /*  7 */
        "ru-RU",   /*  8 */
        "ko-KR",   /*  9 */
        "zh-Hant", /* 10 */
        "zh-Hans", /* 11 */
        "fi-FI",   /* 12 */
        "sv-SE",   /* 13 */
        "da-DK",   /* 14 */
        "nb-NO",   /* 15 */
        "pl-PL",   /* 16 */
        "pt-BR",   /* 17 */
        "en-GB",   /* 18 */
        "tr-TR",   /* 19 */
        "es-419",  /* 20 */
        "ar-AE",   /* 21 */
        "fr-CA",   /* 22 */
        "cs-CZ",   /* 23 */
        "hu-HU",   /* 24 */
        "el-GR",   /* 25 */
        "ro-RO",   /* 26 */
        "th-TH",   /* 27 */
        "vi-VN",   /* 28 */
        "id-ID",   /* 29 */
        "uk-UA",   /* 30 */
    };
    int32_t lang = 1;
    if (sceSystemServiceParamGetInt(PORT_SCE_SYS_PARAM_ID_LANG, &lang) == 0 &&
        lang >= 0 && (size_t)lang < (sizeof(kLangTable) / sizeof(kLangTable[0]))) {
        return kLangTable[lang];
    }
    return "en-US";
}

const char *plat_ui_language(void) {
    static const char *cached = NULL;
    if (!cached) {
        cached = ps5_system_lang_bcp47();
    }
    return cached;
}

const char *plat_user_locale(void) {
    return plat_ui_language();
}

int plat_font_path(const char *lang, char *out, size_t cap) {
    (void)lang;
    if (out && cap > 0) {
        out[0] = '\0';
    }
    return 0;
}

int plat_os_version(char *out, size_t cap) {
    if (!out || cap == 0) {
        return 0;
    }
    struct ps5_kernel_sw_version sw;
    memset(&sw, 0, sizeof(sw));
    sw.size = sizeof(sw);
    if (sceKernelGetSystemSwVersion(&sw) == 0 && sw.text[0]) {
        sw.text[sizeof(sw.text) - 1] = '\0';
        int n = snprintf(out, cap, "PS5 FW %s", sw.text);
        return (n > 0 && (size_t)n < cap) ? 1 : 0;
    }
    int n = snprintf(out, cap, "PS5");
    return (n > 0 && (size_t)n < cap) ? 1 : 0;
}

int plat_stderr_path(char *out, size_t cap) {
    /* On PS5 stderr is piped to klog, not redirected to a regular file.
     * Returning 0 lets runtime/main.c:log_open() create and rotate
     * /data/port-ps5/logs/port.log for all rt_log/rt_fatal/crash_handler output. */
    (void)out;
    (void)cap;
    return 0;
}

/* ---- Desktop stubs ---- */
int plat_clipboard_set(const char *utf8) {
    (void)utf8;
    return 0;
}

int plat_open_folder(const char *path) {
    (void)path;
    return 0;
}

/* ---- Dynamic libraries (static Mesa RADV PS5 Vulkan bridge) ---- */
static int g_radv_sentinel = 1;

void *plat_lib_open(const char *name) {
    if (name && strstr(name, "vulkan") != NULL && vk_icdGetInstanceProcAddr != NULL) {
        return &g_radv_sentinel;
    }
    return NULL;
}

void *plat_lib_sym(void *lib, const char *name) {
    if (lib == &g_radv_sentinel && name != NULL && vk_icdGetInstanceProcAddr != NULL) {
        if (strcmp(name, "vkGetInstanceProcAddr") == 0 ||
            strcmp(name, "vk_icdGetInstanceProcAddr") == 0) {
            return (void *)(uintptr_t)vk_icdGetInstanceProcAddr;
        }
    }
    return NULL;
}

/* ---- Machine load counters ---- */
struct PlatLoad {
    uint64_t prev_wall_ns;
    uint64_t prev_cpu_ns;
};

PlatLoad *plat_load_open(const uint8_t *gpu_luid, int pci_bus) {
    (void)gpu_luid;
    (void)pci_bus;
    PlatLoad *l = (PlatLoad *)calloc(1, sizeof(*l));
    return l;
}

void plat_load_close(PlatLoad *l) {
    free(l);
}

void plat_cpu_load(PlatLoad *l, float *total_pct, float *proc_pct, float *temp_c) {
    if (total_pct) *total_pct = -1.0f;
    if (proc_pct) *proc_pct = -1.0f;
    if (temp_c) *temp_c = -1.0f;
    if (!l) {
        return;
    }
    uint64_t wall = plat_now_ns();
    uint64_t cpu = plat_process_cpu_ns();
    if (l->prev_wall_ns != 0 && wall > l->prev_wall_ns && cpu >= l->prev_cpu_ns) {
        uint64_t dt_wall = wall - l->prev_wall_ns;
        uint64_t dt_cpu = cpu - l->prev_cpu_ns;
        uint32_t cpus = plat_cpu_usable();
        if (cpus > 0 && proc_pct) {
            *proc_pct = (float)(100.0 * (double)dt_cpu / ((double)dt_wall * (double)cpus));
        }
    }
    l->prev_wall_ns = wall;
    l->prev_cpu_ns = cpu;
}

void plat_gpu_load(PlatLoad *l, float *load_pct, float *vram_used_mb) {
    (void)l;
    if (load_pct) *load_pct = -1.0f;
    if (vram_used_mb) *vram_used_mb = -1.0f;
}

/* ---- Child processes (offline: unsupported; dev bring-up: optional tcp:// remote xlate bridge) ---- */
struct PlatChild {
    int fd;
    char *req_buf;
    size_t req_len;
    size_t req_cap;
    char *resp_buf;
    size_t resp_len;
    size_t resp_pos;
};

static int xlate_send_all(int fd, const void *buf, size_t n) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    while (sent < n) {
        ssize_t w = send(fd, p + sent, n - sent, 0);
        if (w <= 0) {
            if (w < 0 && errno == EINTR) continue;
            return 0;
        }
        sent += (size_t)w;
    }
    return 1;
}

static int xlate_recv_all(int fd, void *buf, size_t n) {
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < n) {
        ssize_t r = recv(fd, p + got, n - got, 0);
        if (r <= 0) {
            if (r < 0 && errno == EINTR) continue;
            return 0;
        }
        got += (size_t)r;
    }
    return 1;
}

static int xlate_extract_json_str(const char *json, const char *field, char *out, size_t cap) {
    char pat[64];
    int plen = snprintf(pat, sizeof(pat), "\"%s\":\"", field);
    if (plen <= 0 || (size_t)plen >= sizeof(pat)) return 0;
    const char *p = strstr(json, pat);
    if (!p) return 0;
    p += plen;
    size_t oi = 0;
    while (*p && *p != '"' && oi + 1u < cap) {
        if (*p == '\\' && p[1]) {
            ++p;
        }
        out[oi++] = *p++;
    }
    out[oi] = '\0';
    return (*p == '"') ? 1 : 0;
}

static uint8_t *xlate_read_file(const char *path, size_t *out_len) {
    *out_len = 0;
    int fd = open(path, O_RDONLY);
    if (fd < 0) return NULL;
    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size < 0 || st.st_size > (64LL << 20)) {
        (void)close(fd);
        return NULL;
    }
    size_t sz = (size_t)st.st_size;
    uint8_t *buf = (uint8_t *)malloc(sz ? sz : 1u);
    if (!buf) {
        (void)close(fd);
        return NULL;
    }
    size_t off = 0;
    while (off < sz) {
        ssize_t r = read(fd, buf + off, sz - off);
        if (r <= 0) {
            if (r < 0 && errno == EINTR) continue;
            free(buf);
            (void)close(fd);
            return NULL;
        }
        off += (size_t)r;
    }
    (void)close(fd);
    *out_len = sz;
    return buf;
}

static int xlate_write_file(const char *path, const void *data, size_t n) {
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
    if (fd < 0) return 0;
    int ok = write_all_fd(fd, data, n);
    (void)close(fd);
    return ok;
}

PlatChild *plat_child_start(const char *exe, const char *arg, uint32_t *err) {
    if (exe && *exe) {
        int fd = open(exe, O_RDONLY);
        if (fd >= 0) {
            char spec[128];
            ssize_t n = read(fd, spec, sizeof(spec) - 1u);
            (void)close(fd);
            if (n > 6) {
                spec[n] = '\0';
                while (n > 0 && (spec[n - 1] == '\n' || spec[n - 1] == '\r' || spec[n - 1] == ' ')) {
                    spec[--n] = '\0';
                }
                if (strncmp(spec, "tcp://", 6) == 0) {
                    const char *hp = spec + 6;
                    const char *colon = strchr(hp, ':');
                    if (colon && colon > hp) {
                        char host[64];
                        size_t hlen = (size_t)(colon - hp);
                        if (hlen < sizeof(host)) {
                            memcpy(host, hp, hlen);
                            host[hlen] = '\0';
                            int port = atoi(colon + 1);
                            struct sockaddr_in sa;
                            memset(&sa, 0, sizeof(sa));
                            sa.sin_len = (uint8_t)sizeof(sa);
                            sa.sin_family = AF_INET;
                            sa.sin_port = htons((uint16_t)port);
                            if (port > 0 && port < 65536 && inet_pton(AF_INET, host, &sa.sin_addr) == 1) {
                                int s = socket(AF_INET, SOCK_STREAM, 0);
                                if (s >= 0) {
                                    struct timeval tv;
                                    tv.tv_sec = 3;
                                    tv.tv_usec = 0;
                                    (void)setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
                                    (void)setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
                                    if (connect(s, (const struct sockaddr *)&sa, sizeof(sa)) == 0) {
                                        tv.tv_sec = 15;
                                        (void)setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
                                        PlatChild *c = (PlatChild *)calloc(1, sizeof(*c));
                                        if (c) {
                                            c->fd = s;
                                            char msg[192];
                                            snprintf(msg, sizeof(msg),
                                                     "[" PORT_DATA_SLUG "][xlate] connected remote translator %s:%d\n",
                                                     host, port);
                                            port_ps5_klog(msg);
                                            return c;
                                        }
                                    } else {
                                        int ce = errno;
                                        char emsg[192];
                                        snprintf(emsg, sizeof(emsg),
                                                 "[" PORT_DATA_SLUG "][xlate] connect(%s:%d) failed errno=%d\n",
                                                 host, port, ce);
                                        port_ps5_klog(emsg);
                                    }
                                    (void)close(s);
                                } else {
                                    int se = errno;
                                    char emsg[160];
                                    snprintf(emsg, sizeof(emsg),
                                             "[" PORT_DATA_SLUG "][xlate] socket() failed errno=%d\n", se);
                                    port_ps5_klog(emsg);
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    char msg[256];
    snprintf(
        msg, sizeof(msg),
        "[" PORT_DATA_SLUG "] plat_child_start(%s, %s): child processes unsupported on PS5\n",
        exe ? exe : "(null)", arg ? arg : "(null)"
    );
    port_ps5_klog(msg);
    if (err) {
        *err = (uint32_t)ENOENT;
    }
    return NULL;
}

void plat_child_stop(PlatChild *c) {
    if (!c) return;
    if (c->fd >= 0) {
        (void)close(c->fd);
    }
    free(c->req_buf);
    free(c->resp_buf);
    free(c);
}

int plat_child_write(PlatChild *c, const void *data, size_t n) {
    if (!c || c->fd < 0 || (!data && n > 0)) {
        return 0;
    }
    if (n == 0) {
        return 1;
    }
    if (c->req_len + n + 1u > c->req_cap) {
        size_t ncap = c->req_cap ? c->req_cap * 2u : 4096u;
        while (ncap < c->req_len + n + 1u) {
            ncap *= 2u;
        }
        char *nb = (char *)realloc(c->req_buf, ncap);
        if (!nb) return 0;
        c->req_buf = nb;
        c->req_cap = ncap;
    }
    memcpy(c->req_buf + c->req_len, data, n);
    c->req_len += n;
    c->req_buf[c->req_len] = '\0';

    if (!memchr(data, '\n', n)) {
        return 1;
    }
    /* Strip trailing newline(s) for framing. */
    size_t line_len = c->req_len;
    while (line_len > 0 && (c->req_buf[line_len - 1u] == '\n' || c->req_buf[line_len - 1u] == '\r')) {
        --line_len;
    }
    c->req_buf[line_len] = '\0';

    char key[128] = {0}, code_path[PLAT_PATH_MAX] = {0}, out_dir[PLAT_PATH_MAX] = {0};
    if (!xlate_extract_json_str(c->req_buf, "key", key, sizeof(key)) ||
        !xlate_extract_json_str(c->req_buf, "code", code_path, sizeof(code_path)) ||
        !xlate_extract_json_str(c->req_buf, "out", out_dir, sizeof(out_dir))) {
        c->req_len = 0;
        return 0;
    }

    size_t code_len = 0;
    uint8_t *code_buf = xlate_read_file(code_path, &code_len);
    if (!code_buf) {
        c->req_len = 0;
        return 0;
    }

    uint32_t hdr[2];
    hdr[0] = (uint32_t)line_len;
    hdr[1] = (uint32_t)code_len;
    int ok = xlate_send_all(c->fd, hdr, sizeof(hdr)) &&
             xlate_send_all(c->fd, c->req_buf, line_len) &&
             (code_len == 0 || xlate_send_all(c->fd, code_buf, code_len));
    free(code_buf);
    c->req_len = 0;
    if (!ok) {
        return 0;
    }

    uint32_t rhdr[3] = {0, 0, 0};
    if (!xlate_recv_all(c->fd, rhdr, sizeof(rhdr))) {
        return 0;
    }
    uint32_t reply_len = rhdr[0];
    uint32_t spv_len = rhdr[1];
    uint32_t res_len = rhdr[2];
    if (reply_len > (1u << 20) || spv_len > (32u << 20) || res_len > (8u << 20)) {
        return 0;
    }

    char *reply = (char *)malloc((size_t)reply_len + 2u);
    uint8_t *spv = spv_len ? (uint8_t *)malloc(spv_len) : NULL;
    uint8_t *res = res_len ? (uint8_t *)malloc(res_len) : NULL;
    if (!reply || (spv_len && !spv) || (res_len && !res)) {
        free(reply);
        free(spv);
        free(res);
        return 0;
    }

    ok = (reply_len == 0 || xlate_recv_all(c->fd, reply, reply_len)) &&
         (spv_len == 0 || xlate_recv_all(c->fd, spv, spv_len)) &&
         (res_len == 0 || xlate_recv_all(c->fd, res, res_len));
    if (!ok) {
        free(reply);
        free(spv);
        free(res);
        return 0;
    }

    if (spv_len > 0 && res_len > 0) {
        char spv_path[PLAT_PATH_MAX + 96];
        char res_path[PLAT_PATH_MAX + 96];
        snprintf(spv_path, sizeof(spv_path), "%s/%s.spv", out_dir, key);
        snprintf(res_path, sizeof(res_path), "%s/%s.res.json", out_dir, key);
        (void)xlate_write_file(spv_path, spv, spv_len);
        (void)xlate_write_file(res_path, res, res_len);
    }
    free(spv);
    free(res);

    reply[reply_len] = '\n';
    reply[reply_len + 1u] = '\0';
    free(c->resp_buf);
    c->resp_buf = reply;
    c->resp_len = (size_t)reply_len + 1u;
    c->resp_pos = 0;
    return 1;
}

long plat_child_read(PlatChild *c, void *buf, size_t cap) {
    if (!c || !buf || cap == 0) {
        return -1L;
    }
    if (!c->resp_buf || c->resp_pos >= c->resp_len) {
        return 0L;
    }
    size_t avail = c->resp_len - c->resp_pos;
    size_t take = (avail < cap) ? avail : cap;
    memcpy(buf, c->resp_buf + c->resp_pos, take);
    c->resp_pos += take;
    return (long)take;
}
