/*
 * bayo2-ps5-recomp — PlayStation 5 (Prospero / x86_64-sie-ps5) Win32 compatibility layer.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Replaces third_party/upstream/runtime/linux/win32_compat.c for PS5 without modifying
 * third_party/upstream/:
 *   - Lazy 64 KiB DMEM demand-commit (BAYO2_PS5_DIRECT_MEM_TYPE = 12, WB Onion RAM) with
 *     private-VA zeroing before shared guest VA publication.
 *   - sceKernelMprotect(..., PROT_READ) + SIGSEGV dirty-page write-watch (no Linux syscalls).
 *   - 20-line x86-64 System V callee-saved fiber switcher + 4 MiB posix_memalign(0x4000) stacks.
 *   - sceKernelReadTsc() high-resolution QPC + sub-250 us TSC spin in Sleep().
 *   - port_ps5_mem_back_range() guarded strictly to reserved guest VA before pread/pwrite.
 *   - Static LoadLibraryA/GetProcAddress dispatch for ssbu_glslang.dll and Vulkan ICD procs.
 *   - Clean ExitProcess(0) via sceSystemServiceLoadExec("exit", NULL) and startup housekeeping.
 */

#include <malloc_np.h>

#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wbuiltin-macro-redefined"
#pragma push_macro("__STDC__")
#undef __STDC__
#define __STDC__ 0
#include "windows.h"
#pragma pop_macro("__STDC__")
#pragma clang diagnostic pop

#include "psapi.h"
#include "wincrypt.h"
#include "bayo2_ps5_va.h"
#include "port_plat_ps5.h"

#include <ps5platform/kernel.h>
#include <ps5platform/klog.h>
#include <ps5platform/libc.h>

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <fnmatch.h>
#include <limits.h>
#include <math.h>
#include <signal.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>

_Static_assert(BAYO2_PS5_DIRECT_MEM_TYPE == PS5_KERNEL_DIRECT_TYPE_CPU,
               "Bayo2 DMEM type must match PS5_KERNEL_DIRECT_TYPE_CPU (12)");
_Static_assert(offsetof(ucontext_t, uc_mcontext) == 64,
               "PS5 ucontext_t layout mismatch: uc_mcontext must be at offset 64");
_Static_assert(sizeof(WCHAR) == 2, "PS5 ABI requires 16-bit WCHAR");

/* ---- PS5 libkernel / SystemService / UserService externs ---- */
extern int32_t sceKernelUsleep(uint32_t microseconds);
extern int32_t sceSystemServiceLoadExec(const char *path, const char *const *argv);
extern int32_t sceSystemServiceHideSplashScreen(void);
extern int32_t scePthreadSetprio(pthread_t thread, int prio);
extern int32_t sceUserServiceInitialize(const void *params) __attribute__((weak));
extern int32_t sceUserServiceGetInitialUser(int32_t *user_id) __attribute__((weak));
extern int32_t sceUserServiceGetUserName(int32_t user_id, char *user_name, size_t size) __attribute__((weak));

/* ---- Static dispatch weak targets (glslang, Vulkan ICD/dispatch, game_eh, opus) ---- */
extern int ssbu_glsl_to_spirv(int stage, const char *src, uint32_t **words, size_t *count,
                              char *log, size_t log_size) __attribute__((weak));
extern void ssbu_spirv_free(uint32_t *words) __attribute__((weak));
extern void *vk_icdGetInstanceProcAddr(void *instance, const char *pName) __attribute__((weak));
extern void game_eh_bind(void) __attribute__((weak));
extern int opus_decoder_get_size(int channels) __attribute__((weak));
extern int opus_decoder_init(void *st, int fs, int channels) __attribute__((weak));
extern int opus_decode(void *st, const unsigned char *data, int len, int16_t *pcm,
                       int frame_size, int decode_fec) __attribute__((weak));

#define VK_DISPATCH_WEAK_DECL(name) extern void name(void) __attribute__((weak))
VK_DISPATCH_WEAK_DECL(vkEnumerateInstanceLayerProperties);
VK_DISPATCH_WEAK_DECL(vkEnumerateInstanceExtensionProperties);
VK_DISPATCH_WEAK_DECL(vkEnumerateInstanceVersion);
VK_DISPATCH_WEAK_DECL(vkCreateInstance);
VK_DISPATCH_WEAK_DECL(vkDestroyInstance);
VK_DISPATCH_WEAK_DECL(vkGetInstanceProcAddr);
VK_DISPATCH_WEAK_DECL(vkEnumeratePhysicalDevices);
VK_DISPATCH_WEAK_DECL(vkGetPhysicalDeviceProperties);
VK_DISPATCH_WEAK_DECL(vkGetPhysicalDeviceQueueFamilyProperties);
VK_DISPATCH_WEAK_DECL(vkEnumerateDeviceExtensionProperties);
VK_DISPATCH_WEAK_DECL(vkDestroySurfaceKHR);
VK_DISPATCH_WEAK_DECL(vkGetPhysicalDeviceSurfaceSupportKHR);
VK_DISPATCH_WEAK_DECL(vkGetPhysicalDeviceSurfaceCapabilitiesKHR);
VK_DISPATCH_WEAK_DECL(vkGetPhysicalDeviceSurfaceFormatsKHR);
VK_DISPATCH_WEAK_DECL(vkGetPhysicalDeviceSurfacePresentModesKHR);
VK_DISPATCH_WEAK_DECL(vkCreateDevice);
VK_DISPATCH_WEAK_DECL(vkDestroyDevice);
VK_DISPATCH_WEAK_DECL(vkGetDeviceQueue);
VK_DISPATCH_WEAK_DECL(vkDeviceWaitIdle);
VK_DISPATCH_WEAK_DECL(vkCreateSwapchainKHR);
VK_DISPATCH_WEAK_DECL(vkDestroySwapchainKHR);
VK_DISPATCH_WEAK_DECL(vkGetSwapchainImagesKHR);
VK_DISPATCH_WEAK_DECL(vkAcquireNextImageKHR);
VK_DISPATCH_WEAK_DECL(vkQueuePresentKHR);
VK_DISPATCH_WEAK_DECL(vkQueueSubmit);
VK_DISPATCH_WEAK_DECL(vkCreateCommandPool);
VK_DISPATCH_WEAK_DECL(vkDestroyCommandPool);
VK_DISPATCH_WEAK_DECL(vkAllocateCommandBuffers);
VK_DISPATCH_WEAK_DECL(vkBeginCommandBuffer);
VK_DISPATCH_WEAK_DECL(vkEndCommandBuffer);
VK_DISPATCH_WEAK_DECL(vkResetCommandBuffer);
VK_DISPATCH_WEAK_DECL(vkCmdPipelineBarrier);
VK_DISPATCH_WEAK_DECL(vkCmdClearColorImage);
VK_DISPATCH_WEAK_DECL(vkCreateSemaphore);
VK_DISPATCH_WEAK_DECL(vkDestroySemaphore);
VK_DISPATCH_WEAK_DECL(vkCreateFence);
VK_DISPATCH_WEAK_DECL(vkDestroyFence);
VK_DISPATCH_WEAK_DECL(vkWaitForFences);
VK_DISPATCH_WEAK_DECL(vkResetFences);
#undef VK_DISPATCH_WEAK_DECL

/* ---- PS5 data root, klog, and startup housekeeping ---- */
static volatile int32_t g_data_root_state = 0;
static char g_data_root[256] = "/data/bayo2-ps5";
static pthread_mutex_t g_klog_mu = PTHREAD_MUTEX_INITIALIZER;
static int g_klog_fd = -1;

static int ps5_read_small_file(const char *path, char *out, size_t cap) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return 0;
    }
    ssize_t n = read(fd, out, cap - 1u);
    close(fd);
    if (n <= 0) {
        return 0;
    }
    out[n] = '\0';
    while (n > 0 && (out[n - 1] == '\n' || out[n - 1] == '\r' ||
                     out[n - 1] == ' ' || out[n - 1] == '/')) {
        out[--n] = '\0';
    }
    return n > 1 && out[0] == '/';
}

const char *port_ps5_data_root(void) {
    if (__builtin_expect(__atomic_load_n(&g_data_root_state, __ATOMIC_ACQUIRE) == 2, 1)) {
        return g_data_root;
    }
    int32_t exp = 0;
    if (!__atomic_compare_exchange_n(&g_data_root_state, &exp, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED)) {
        while (__atomic_load_n(&g_data_root_state, __ATOMIC_ACQUIRE) != 2) {
            __builtin_ia32_pause();
        }
        return g_data_root;
    }

    int resolved = ps5_read_small_file("/app0/bayo2_data_root.txt", g_data_root, sizeof(g_data_root));
    if (!resolved) {
        const char *env = getenv("BAYO2_PS5_DATA_ROOT");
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
    if (!resolved) {
        static const char *const k_drives[] = {
            "/mnt/ext1/bayo2-ps5",
            "/mnt/ext0/bayo2-ps5",
            "/mnt/usb0/bayo2-ps5",
            "/data/bayo2-ps5",
        };
        for (size_t i = 0; i < sizeof(k_drives) / sizeof(k_drives[0]); ++i) {
            struct stat st;
            if (stat(k_drives[i], &st) == 0 && S_ISDIR(st.st_mode)) {
                snprintf(g_data_root, sizeof(g_data_root), "%s", k_drives[i]);
                resolved = 1;
                break;
            }
        }
    }
    if (!resolved) {
        snprintf(g_data_root, sizeof(g_data_root), "/data/bayo2-ps5");
    }
    __atomic_store_n(&g_data_root_state, 2, __ATOMIC_RELEASE);
    return g_data_root;
}

void port_ps5_klog(const char *msg) {
    if (!msg || !*msg) {
        return;
    }
    (void)sceKernelDebugOutText(0, msg);
    pthread_mutex_lock(&g_klog_mu);
    if (g_klog_fd < 0) {
        const char *root = port_ps5_data_root();
        char logs_dir[320];
        char log_path[340];
        snprintf(logs_dir, sizeof(logs_dir), "%s/logs", root);
        snprintf(log_path, sizeof(log_path), "%s/bayo2_ps5.log", logs_dir);
        (void)mkdir(root, 0777);
        (void)mkdir(logs_dir, 0777);
        g_klog_fd = open(log_path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0666);
    }
    if (g_klog_fd >= 0) {
        ssize_t w = write(g_klog_fd, msg, strlen(msg));
        (void)w;
    }
    pthread_mutex_unlock(&g_klog_mu);
}

void port_ps5_klog_signal_safe(const char *msg) {
    if (!msg || !*msg) {
        return;
    }
    (void)sceKernelDebugOutText(0, msg);
    int fd = __atomic_load_n(&g_klog_fd, __ATOMIC_RELAXED);
    if (fd >= 0) {
        size_t len = 0;
        while (msg[len] != '\0') {
            ++len;
        }
        ssize_t w = write(fd, msg, len);
        (void)w;
    }
}

static volatile int g_housekeeping_done = 0;

static void *bayo2_exit_watchdog_thread(void *arg) {
    (void)arg;
    const char *root = port_ps5_data_root();
    (void)mkdir(root, 0777);
    char exit_flag[320];
    snprintf(exit_flag, sizeof(exit_flag), "%s/exit.flag", root);
    for (;;) {
        struct stat st;
        if (stat(exit_flag, &st) == 0) {
            (void)unlink(exit_flag);
            (void)sceSystemServiceLoadExec("exit", NULL);
            _exit(0);
        }
        usleep(250000u);
    }
    return NULL;
}

void bayo2_ps5_startup_housekeeping(void) {
    int expected = 0;
    if (!__atomic_compare_exchange_n(&g_housekeeping_done, &expected, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        return;
    }
    /* Dismiss PS5 Shell pic0.dds splash overlay so HDMI Vulkan output is visible
     * and the Control Center transitions out of the launching/splash state. */
    (void)sceSystemServiceHideSplashScreen();
    const char *root = port_ps5_data_root();
    (void)mkdir(root, 0777);
    char exit_flag[320];
    char verbose_flag[320];
    snprintf(exit_flag, sizeof(exit_flag), "%s/exit.flag", root);
    snprintf(verbose_flag, sizeof(verbose_flag), "%s/verbose.flag", root);
    (void)unlink(exit_flag);
    {
        pthread_t wth;
        pthread_attr_t wa;
        pthread_attr_init(&wa);
        pthread_attr_setdetachstate(&wa, PTHREAD_CREATE_DETACHED);
        pthread_attr_setstacksize(&wa, 256u * 1024u);
        (void)pthread_create(&wth, &wa, bayo2_exit_watchdog_thread, NULL);
        pthread_attr_destroy(&wa);
    }

    struct stat st;
    const char *env_verbose = getenv("BAYO2_VERBOSE");
    int verbose = (stat(verbose_flag, &st) == 0) || (env_verbose && env_verbose[0] == '1');
    if (verbose) {
        char log_dir[320];
        char log_path[384];
        snprintf(log_dir, sizeof(log_dir), "%s/logs", root);
        (void)mkdir(log_dir, 0777);
        snprintf(log_path, sizeof(log_path), "%s/logs/bayo2_boot.log", root);
        int lfd = open(log_path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
        if (lfd >= 0) {
            (void)write(lfd, "[bayo2-ps5] startup housekeeping OK\n", 36);
            (void)dup2(lfd, STDOUT_FILENO);
            (void)dup2(lfd, STDERR_FILENO);
            if (lfd != STDOUT_FILENO && lfd != STDERR_FILENO) {
                close(lfd);
            }
            (void)freopen(log_path, "a", stdout);
            (void)freopen(log_path, "a", stderr);
            setvbuf(stdout, NULL, _IONBF, 0);
            setvbuf(stderr, NULL, _IONBF, 0);
        }
    } else {
        int devnull = open("/dev/null", O_WRONLY | O_CLOEXEC);
        if (devnull >= 0) {
            (void)dup2(devnull, STDOUT_FILENO);
            (void)dup2(devnull, STDERR_FILENO);
            if (devnull != STDOUT_FILENO && devnull != STDERR_FILENO) {
                close(devnull);
            }
            (void)freopen("/dev/null", "w", stdout);
            (void)freopen("/dev/null", "w", stderr);
        }
    }

    /* Wire B2recomp runtime environment variables & working directory for PS5. */
    char buf[512];
    if (!getenv("SSBU_ROMFS")) {
        if (stat("/app0/game/romfs", &st) == 0 && S_ISDIR(st.st_mode)) {
            setenv("SSBU_ROMFS", "/app0/game/romfs", 0);
        } else if (stat("/app0/romfs", &st) == 0 && S_ISDIR(st.st_mode)) {
            setenv("SSBU_ROMFS", "/app0/romfs", 0);
        } else {
            snprintf(buf, sizeof(buf), "%s/game/romfs", root);
            setenv("SSBU_ROMFS", buf, 0);
        }
    }
    if (!getenv("SSBU_USERDATA")) {
        snprintf(buf, sizeof(buf), "%s/saves", root);
        (void)mkdir(buf, 0777);
        setenv("SSBU_USERDATA", buf, 0);
    }
    if (!getenv("SSBU_MODS")) {
        int has_user_mods = 0;
        snprintf(buf, sizeof(buf), "%s/mods", root);
        DIR *md = opendir(buf);
        if (md != NULL) {
            struct dirent *de;
            while ((de = readdir(md)) != NULL) {
                if (de->d_name[0] != '.') {
                    has_user_mods = 1;
                    break;
                }
            }
            closedir(md);
        }
        if (!has_user_mods && stat("/app0/mods", &st) == 0 && S_ISDIR(st.st_mode)) {
            setenv("SSBU_MODS", "/app0/mods", 0);
        } else {
            setenv("SSBU_MODS", buf, 0);
        }
    }
    if (!getenv("SSBU_TRACE")) {
        if (verbose) {
            snprintf(buf, sizeof(buf), "%s/logs", root);
            (void)mkdir(buf, 0777);
            snprintf(buf, sizeof(buf), "%s/logs/boot_trace.txt", root);
            setenv("SSBU_TRACE", buf, 0);
        } else {
            setenv("SSBU_TRACE", "/dev/null", 0);
        }
    }
    if (!getenv("SSBU_VK_PRESENT")) {
        setenv("SSBU_VK_PRESENT", "fifo", 0);
    }
    if (!getenv("SSBU_VK_GPL")) {
        setenv("SSBU_VK_GPL", "0", 0);
    }
    if (!getenv("SSBU_VK_WATCHDOG")) {
        setenv("SSBU_VK_WATCHDOG", "0", 0);
    }
    if (!getenv("SSBU_VK_FLASHLOG")) {
        setenv("SSBU_VK_FLASHLOG", "0", 0);
    }
    if (!getenv("SSBU_VK_MISSING")) {
        setenv("SSBU_VK_MISSING", "warn", 0);
    }
    if (!getenv("SSBU_VOLUME")) {
        setenv("SSBU_VOLUME", "100", 0);
    }
    if (!getenv("SSBU_FONTS")) {
        if (stat("/app0/sysdata/fonts", &st) == 0 && S_ISDIR(st.st_mode)) {
            setenv("SSBU_FONTS", "/app0/sysdata/fonts", 0);
        } else {
            snprintf(buf, sizeof(buf), "%s/sysdata", root);
            (void)mkdir(buf, 0777);
            snprintf(buf, sizeof(buf), "%s/sysdata/fonts", root);
            (void)mkdir(buf, 0777);
            setenv("SSBU_FONTS", buf, 0);
        }
    }
    if (!getenv("MESA_SHADER_CACHE_DIR")) {
        snprintf(buf, sizeof(buf), "%s/mesa-cache", root);
        (void)mkdir(buf, 0777);
        setenv("MESA_SHADER_CACHE_DIR", buf, 0);
    }

    /* Locate main.elf + sdk.elf directory so boot.c default argv[1]="main.elf" resolves. */
    const char *exefs_candidates[3] = {
        "/app0/exefs",
        "/app0",
        NULL,
    };
    char data_exefs[512];
    snprintf(data_exefs, sizeof(data_exefs), "%s/game/exefs", root);
    exefs_candidates[2] = data_exefs;
    for (int i = 0; i < 3; ++i) {
        snprintf(buf, sizeof(buf), "%s/main.elf", exefs_candidates[i]);
        if (stat(buf, &st) == 0) {
            (void)chdir(exefs_candidates[i]);
            break;
        }
    }
}

/* PS5 .text is execute-only (XOM); skip hostrt.c audit_trivial() .text byte inspection. */
void audit_startup(void) {}

/* ---- process arguments and environment ---- */
int __argc;
char **__argv;

extern int bayo2_upstream_main(int argc, char **argv) __attribute__((weak));

__attribute__((weak)) int main(int argc, char **argv) {
    bayo2_ps5_startup_housekeeping();
    if (!bayo2_upstream_main) {
        return 0;
    }
    if (argc > 1 && argv && argv[1] && argv[1][0] == '/') {
        return bayo2_upstream_main(argc, argv);
    }
    const char *root = port_ps5_data_root();
    static char elf_path[512];
    char cand[3][512];
    snprintf(cand[0], sizeof(cand[0]), "/app0/main.elf");
    snprintf(cand[1], sizeof(cand[1]), "/app0/exefs/main.elf");
    snprintf(cand[2], sizeof(cand[2]), "%s/game/exefs/main.elf", root);
    elf_path[0] = '\0';
    struct stat st;
    for (int i = 0; i < 3; ++i) {
        if (stat(cand[i], &st) == 0) {
            snprintf(elf_path, sizeof(elf_path), "%s", cand[i]);
            break;
        }
    }
    if (!elf_path[0]) {
        snprintf(elf_path, sizeof(elf_path), "%s", cand[0]);
    }
    static char *fake_argv[3];
    fake_argv[0] = (argc > 0 && argv && argv[0]) ? argv[0] : (char *)"/app0/eboot.bin";
    fake_argv[1] = elf_path;
    fake_argv[2] = NULL;
    __argc = 2;
    __argv = fake_argv;
    return bayo2_upstream_main(2, fake_argv);
}

__attribute__((constructor))
static void compat_args(void) {
    __argc = 0;
    __argv = NULL;
    bayo2_ps5_startup_housekeeping();
}

int _putenv(const char *kv) {
    return putenv(strdup(kv)) ? -1 : 0;
}

char *_fullpath(char *out, const char *path, size_t n) {
    char tmp[PATH_MAX];
    char p[PATH_MAX];
    snprintf(p, sizeof p, "%s", path ? path : "");
    for (char *c = p; *c; c++) {
        if (*c == '\\') *c = '/';
    }
    char *r = ps5_realpath(p, tmp);
    if (!r) {
        if (p[0] == '/') {
            snprintf(tmp, sizeof tmp, "%s", p);
        } else {
            char cwd[PATH_MAX];
            if (!ps5_getcwd(cwd, sizeof cwd)) {
                return NULL;
            }
            snprintf(tmp, sizeof tmp, "%s/%s", cwd, p);
        }
    }
    size_t len = strlen(tmp) + 1u;
    if (!out) {
        return strdup(tmp);
    }
    if (len > n) {
        return NULL;
    }
    memcpy(out, tmp, len);
    return out;
}

/* ---- time (sceKernelReadTsc + sub-250 us TSC spin in Sleep) ---- */
static uint64_t g_tsc_freq = 0;

static uint64_t ps5_tsc_freq(void) {
    uint64_t f = __atomic_load_n(&g_tsc_freq, __ATOMIC_ACQUIRE);
    if (__builtin_expect(f == 0, 0)) {
        f = sceKernelGetTscFrequency();
        if (f == 0) {
            f = 1000000000ULL;
        }
        __atomic_store_n(&g_tsc_freq, f, __ATOMIC_RELEASE);
    }
    return f;
}

static int64_t now_ns(void) {
    uint64_t tsc = sceKernelReadTsc();
    uint64_t freq = ps5_tsc_freq();
    return (int64_t)(((__uint128_t)tsc * 1000000000ULL) / freq);
}

BOOL QueryPerformanceCounter(LARGE_INTEGER *c) {
    c->QuadPart = (LONGLONG)sceKernelReadTsc();
    return TRUE;
}

BOOL QueryPerformanceFrequency(LARGE_INTEGER *f) {
    f->QuadPart = (LONGLONG)ps5_tsc_freq();
    return TRUE;
}

ULONGLONG GetTickCount64(void) {
    return (ULONGLONG)(now_ns() / 1000000LL);
}

void Sleep(DWORD ms) {
    if (!ms) {
        sched_yield();
        return;
    }
    const uint64_t freq = ps5_tsc_freq();
    const uint64_t start = sceKernelReadTsc();
    const uint64_t wait_ticks = (uint64_t)(((__uint128_t)ms * freq) / 1000ULL);
    const uint64_t target = start + wait_ticks;
    const uint64_t spin_window = (uint64_t)(((__uint128_t)250ULL * freq) / 1000000ULL);

    for (;;) {
        uint64_t cur = sceKernelReadTsc();
        if (cur >= target) {
            break;
        }
        uint64_t rem = target - cur;
        if (rem <= spin_window) {
            /* Sub-250 us TSC spin avoids PS5 sceKernelUsleep 1-4 ms timer slack. */
            while (sceKernelReadTsc() < target) {
                __builtin_ia32_pause();
            }
            break;
        }
        uint64_t sleep_ticks = rem - spin_window;
        uint64_t us = (uint64_t)(((__uint128_t)sleep_ticks * 1000000ULL) / freq);
        if (us > 1000000ULL) {
            us = 1000000ULL;
        }
        if (us > 0) {
            (void)sceKernelUsleep((uint32_t)us);
        } else {
            __builtin_ia32_pause();
        }
    }
}

void GetSystemTimeAsFileTime(FILETIME *ft) {
    struct timespec t;
    clock_gettime(CLOCK_REALTIME, &t);
    uint64_t v = (uint64_t)t.tv_sec * 10000000ULL + (uint64_t)t.tv_nsec / 100ULL + 116444736000000000ULL;
    ft->dwLowDateTime = (DWORD)v;
    ft->dwHighDateTime = (DWORD)(v >> 32);
}

static void st_of(const struct tm *t, long ms, SYSTEMTIME *st) {
    st->wYear = (WORD)(t->tm_year + 1900);
    st->wMonth = (WORD)(t->tm_mon + 1);
    st->wDayOfWeek = (WORD)t->tm_wday;
    st->wDay = (WORD)t->tm_mday;
    st->wHour = (WORD)t->tm_hour;
    st->wMinute = (WORD)t->tm_min;
    st->wSecond = (WORD)t->tm_sec;
    st->wMilliseconds = (WORD)ms;
}

void GetLocalTime(SYSTEMTIME *st) {
    struct timespec t;
    struct tm m;
    clock_gettime(CLOCK_REALTIME, &t);
    ps5_localtime_r(&t.tv_sec, &m);
    st_of(&m, t.tv_nsec / 1000000L, st);
}

void GetSystemTime(SYSTEMTIME *st) {
    struct timespec t;
    struct tm m;
    clock_gettime(CLOCK_REALTIME, &t);
    ps5_gmtime_r(&t.tv_sec, &m);
    st_of(&m, t.tv_nsec / 1000000L, st);
}

DWORD GetCurrentProcessorNumber(void) {
    int32_t c = sceKernelGetCurrentCpu();
    return c < 0 ? 0u : (DWORD)c;
}

static struct timespec realtime_deadline_ms(DWORD ms) {
    struct timespec t;
    clock_gettime(CLOCK_REALTIME, &t);
    int64_t ns = (int64_t)t.tv_sec * 1000000000LL + t.tv_nsec + (int64_t)ms * 1000000LL;
    return (struct timespec){ (time_t)(ns / 1000000000LL), (long)(ns % 1000000000LL) };
}

static struct timespec monotonic_ts_of_ns(int64_t monotonic_ns) {
    return (struct timespec){ (time_t)(monotonic_ns / 1000000000LL), (long)(monotonic_ns % 1000000000LL) };
}

/* ---- last error & thread id ---- */
static _Thread_local DWORD tl_last_error = 0;
static _Thread_local DWORD tl_tid = 0;
static volatile uint32_t g_next_tid = 1u;

DWORD GetLastError(void) {
    return tl_last_error;
}

void SetLastError(DWORD e) {
    tl_last_error = e;
}

DWORD GetCurrentThreadId(void) {
    if (__builtin_expect(tl_tid == 0, 0)) {
        uint32_t id = __atomic_fetch_add(&g_next_tid, 1u, __ATOMIC_RELAXED);
        if (id == 0) {
            id = __atomic_fetch_add(&g_next_tid, 1u, __ATOMIC_RELAXED);
        }
        tl_tid = id;
    }
    return tl_tid;
}

/* ---- critical sections, condition variables, init-once ---- */
void InitializeCriticalSection(CRITICAL_SECTION *c) {
    c->LockCount = -1;
    c->RecursionCount = 0;
    c->OwningThread = NULL;
    pthread_mutexattr_t a;
    pthread_mutexattr_init(&a);
    pthread_mutexattr_settype(&a, PTHREAD_MUTEX_RECURSIVE);
    pthread_mutex_init(&c->m, &a);
    pthread_mutexattr_destroy(&a);
    c->ready = 1;
}

static BOOL cv_sleep(CONDITION_VARIABLE *v, DWORD ms, void (*release)(void *), void (*acquire)(void *), void *lock) {
    struct timespec dl = ms == INFINITE ? (struct timespec){0, 0} : realtime_deadline_ms(ms);
    int timed_out = 0;
    pthread_mutex_lock(&v->m);
    uint64_t seq = v->seq;
    release(lock);
    while (v->seq == seq) {
        if (ms == INFINITE) {
            pthread_cond_wait(&v->c, &v->m);
        } else if (pthread_cond_timedwait(&v->c, &v->m, &dl) == ETIMEDOUT) {
            timed_out = (v->seq == seq);
            break;
        }
    }
    pthread_mutex_unlock(&v->m);
    acquire(lock);
    if (timed_out) {
        SetLastError(ERROR_TIMEOUT);
        return FALSE;
    }
    return TRUE;
}

static void cs_release(void *l) { LeaveCriticalSection((CRITICAL_SECTION *)l); }
static void cs_acquire(void *l) { EnterCriticalSection((CRITICAL_SECTION *)l); }
static void srw_release(void *l) { ReleaseSRWLockExclusive((SRWLOCK *)l); }
static void srw_acquire_x(void *l) { AcquireSRWLockExclusive((SRWLOCK *)l); }
static void srw_acquire_s(void *l) { AcquireSRWLockShared((SRWLOCK *)l); }

BOOL SleepConditionVariableCS(CONDITION_VARIABLE *v, CRITICAL_SECTION *c, DWORD ms) {
    return cv_sleep(v, ms, cs_release, cs_acquire, c);
}

BOOL SleepConditionVariableSRW(CONDITION_VARIABLE *v, SRWLOCK *s, DWORD ms, ULONG flags) {
    return cv_sleep(v, ms, srw_release,
                    (flags & CONDITION_VARIABLE_LOCKMODE_SHARED) ? srw_acquire_s : srw_acquire_x, s);
}

static pthread_mutex_t g_once_m = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_once_c = PTHREAD_COND_INITIALIZER;

BOOL InitOnceExecuteOnce(INIT_ONCE *o, PINIT_ONCE_FN fn, void *param, void **ctx) {
    if (__atomic_load_n(&o->state, __ATOMIC_ACQUIRE) == 2) {
        return TRUE;
    }
    pthread_mutex_lock(&g_once_m);
    while (o->state == 1) {
        pthread_cond_wait(&g_once_c, &g_once_m);
    }
    if (o->state == 2) {
        pthread_mutex_unlock(&g_once_m);
        return TRUE;
    }
    o->state = 1;
    pthread_mutex_unlock(&g_once_m);
    BOOL ok = fn(o, param, ctx);
    pthread_mutex_lock(&g_once_m);
    __atomic_store_n(&o->state, ok ? 2 : 0, __ATOMIC_RELEASE);
    pthread_cond_broadcast(&g_once_c);
    pthread_mutex_unlock(&g_once_m);
    return ok;
}

/* ---- kernel objects: threads, events, waitable timers, semaphores, mutexes, mappings ---- */
enum { H_THREAD = 1, H_EVENT, H_TIMER, H_MUTEX, H_PROC, H_MAP, H_SEM };

typedef struct Obj {
    int kind, manual;
    _Atomic int refs;
    pthread_mutex_t m;
    pthread_cond_t c;
    int signaled;
    /* thread */
    pthread_t th;
    LPTHREAD_START_ROUTINE fn;
    void *arg;
    volatile DWORD tid;
    int suspended;
    DWORD exit_code;
    /* timer */
    int armed;
    int64_t due, period;
    /* mutex, process, file mapping, semaphore */
    int fd, owned;
    DWORD owner;
    pid_t pid;
    uint64_t size;
    int map_write;
    char mutex_name[128];
} Obj;

#define IS_FH(h) ((h) != INVALID_HANDLE_VALUE && ((intptr_t)(h) & 3) == 3)
#define FH_FD(h) ((int)((intptr_t)(h) >> 2))
#define FH_OF(fd) ((HANDLE)(((intptr_t)(fd) << 2) | 3))
#define PSEUDO_THREAD ((HANDLE)(intptr_t)-2)

static int64_t monotonic_clock_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000000000LL + (int64_t)t.tv_nsec;
}

static Obj *obj_new(int kind) {
    Obj *o = (Obj *)calloc(1, sizeof *o);
    if (!o) {
        return NULL;
    }
    o->kind = kind;
    atomic_init(&o->refs, 1);
    o->fd = -1;
    pthread_mutex_init(&o->m, NULL);
    pthread_condattr_t a;
    pthread_condattr_init(&a);
    pthread_condattr_setclock(&a, CLOCK_MONOTONIC);
    pthread_cond_init(&o->c, &a);
    pthread_condattr_destroy(&a);
    return o;
}

static pthread_mutex_t g_named_mutex_m = PTHREAD_MUTEX_INITIALIZER;
static Obj *g_named_mutexes[64];

static void obj_unref(Obj *o) {
    if (atomic_fetch_sub_explicit(&o->refs, 1, memory_order_acq_rel) > 1) {
        return;
    }
    if (o->kind == H_MUTEX && o->mutex_name[0]) {
        pthread_mutex_lock(&g_named_mutex_m);
        for (size_t i = 0; i < sizeof(g_named_mutexes) / sizeof(g_named_mutexes[0]); ++i) {
            if (g_named_mutexes[i] == o) {
                g_named_mutexes[i] = NULL;
                break;
            }
        }
        pthread_mutex_unlock(&g_named_mutex_m);
    }
    if (o->fd >= 0) {
        close(o->fd);
    }
    pthread_mutex_destroy(&o->m);
    pthread_cond_destroy(&o->c);
    free(o);
}

static void *thread_main(void *p) {
    Obj *o = (Obj *)p;
    pthread_mutex_lock(&o->m);
    o->tid = GetCurrentThreadId();
    pthread_cond_broadcast(&o->c);
    while (o->suspended) {
        pthread_cond_wait(&o->c, &o->m);
    }
    pthread_mutex_unlock(&o->m);
    DWORD r = o->fn(o->arg);
    pthread_mutex_lock(&o->m);
    o->exit_code = r;
    o->signaled = 1;
    pthread_cond_broadcast(&o->c);
    pthread_mutex_unlock(&o->m);
    obj_unref(o);
    return NULL;
}

HANDLE CreateThread(SECURITY_ATTRIBUTES *sa, SIZE_T stack, LPTHREAD_START_ROUTINE fn, void *arg, DWORD flags, DWORD *tid) {
    (void)sa;
    Obj *o = obj_new(H_THREAD);
    if (!o) {
        SetLastError(8);
        return NULL;
    }
    o->fn = fn;
    o->arg = arg;
    o->manual = 1;
    o->suspended = (flags & CREATE_SUSPENDED) != 0;
    atomic_init(&o->refs, 2);

    pthread_attr_t a;
    pthread_attr_init(&a);
    if (stack < (SIZE_T)(2u << 20)) {
        stack = (SIZE_T)(2u << 20);
    }
    if (stack > (SIZE_T)(8u << 20)) {
        stack = (SIZE_T)(8u << 20);
    }
    pthread_attr_setstacksize(&a, stack);
    pthread_attr_setdetachstate(&a, PTHREAD_CREATE_DETACHED);
    int e = pthread_create(&o->th, &a, thread_main, o);
    pthread_attr_destroy(&a);
    if (e) {
        pthread_mutex_destroy(&o->m);
        pthread_cond_destroy(&o->c);
        free(o);
        SetLastError((DWORD)e);
        return NULL;
    }

    pthread_mutex_lock(&o->m);
    while (!o->tid) {
        pthread_cond_wait(&o->c, &o->m);
    }
    pthread_mutex_unlock(&o->m);
    if (tid) {
        *tid = o->tid;
    }
    return o;
}

DWORD ResumeThread(HANDLE h) {
    Obj *o = (Obj *)h;
    if (!h || h == PSEUDO_THREAD || h == INVALID_HANDLE_VALUE || o->kind != H_THREAD) {
        return (DWORD)-1;
    }
    pthread_mutex_lock(&o->m);
    DWORD was = (DWORD)o->suspended;
    o->suspended = 0;
    pthread_cond_broadcast(&o->c);
    pthread_mutex_unlock(&o->m);
    return was;
}

HANDLE GetCurrentThread(void) {
    return PSEUDO_THREAD;
}

DWORD GetThreadId(HANDLE h) {
    return h == PSEUDO_THREAD ? GetCurrentThreadId() : ((Obj *)h)->tid;
}

static pthread_t pthread_of(HANDLE h) {
    return h == PSEUDO_THREAD ? pthread_self() : ((Obj *)h)->th;
}

BOOL SetThreadPriority(HANDLE h, int prio) {
    if (!h || h == INVALID_HANDLE_VALUE) {
        return FALSE;
    }
    if (h != PSEUDO_THREAD && ((Obj *)h)->signaled) {
        return TRUE;
    }
    int p = 700;
    if (prio >= THREAD_PRIORITY_TIME_CRITICAL) p = 500;
    else if (prio >= THREAD_PRIORITY_HIGHEST) p = 600;
    else if (prio >= THREAD_PRIORITY_ABOVE_NORMAL) p = 650;
    else if (prio <= THREAD_PRIORITY_LOWEST) p = 760;
    else if (prio <= THREAD_PRIORITY_BELOW_NORMAL) p = 730;
    (void)scePthreadSetprio(pthread_of(h), p);
    return TRUE;
}

DWORD_PTR SetThreadAffinityMask(HANDLE h, DWORD_PTR mask) {
    if (!h || h == INVALID_HANDLE_VALUE || !mask) {
        return 0;
    }
    if (h != PSEUDO_THREAD && ((Obj *)h)->signaled) {
        return 0;
    }
    pthread_t th = pthread_of(h);
    uint64_t prev = 0;
    (void)scePthreadGetaffinity(th, &prev);
    if (scePthreadSetaffinity(th, (uint64_t)mask) != 0) {
        return 0;
    }
    return prev ? (DWORD_PTR)prev : 1;
}

BOOL GetProcessAffinityMask(HANDLE p, DWORD_PTR *proc, DWORD_PTR *sys) {
    (void)p;
    uint64_t m = 0;
    if (scePthreadGetaffinity(pthread_self(), &m) != 0 || m == 0) {
        m = 0x1FFFULL;
    }
    if (proc) *proc = (DWORD_PTR)m;
    if (sys) *sys = (DWORD_PTR)m;
    return TRUE;
}

HANDLE CreateEventA(SECURITY_ATTRIBUTES *sa, BOOL manual, BOOL initial, LPCSTR name) {
    (void)sa;
    (void)name;
    Obj *o = obj_new(H_EVENT);
    if (!o) {
        return NULL;
    }
    o->manual = manual;
    o->signaled = initial != 0;
    return o;
}

BOOL SetEvent(HANDLE h) {
    Obj *o = (Obj *)h;
    pthread_mutex_lock(&o->m);
    o->signaled = 1;
    pthread_cond_broadcast(&o->c);
    pthread_mutex_unlock(&o->m);
    return TRUE;
}

BOOL ResetEvent(HANDLE h) {
    Obj *o = (Obj *)h;
    pthread_mutex_lock(&o->m);
    o->signaled = 0;
    pthread_mutex_unlock(&o->m);
    return TRUE;
}

HANDLE CreateWaitableTimerExW(SECURITY_ATTRIBUTES *sa, LPCWSTR name, DWORD flags, DWORD access) {
    (void)sa;
    (void)name;
    (void)access;
    Obj *o = obj_new(H_TIMER);
    if (!o) {
        return NULL;
    }
    o->manual = (flags & 1u) != 0;
    return o;
}

BOOL SetWaitableTimer(HANDLE h, const LARGE_INTEGER *due, LONG period, void *fn, void *arg, BOOL resume) {
    (void)fn;
    (void)arg;
    (void)resume;
    Obj *o = (Obj *)h;
    int64_t d = due->QuadPart;
    int64_t at;
    int64_t mono = monotonic_clock_ns();
    if (d < 0) {
        at = mono + (-d) * 100LL;
    } else {
        FILETIME ft;
        GetSystemTimeAsFileTime(&ft);
        int64_t wall = (int64_t)(((uint64_t)ft.dwHighDateTime << 32) | ft.dwLowDateTime);
        at = mono + (d - wall) * 100LL;
    }
    pthread_mutex_lock(&o->m);
    o->due = at;
    o->period = (int64_t)period * 1000000LL;
    o->armed = 1;
    o->signaled = 0;
    pthread_cond_broadcast(&o->c);
    pthread_mutex_unlock(&o->m);
    return TRUE;
}

static int obj_take(Obj *o) {
    if (o->kind == H_TIMER && o->armed && !o->signaled && monotonic_clock_ns() >= o->due) {
        o->signaled = 1;
        if (o->period > 0) o->due += o->period;
        else o->armed = 0;
    }
    if (o->kind == H_SEM) {
        if (o->owned <= 0) return 0;
        o->owned--;
        return 1;
    }
    if (!o->signaled) return 0;
    if (!o->manual && o->kind != H_THREAD) o->signaled = 0;
    return 1;
}

static DWORD wait_special(Obj *o, DWORD ms);

DWORD WaitForSingleObject(HANDLE h, DWORD ms) {
    if (h == PSEUDO_THREAD || h == INVALID_HANDLE_VALUE || !h || IS_FH(h)) {
        return WAIT_FAILED;
    }
    Obj *o = (Obj *)h;
    if (o->kind == H_MUTEX || o->kind == H_PROC) {
        return wait_special(o, ms);
    }
    int64_t mono_now = monotonic_clock_ns();
    int64_t until = ms == INFINITE ? INT64_MAX : mono_now + (int64_t)ms * 1000000LL;
    DWORD r = WAIT_TIMEOUT;
    pthread_mutex_lock(&o->m);
    for (;;) {
        if (obj_take(o)) {
            r = WAIT_OBJECT_0;
            break;
        }
        int64_t wake = until;
        if (o->kind == H_TIMER && o->armed && o->due < wake) {
            wake = o->due;
        }
        if (wake != INT64_MAX && monotonic_clock_ns() >= until) {
            break;
        }
        if (wake == INT64_MAX) {
            pthread_cond_wait(&o->c, &o->m);
        } else {
            struct timespec t = monotonic_ts_of_ns(wake);
            pthread_cond_timedwait(&o->c, &o->m, &t);
        }
    }
    pthread_mutex_unlock(&o->m);
    return r;
}

DWORD WaitForMultipleObjects(DWORD n, const HANDLE *hs, BOOL all, DWORD ms) {
    int64_t until = ms == INFINITE ? INT64_MAX : monotonic_clock_ns() + (int64_t)ms * 1000000LL;
    if (all) {
        for (DWORD i = 0; i < n; i++) {
            int64_t left = until == INT64_MAX ? -1 : (until - monotonic_clock_ns()) / 1000000LL;
            DWORD wait_ms = (until == INT64_MAX) ? INFINITE : (left < 0 ? 0u : (DWORD)left);
            if (WaitForSingleObject(hs[i], wait_ms) != WAIT_OBJECT_0) {
                return WAIT_TIMEOUT;
            }
        }
        return WAIT_OBJECT_0;
    }
    for (;;) {
        for (DWORD i = 0; i < n; i++) {
            if (WaitForSingleObject(hs[i], 0) == WAIT_OBJECT_0) {
                return WAIT_OBJECT_0 + i;
            }
        }
        if (monotonic_clock_ns() >= until) {
            return WAIT_TIMEOUT;
        }
        Sleep(1);
    }
}

BOOL CloseHandle(HANDLE h) {
    if (!h || h == PSEUDO_THREAD || h == INVALID_HANDLE_VALUE) {
        return TRUE;
    }
    if (IS_FH(h)) {
        return close(FH_FD(h)) == 0;
    }
    obj_unref((Obj *)h);
    return TRUE;
}

void ExitProcess(UINT code) {
    {
        const char *root = port_ps5_data_root();
        char ldir[352];
        char cpath[384];
        (void)mkdir(root, 0777);
        snprintf(ldir, sizeof(ldir), "%s/logs", root);
        (void)mkdir(ldir, 0777);
        snprintf(cpath, sizeof(cpath), "%s/logs/bayo2_crash.log", root);
        int cfd = open(cpath, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0666);
        if (cfd >= 0) {
            char msg[512];
            uintptr_t ra0 = (uintptr_t)__builtin_return_address(0);
            uintptr_t *fp = (uintptr_t *)__builtin_frame_address(0);
            unsigned long long off0 = ra0 >= 0x400000u ? (unsigned long long)(ra0 - 0x400000u) : (unsigned long long)ra0;
            int n = snprintf(msg, sizeof(msg), "[bayo2-ps5] ExitProcess(code=%u) ra0=0x%llx pie_off0=0x%llx",
                             (unsigned)code, (unsigned long long)ra0, off0);
            for (int depth = 1; depth <= 6 && fp && ((uintptr_t)fp > 0x10000u) && (((uintptr_t)fp & 7u) == 0u); ++depth) {
                uintptr_t next_fp = fp[0];
                uintptr_t ra = fp[1];
                if (!ra || next_fp <= (uintptr_t)fp || next_fp - (uintptr_t)fp > (16u << 20)) break;
                unsigned long long off = ra >= 0x400000u ? (unsigned long long)(ra - 0x400000u) : (unsigned long long)ra;
                n += snprintf(msg + n, sizeof(msg) - (size_t)n, " f%d=0x%llx", depth, off);
                fp = (uintptr_t *)next_fp;
            }
            if (n > 0 && n < (int)sizeof(msg) - 1) {
                msg[n++] = '\n';
                (void)write(cfd, msg, (size_t)n);
            }
            close(cfd);
        }
    }
    fflush(NULL);
    if (code == 0) {
        (void)sceSystemServiceLoadExec("exit", NULL);
    }
    _exit((int)code);
}

/* ---- fibers (x86-64 SysV callee-saved switcher + 4 MiB posix_memalign(0x4000) stacks) & FLS ---- */
#define FLS_SLOTS 64
#define FIBER_STACK_BYTES (4u << 20)

typedef struct Fiber {
    void *sp;
    void *stack;
    size_t stack_size;
    LPFIBER_START_ROUTINE fn;
    void *param;
    int is_thread;
    void *fls[FLS_SLOTS];
} Fiber;

static _Thread_local Fiber *t_fiber = NULL;
static _Thread_local void *t_fls[FLS_SLOTS];
static PFLS_CALLBACK_FUNCTION g_fls_cb[FLS_SLOTS];
static volatile int g_fls_used[FLS_SLOTS];
static pthread_key_t g_fls_key;
static pthread_once_t g_fls_once = PTHREAD_ONCE_INIT;

void bayo2_ps5_fiber_swap(void **save_sp, void *load_sp);
void bayo2_ps5_fiber_entry(void);
static void bayo2_ps5_fiber_trampoline(void) __attribute__((used, noreturn));

__asm__(
    ".text\n"
    ".globl bayo2_ps5_fiber_swap\n"
    ".type bayo2_ps5_fiber_swap, @function\n"
    ".p2align 4\n"
    "bayo2_ps5_fiber_swap:\n"
    "    pushq %rbp\n"
    "    pushq %rbx\n"
    "    pushq %r12\n"
    "    pushq %r13\n"
    "    pushq %r14\n"
    "    pushq %r15\n"
    "    movq %rsp, (%rdi)\n"
    "    movq %rsi, %rsp\n"
    "    popq %r15\n"
    "    popq %r14\n"
    "    popq %r13\n"
    "    popq %r12\n"
    "    popq %rbx\n"
    "    popq %rbp\n"
    "    ret\n"
    ".size bayo2_ps5_fiber_swap, .-bayo2_ps5_fiber_swap\n"
    ".globl bayo2_ps5_fiber_entry\n"
    ".type bayo2_ps5_fiber_entry, @function\n"
    ".p2align 4\n"
    "bayo2_ps5_fiber_entry:\n"
    "    jmp bayo2_ps5_fiber_trampoline\n"
    ".size bayo2_ps5_fiber_entry, .-bayo2_ps5_fiber_entry\n"
);

static void fls_run(void **slots) {
    for (int i = 0; i < FLS_SLOTS; i++) {
        if (slots[i] && g_fls_used[i] && g_fls_cb[i]) {
            void *v = slots[i];
            slots[i] = NULL;
            g_fls_cb[i](v);
        }
    }
}

static void fls_thread_end(void *unused) {
    (void)unused;
    fls_run(t_fiber ? t_fiber->fls : t_fls);
}

static void fls_init(void) {
    pthread_key_create(&g_fls_key, fls_thread_end);
}

static void **fls_slots(void) {
    pthread_once(&g_fls_once, fls_init);
    pthread_setspecific(g_fls_key, (void *)1);
    return t_fiber ? t_fiber->fls : t_fls;
}

DWORD FlsAlloc(PFLS_CALLBACK_FUNCTION cb) {
    for (int i = 0; i < FLS_SLOTS; i++) {
        if (!__atomic_exchange_n(&g_fls_used[i], 1, __ATOMIC_ACQ_REL)) {
            g_fls_cb[i] = cb;
            return (DWORD)i;
        }
    }
    return FLS_OUT_OF_INDEXES;
}

void *FlsGetValue(DWORD i) {
    return i < FLS_SLOTS ? fls_slots()[i] : NULL;
}

BOOL FlsSetValue(DWORD i, void *v) {
    if (i >= FLS_SLOTS) {
        return FALSE;
    }
    fls_slots()[i] = v;
    return TRUE;
}

BOOL FlsFree(DWORD i) {
    if (i >= FLS_SLOTS) {
        return FALSE;
    }
    g_fls_cb[i] = NULL;
    __atomic_store_n(&g_fls_used[i], 0, __ATOMIC_RELEASE);
    return TRUE;
}

static void bayo2_ps5_fiber_trampoline(void) {
    Fiber *f = t_fiber;
    f->fn(f->param);
    fls_run(f->fls);
    pthread_exit(NULL);
}

void *ConvertThreadToFiber(void *param) {
    if (t_fiber) {
        return t_fiber;
    }
    Fiber *f = (Fiber *)calloc(1, sizeof *f);
    if (!f) {
        return NULL;
    }
    f->is_thread = 1;
    f->param = param;
    memcpy(f->fls, t_fls, sizeof f->fls);
    t_fiber = f;
    return f;
}

void *CreateFiberEx(SIZE_T commit, SIZE_T reserve, DWORD flags, LPFIBER_START_ROUTINE fn, void *param) {
    (void)commit;
    (void)reserve;
    (void)flags;
    void *mem = NULL;
    const size_t size = FIBER_STACK_BYTES;
    if (posix_memalign(&mem, 0x4000u, size) != 0 || !mem) {
        return NULL;
    }
    Fiber *f = (Fiber *)calloc(1, sizeof *f);
    if (!f) {
        free(mem);
        return NULL;
    }
    f->stack = mem;
    f->stack_size = size;
    f->fn = fn;
    f->param = param;

    uint64_t *top = (uint64_t *)(((uintptr_t)mem + size) & ~(uintptr_t)15u);
    uint64_t *sp = top - 8;
    sp[0] = 0; /* r15 */
    sp[1] = 0; /* r14 */
    sp[2] = 0; /* r13 */
    sp[3] = 0; /* r12 */
    sp[4] = 0; /* rbx */
    sp[5] = 0; /* rbp */
    sp[6] = (uint64_t)(uintptr_t)&bayo2_ps5_fiber_entry;
    sp[7] = 0;
    f->sp = sp;
    return f;
}

void SwitchToFiber(void *fiber) {
    Fiber *from = t_fiber;
    Fiber *to = (Fiber *)fiber;
    if (!to) {
        return;
    }
    if (!from) {
        void *scratch_sp = NULL;
        t_fiber = to;
        bayo2_ps5_fiber_swap(&scratch_sp, to->sp);
        return;
    }
    if (from == to) {
        return;
    }
    t_fiber = to;
    bayo2_ps5_fiber_swap(&from->sp, to->sp);
}

void DeleteFiber(void *fiber) {
    Fiber *f = (Fiber *)fiber;
    if (!f) {
        return;
    }
    if (f == t_fiber) {
        fls_run(f->fls);
        pthread_exit(NULL);
    }
    fls_run(f->fls);
    if (f->stack) {
        free(f->stack);
    }
    free(f);
}

void *GetCurrentFiber(void) {
    return t_fiber;
}

void *GetFiberData(void) {
    return t_fiber ? t_fiber->param : NULL;
}

/* ---- virtual memory: sparse 2-level page table + lazy 64 KiB DMEM (type 12) + SIGSEGV write-watch ---- */
#define VM_PG_4K        0x1000ULL
#define VM_PG_16K       0x4000ULL
#define VM_UNIT_64K     0x10000ULL
#define VM_BLOCK_2M     (2ULL << 20)
#define VM_L1_SLOTS     512u
#define VM_L2_SLOTS     512u
#define VM_SUBPAGES_BLK 512u
#define VM_HPAGES_BLK   128u
#define VM_UNITS_BLK    32u
#define VM_MAX_RANGES   256

#define ST_RESERVED 0u
#define ST_NONE     1u
#define ST_READ     2u
#define ST_EXEC     3u
#define ST_RX       4u
#define ST_RW       5u
#define ST_RWX      6u

#define HW_PROT_GPU (PS5_KERNEL_PROT_GPU_READ | PS5_KERNEL_PROT_GPU_WRITE)
#define HW_PROT_RO  (PS5_KERNEL_PROT_CPU_READ | HW_PROT_GPU)
#define HW_PROT_RW  (PS5_KERNEL_PROT_CPU_READ | PS5_KERNEL_PROT_CPU_WRITE | HW_PROT_GPU)

typedef struct VmBlock {
    uint8_t state[VM_SUBPAGES_BLK];
    uint64_t ww_dirty_16k[2]; /* 128 x 16 KiB hardware pages per 2 MiB block */
    int64_t dmem_off[VM_UNITS_BLK];
} VmBlock;

typedef struct VmL2 {
    VmBlock *blocks[VM_L2_SLOTS];
} VmL2;

typedef struct VmRange {
    uint64_t base;
    uint64_t size;
    int ww;
    DWORD alloc_prot;
} VmRange;

static VmL2 *g_vm_l1[VM_L1_SLOTS];
static VmRange g_vm_ranges[VM_MAX_RANGES];
static volatile int g_vm_range_count = 0;
static pthread_mutex_t g_vm_mu = PTHREAD_MUTEX_INITIALIZER;
static volatile DWORD g_vm_owner_tid = 0;
static volatile int g_sig_installed = 0;

static PVECTORED_EXCEPTION_HANDLER g_veh[8];
static LPTOP_LEVEL_EXCEPTION_FILTER g_top_filter = NULL;

static inline uint64_t align_down_u64(uint64_t v, uint64_t a) {
    return v & ~(a - 1ULL);
}

static inline uint64_t align_up_u64(uint64_t v, uint64_t a) {
    return (v + a - 1ULL) & ~(a - 1ULL);
}

static inline void vm_lock(void) {
    pthread_mutex_lock(&g_vm_mu);
    __atomic_store_n(&g_vm_owner_tid, GetCurrentThreadId(), __ATOMIC_RELEASE);
}

static inline void vm_unlock(void) {
    __atomic_store_n(&g_vm_owner_tid, 0u, __ATOMIC_RELEASE);
    pthread_mutex_unlock(&g_vm_mu);
}

static int64_t dmem_pool_limit(void) {
    static int64_t cached = 0;
    int64_t v = __atomic_load_n(&cached, __ATOMIC_RELAXED);
    if (v <= 0) {
        v = sceKernelGetDirectMemorySize();
        if (v > 0) {
            __atomic_store_n(&cached, v, __ATOMIC_RELAXED);
        }
    }
    return v;
}

static VmRange *find_range_locked(uint64_t addr) {
    int n = __atomic_load_n(&g_vm_range_count, __ATOMIC_ACQUIRE);
    for (int i = 0; i < n; ++i) {
        if (addr >= g_vm_ranges[i].base && addr < g_vm_ranges[i].base + g_vm_ranges[i].size) {
            return &g_vm_ranges[i];
        }
    }
    return NULL;
}

static int range_overlaps_locked(uint64_t base, uint64_t size) {
    uint64_t end = base + size;
    int n = __atomic_load_n(&g_vm_range_count, __ATOMIC_ACQUIRE);
    for (int i = 0; i < n; ++i) {
        uint64_t r0 = g_vm_ranges[i].base;
        uint64_t r1 = r0 + g_vm_ranges[i].size;
        if (base < r1 && end > r0) {
            return 1;
        }
    }
    return 0;
}

static VmBlock *pt_get_block_locked(uint64_t addr, int create) {
    if (addr >= PORT_PS5_GUEST_VA_LIMIT) {
        return NULL;
    }
    uint32_t l1 = (uint32_t)((addr >> 30) & (VM_L1_SLOTS - 1u));
    uint32_t l2 = (uint32_t)((addr >> 21) & (VM_L2_SLOTS - 1u));
    VmL2 *t2 = g_vm_l1[l1];
    if (!t2) {
        if (!create) {
            return NULL;
        }
        t2 = (VmL2 *)calloc(1, sizeof(*t2));
        if (!t2) {
            return NULL;
        }
        g_vm_l1[l1] = t2;
    }
    VmBlock *blk = t2->blocks[l2];
    if (!blk && create) {
        blk = (VmBlock *)calloc(1, sizeof(*blk));
        if (!blk) {
            return NULL;
        }
        for (uint32_t u = 0; u < VM_UNITS_BLK; ++u) {
            blk->dmem_off[u] = -1;
        }
        t2->blocks[l2] = blk;
    }
    return blk;
}

static uint8_t state_of_win_prot(DWORD p) {
    if (p & PAGE_GUARD) {
        return ST_NONE;
    }
    switch (p & 0xffu) {
    case PAGE_NOACCESS: return ST_NONE;
    case PAGE_READONLY: return ST_READ;
    case PAGE_READWRITE: return ST_RW;
    case PAGE_EXECUTE: return ST_EXEC;
    case PAGE_EXECUTE_READ: return ST_RX;
    case PAGE_EXECUTE_READWRITE: return ST_RWX;
    default: return ST_RW;
    }
}

static DWORD win_prot_of_state(uint8_t st) {
    switch (st) {
    case ST_RESERVED: return 0;
    case ST_NONE: return PAGE_NOACCESS;
    case ST_READ: return PAGE_READONLY;
    case ST_EXEC: return PAGE_EXECUTE;
    case ST_RX: return PAGE_EXECUTE_READ;
    case ST_RW: return PAGE_READWRITE;
    case ST_RWX: return PAGE_EXECUTE_READWRITE;
    default: return PAGE_NOACCESS;
    }
}

static int ww_is_dirty_16k(const VmBlock *blk, uint32_t hp) {
    return (blk->ww_dirty_16k[hp >> 6] & (1ULL << (hp & 63u))) != 0ULL;
}

static void ww_set_dirty_16k(VmBlock *blk, uint32_t hp) {
    blk->ww_dirty_16k[hp >> 6] |= (1ULL << (hp & 63u));
}

static void ww_clear_dirty_16k(VmBlock *blk, uint32_t hp) {
    blk->ww_dirty_16k[hp >> 6] &= ~(1ULL << (hp & 63u));
}

static int hw_prot_for_16k_locked(const VmBlock *blk, uint32_t hp, int is_ww) {
    uint32_t base_sub = hp << 2;
    int readable = 0;
    int writable = 0;
    int exec = 0;
    for (uint32_t k = 0; k < 4u; ++k) {
        uint8_t s = blk->state[base_sub + k];
        if (s == ST_READ || s == ST_RX || s == ST_RW || s == ST_RWX) readable = 1;
        if (s == ST_RW || s == ST_RWX) writable = 1;
        if (s == ST_EXEC || s == ST_RX || s == ST_RWX) exec = 1;
    }
    if (writable) {
        if (is_ww && !ww_is_dirty_16k(blk, hp)) {
            return HW_PROT_RO | (exec ? PS5_KERNEL_PROT_CPU_EXEC : 0);
        }
        return HW_PROT_RW | (exec ? PS5_KERNEL_PROT_CPU_EXEC : 0);
    }
    if (readable) {
        return HW_PROT_RO | (exec ? PS5_KERNEL_PROT_CPU_EXEC : 0);
    }
    if (exec) {
        return PS5_KERNEL_PROT_CPU_EXEC | HW_PROT_GPU;
    }
    return 0;
}

static volatile int32_t g_last_mprotect_rc = 0;
static volatile uint64_t g_last_mprotect_addr = 0;
static volatile int g_last_mprotect_prot = 0;

static void sync_hw_prot_locked(uint64_t lo, uint64_t hi) {
    uint64_t cur = align_down_u64(lo, VM_PG_16K);
    uint64_t end = align_up_u64(hi, VM_PG_16K);
    while (cur < end) {
        VmRange *r = find_range_locked(cur);
        VmBlock *blk = pt_get_block_locked(cur, 0);
        uint32_t unit_idx = (uint32_t)((cur >> 16) & (VM_UNITS_BLK - 1u));
        if (!r || !blk || blk->dmem_off[unit_idx] < 0) {
            cur = align_down_u64(cur, VM_UNIT_64K) + VM_UNIT_64K;
            continue;
        }
        uint32_t hp = (uint32_t)((cur >> 14) & (VM_HPAGES_BLK - 1u));
        int prot = hw_prot_for_16k_locked(blk, hp, r->ww);
        uint64_t run_end = cur + VM_PG_16K;
        while (run_end < end) {
            VmRange *nr = find_range_locked(run_end);
            VmBlock *nblk = pt_get_block_locked(run_end, 0);
            uint32_t nunit = (uint32_t)((run_end >> 16) & (VM_UNITS_BLK - 1u));
            if (!nr || !nblk || nblk->dmem_off[nunit] < 0) {
                break;
            }
            uint32_t nhp = (uint32_t)((run_end >> 14) & (VM_HPAGES_BLK - 1u));
            if (hw_prot_for_16k_locked(nblk, nhp, nr->ww) != prot) {
                break;
            }
            run_end += VM_PG_16K;
        }
        int32_t mrc = sceKernelMprotect((void *)(uintptr_t)cur, (size_t)(run_end - cur), prot);
        if (mrc != 0) {
            g_last_mprotect_rc = mrc;
            g_last_mprotect_addr = cur;
            g_last_mprotect_prot = prot;
        }
        cur = run_end;
    }
}

static int ensure_unit_backed_locked(uint64_t unit_addr, VmBlock *blk, int is_ww) {
    uint32_t unit_idx = (uint32_t)((unit_addr >> 16) & (VM_UNITS_BLK - 1u));
    if (blk->dmem_off[unit_idx] >= 0) {
        return 1;
    }
    int64_t limit = dmem_pool_limit();
    if (limit <= 0) {
        return 0;
    }
    int64_t phys = 0;
    int32_t rc = sceKernelAllocateDirectMemory(
        0, limit, (size_t)VM_UNIT_64K, (size_t)VM_UNIT_64K,
        BAYO2_PS5_DIRECT_MEM_TYPE, &phys
    );
    if (rc != 0) {
        return 0;
    }
    /* Zero physical DMEM in a private temporary mapping before publishing at shared guest VA. */
    void *tmp = NULL;
    rc = sceKernelMapDirectMemory(
        &tmp, (size_t)VM_UNIT_64K,
        PS5_KERNEL_PROT_CPU_READ | PS5_KERNEL_PROT_CPU_WRITE,
        0, phys, (size_t)VM_UNIT_64K
    );
    if (rc != 0 || tmp == NULL) {
        (void)sceKernelReleaseDirectMemory(phys, (size_t)VM_UNIT_64K);
        return 0;
    }
    memset(tmp, 0, (size_t)VM_UNIT_64K);
    (void)sceKernelMunmap(tmp, (size_t)VM_UNIT_64K);

    /* Always map with HW_PROT_RW so PS5 VM max_protection allows later sceKernelMprotect upgrades
     * (e.g., write-watch RO -> RW on first write or decommit NONE -> RW). */
    void *va = (void *)(uintptr_t)unit_addr;
    rc = sceKernelMapDirectMemory(
        &va, (size_t)VM_UNIT_64K, HW_PROT_RW, PS5_KERNEL_MAP_FIXED,
        phys, (size_t)VM_UNIT_64K
    );
    if (rc != 0 || (uint64_t)(uintptr_t)va != unit_addr) {
        (void)sceKernelReleaseDirectMemory(phys, (size_t)VM_UNIT_64K);
        return 0;
    }
    blk->dmem_off[unit_idx] = phys;
    sync_hw_prot_locked(unit_addr, unit_addr + VM_UNIT_64K);
    return 1;
}

static void uctx_to_win_context(const ucontext_t *uc, CONTEXT *c) {
    memset(c, 0, sizeof(*c));
    c->ContextFlags = CONTEXT_FULL;
    if (!uc) {
        return;
    }
    const mcontext_t *mc = &uc->uc_mcontext;
    c->Rax = (DWORD64)mc->mc_rax;
    c->Rcx = (DWORD64)mc->mc_rcx;
    c->Rdx = (DWORD64)mc->mc_rdx;
    c->Rbx = (DWORD64)mc->mc_rbx;
    c->Rsp = (DWORD64)mc->mc_rsp;
    c->Rbp = (DWORD64)mc->mc_rbp;
    c->Rsi = (DWORD64)mc->mc_rsi;
    c->Rdi = (DWORD64)mc->mc_rdi;
    c->R8 = (DWORD64)mc->mc_r8;
    c->R9 = (DWORD64)mc->mc_r9;
    c->R10 = (DWORD64)mc->mc_r10;
    c->R11 = (DWORD64)mc->mc_r11;
    c->R12 = (DWORD64)mc->mc_r12;
    c->R13 = (DWORD64)mc->mc_r13;
    c->R14 = (DWORD64)mc->mc_r14;
    c->R15 = (DWORD64)mc->mc_r15;
    c->Rip = (DWORD64)mc->mc_rip;
    c->EFlags = (DWORD)mc->mc_rflags;
}

static void win_context_to_uctx(const CONTEXT *c, ucontext_t *uc) {
    if (!uc) {
        return;
    }
    mcontext_t *mc = &uc->uc_mcontext;
    mc->mc_rax = (__register_t)c->Rax;
    mc->mc_rcx = (__register_t)c->Rcx;
    mc->mc_rdx = (__register_t)c->Rdx;
    mc->mc_rbx = (__register_t)c->Rbx;
    mc->mc_rsp = (__register_t)c->Rsp;
    mc->mc_rbp = (__register_t)c->Rbp;
    mc->mc_rsi = (__register_t)c->Rsi;
    mc->mc_rdi = (__register_t)c->Rdi;
    mc->mc_r8 = (__register_t)c->R8;
    mc->mc_r9 = (__register_t)c->R9;
    mc->mc_r10 = (__register_t)c->R10;
    mc->mc_r11 = (__register_t)c->R11;
    mc->mc_r12 = (__register_t)c->R12;
    mc->mc_r13 = (__register_t)c->R13;
    mc->mc_r14 = (__register_t)c->R14;
    mc->mc_r15 = (__register_t)c->R15;
    mc->mc_rip = (__register_t)c->Rip;
    mc->mc_rflags = (__register_t)c->EFlags;
}

static void setup_alt_sigstack(void) {
    stack_t cur;
    if (sigaltstack(NULL, &cur) == 0 && !(cur.ss_flags & SS_DISABLE)) {
        return;
    }
    const size_t sz = 64u << 10;
    void *sp = calloc(1, sz);
    if (!sp) {
        return;
    }
    stack_t ss;
    memset(&ss, 0, sizeof(ss));
    ss.ss_sp = sp;
    ss.ss_size = sz;
    (void)sigaltstack(&ss, NULL);
}

static void ps5_fault_signal_handler(int sig, siginfo_t *si, void *uctx) {
    ucontext_t *uc = (ucontext_t *)uctx;
    uint64_t fault_addr = (uint64_t)(uintptr_t)(si ? si->si_addr : NULL);
    uint64_t mc_err = uc ? (uint64_t)uc->uc_mcontext.mc_err : 0ULL;
    uintptr_t rip = uc ? (uintptr_t)uc->uc_mcontext.mc_rip : 0u;
    int is_write = ((mc_err & 2ULL) != 0ULL);

    uint32_t diag_repeat = 0;
    if (sig == SIGSEGV && fault_addr != 0 && fault_addr < PORT_PS5_GUEST_VA_LIMIT) {
        static _Thread_local uint64_t tl_last_addr = 0;
        static _Thread_local uintptr_t tl_last_rip = 0;
        static _Thread_local uint32_t tl_repeat_count = 0;
        if (fault_addr != tl_last_addr || rip != tl_last_rip) {
            tl_last_addr = fault_addr;
            tl_last_rip = rip;
            tl_repeat_count = 0;
        }
        diag_repeat = tl_repeat_count;

        if (tl_repeat_count < 4u &&
            __atomic_load_n(&g_vm_owner_tid, __ATOMIC_ACQUIRE) != GetCurrentThreadId()) {
            vm_lock();
            int handled = 0;
            int made_progress = 0;
            VmRange *r = find_range_locked(fault_addr);
            if (r != NULL) {
                VmBlock *blk = pt_get_block_locked(fault_addr, 0);
                uint32_t sub = (uint32_t)((fault_addr >> 12) & (VM_SUBPAGES_BLK - 1u));
                uint8_t st = blk ? blk->state[sub] : ST_RESERVED;
                int permitted = is_write ? (st == ST_RW || st == ST_RWX) : (st >= ST_READ);
                if (blk && permitted) {
                    uint64_t u_addr = align_down_u64(fault_addr, VM_UNIT_64K);
                    uint32_t unit_idx = (uint32_t)((u_addr >> 16) & (VM_UNITS_BLK - 1u));
                    uint32_t hp = (uint32_t)((fault_addr >> 14) & (VM_HPAGES_BLK - 1u));

                    /* 1) Lazy 64 KiB DMEM demand-commit (WB Onion type 12). */
                    if (blk->dmem_off[unit_idx] < 0) {
                        if (r->ww && is_write) {
                            ww_set_dirty_16k(blk, hp);
                        }
                        if (ensure_unit_backed_locked(u_addr, blk, r->ww)) {
                            sync_hw_prot_locked(u_addr, u_addr + VM_UNIT_64K);
                            handled = 1;
                            made_progress = 1;
                        }
                    } else if (r->ww && is_write && !ww_is_dirty_16k(blk, hp)) {
                        /* 2) Write-watch dirty-page tracking BEFORE crash/VEH handlers. */
                        uint64_t hp_addr = align_down_u64(fault_addr, VM_PG_16K);
                        ww_set_dirty_16k(blk, hp);
                        sync_hw_prot_locked(hp_addr, hp_addr + VM_PG_16K);
                        handled = 1;
                        made_progress = 1;
                    } else {
                        /* 3) Concurrent thread already backed/dirtied the page: sync and retry
                         * up to 4 consecutive no-progress faults before treating as a real fault. */
                        uint64_t hp_addr = align_down_u64(fault_addr, VM_PG_16K);
                        sync_hw_prot_locked(hp_addr, hp_addr + VM_PG_16K);
                        handled = 1;
                    }
                }
            }
            vm_unlock();
            if (handled) {
                tl_repeat_count = made_progress ? 0u : (tl_repeat_count + 1u);
                return;
            }
        }
    }

    /* 3) Delegate to Win32 Vectored Exception Handlers and top-level filter. */
    EXCEPTION_RECORD er;
    CONTEXT ctx;
    EXCEPTION_POINTERS ep;
    memset(&er, 0, sizeof(er));
    er.ExceptionCode = (sig == SIGSEGV || sig == SIGBUS) ? EXCEPTION_ACCESS_VIOLATION
                     : (sig == SIGILL) ? 0xC000001Du
                                       : 0xC0000094u;
    er.ExceptionAddress = (void *)rip;
    if (sig == SIGSEGV || sig == SIGBUS) {
        er.NumberParameters = 2;
        er.ExceptionInformation[0] = (mc_err & 16ULL) ? 8u : (is_write ? 1u : 0u);
        er.ExceptionInformation[1] = (ULONG_PTR)fault_addr;
    }
    uctx_to_win_context(uc, &ctx);
    ep.ExceptionRecord = &er;
    ep.ContextRecord = &ctx;

    for (int i = 0; i < 8; i++) {
        PVECTORED_EXCEPTION_HANDLER vh = __atomic_load_n(&g_veh[i], __ATOMIC_ACQUIRE);
        if (vh && vh(&ep) == EXCEPTION_CONTINUE_EXECUTION) {
            win_context_to_uctx(&ctx, uc);
            return;
        }
    }
    {
        const char *root = port_ps5_data_root();
        char cpath[384];
        snprintf(cpath, sizeof(cpath), "%s/logs/bayo2_crash.log", root);
        int cfd = open(cpath, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
        if (cfd >= 0) {
            char hdr[512];
            unsigned long long pie_off = (unsigned long long)rip >= 0x400000ULL ? ((unsigned long long)rip - 0x400000ULL) : (unsigned long long)rip;
            int n = snprintf(hdr, sizeof(hdr),
                             "[bayo2-ps5] CRASH sig=%d addr=0x%llx rip=0x%llx pie_off=0x%llx err=0x%llx\n",
                             sig, (unsigned long long)fault_addr, (unsigned long long)rip, pie_off, (unsigned long long)mc_err);
            if (n > 0) (void)write(cfd, hdr, (size_t)n);
            /* Dump VM table state for fault_addr without blocking if g_vm_mu is owned by us */
            DWORD cur_tid = GetCurrentThreadId();
            DWORD own_tid = __atomic_load_n(&g_vm_owner_tid, __ATOMIC_ACQUIRE);
            VmRange *dr = (own_tid != cur_tid) ? find_range_locked(fault_addr) : NULL;
            VmBlock *dblk = (dr && fault_addr < PORT_PS5_GUEST_VA_LIMIT) ? pt_get_block_locked(fault_addr, 0) : NULL;
            uint32_t dsub = (uint32_t)((fault_addr >> 12) & (VM_SUBPAGES_BLK - 1u));
            uint32_t du = (uint32_t)((fault_addr >> 16) & (VM_UNITS_BLK - 1u));
            uint32_t dhp = (uint32_t)((fault_addr >> 14) & (VM_HPAGES_BLK - 1u));
            void *qs = NULL, *qe = NULL;
            uint32_t qp = 0;
            int32_t qrc = sceKernelQueryMemoryProtection((void *)(uintptr_t)fault_addr, &qs, &qe, &qp);
            int n2 = snprintf(hdr, sizeof(hdr),
                              "[bayo2-ps5] VM diag: rep=%u cur_tid=%u own_tid=%u r=%p base=0x%llx sz=0x%llx ww=%d blk=%p st=%u dmem=0x%llx dirty=%d want_prot=0x%x qrc=0x%x q=[%p,%p) qprot=0x%x last_mp_rc=0x%x\n",
                              (unsigned)diag_repeat,
                              (unsigned)cur_tid, (unsigned)own_tid, (void *)dr,
                              dr ? (unsigned long long)dr->base : 0ULL,
                              dr ? (unsigned long long)dr->size : 0ULL,
                              dr ? dr->ww : -1,
                              (void *)dblk,
                              dblk ? (unsigned)dblk->state[dsub] : 255u,
                              dblk ? (unsigned long long)dblk->dmem_off[du] : 0ULL,
                              dblk ? ww_is_dirty_16k(dblk, dhp) : -1,
                              (dr && dblk) ? hw_prot_for_16k_locked(dblk, dhp, dr->ww) : -1,
                              (unsigned)qrc, qs, qe, qp,
                              (unsigned)g_last_mprotect_rc);
            if (n2 > 0) (void)write(cfd, hdr, (size_t)n2);
            (void)dup2(cfd, STDOUT_FILENO);
            (void)dup2(cfd, STDERR_FILENO);
            if (cfd != STDOUT_FILENO && cfd != STDERR_FILENO) close(cfd);
            (void)freopen(cpath, "a", stdout);
            (void)freopen(cpath, "a", stderr);
            setvbuf(stdout, NULL, _IONBF, 0);
            setvbuf(stderr, NULL, _IONBF, 0);
        }
    }
    LPTOP_LEVEL_EXCEPTION_FILTER top = __atomic_load_n(&g_top_filter, __ATOMIC_ACQUIRE);
    if (top && top(&ep) == EXCEPTION_CONTINUE_EXECUTION) {
        win_context_to_uctx(&ctx, uc);
        return;
    }

    char msg[192];
    snprintf(msg, sizeof(msg),
             "[bayo2-ps5] FATAL signal=%d addr=0x%llx rip=0x%llx err=0x%llx\n",
             sig, (unsigned long long)fault_addr, (unsigned long long)rip, (unsigned long long)mc_err);
    port_ps5_klog_signal_safe(msg);
    _exit(128 + sig);
}

static void install_fault_handlers(void) {
    int expected = 0;
    if (!__atomic_compare_exchange_n(&g_sig_installed, &expected, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        return;
    }
    setup_alt_sigstack();
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = ps5_fault_signal_handler;
    sa.sa_flags = SA_SIGINFO | SA_ONSTACK | SA_NODEFER;
    sigemptyset(&sa.sa_mask);
    (void)sigaction(SIGSEGV, &sa, NULL);
    (void)sigaction(SIGBUS, &sa, NULL);
    (void)sigaction(SIGILL, &sa, NULL);
    (void)sigaction(SIGFPE, &sa, NULL);
}

static int reserve_chunked_va(uint64_t addr, uint64_t size) {
    uint64_t cur = addr;
    uint64_t rem = size;
    while (rem > 0) {
        uint64_t chunk = rem > BAYO2_PS5_MAX_RESERVE_CHUNK ? BAYO2_PS5_MAX_RESERVE_CHUNK : rem;
        void *va = (void *)(uintptr_t)cur;
        int32_t rc = sceKernelReserveVirtualRange(&va, (size_t)chunk, 0, (size_t)VM_UNIT_64K);
        if (rc != 0 || (uint64_t)(uintptr_t)va != cur) {
            if (rc == 0 && va != NULL) {
                (void)sceKernelMunmap(va, (size_t)chunk);
            }
            if (cur > addr) {
                (void)sceKernelMunmap((void *)(uintptr_t)addr, (size_t)(cur - addr));
            }
            return 0;
        }
        cur += chunk;
        rem -= chunk;
    }
    return 1;
}

void *VirtualAlloc(void *addr, SIZE_T size, DWORD type, DWORD prot) {
    if (!size) {
        SetLastError(87);
        return NULL;
    }
    install_fault_handlers();
    uint64_t a = (uint64_t)(uintptr_t)addr;

    vm_lock();
    VmRange *r = a ? find_range_locked(a) : NULL;
    if (r && (type & MEM_COMMIT)) {
        uint64_t s = align_down_u64(a, VM_PG_4K);
        uint64_t e = align_up_u64(a + (uint64_t)size, VM_PG_4K);
        if (e < s || e > r->base + r->size) {
            vm_unlock();
            SetLastError(487);
            return NULL;
        }
        uint8_t st = state_of_win_prot(prot);
        for (uint64_t p = s; p < e; p += VM_PG_4K) {
            VmBlock *blk = pt_get_block_locked(p, 1);
            if (!blk) {
                vm_unlock();
                SetLastError(8);
                return NULL;
            }
            uint32_t sub = (uint32_t)((p >> 12) & (VM_SUBPAGES_BLK - 1u));
            blk->state[sub] = st;
            if (r->ww) {
                uint32_t hp = (uint32_t)((p >> 14) & (VM_HPAGES_BLK - 1u));
                ww_clear_dirty_16k(blk, hp);
            }
        }
        sync_hw_prot_locked(s, e);
        vm_unlock();
        return (void *)(uintptr_t)s;
    }
    if (r) {
        vm_unlock();
        SetLastError(487);
        return NULL;
    }

    int cur_n = __atomic_load_n(&g_vm_range_count, __ATOMIC_RELAXED);
    if (cur_n >= VM_MAX_RANGES) {
        vm_unlock();
        SetLastError(8);
        return NULL;
    }

    uint64_t n = align_up_u64((uint64_t)size, VM_UNIT_64K);
    uint64_t base = 0;
    if (a) {
        uint64_t req = align_down_u64(a, VM_UNIT_64K);
        n = align_up_u64(a + (uint64_t)size, VM_UNIT_64K) - req;
        if (req + n < req || req + n > PORT_PS5_GUEST_VA_LIMIT || range_overlaps_locked(req, n)) {
            vm_unlock();
            SetLastError(487);
            return NULL;
        }
        if (!reserve_chunked_va(req, n)) {
            vm_unlock();
            SetLastError(487);
            return NULL;
        }
        base = req;
    } else {
        if (n > BAYO2_PS5_MAX_RESERVE_CHUNK) {
            vm_unlock();
            SetLastError(8);
            return NULL;
        }
        void *va = NULL;
        if (sceKernelReserveVirtualRange(&va, (size_t)n, 0, (size_t)VM_UNIT_64K) != 0 || !va) {
            vm_unlock();
            SetLastError(8);
            return NULL;
        }
        base = (uint64_t)(uintptr_t)va;
        if (base + n > PORT_PS5_GUEST_VA_LIMIT) {
            (void)sceKernelMunmap(va, (size_t)n);
            vm_unlock();
            SetLastError(8);
            return NULL;
        }
    }

    int ww = (type & MEM_WRITE_WATCH) != 0;
    g_vm_ranges[cur_n].base = base;
    g_vm_ranges[cur_n].size = n;
    g_vm_ranges[cur_n].ww = ww;
    g_vm_ranges[cur_n].alloc_prot = prot;
    __atomic_store_n(&g_vm_range_count, cur_n + 1, __ATOMIC_RELEASE);

    if (type & MEM_COMMIT) {
        uint8_t st = state_of_win_prot(prot);
        for (uint64_t p = base; p < base + n; p += VM_PG_4K) {
            VmBlock *blk = pt_get_block_locked(p, 1);
            if (!blk) {
                vm_unlock();
                SetLastError(8);
                return NULL;
            }
            uint32_t sub = (uint32_t)((p >> 12) & (VM_SUBPAGES_BLK - 1u));
            blk->state[sub] = st;
        }
    }
    vm_unlock();
    if ((type & MEM_COMMIT) && n <= (128ULL << 20)) {
        (void)port_ps5_mem_back_range(base, n, 1);
    }
    return (void *)(uintptr_t)base;
}

static int unit_64k_all_reserved_locked(const VmBlock *blk, uint32_t unit_idx) {
    uint32_t base_sub = unit_idx << 4;
    for (uint32_t k = 0; k < 16u; ++k) {
        if (blk->state[base_sub + k] != ST_RESERVED) {
            return 0;
        }
    }
    return 1;
}

BOOL VirtualFree(void *addr, SIZE_T size, DWORD type) {
    uint64_t a = (uint64_t)(uintptr_t)addr;
    vm_lock();
    VmRange *r = find_range_locked(a);
    if (!r) {
        vm_unlock();
        SetLastError(487);
        return FALSE;
    }
    if (type & MEM_RELEASE) {
        if (a != r->base || size != 0) {
            vm_unlock();
            SetLastError(87);
            return FALSE;
        }
        uint64_t r_base = r->base;
        uint64_t r_size = r->size;
        for (uint64_t u = r_base; u < r_base + r_size; u += VM_UNIT_64K) {
            VmBlock *blk = pt_get_block_locked(u, 0);
            if (!blk) {
                uint64_t next_blk = align_down_u64(u, VM_BLOCK_2M) + VM_BLOCK_2M;
                u = (next_blk < r_base + r_size ? next_blk : r_base + r_size) - VM_UNIT_64K;
                continue;
            }
            uint32_t unit_idx = (uint32_t)((u >> 16) & (VM_UNITS_BLK - 1u));
            uint32_t base_sub = unit_idx << 4;
            for (uint32_t k = 0; k < 16u; ++k) {
                blk->state[base_sub + k] = ST_RESERVED;
            }
            for (uint32_t k = 0; k < 4u; ++k) {
                ww_clear_dirty_16k(blk, (unit_idx << 2) + k);
            }
            if (blk->dmem_off[unit_idx] >= 0) {
                int64_t phys = blk->dmem_off[unit_idx];
                blk->dmem_off[unit_idx] = -1;
                (void)sceKernelMunmap((void *)(uintptr_t)u, (size_t)VM_UNIT_64K);
                (void)sceKernelReleaseDirectMemory(phys, (size_t)VM_UNIT_64K);
            }
        }
        (void)sceKernelMunmap((void *)(uintptr_t)r_base, (size_t)r_size);
        int cnt = __atomic_load_n(&g_vm_range_count, __ATOMIC_RELAXED);
        int idx = (int)(r - g_vm_ranges);
        g_vm_ranges[idx] = g_vm_ranges[cnt - 1];
        __atomic_store_n(&g_vm_range_count, cnt - 1, __ATOMIC_RELEASE);
        vm_unlock();
        return TRUE;
    }

    uint64_t s = align_down_u64(a, VM_PG_4K);
    uint64_t e = size ? align_up_u64(a + (uint64_t)size, VM_PG_4K) : (r->base + r->size);
    if (e < s || e > r->base + r->size) {
        vm_unlock();
        SetLastError(87);
        return FALSE;
    }
    for (uint64_t p = s; p < e; p += VM_PG_4K) {
        VmBlock *blk = pt_get_block_locked(p, 0);
        if (blk) {
            uint32_t sub = (uint32_t)((p >> 12) & (VM_SUBPAGES_BLK - 1u));
            blk->state[sub] = ST_RESERVED;
            uint32_t hp = (uint32_t)((p >> 14) & (VM_HPAGES_BLK - 1u));
            ww_clear_dirty_16k(blk, hp);
        }
    }
    uint64_t u_lo = align_down_u64(s, VM_UNIT_64K);
    uint64_t u_hi = align_up_u64(e, VM_UNIT_64K);
    for (uint64_t u = u_lo; u < u_hi; u += VM_UNIT_64K) {
        VmBlock *blk = pt_get_block_locked(u, 0);
        if (!blk) {
            continue;
        }
        uint32_t unit_idx = (uint32_t)((u >> 16) & (VM_UNITS_BLK - 1u));
        int64_t phys = blk->dmem_off[unit_idx];
        if (phys < 0) {
            continue;
        }
        if (unit_64k_all_reserved_locked(blk, unit_idx)) {
            (void)sceKernelMunmap((void *)(uintptr_t)u, (size_t)VM_UNIT_64K);
            (void)sceKernelReleaseDirectMemory(phys, (size_t)VM_UNIT_64K);
            blk->dmem_off[unit_idx] = -1;
            void *re_va = (void *)(uintptr_t)u;
            int32_t rrc = sceKernelReserveVirtualRange(&re_va, (size_t)VM_UNIT_64K, 0, (size_t)VM_UNIT_64K);
            if (rrc == 0 && (uint64_t)(uintptr_t)re_va != u && re_va != NULL) {
                (void)sceKernelMunmap(re_va, (size_t)VM_UNIT_64K);
            }
        } else {
            uint64_t z0 = u > s ? u : s;
            uint64_t z1 = (u + VM_UNIT_64K) < e ? (u + VM_UNIT_64K) : e;
            if (z0 < z1) {
                uint64_t hw0 = align_down_u64(z0, VM_PG_16K);
                uint64_t hw1 = align_up_u64(z1, VM_PG_16K);
                (void)sceKernelMprotect((void *)(uintptr_t)hw0, (size_t)(hw1 - hw0), HW_PROT_RW);
                memset((void *)(uintptr_t)z0, 0, (size_t)(z1 - z0));
                sync_hw_prot_locked(z0, z1);
            }
        }
    }
    vm_unlock();
    return TRUE;
}

UINT GetWriteWatch(DWORD flags, void *base, SIZE_T n, void **addrs, ULONG_PTR *count, ULONG *gran) {
    if (!base || !n || !count) {
        return 1;
    }
    uint64_t s = align_down_u64((uint64_t)(uintptr_t)base, VM_PG_4K);
    uint64_t e = align_up_u64((uint64_t)(uintptr_t)base + (uint64_t)n, VM_PG_4K);
    vm_lock();
    VmRange *r = find_range_locked(s);
    if (!r || !r->ww || e < s || e > r->base + r->size) {
        vm_unlock();
        return 1;
    }
    if (gran) {
        *gran = (ULONG)VM_PG_4K;
    }
    ULONG_PTR cap = *count;
    ULONG_PTR k = 0;
    uint64_t reset_end = s;

    uint64_t cur = s;
    while (cur < e && k < cap) {
        VmBlock *blk = pt_get_block_locked(cur, 0);
        if (!blk) {
            uint64_t next_blk = align_down_u64(cur, VM_BLOCK_2M) + VM_BLOCK_2M;
            cur = next_blk < e ? next_blk : e;
            continue;
        }
        uint32_t hp = (uint32_t)((cur >> 14) & (VM_HPAGES_BLK - 1u));
        uint32_t sub = (uint32_t)((cur >> 12) & (VM_SUBPAGES_BLK - 1u));
        uint8_t st = blk->state[sub];
        if ((st == ST_RW || st == ST_RWX) && ww_is_dirty_16k(blk, hp)) {
            if (addrs) {
                addrs[k] = (void *)(uintptr_t)cur;
            }
            ++k;
            reset_end = cur + VM_PG_4K;
        }
        cur += VM_PG_4K;
    }

    if ((flags & WRITE_WATCH_FLAG_RESET) && k > 0) {
        uint64_t hp_lo = align_down_u64(s, VM_PG_16K);
        uint64_t hp_hi = align_up_u64(reset_end, VM_PG_16K);
        for (uint64_t h = hp_lo; h < hp_hi; h += VM_PG_16K) {
            VmBlock *blk = pt_get_block_locked(h, 0);
            if (blk) {
                uint32_t hp = (uint32_t)((h >> 14) & (VM_HPAGES_BLK - 1u));
                ww_clear_dirty_16k(blk, hp);
            }
        }
        sync_hw_prot_locked(hp_lo, hp_hi);
    }
    *count = k;
    vm_unlock();
    return 0;
}

UINT ResetWriteWatch(void *base, SIZE_T n) {
    if (!base || !n) {
        return 1;
    }
    uint64_t s = align_down_u64((uint64_t)(uintptr_t)base, VM_PG_4K);
    uint64_t e = align_up_u64((uint64_t)(uintptr_t)base + (uint64_t)n, VM_PG_4K);
    vm_lock();
    VmRange *r = find_range_locked(s);
    if (!r || !r->ww || e < s || e > r->base + r->size) {
        vm_unlock();
        return 1;
    }
    uint64_t hp_lo = align_down_u64(s, VM_PG_16K);
    uint64_t hp_hi = align_up_u64(e, VM_PG_16K);
    for (uint64_t h = hp_lo; h < hp_hi; h += VM_PG_16K) {
        VmBlock *blk = pt_get_block_locked(h, 0);
        if (blk) {
            uint32_t hp = (uint32_t)((h >> 14) & (VM_HPAGES_BLK - 1u));
            ww_clear_dirty_16k(blk, hp);
        }
    }
    sync_hw_prot_locked(hp_lo, hp_hi);
    vm_unlock();
    return 0;
}

static DWORD win_prot_of_sce(uint32_t p) {
    if (p == 0) return PAGE_NOACCESS;
    if (p & PS5_KERNEL_PROT_CPU_EXEC) {
        if (p & PS5_KERNEL_PROT_CPU_WRITE) return PAGE_EXECUTE_READWRITE;
        if (p & PS5_KERNEL_PROT_CPU_READ) return PAGE_EXECUTE_READ;
        return PAGE_EXECUTE;
    }
    return (p & PS5_KERNEL_PROT_CPU_WRITE) ? PAGE_READWRITE : PAGE_READONLY;
}

SIZE_T VirtualQuery(const void *addr, MEMORY_BASIC_INFORMATION *mbi, SIZE_T len) {
    if (!mbi || len < sizeof *mbi) {
        return 0;
    }
    uint64_t a = align_down_u64((uint64_t)(uintptr_t)addr, VM_PG_4K);
    memset(mbi, 0, sizeof *mbi);
    mbi->BaseAddress = (void *)(uintptr_t)a;

    if (a < PORT_PS5_GUEST_VA_LIMIT) {
        vm_lock();
        VmRange *r = find_range_locked(a);
        if (r) {
            uint64_t lim = r->base + r->size;
            VmBlock *blk0 = pt_get_block_locked(a, 0);
            uint8_t s0 = blk0 ? blk0->state[(a >> 12) & (VM_SUBPAGES_BLK - 1u)] : ST_RESERVED;
            uint64_t cur = a;
            while (cur < lim) {
                VmBlock *blk = pt_get_block_locked(cur, 0);
                if (!blk) {
                    if (s0 != ST_RESERVED) break;
                    uint64_t nb = align_down_u64(cur, VM_BLOCK_2M) + VM_BLOCK_2M;
                    cur = nb < lim ? nb : lim;
                    continue;
                }
                uint32_t sub = (uint32_t)((cur >> 12) & (VM_SUBPAGES_BLK - 1u));
                if (blk->state[sub] != s0) {
                    break;
                }
                cur += VM_PG_4K;
            }
            mbi->AllocationBase = (void *)(uintptr_t)r->base;
            mbi->AllocationProtect = r->alloc_prot ? r->alloc_prot : PAGE_READWRITE;
            mbi->RegionSize = (SIZE_T)(cur - a);
            mbi->State = (s0 == ST_RESERVED) ? MEM_RESERVE : MEM_COMMIT;
            mbi->Protect = win_prot_of_state(s0);
            mbi->Type = MEM_PRIVATE;
            vm_unlock();
            return sizeof *mbi;
        }
        vm_unlock();
    }

    void *q_start = NULL;
    void *q_end = NULL;
    uint32_t q_prot = 0;
    if (sceKernelQueryMemoryProtection((void *)(uintptr_t)a, &q_start, &q_end, &q_prot) == 0 &&
        q_end > (void *)(uintptr_t)a && q_prot != 0) {
        mbi->AllocationBase = q_start;
        mbi->AllocationProtect = win_prot_of_sce(q_prot);
        mbi->RegionSize = (SIZE_T)((uintptr_t)q_end - (uintptr_t)a);
        mbi->State = MEM_COMMIT;
        mbi->Protect = mbi->AllocationProtect;
        mbi->Type = MEM_PRIVATE;
        return sizeof *mbi;
    }

    mbi->State = MEM_FREE;
    mbi->Protect = PAGE_NOACCESS;
    mbi->RegionSize = (SIZE_T)VM_UNIT_64K;
    return sizeof *mbi;
}

BOOL VirtualProtect(void *addr, SIZE_T size, DWORD prot, DWORD *old) {
    if (!size) {
        return FALSE;
    }
    MEMORY_BASIC_INFORMATION mbi;
    if (old) {
        *old = VirtualQuery(addr, &mbi, sizeof mbi) ? mbi.Protect : PAGE_NOACCESS;
    }
    uint64_t s = align_down_u64((uint64_t)(uintptr_t)addr, VM_PG_4K);
    uint64_t e = align_up_u64((uint64_t)(uintptr_t)addr + (uint64_t)size, VM_PG_4K);

    vm_lock();
    VmRange *r = find_range_locked(s);
    if (r && e <= r->base + r->size) {
        uint8_t st = state_of_win_prot(prot);
        for (uint64_t p = s; p < e; p += VM_PG_4K) {
            VmBlock *blk = pt_get_block_locked(p, 1);
            if (!blk) {
                vm_unlock();
                return FALSE;
            }
            uint32_t sub = (uint32_t)((p >> 12) & (VM_SUBPAGES_BLK - 1u));
            blk->state[sub] = st;
        }
        sync_hw_prot_locked(s, e);
        vm_unlock();
        return TRUE;
    }
    vm_unlock();

    uint64_t hw0 = align_down_u64(s, VM_PG_16K);
    uint64_t hw1 = align_up_u64(e, VM_PG_16K);
    uint8_t st = state_of_win_prot(prot);
    int hw_p = 0;
    if (st == ST_RW || st == ST_RWX) hw_p = HW_PROT_RW;
    else if (st == ST_READ || st == ST_RX) hw_p = HW_PROT_RO;
    if (st == ST_EXEC || st == ST_RX || st == ST_RWX) hw_p |= PS5_KERNEL_PROT_CPU_EXEC;
    return sceKernelMprotect((void *)(uintptr_t)hw0, (size_t)(hw1 - hw0), hw_p) == 0;
}

BOOL IsBadWritePtr(void *p, UINT_PTR n) {
    uintptr_t a = (uintptr_t)p;
    uintptr_t end = a + (n ? n : 1u);
    while (a < end) {
        MEMORY_BASIC_INFORMATION mbi;
        if (!VirtualQuery((void *)a, &mbi, sizeof mbi) || mbi.State != MEM_COMMIT ||
            !(mbi.Protect & (PAGE_READWRITE | PAGE_EXECUTE_READWRITE))) {
            return TRUE;
        }
        a = (uintptr_t)mbi.BaseAddress + mbi.RegionSize;
    }
    return FALSE;
}

BOOL IsBadReadPtr(const void *p, UINT_PTR n) {
    uintptr_t a = (uintptr_t)p;
    uintptr_t end = a + (n ? n : 1u);
    while (a < end) {
        MEMORY_BASIC_INFORMATION mbi;
        if (!VirtualQuery((void *)a, &mbi, sizeof mbi) || mbi.State != MEM_COMMIT || !(mbi.Protect & 0xEEu)) {
            return TRUE;
        }
        a = (uintptr_t)mbi.BaseAddress + mbi.RegionSize;
    }
    return FALSE;
}

/* Back lazy guest VA pages strictly within VirtualAlloc-reserved guest ranges before POSIX pread/pwrite. */
int port_ps5_mem_back_range(uint64_t addr, uint64_t n, int require_rw) {
    if (n == 0 || addr >= PORT_PS5_GUEST_VA_LIMIT) {
        return 1;
    }
    if (addr + n < addr) {
        return 0;
    }
    vm_lock();
    VmRange *r = find_range_locked(addr);
    if (!r) {
        /* Host mspace/stack pointer outside guest reservations: never overmap. */
        vm_unlock();
        return 1;
    }
    uint64_t lim = addr + n;
    if (lim > r->base + r->size) {
        vm_unlock();
        return 0;
    }

    uint64_t p_lo = align_down_u64(addr, VM_PG_4K);
    uint64_t p_hi = align_up_u64(lim, VM_PG_4K);
    for (uint64_t p = p_lo; p < p_hi; p += VM_PG_4K) {
        VmBlock *blk = pt_get_block_locked(p, 0);
        uint8_t st = blk ? blk->state[(p >> 12) & (VM_SUBPAGES_BLK - 1u)] : ST_RESERVED;
        if (require_rw ? (st != ST_RW && st != ST_RWX) : (st < ST_READ)) {
            vm_unlock();
            return 0;
        }
    }

    uint64_t u_lo = align_down_u64(p_lo, VM_UNIT_64K);
    uint64_t u_hi = align_up_u64(p_hi, VM_UNIT_64K);
    int sync_needed = 0;
    for (uint64_t u = u_lo; u < u_hi; u += VM_UNIT_64K) {
        VmBlock *blk = pt_get_block_locked(u, 1);
        uint32_t unit_idx = (uint32_t)((u >> 16) & (VM_UNITS_BLK - 1u));
        if (!blk) {
            vm_unlock();
            return 0;
        }
        if (blk->dmem_off[unit_idx] < 0) {
            if (!ensure_unit_backed_locked(u, blk, r->ww)) {
                vm_unlock();
                return 0;
            }
            sync_needed = 1;
        }
    }
    if (require_rw && r->ww) {
        uint64_t hp_lo = align_down_u64(p_lo, VM_PG_16K);
        uint64_t hp_hi = align_up_u64(p_hi, VM_PG_16K);
        for (uint64_t h = hp_lo; h < hp_hi; h += VM_PG_16K) {
            VmBlock *blk = pt_get_block_locked(h, 0);
            if (blk) {
                uint32_t hp = (uint32_t)((h >> 14) & (VM_HPAGES_BLK - 1u));
                if (!ww_is_dirty_16k(blk, hp)) {
                    ww_set_dirty_16k(blk, hp);
                    sync_needed = 1;
                }
            }
        }
    }
    if (sync_needed) {
        sync_hw_prot_locked(u_lo, u_hi);
    }
    vm_unlock();
    return 1;
}

int port_ps5_mem_back_import(uint64_t addr, uint64_t n) {
    if (n == 0 || addr >= PORT_PS5_GUEST_VA_LIMIT) {
        return 1;
    }
    if (addr + n < addr) {
        return 0;
    }
    vm_lock();
    VmRange *r = find_range_locked(addr);
    if (!r) {
        vm_unlock();
        return 1;
    }
    uint64_t lim = addr + n;
    if (lim > r->base + r->size) {
        vm_unlock();
        return 0;
    }

    uint64_t u_lo = align_down_u64(addr, VM_UNIT_64K);
    uint64_t u_hi = align_up_u64(lim, VM_UNIT_64K);
    int backed_any = 0;
    for (uint64_t u = u_lo; u < u_hi; u += VM_UNIT_64K) {
        VmBlock *blk = pt_get_block_locked(u, 1);
        uint32_t unit_idx = (uint32_t)((u >> 16) & (VM_UNITS_BLK - 1u));
        if (!blk) {
            vm_unlock();
            return 0;
        }
        if (blk->dmem_off[unit_idx] < 0) {
            if (!ensure_unit_backed_locked(u, blk, r->ww)) {
                vm_unlock();
                return 0;
            }
            backed_any = 1;
        }
    }
    if (backed_any) {
        sync_hw_prot_locked(u_lo, u_hi);
    }
    uint64_t hp_lo = align_down_u64(addr, VM_PG_16K);
    uint64_t hp_hi = align_up_u64(lim, VM_PG_16K);
    for (uint64_t h = hp_lo; h < hp_hi; h += VM_PG_16K) {
        VmBlock *blk = pt_get_block_locked(h, 0);
        uint32_t hp = (uint32_t)((h >> 14) & (VM_HPAGES_BLK - 1u));
        int prot = blk ? hw_prot_for_16k_locked(blk, hp, r->ww) : 0;
        if (prot == 0) {
            (void)sceKernelMprotect((void *)(uintptr_t)h, (size_t)VM_PG_16K, HW_PROT_RO);
        }
    }
    vm_unlock();
    return 1;
}

/* ---- modules: static dispatch table (no dlopen/dlsym) ---- */
#define H_MOD_SELF    ((HMODULE)(uintptr_t)0x42415900u)
#define H_MOD_GLSLANG ((HMODULE)(uintptr_t)0x42415901u)
#define H_MOD_VULKAN  ((HMODULE)(uintptr_t)0x42415902u)
#define H_MOD_GAME    ((HMODULE)(uintptr_t)0x42415903u)
#define H_MOD_SDL3    ((HMODULE)(uintptr_t)0x42415904u)
#define H_MOD_OPUS    ((HMODULE)(uintptr_t)0x42415905u)

static void *ps5_vk_get_instance_proc_addr(void *instance, const char *name) {
    if (vk_icdGetInstanceProcAddr) {
        void *p = vk_icdGetInstanceProcAddr(instance, name);
        if (p) {
            return p;
        }
    }
    if (vkGetInstanceProcAddr && instance != NULL) {
        typedef void *(*PfnGipa)(void *, const char *);
        return ((PfnGipa)vkGetInstanceProcAddr)(instance, name);
    }
    return NULL;
}

static HMODULE lookup_static_module(LPCSTR name) {
    if (!name) {
        return H_MOD_SELF;
    }
    char low[MAX_PATH];
    size_t i = 0;
    for (; name[i] && i + 1 < sizeof(low); i++) {
        low[i] = (char)(name[i] >= 'A' && name[i] <= 'Z' ? name[i] + 32 : name[i]);
    }
    low[i] = '\0';
    const char *bs = strrchr(low, '\\');
    const char *fs = strrchr(low, '/');
    const char *base = bs > fs ? bs + 1 : (fs ? fs + 1 : low);

    if (!strcmp(base, "ssbu_glslang.dll") || !strcmp(base, "libssbu_glslang.so")) return H_MOD_GLSLANG;
    if (!strcmp(base, "vulkan-1.dll") || !strcmp(base, "libvulkan.so.1")) return H_MOD_VULKAN;
    if (!strcmp(base, "game.dll") || !strcmp(base, "game.so")) return H_MOD_GAME;
    if (!strcmp(base, "sdl3.dll") || !strcmp(base, "libsdl3.so.0")) return H_MOD_SDL3;
    if (!strcmp(base, "libopus-0.dll") || !strcmp(base, "opus.dll") || !strcmp(base, "libopus.so.0")) return H_MOD_OPUS;
    return NULL;
}

HMODULE LoadLibraryA(LPCSTR name) {
    HMODULE h = lookup_static_module(name);
    if (!h) {
        SetLastError(126);
    }
    return h;
}

HMODULE GetModuleHandleA(LPCSTR name) {
    return lookup_static_module(name);
}

BOOL GetModuleHandleExA(DWORD flags, LPCSTR name, HMODULE *out) {
    if (!out) {
        return FALSE;
    }
    if (flags & GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS) {
        *out = H_MOD_SELF;
        return TRUE;
    }
    *out = GetModuleHandleA(name);
    return *out != NULL;
}

void *GetProcAddress(HMODULE m, LPCSTR name) {
    if (!name) {
        return NULL;
    }
    if (m == H_MOD_GLSLANG || m == NULL || m == H_MOD_SELF) {
        if (!strcmp(name, "ssbu_glsl_to_spirv")) return (void *)ssbu_glsl_to_spirv;
        if (!strcmp(name, "ssbu_spirv_free")) return (void *)ssbu_spirv_free;
    }
    if (m == H_MOD_GAME || m == NULL || m == H_MOD_SELF) {
        if (!strcmp(name, "game_eh_bind")) return (void *)game_eh_bind;
    }
    if (m == H_MOD_OPUS || m == NULL || m == H_MOD_SELF) {
        if (!strcmp(name, "opus_decoder_get_size")) return (void *)opus_decoder_get_size;
        if (!strcmp(name, "opus_decoder_init")) return (void *)opus_decoder_init;
        if (!strcmp(name, "opus_decode")) return (void *)opus_decode;
    }
    if (m == H_MOD_VULKAN || ((m == NULL || m == H_MOD_SELF) && strncmp(name, "vk", 2) == 0)) {
        if (!strcmp(name, "vkGetInstanceProcAddr")) {
            return vkGetInstanceProcAddr ? (void *)vkGetInstanceProcAddr : (void *)ps5_vk_get_instance_proc_addr;
        }
        static const struct {
            const char *name;
            void (*fn)(void);
        } k_vk_procs[] = {
            {"vkEnumerateInstanceLayerProperties", vkEnumerateInstanceLayerProperties},
            {"vkEnumerateInstanceExtensionProperties", vkEnumerateInstanceExtensionProperties},
            {"vkEnumerateInstanceVersion", vkEnumerateInstanceVersion},
            {"vkCreateInstance", vkCreateInstance},
            {"vkDestroyInstance", vkDestroyInstance},
            {"vkEnumeratePhysicalDevices", vkEnumeratePhysicalDevices},
            {"vkGetPhysicalDeviceProperties", vkGetPhysicalDeviceProperties},
            {"vkGetPhysicalDeviceQueueFamilyProperties", vkGetPhysicalDeviceQueueFamilyProperties},
            {"vkEnumerateDeviceExtensionProperties", vkEnumerateDeviceExtensionProperties},
            {"vkDestroySurfaceKHR", vkDestroySurfaceKHR},
            {"vkGetPhysicalDeviceSurfaceSupportKHR", vkGetPhysicalDeviceSurfaceSupportKHR},
            {"vkGetPhysicalDeviceSurfaceCapabilitiesKHR", vkGetPhysicalDeviceSurfaceCapabilitiesKHR},
            {"vkGetPhysicalDeviceSurfaceFormatsKHR", vkGetPhysicalDeviceSurfaceFormatsKHR},
            {"vkGetPhysicalDeviceSurfacePresentModesKHR", vkGetPhysicalDeviceSurfacePresentModesKHR},
            {"vkCreateDevice", vkCreateDevice},
            {"vkDestroyDevice", vkDestroyDevice},
            {"vkGetDeviceQueue", vkGetDeviceQueue},
            {"vkDeviceWaitIdle", vkDeviceWaitIdle},
            {"vkCreateSwapchainKHR", vkCreateSwapchainKHR},
            {"vkDestroySwapchainKHR", vkDestroySwapchainKHR},
            {"vkGetSwapchainImagesKHR", vkGetSwapchainImagesKHR},
            {"vkAcquireNextImageKHR", vkAcquireNextImageKHR},
            {"vkQueuePresentKHR", vkQueuePresentKHR},
            {"vkQueueSubmit", vkQueueSubmit},
            {"vkCreateCommandPool", vkCreateCommandPool},
            {"vkDestroyCommandPool", vkDestroyCommandPool},
            {"vkAllocateCommandBuffers", vkAllocateCommandBuffers},
            {"vkBeginCommandBuffer", vkBeginCommandBuffer},
            {"vkEndCommandBuffer", vkEndCommandBuffer},
            {"vkResetCommandBuffer", vkResetCommandBuffer},
            {"vkCmdPipelineBarrier", vkCmdPipelineBarrier},
            {"vkCmdClearColorImage", vkCmdClearColorImage},
            {"vkCreateSemaphore", vkCreateSemaphore},
            {"vkDestroySemaphore", vkDestroySemaphore},
            {"vkCreateFence", vkCreateFence},
            {"vkDestroyFence", vkDestroyFence},
            {"vkWaitForFences", vkWaitForFences},
            {"vkResetFences", vkResetFences},
        };
        for (size_t i = 0; i < sizeof(k_vk_procs) / sizeof(k_vk_procs[0]); ++i) {
            if (!strcmp(name, k_vk_procs[i].name) && k_vk_procs[i].fn != NULL) {
                return (void *)k_vk_procs[i].fn;
            }
        }
        if (vk_icdGetInstanceProcAddr) {
            extern void *port_vk_get_cached_instance(void) __attribute__((weak));
            void *inst = port_vk_get_cached_instance ? port_vk_get_cached_instance() : NULL;
            if (inst) {
                void *p = vk_icdGetInstanceProcAddr(inst, name);
                if (p) {
                    return p;
                }
            }
            return vk_icdGetInstanceProcAddr(NULL, name);
        }
    }
    return NULL;
}

BOOL FreeLibrary(HMODULE m) {
    (void)m;
    return TRUE;
}

DWORD GetModuleFileNameA(HMODULE m, char *out, DWORD n) {
    (void)m;
    if (!out || !n) {
        return 0;
    }
    snprintf(out, n, "%s/eboot.bin", port_ps5_data_root());
    for (char *c = out; *c; c++) {
        if (*c == '/') *c = '\\';
    }
    return (DWORD)strlen(out);
}

/* ---- files and folders (case-insensitive lookup using ps5_opendir/ps5_readdir/ps5_closedir) ---- */
static void ci_fix(char *p) {
    struct stat st;
    if (!*p || !stat(p, &st)) {
        return;
    }
    char out[PATH_MAX];
    size_t o = 0;
    const char *s = p;
    if (*s == '/') {
        out[o++] = '/';
        s++;
    }
    out[o] = '\0';
    while (*s) {
        const char *e = strchr(s, '/');
        size_t len = e ? (size_t)(e - s) : strlen(s);
        char comp[256], trial[PATH_MAX];
        if (len >= sizeof(comp)) {
            return;
        }
        memcpy(comp, s, len);
        comp[len] = '\0';
        snprintf(trial, sizeof(trial), "%s%s", out, comp);
        if (len && stat(trial, &st)) {
            DIR *d = ps5_opendir(o ? out : ".");
            struct dirent *de;
            int found = 0;
            if (d) {
                while ((de = ps5_readdir(d))) {
                    if (!strcasecmp(de->d_name, comp)) {
                        snprintf(comp, sizeof(comp), "%s", de->d_name);
                        found = 1;
                        break;
                    }
                }
                ps5_closedir(d);
            }
            if (!found) {
                snprintf(out + o, sizeof(out) - o, "%s", s);
                break;
            }
        }
        o += (size_t)snprintf(out + o, sizeof(out) - o, "%s%s", comp, e ? "/" : "");
        if (!e || o >= sizeof(out)) {
            break;
        }
        s = e + 1;
    }
    snprintf(p, PATH_MAX, "%s", out);
}

static const char *upath(const char *in, char *buf) {
    snprintf(buf, PATH_MAX, "%s", in ? in : "");
    for (char *c = buf; *c; c++) {
        if (*c == '\\') *c = '/';
    }
    ci_fix(buf);
    return buf;
}

#undef fopen
FILE *recomps_fopen(const char *path, const char *mode) {
    char b[PATH_MAX];
    return fopen(path ? upath(path, b) : path, mode);
}
#define fopen recomps_fopen

static DWORD err_of(int e) {
    return e == ENOENT ? ERROR_FILE_NOT_FOUND
         : e == EEXIST ? ERROR_ALREADY_EXISTS
         : e == ENOTDIR ? ERROR_PATH_NOT_FOUND
         : (DWORD)e;
}

BOOL CreateDirectoryA(LPCSTR path, SECURITY_ATTRIBUTES *sa) {
    (void)sa;
    char b[PATH_MAX];
    if (!mkdir(upath(path, b), 0777)) {
        return TRUE;
    }
    SetLastError(err_of(errno));
    return FALSE;
}

BOOL RemoveDirectoryA(LPCSTR path) {
    char b[PATH_MAX];
    if (!rmdir(upath(path, b))) {
        return TRUE;
    }
    SetLastError(err_of(errno));
    return FALSE;
}

BOOL DeleteFileA(LPCSTR path) {
    char b[PATH_MAX];
    if (!unlink(upath(path, b))) {
        return TRUE;
    }
    SetLastError(err_of(errno));
    return FALSE;
}

BOOL MoveFileExA(LPCSTR from, LPCSTR to, DWORD flags) {
    char a[PATH_MAX], b[PATH_MAX];
    struct stat st;
    upath(from, a);
    upath(to, b);
    if (!(flags & MOVEFILE_REPLACE_EXISTING) && !stat(b, &st)) {
        SetLastError(ERROR_ALREADY_EXISTS);
        return FALSE;
    }
    if (!rename(a, b)) {
        return TRUE;
    }
    SetLastError(err_of(errno));
    return FALSE;
}

static void ft_of(time_t t, long ns, FILETIME *ft) {
    uint64_t v = (uint64_t)t * 10000000ULL + (uint64_t)ns / 100ULL + 116444736000000000ULL;
    ft->dwLowDateTime = (DWORD)v;
    ft->dwHighDateTime = (DWORD)(v >> 32);
}

DWORD GetFileAttributesA(LPCSTR path) {
    char b[PATH_MAX];
    struct stat st;
    if (stat(upath(path, b), &st)) {
        SetLastError(err_of(errno));
        return INVALID_FILE_ATTRIBUTES;
    }
    DWORD a = S_ISDIR(st.st_mode) ? FILE_ATTRIBUTE_DIRECTORY : 0;
    if (!(st.st_mode & S_IWUSR)) {
        a |= FILE_ATTRIBUTE_READONLY;
    }
    return a ? a : FILE_ATTRIBUTE_NORMAL;
}

BOOL GetFileAttributesExA(LPCSTR path, GET_FILEEX_INFO_LEVELS lvl, void *out) {
    (void)lvl;
    char b[PATH_MAX];
    struct stat st;
    WIN32_FILE_ATTRIBUTE_DATA *d = (WIN32_FILE_ATTRIBUTE_DATA *)out;
    if (stat(upath(path, b), &st)) {
        SetLastError(err_of(errno));
        return FALSE;
    }
    memset(d, 0, sizeof *d);
    d->dwFileAttributes = GetFileAttributesA(path);
    ft_of(st.st_ctim.tv_sec, st.st_ctim.tv_nsec, &d->ftCreationTime);
    ft_of(st.st_atim.tv_sec, st.st_atim.tv_nsec, &d->ftLastAccessTime);
    ft_of(st.st_mtim.tv_sec, st.st_mtim.tv_nsec, &d->ftLastWriteTime);
    d->nFileSizeHigh = (DWORD)((uint64_t)st.st_size >> 32);
    d->nFileSizeLow = (DWORD)st.st_size;
    return TRUE;
}

DWORD GetTempPathA(DWORD n, char *out) {
    char b[PATH_MAX];
    snprintf(b, sizeof b, "%s/tmp/", port_ps5_data_root());
    (void)mkdir(b, 0777);
    size_t need = strlen(b) + 1u;
    if (need > n) {
        return (DWORD)need;
    }
    memcpy(out, b, need);
    return (DWORD)(need - 1u);
}

/* ---- text: UTF-8 <-> UTF-16 (16-bit WCHAR on PS5) ---- */
int MultiByteToWideChar(UINT cp, DWORD flags, LPCSTR s, int n, WCHAR *out, int on) {
    (void)cp;
    (void)flags;
    const unsigned char *p = (const unsigned char *)s;
    const unsigned char *e = n < 0 ? p + strlen(s) + 1 : p + n;
    int k = 0;
    while (p < e) {
        uint32_t c = *p++;
        int extra = c >= 0xF0 ? 3 : c >= 0xE0 ? 2 : c >= 0xC0 ? 1 : 0;
        if (extra) {
            c &= 0x3Fu >> extra;
            while (extra-- && p < e) {
                c = (c << 6) | (*p++ & 0x3Fu);
            }
        }
        if (c >= 0x10000u) {
            uint32_t u = c - 0x10000u;
            if (on) {
                if (k + 2 > on) {
                    SetLastError(122);
                    return 0;
                }
                out[k] = (WCHAR)(0xD800u + (u >> 10));
                out[k + 1] = (WCHAR)(0xDC00u + (u & 0x3FFu));
            }
            k += 2;
        } else {
            if (on) {
                if (k >= on) {
                    SetLastError(122);
                    return 0;
                }
                out[k] = (WCHAR)c;
            }
            k++;
        }
    }
    return k;
}

int WideCharToMultiByte(UINT cp, DWORD flags, LPCWSTR s, int n, char *out, int on, LPCSTR def, BOOL *used) {
    (void)cp;
    (void)flags;
    (void)def;
    if (used) {
        *used = FALSE;
    }
    size_t len = n < 0 ? wcslen(s) + 1u : (size_t)n;
    int k = 0;
    for (size_t i = 0; i < len; i++) {
        uint32_t c = (uint16_t)s[i];
        if (c >= 0xD800u && c <= 0xDBFFu && i + 1 < len) {
            uint32_t lo = (uint16_t)s[i + 1];
            if (lo >= 0xDC00u && lo <= 0xDFFFu) {
                c = 0x10000u + (((c - 0xD800u) << 10) | (lo - 0xDC00u));
                i++;
            }
        }
        char b[4];
        int m;
        if (c < 0x80u) {
            b[0] = (char)c;
            m = 1;
        } else if (c < 0x800u) {
            b[0] = (char)(0xC0u | (c >> 6));
            b[1] = (char)(0x80u | (c & 0x3Fu));
            m = 2;
        } else if (c < 0x10000u) {
            b[0] = (char)(0xE0u | (c >> 12));
            b[1] = (char)(0x80u | ((c >> 6) & 0x3Fu));
            b[2] = (char)(0x80u | (c & 0x3Fu));
            m = 3;
        } else {
            b[0] = (char)(0xF0u | (c >> 18));
            b[1] = (char)(0x80u | ((c >> 12) & 0x3Fu));
            b[2] = (char)(0x80u | ((c >> 6) & 0x3Fu));
            b[3] = (char)(0x80u | (c & 0x3Fu));
            m = 4;
        }
        if (on) {
            if (k + m > on) {
                SetLastError(122);
                return 0;
            }
            memcpy(out + k, b, (size_t)m);
        }
        k += m;
    }
    return k;
}

/* ---- misc ---- */
BOOLEAN SystemFunction036(void *buf, ULONG len) {
    if (buf && len) {
        ps5_arc4random_buf(buf, (size_t)len);
    }
    return TRUE;
}

void RaiseException(DWORD code, DWORD flags, DWORD n, const ULONG_PTR *args) {
    (void)flags;
    (void)n;
    (void)args;
    char msg[96];
    snprintf(msg, sizeof(msg), "[bayo2-ps5] RaiseException 0x%08x: stopping\n", code);
    port_ps5_klog(msg);
    fflush(NULL);
    abort();
}

/* ---- directory listing ---- */
typedef struct {
    DIR *d;
    char dir[PATH_MAX];
    char pat[MAX_PATH];
} Find;

static int find_next(Find *f, WIN32_FIND_DATAA *fd) {
    struct dirent *e;
    while ((e = ps5_readdir(f->d))) {
        if (fnmatch(f->pat, e->d_name, FNM_CASEFOLD)) {
            continue;
        }
        char full[PATH_MAX + MAX_PATH];
        struct stat st;
        snprintf(full, sizeof(full), "%s/%s", f->dir, e->d_name);
        memset(fd, 0, sizeof *fd);
        if (!stat(full, &st)) {
            fd->dwFileAttributes = S_ISDIR(st.st_mode) ? FILE_ATTRIBUTE_DIRECTORY : FILE_ATTRIBUTE_NORMAL;
            fd->nFileSizeHigh = (DWORD)((uint64_t)st.st_size >> 32);
            fd->nFileSizeLow = (DWORD)st.st_size;
            ft_of(st.st_mtim.tv_sec, st.st_mtim.tv_nsec, &fd->ftLastWriteTime);
            ft_of(st.st_ctim.tv_sec, st.st_ctim.tv_nsec, &fd->ftCreationTime);
            ft_of(st.st_atim.tv_sec, st.st_atim.tv_nsec, &fd->ftLastAccessTime);
        }
        snprintf(fd->cFileName, sizeof(fd->cFileName), "%s", e->d_name);
        return 1;
    }
    return 0;
}

HANDLE FindFirstFileA(LPCSTR pattern, WIN32_FIND_DATAA *fd) {
    char p[PATH_MAX];
    upath(pattern, p);
    Find *f = (Find *)calloc(1, sizeof *f);
    if (!f) {
        SetLastError(8);
        return INVALID_HANDLE_VALUE;
    }
    char *slash = strrchr(p, '/');
    if (slash) {
        *slash = '\0';
        snprintf(f->dir, sizeof(f->dir), "%s", *p ? p : "/");
        snprintf(f->pat, sizeof(f->pat), "%s", slash + 1);
    } else {
        snprintf(f->dir, sizeof(f->dir), ".");
        snprintf(f->pat, sizeof(f->pat), "%s", p);
    }
    if (!strcmp(f->pat, "*.*")) {
        snprintf(f->pat, sizeof(f->pat), "*");
    }
    if (!(f->d = ps5_opendir(f->dir))) {
        free(f);
        SetLastError(ERROR_PATH_NOT_FOUND);
        return INVALID_HANDLE_VALUE;
    }
    if (!find_next(f, fd)) {
        ps5_closedir(f->d);
        free(f);
        SetLastError(ERROR_FILE_NOT_FOUND);
        return INVALID_HANDLE_VALUE;
    }
    return f;
}

BOOL FindNextFileA(HANDLE h, WIN32_FIND_DATAA *fd) {
    if (find_next((Find *)h, fd)) {
        return TRUE;
    }
    SetLastError(18);
    return FALSE;
}

static void fd_w(const WIN32_FIND_DATAA *a, WIN32_FIND_DATAW *w) {
    memcpy(w, a, offsetof(WIN32_FIND_DATAA, cFileName));
    MultiByteToWideChar(CP_UTF8, 0, a->cFileName, -1, w->cFileName, MAX_PATH);
    w->cAlternateFileName[0] = 0;
}

HANDLE FindFirstFileW(LPCWSTR pattern, WIN32_FIND_DATAW *fd) {
    char p[PATH_MAX];
    WIN32_FIND_DATAA a;
    if (!WideCharToMultiByte(CP_UTF8, 0, pattern, -1, p, sizeof p, NULL, NULL)) {
        return INVALID_HANDLE_VALUE;
    }
    HANDLE h = FindFirstFileA(p, &a);
    if (h != INVALID_HANDLE_VALUE) {
        fd_w(&a, fd);
    }
    return h;
}

BOOL FindNextFileW(HANDLE h, WIN32_FIND_DATAW *fd) {
    WIN32_FIND_DATAA a;
    if (!FindNextFileA(h, &a)) {
        return FALSE;
    }
    fd_w(&a, fd);
    return TRUE;
}

BOOL FindClose(HANDLE h) {
    Find *f = (Find *)h;
    if (!f || h == INVALID_HANDLE_VALUE) {
        return FALSE;
    }
    ps5_closedir(f->d);
    free(f);
    return TRUE;
}

/* ---- exceptions & context ---- */
void *AddVectoredExceptionHandler(ULONG first, PVECTORED_EXCEPTION_HANDLER h) {
    (void)first;
    install_fault_handlers();
    for (int i = 0; i < 8; i++) {
        PVECTORED_EXCEPTION_HANDLER exp = NULL;
        if (__atomic_compare_exchange_n(&g_veh[i], &exp, h, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED)) {
            return &g_veh[i];
        }
    }
    return NULL;
}

ULONG RemoveVectoredExceptionHandler(void *h) {
    PVECTORED_EXCEPTION_HANDLER *s = (PVECTORED_EXCEPTION_HANDLER *)h;
    if (!s) {
        return 0;
    }
    __atomic_store_n(s, NULL, __ATOMIC_RELEASE);
    return 1;
}

LPTOP_LEVEL_EXCEPTION_FILTER SetUnhandledExceptionFilter(LPTOP_LEVEL_EXCEPTION_FILTER f) {
    install_fault_handlers();
    return __atomic_exchange_n(&g_top_filter, f, __ATOMIC_ACQ_REL);
}

void RtlCaptureContext(CONTEXT *c) {
    memset(c, 0, sizeof *c);
    c->Rip = (DWORD64)(uintptr_t)__builtin_return_address(0);
    c->Rsp = (DWORD64)(uintptr_t)__builtin_frame_address(0);
    c->Rbp = c->Rsp;
}

/* ---- minimal POSIX fnmatch() (absent from PS5 libSceLibcInternal.so) ---- */
int fnmatch(const char *pattern, const char *string, int flags) {
    int nocase = (flags & 0x10) != 0; /* FNM_CASEFOLD */
    const char *p = pattern, *s = string;
    const char *star_p = NULL, *star_s = NULL;
    while (*s) {
        if (*p == '*') {
            star_p = ++p;
            star_s = s;
        } else if (*p == '?' ||
                   (nocase ? (((*p >= 'A' && *p <= 'Z') ? (*p + 32) : *p) ==
                              ((*s >= 'A' && *s <= 'Z') ? (*s + 32) : *s))
                           : (*p == *s))) {
            p++;
            s++;
        } else if (star_p) {
            p = star_p;
            s = ++star_s;
        } else {
            return 1; /* FNM_NOMATCH */
        }
    }
    while (*p == '*') {
        p++;
    }
    return *p ? 1 : 0;
}

/* ---- memory counters (psapi.h) ---- */
__attribute__((weak)) int port_mem_query_arena(PortPs5Arena *out) {
    if (!out) {
        return 0;
    }
    memset(out, 0, sizeof *out);
    uint64_t total = (uint64_t)sceKernelGetDirectMemorySize();
    out->dmem_total_bytes = total;
    out->dmem_free_bytes = total;
    out->dmem_largest_bytes = total;
    out->fmem_free_bytes = 512ULL * 1024ULL * 1024ULL;
    out->free_ranges = 1u;
    out->floor_mb = 220u;
    out->floor_ok = (total >= (uint64_t)out->floor_mb * 1024ULL * 1024ULL) ? 1 : 0;
    return 1;
}

__attribute__((weak)) int port_mem_query_heap(PortPs5HeapInfo *out) {
    if (!out) {
        return 0;
    }
    memset(out, 0, sizeof *out);
    out->arenas = 1u;
    out->segments = 1u;
    return 1;
}

BOOL GetProcessMemoryInfo(HANDLE p, PROCESS_MEMORY_COUNTERS *pmc, DWORD cb) {
    (void)p;
    if (!pmc || cb < sizeof(DWORD) * 2) {
        return FALSE;
    }
    memset(pmc, 0, cb < sizeof *pmc ? cb : sizeof *pmc);
    PortPs5Arena arena;
    PortPs5HeapInfo heap;
    uint64_t rss = 0;
    uint64_t peak = 0;
    if (port_mem_query_arena(&arena) && arena.dmem_total_bytes >= arena.dmem_free_bytes) {
        rss = arena.dmem_total_bytes - arena.dmem_free_bytes;
    }
    if (port_mem_query_heap(&heap)) {
        rss += heap.in_use_bytes;
        peak = rss + heap.peak_bytes;
    } else {
        peak = rss;
    }
    pmc->cb = cb;
    pmc->WorkingSetSize = (SIZE_T)rss;
    pmc->PeakWorkingSetSize = (SIZE_T)peak;
    pmc->PagefileUsage = (SIZE_T)rss;
    pmc->PeakPagefileUsage = (SIZE_T)peak;
    if (cb >= sizeof(PROCESS_MEMORY_COUNTERS_EX)) {
        pmc->PrivateUsage = (SIZE_T)rss;
    }
    return TRUE;
}

/* ---- file handles, guarded guest VA backing before pread/pwrite, mappings, mutexes ---- */
BOOL SetFilePointerEx(HANDLE h, LARGE_INTEGER to, LARGE_INTEGER *now, DWORD how) {
    off_t r = lseek(FH_FD(h), (off_t)to.QuadPart,
                    how == FILE_END ? SEEK_END : how == FILE_CURRENT ? SEEK_CUR : SEEK_SET);
    if (r < 0) {
        SetLastError(err_of(errno));
        return FALSE;
    }
    if (now) {
        now->QuadPart = r;
    }
    return TRUE;
}

BOOL SetEndOfFile(HANDLE h) {
    int fd = FH_FD(h);
    off_t at = lseek(fd, 0, SEEK_CUR);
    if (at < 0 || ftruncate(fd, at)) {
        SetLastError(err_of(errno));
        return FALSE;
    }
    return TRUE;
}

BOOL ReadProcessMemory(HANDLE p, LPCVOID from, void *to, SIZE_T n, SIZE_T *got) {
    (void)p;
    if (got) {
        *got = 0;
    }
    if (!from || !to) {
        return FALSE;
    }
    if (n == 0) {
        return TRUE;
    }
    if (IsBadReadPtr(from, n)) {
        return FALSE;
    }
    uint64_t addr = (uint64_t)(uintptr_t)from;
    if (addr < PORT_PS5_GUEST_VA_LIMIT) {
        vm_lock();
        VmRange *r = find_range_locked(addr);
        if (r && addr + (uint64_t)n <= r->base + r->size) {
            uint8_t *dst = (uint8_t *)to;
            uint64_t cur = addr;
            uint64_t lim = addr + (uint64_t)n;
            while (cur < lim) {
                uint64_t u_next = align_down_u64(cur, VM_UNIT_64K) + VM_UNIT_64K;
                uint64_t chunk = (u_next < lim ? u_next : lim) - cur;
                VmBlock *blk = pt_get_block_locked(cur, 0);
                uint32_t unit_idx = (uint32_t)((cur >> 16) & (VM_UNITS_BLK - 1u));
                if (!blk || blk->dmem_off[unit_idx] < 0) {
                    memset(dst, 0, (size_t)chunk);
                } else {
                    memcpy(dst, (const void *)(uintptr_t)cur, (size_t)chunk);
                }
                dst += chunk;
                cur += chunk;
            }
            vm_unlock();
            if (got) *got = n;
            return TRUE;
        }
        vm_unlock();
    }
    memcpy(to, from, n);
    if (got) {
        *got = n;
    }
    return TRUE;
}

HANDLE CreateFileA(LPCSTR path, DWORD access, DWORD share, SECURITY_ATTRIBUTES *sa,
                   DWORD disposition, DWORD flags, HANDLE tmpl) {
    (void)share;
    (void)sa;
    (void)flags;
    (void)tmpl;
    char b[PATH_MAX];
    struct stat st;
    upath(path, b);
    int existed = stat(b, &st) == 0;
    int fl = (access & GENERIC_WRITE) ? ((access & GENERIC_READ) ? O_RDWR : O_WRONLY) : O_RDONLY;
    if (existed && S_ISDIR(st.st_mode)) {
        fl = O_RDONLY;
    }
    switch (disposition) {
    case CREATE_NEW: fl |= O_CREAT | O_EXCL; break;
    case CREATE_ALWAYS: fl |= O_CREAT | O_TRUNC; break;
    case OPEN_ALWAYS: fl |= O_CREAT; break;
    case TRUNCATE_EXISTING: fl |= O_TRUNC; break;
    default: break;
    }
    int fd = open(b, fl | O_CLOEXEC, 0666);
    if (fd < 0) {
        SetLastError(errno == EEXIST ? ERROR_FILE_EXISTS
                   : errno == EACCES ? ERROR_ACCESS_DENIED
                   : err_of(errno));
        return INVALID_HANDLE_VALUE;
    }
    SetLastError(existed && (disposition == CREATE_ALWAYS || disposition == OPEN_ALWAYS)
                 ? ERROR_ALREADY_EXISTS : 0);
    return FH_OF(fd);
}

BOOL ReadFile(HANDLE h, void *buf, DWORD n, DWORD *got, void *overlapped) {
    if (n > 0 && buf && (uintptr_t)buf < PORT_PS5_GUEST_VA_LIMIT) {
        if (!port_ps5_mem_back_range((uint64_t)(uintptr_t)buf, (uint64_t)n, 1)) {
            if (got) *got = 0;
            SetLastError(ERROR_ACCESS_DENIED);
            return FALSE;
        }
    }
    size_t done = 0;
    const OVERLAPPED *ov = (const OVERLAPPED *)overlapped;
    while (done < n) {
        ssize_t r = ov
            ? pread(FH_FD(h), (char *)buf + done, n - done,
                    (off_t)(((uint64_t)ov->OffsetHigh << 32 | ov->Offset) + done))
            : read(FH_FD(h), (char *)buf + done, n - done);
        if (r < 0) {
            if (errno == EINTR) continue;
            if (got) *got = (DWORD)done;
            SetLastError(err_of(errno));
            return FALSE;
        }
        if (!r) break;
        done += (size_t)r;
    }
    if (got) *got = (DWORD)done;
    return TRUE;
}

BOOL WriteFile(HANDLE h, const void *buf, DWORD n, DWORD *put, void *overlapped) {
    if (n > 0 && buf && (uintptr_t)buf < PORT_PS5_GUEST_VA_LIMIT) {
        if (!port_ps5_mem_back_range((uint64_t)(uintptr_t)buf, (uint64_t)n, 0)) {
            if (put) *put = 0;
            SetLastError(ERROR_ACCESS_DENIED);
            return FALSE;
        }
    }
    size_t done = 0;
    const OVERLAPPED *ov = (const OVERLAPPED *)overlapped;
    while (done < n) {
        ssize_t r = ov
            ? pwrite(FH_FD(h), (const char *)buf + done, n - done,
                     (off_t)(((uint64_t)ov->OffsetHigh << 32 | ov->Offset) + done))
            : write(FH_FD(h), (const char *)buf + done, n - done);
        if (r < 0) {
            if (errno == EINTR) continue;
            if (put) *put = (DWORD)done;
            SetLastError(err_of(errno));
            return FALSE;
        }
        done += (size_t)r;
    }
    if (put) *put = (DWORD)done;
    return TRUE;
}

BOOL GetUserNameW(WCHAR *out, DWORD *n) {
    char user_buf[64] = {0};
    const char *u = getenv("USER");
    if ((!u || !*u) && sceUserServiceGetInitialUser && sceUserServiceGetUserName) {
        if (sceUserServiceInitialize) {
            (void)sceUserServiceInitialize(NULL);
        }
        int32_t uid = -1;
        if (sceUserServiceGetInitialUser(&uid) >= 0 && uid >= 0 &&
            sceUserServiceGetUserName(uid, user_buf, sizeof(user_buf)) >= 0 && user_buf[0]) {
            u = user_buf;
        }
    }
    if (!u || !*u) {
        u = "PS5User";
    }
    int k = MultiByteToWideChar(CP_UTF8, 0, u, -1, out, (int)*n);
    if (!k) {
        return FALSE;
    }
    *n = (DWORD)k;
    return TRUE;
}

BOOL GetFileSizeEx(HANDLE h, LARGE_INTEGER *size) {
    struct stat st;
    if (fstat(FH_FD(h), &st)) {
        return FALSE;
    }
    size->QuadPart = st.st_size;
    return TRUE;
}

DWORD GetFileSize(HANDLE h, DWORD *high) {
    LARGE_INTEGER s;
    if (!GetFileSizeEx(h, &s)) {
        return 0xFFFFFFFFu;
    }
    if (high) {
        *high = (DWORD)((uint64_t)s.QuadPart >> 32);
    }
    return (DWORD)s.QuadPart;
}

BOOL FlushFileBuffers(HANDLE h) {
    return fsync(FH_FD(h)) == 0;
}

BOOL CopyFileA(LPCSTR from, LPCSTR to, BOOL fail_if_exists) {
    char a[PATH_MAX], b[PATH_MAX], buf[1 << 16];
    struct stat st;
    upath(from, a);
    upath(to, b);
    int in = open(a, O_RDONLY | O_CLOEXEC);
    if (in < 0) {
        SetLastError(err_of(errno));
        return FALSE;
    }
    fstat(in, &st);
    int out = open(b, O_WRONLY | O_CREAT | O_CLOEXEC | (fail_if_exists ? O_EXCL : O_TRUNC),
                   (st.st_mode & 0777) ? (st.st_mode & 0777) : 0666);
    if (out < 0) {
        SetLastError(errno == EEXIST ? ERROR_FILE_EXISTS : err_of(errno));
        close(in);
        return FALSE;
    }
    ssize_t r;
    int ok = 1;
    while ((r = read(in, buf, sizeof buf)) > 0) {
        if (write(out, buf, (size_t)r) != r) {
            ok = 0;
            break;
        }
    }
    if (r < 0) ok = 0;
    close(in);
    if (close(out)) ok = 0;
    return ok;
}

BOOL SetFileAttributesA(LPCSTR path, DWORD attrs) {
    char b[PATH_MAX];
    struct stat st;
    if (stat(upath(path, b), &st)) {
        SetLastError(err_of(errno));
        return FALSE;
    }
    mode_t m = (attrs & FILE_ATTRIBUTE_READONLY) ? (st.st_mode & ~(mode_t)0222) : (st.st_mode | S_IWUSR);
    return chmod(b, m & 07777) == 0;
}

BOOL GetDiskFreeSpaceExA(LPCSTR path, ULARGE_INTEGER *avail, ULARGE_INTEGER *total, ULARGE_INTEGER *free_) {
    char b[PATH_MAX];
    struct statvfs v;
    if (ps5_statvfs(upath(path ? path : ".", b), &v)) {
        return FALSE;
    }
    if (avail) avail->QuadPart = (ULONGLONG)v.f_bavail * v.f_frsize;
    if (total) total->QuadPart = (ULONGLONG)v.f_blocks * v.f_frsize;
    if (free_) free_->QuadPart = (ULONGLONG)v.f_bfree * v.f_frsize;
    return TRUE;
}

HANDLE CreateFileMappingA(HANDLE file, SECURITY_ATTRIBUTES *sa, DWORD prot, DWORD hi, DWORD lo, LPCSTR name) {
    (void)sa;
    (void)name;
    LARGE_INTEGER s;
    if (!IS_FH(file) || !GetFileSizeEx(file, &s)) {
        return NULL;
    }
    Obj *o = obj_new(H_MAP);
    if (!o) {
        return NULL;
    }
    o->fd = dup(FH_FD(file));
    o->size = (hi || lo) ? (((uint64_t)hi << 32) | lo) : (uint64_t)s.QuadPart;
    o->map_write = (prot & 0xffu) == PAGE_READWRITE;
    return o;
}

static struct { const void *p; size_t n; } g_views[256];
static pthread_mutex_t g_views_m = PTHREAD_MUTEX_INITIALIZER;

void *MapViewOfFile(HANDLE map, DWORD access, DWORD off_hi, DWORD off_lo, SIZE_T n) {
    Obj *o = (Obj *)map;
    uint64_t off = ((uint64_t)off_hi << 32) | off_lo;
    if (!o || o->kind != H_MAP || off > o->size) {
        return NULL;
    }
    if (!n) {
        n = (SIZE_T)(o->size - off);
    }
    int prot = PROT_READ | ((access & FILE_MAP_WRITE) && o->map_write ? PROT_WRITE : 0);
    void *p = mmap(NULL, n, prot, MAP_SHARED, o->fd, (off_t)off);
    if (p == MAP_FAILED) {
        p = mmap(NULL, n, prot, MAP_PRIVATE, o->fd, (off_t)off);
    }
    if (p == MAP_FAILED) {
        return NULL;
    }
    pthread_mutex_lock(&g_views_m);
    for (int i = 0; i < 256; i++) {
        if (!g_views[i].p) {
            g_views[i].p = p;
            g_views[i].n = n;
            break;
        }
    }
    pthread_mutex_unlock(&g_views_m);
    return p;
}

BOOL UnmapViewOfFile(const void *p) {
    size_t n = 0;
    pthread_mutex_lock(&g_views_m);
    for (int i = 0; i < 256; i++) {
        if (g_views[i].p == p) {
            n = g_views[i].n;
            g_views[i].p = NULL;
            break;
        }
    }
    pthread_mutex_unlock(&g_views_m);
    return n && munmap((void *)p, n) == 0;
}

HANDLE CreateMutexA(SECURITY_ATTRIBUTES *sa, BOOL owned, LPCSTR name) {
    (void)sa;
    Obj *o = NULL;
    if (name && *name) {
        pthread_mutex_lock(&g_named_mutex_m);
        for (size_t i = 0; i < sizeof(g_named_mutexes) / sizeof(g_named_mutexes[0]); ++i) {
            Obj *cand = g_named_mutexes[i];
            if (cand && strcmp(cand->mutex_name, name) == 0) {
                int refs = atomic_load_explicit(&cand->refs, memory_order_acquire);
                while (refs > 0) {
                    if (atomic_compare_exchange_weak(&cand->refs, &refs, refs + 1)) {
                        o = cand;
                        break;
                    }
                }
                if (o) {
                    break;
                }
            }
        }
        if (!o) {
            o = obj_new(H_MUTEX);
            if (o) {
                snprintf(o->mutex_name, sizeof(o->mutex_name), "%s", name);
                for (size_t i = 0; i < sizeof(g_named_mutexes) / sizeof(g_named_mutexes[0]); ++i) {
                    if (!g_named_mutexes[i]) {
                        g_named_mutexes[i] = o;
                        break;
                    }
                }
            }
        }
        pthread_mutex_unlock(&g_named_mutex_m);
    } else {
        o = obj_new(H_MUTEX);
    }
    if (!o) {
        return NULL;
    }
    if (owned) {
        wait_special(o, INFINITE);
    }
    return o;
}

BOOL ReleaseMutex(HANDLE h) {
    Obj *o = (Obj *)h;
    if (!o || o->kind != H_MUTEX) {
        return FALSE;
    }
    pthread_mutex_lock(&o->m);
    if (!o->owned || o->owner != GetCurrentThreadId()) {
        pthread_mutex_unlock(&o->m);
        return FALSE;
    }
    if (--o->owned == 0) {
        o->owner = 0;
        pthread_cond_broadcast(&o->c);
    }
    pthread_mutex_unlock(&o->m);
    return TRUE;
}

HANDLE OpenProcess(DWORD access, BOOL inherit, DWORD pid) {
    (void)access;
    (void)inherit;
    if (pid != (DWORD)getpid()) {
        SetLastError(87);
        return NULL;
    }
    Obj *o = obj_new(H_PROC);
    if (o) {
        o->pid = (pid_t)pid;
    }
    return o;
}

static DWORD wait_special(Obj *o, DWORD ms) {
    int64_t until = ms == INFINITE ? INT64_MAX : monotonic_clock_ns() + (int64_t)ms * 1000000LL;
    if (o->kind == H_PROC) {
        for (;;) {
            if (o->pid != getpid()) {
                return WAIT_OBJECT_0;
            }
            if (monotonic_clock_ns() >= until) {
                return WAIT_TIMEOUT;
            }
            Sleep(10);
        }
    }
    DWORD me = GetCurrentThreadId();
    pthread_mutex_lock(&o->m);
    for (;;) {
        if (o->owned && o->owner == me) {
            o->owned++;
            pthread_mutex_unlock(&o->m);
            return WAIT_OBJECT_0;
        }
        if (!o->owned) {
            o->owned = 1;
            o->owner = me;
            pthread_mutex_unlock(&o->m);
            return WAIT_OBJECT_0;
        }
        if (monotonic_clock_ns() >= until) {
            pthread_mutex_unlock(&o->m);
            return WAIT_TIMEOUT;
        }
        if (until == INT64_MAX) {
            pthread_cond_wait(&o->c, &o->m);
        } else {
            struct timespec t = monotonic_ts_of_ns(until);
            pthread_cond_timedwait(&o->c, &o->m, &t);
        }
    }
}

/* ---- CryptoAPI subset (wincrypt.h): random bytes, SHA-1 (RFC 3174) and MD5 (RFC 1321) ---- */
typedef struct {
    ALG_ID alg;
    uint64_t len;
    uint8_t buf[64];
    size_t n;
    uint32_t h[5];
    int done;
    uint8_t out[20];
} Hash;

static uint32_t rol32(uint32_t x, int s) {
    return (x << s) | (x >> (32 - s));
}

static void sha1_block(uint32_t *h, const uint8_t *p) {
    uint32_t w[80], a = h[0], b = h[1], c = h[2], d = h[3], e = h[4];
    for (int i = 0; i < 16; i++) {
        w[i] = ((uint32_t)p[4 * i] << 24) | ((uint32_t)p[4 * i + 1] << 16) |
               ((uint32_t)p[4 * i + 2] << 8) | p[4 * i + 3];
    }
    for (int i = 16; i < 80; i++) {
        w[i] = rol32(w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16], 1);
    }
    for (int i = 0; i < 80; i++) {
        uint32_t f, k;
        if (i < 20) { f = (b & c) | (~b & d); k = 0x5A827999u; }
        else if (i < 40) { f = b ^ c ^ d; k = 0x6ED9EBA1u; }
        else if (i < 60) { f = (b & c) | (b & d) | (c & d); k = 0x8F1BBCDCu; }
        else { f = b ^ c ^ d; k = 0xCA62C1D6u; }
        uint32_t t = rol32(a, 5) + f + e + k + w[i];
        e = d;
        d = c;
        c = rol32(b, 30);
        b = a;
        a = t;
    }
    h[0] += a;
    h[1] += b;
    h[2] += c;
    h[3] += d;
    h[4] += e;
}

static void md5_block(uint32_t *h, const uint8_t *p) {
    static const uint32_t K[64] = {
        0xd76aa478u, 0xe8c7b756u, 0x242070dbu, 0xc1bdceeeu,
        0xf57c0fafu, 0x4787c62au, 0xa8304613u, 0xfd469501u,
        0x698098d8u, 0x8b44f7afu, 0xffff5bb1u, 0x895cd7beu,
        0x6b901122u, 0xfd987193u, 0xa679438eu, 0x49b40821u,
        0xf61e2562u, 0xc040b340u, 0x265e5a51u, 0xe9b6c7aau,
        0xd62f105du, 0x02441453u, 0xd8a1e681u, 0xe7d3fbc8u,
        0x21e1cde6u, 0xc33707d6u, 0xf4d50d87u, 0x455a14edu,
        0xa9e3e905u, 0xfcefa3f8u, 0x676f02d9u, 0x8d2a4c8au,
        0xfffa3942u, 0x8771f681u, 0x6d9d6122u, 0xfde5380cu,
        0xa4beea44u, 0x4bdecfa9u, 0xf6bb4b60u, 0xbebfbc70u,
        0x289b7ec6u, 0xeaa127fau, 0xd4ef3085u, 0x04881d05u,
        0xd9d4d039u, 0xe6db99e5u, 0x1fa27cf8u, 0xc4ac5665u,
        0xf4292244u, 0x432aff97u, 0xab9423a7u, 0xfc93a039u,
        0x655b59c3u, 0x8f0ccc92u, 0xffeff47du, 0x85845dd1u,
        0x6fa87e4fu, 0xfe2ce6e0u, 0xa3014314u, 0x4e0811a1u,
        0xf7537e82u, 0xbd3af235u, 0x2ad7d2bbu, 0xeb86d391u
    };
    static const int S[4][4] = {
        {7, 12, 17, 22},
        {5, 9, 14, 20},
        {4, 11, 16, 23},
        {6, 10, 15, 21}
    };
    uint32_t m[16], a = h[0], b = h[1], c = h[2], d = h[3];
    for (int i = 0; i < 16; i++) {
        m[i] = (uint32_t)p[4 * i] | ((uint32_t)p[4 * i + 1] << 8) |
               ((uint32_t)p[4 * i + 2] << 16) | ((uint32_t)p[4 * i + 3] << 24);
    }
    for (int i = 0; i < 64; i++) {
        uint32_t f;
        int g;
        if (i < 16) { f = (b & c) | (~b & d); g = i; }
        else if (i < 32) { f = (d & b) | (~d & c); g = (5 * i + 1) % 16; }
        else if (i < 48) { f = b ^ c ^ d; g = (3 * i + 5) % 16; }
        else { f = c ^ (b | ~d); g = (7 * i) % 16; }
        f += a + K[i] + m[g];
        a = d;
        d = c;
        c = b;
        b += rol32(f, S[i / 16][i % 4]);
    }
    h[0] += a;
    h[1] += b;
    h[2] += c;
    h[3] += d;
}

static void hash_block(Hash *x, const uint8_t *p) {
    if (x->alg == CALG_SHA1) sha1_block(x->h, p);
    else md5_block(x->h, p);
}

BOOL CryptAcquireContextA(HCRYPTPROV *prov, LPCSTR container, LPCSTR provider, DWORD type, DWORD flags) {
    (void)container;
    (void)provider;
    (void)type;
    (void)flags;
    *prov = 1;
    return TRUE;
}

BOOL CryptReleaseContext(HCRYPTPROV prov, DWORD flags) {
    (void)prov;
    (void)flags;
    return TRUE;
}

BOOL CryptGenRandom(HCRYPTPROV prov, DWORD n, BYTE *out) {
    (void)prov;
    return SystemFunction036(out, n);
}

BOOL CryptCreateHash(HCRYPTPROV prov, ALG_ID alg, HCRYPTKEY key, DWORD flags, HCRYPTHASH *out) {
    (void)prov;
    (void)key;
    (void)flags;
    if (alg != CALG_SHA1 && alg != CALG_MD5) {
        SetLastError(0x80090008u);
        return FALSE;
    }
    Hash *x = (Hash *)calloc(1, sizeof *x);
    if (!x) {
        return FALSE;
    }
    x->alg = alg;
    x->h[0] = 0x67452301u;
    x->h[1] = 0xEFCDAB89u;
    x->h[2] = 0x98BADCFEu;
    x->h[3] = 0x10325476u;
    x->h[4] = 0xC3D2E1F0u;
    *out = (HCRYPTHASH)x;
    return TRUE;
}

BOOL CryptHashData(HCRYPTHASH hh, const BYTE *data, DWORD n, DWORD flags) {
    (void)flags;
    Hash *x = (Hash *)hh;
    if (!x || x->done) {
        return FALSE;
    }
    x->len += n;
    while (n) {
        size_t k = 64u - x->n < n ? 64u - x->n : n;
        memcpy(x->buf + x->n, data, k);
        x->n += k;
        data += k;
        n -= (DWORD)k;
        if (x->n == 64u) {
            hash_block(x, x->buf);
            x->n = 0;
        }
    }
    return TRUE;
}

BOOL CryptGetHashParam(HCRYPTHASH hh, DWORD param, BYTE *out, DWORD *n, DWORD flags) {
    (void)flags;
    Hash *x = (Hash *)hh;
    DWORD size = x->alg == CALG_SHA1 ? 20u : 16u;
    if (param == HP_HASHSIZE) {
        if (*n < 4u) return FALSE;
        memcpy(out, &size, 4);
        *n = 4u;
        return TRUE;
    }
    if (param != HP_HASHVAL) {
        return FALSE;
    }
    if (!out) {
        *n = size;
        return TRUE;
    }
    if (*n < size) {
        *n = size;
        SetLastError(234);
        return FALSE;
    }
    if (!x->done) {
        uint64_t bits = x->len * 8ULL;
        x->buf[x->n++] = 0x80u;
        if (x->n > 56u) {
            memset(x->buf + x->n, 0, 64u - x->n);
            hash_block(x, x->buf);
            x->n = 0;
        }
        memset(x->buf + x->n, 0, 56u - x->n);
        for (int i = 0; i < 8; i++) {
            x->buf[56 + i] = (uint8_t)(x->alg == CALG_SHA1 ? (bits >> (56 - 8 * i)) : (bits >> (8 * i)));
        }
        hash_block(x, x->buf);
        for (int i = 0; i < (int)size / 4; i++) {
            for (int k = 0; k < 4; k++) {
                x->out[4 * i + k] = (uint8_t)(x->alg == CALG_SHA1 ? (x->h[i] >> (24 - 8 * k)) : (x->h[i] >> (8 * k)));
            }
        }
        x->done = 1;
    }
    memcpy(out, x->out, size);
    *n = size;
    return TRUE;
}

BOOL CryptDestroyHash(HCRYPTHASH hh) {
    free((Hash *)hh);
    return TRUE;
}

/* ---- user language / locale ---- */
static int user_locale(char *out, size_t n) {
    const char *v = getenv("LANGUAGE");
    char b[64];
    if (!v || !*v) v = getenv("LC_ALL");
    if (!v || !*v) v = getenv("LC_MESSAGES");
    if (!v || !*v) v = getenv("LANG");
    if (!v || !*v || !strcmp(v, "C") || !strcmp(v, "POSIX") || !strncmp(v, "C.", 2)) {
        return 0;
    }
    snprintf(b, sizeof b, "%s", v);
    b[strcspn(b, ":.@")] = '\0';
    for (char *c = b; *c; c++) {
        if (*c == '_') *c = '-';
    }
    snprintf(out, n, "%s", b);
    return out[0] != '\0';
}

BOOL GetUserPreferredUILanguages(DWORD flags, ULONG *count, WCHAR *list, ULONG *size) {
    (void)flags;
    char name[64];
    if (!user_locale(name, sizeof name)) {
        *count = 0;
        return FALSE;
    }
    ULONG need = (ULONG)strlen(name) + 2u;
    if (!list || *size < need) {
        *size = need;
        *count = 1;
        return list == NULL;
    }
    MultiByteToWideChar(CP_UTF8, 0, name, -1, list, (int)*size);
    list[need - 1] = 0;
    *count = 1;
    *size = need;
    return TRUE;
}

int GetUserDefaultLocaleName(WCHAR *out, int n) {
    char name[64];
    if (!user_locale(name, sizeof name)) {
        snprintf(name, sizeof name, "en-US");
    }
    return MultiByteToWideChar(CP_UTF8, 0, name, -1, out, n);
}

/* ---- semaphores & system info ---- */
HANDLE CreateSemaphoreA(SECURITY_ATTRIBUTES *sa, LONG initial, LONG max, LPCSTR name) {
    (void)sa;
    (void)name;
    if (max <= 0 || initial < 0 || initial > max) {
        SetLastError(87);
        return NULL;
    }
    Obj *o = obj_new(H_SEM);
    if (!o) {
        return NULL;
    }
    o->owned = initial;
    o->size = (uint64_t)max;
    return o;
}

BOOL ReleaseSemaphore(HANDLE h, LONG n, LONG *previous) {
    Obj *o = (Obj *)h;
    if (!o || o->kind != H_SEM || n <= 0) {
        return FALSE;
    }
    pthread_mutex_lock(&o->m);
    if ((uint64_t)o->owned + (uint64_t)n > o->size) {
        pthread_mutex_unlock(&o->m);
        SetLastError(298);
        return FALSE;
    }
    if (previous) {
        *previous = o->owned;
    }
    o->owned += n;
    pthread_cond_broadcast(&o->c);
    pthread_mutex_unlock(&o->m);
    return TRUE;
}

int GetThreadPriority(HANDLE h) {
    (void)h;
    return THREAD_PRIORITY_NORMAL;
}

void GetSystemInfo(SYSTEM_INFO *si) {
    memset(si, 0, sizeof *si);
    si->wProcessorArchitecture = 9; /* PROCESSOR_ARCHITECTURE_AMD64 */
    si->dwPageSize = (DWORD)VM_PG_16K;
    si->dwAllocationGranularity = (DWORD)VM_UNIT_64K;
    long n = ps5_sysconf(_SC_NPROCESSORS_ONLN);
    si->dwNumberOfProcessors = n > 0 ? (DWORD)n : 13u;
    si->dwActiveProcessorMask = si->dwNumberOfProcessors >= 64
        ? ~(DWORD_PTR)0
        : (((DWORD_PTR)1 << si->dwNumberOfProcessors) - 1u);
    si->lpMinimumApplicationAddress = (void *)(uintptr_t)0x10000ULL;
    si->lpMaximumApplicationAddress = (void *)(uintptr_t)(PORT_PS5_GUEST_VA_LIMIT - 1ULL);
}

/* ---- watchdog thread-inspection helpers (nvn_vk_wd.c) ---- */
int lx_thread_stack(DWORD tid, uint64_t *pcs, int max) {
    (void)tid;
    (void)pcs;
    (void)max;
    return -1;
}

int lx_thread_read(LxThread *t) {
    (void)t;
    return 0;
}

int lx_threads(LxThread *t, int max) {
    (void)t;
    (void)max;
    return 0;
}

const char *lx_exe_symbol(uint64_t pc, uint64_t *off) {
    (void)pc;
    (void)off;
    return NULL;
}
