/*
 * ps5-switch-recomp-template — PS5 VK_KHR_display direct HDMI window-system backend & probe.
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "port_plat_ps5.h"
#include "port_radv_fixes.h"

int port_display_probe_init(void) {
    const PortRadvConfig cfg = port_radv_default_config();
    if (cfg.gpl != 0 || cfg.replay_threads != 0) {
        return 0;
    }
    if (cfg.astc_bc == 0 || cfg.astc_bc1 == 0 || cfg.vk_subgroup_pin == 0) {
        return 0;
    }
    if (cfg.wave_size != PORT_RADV_WAVE_SIZE || cfg.feedback_mode == NULL || cfg.cache_dir == NULL) {
        return 0;
    }
    return 1;
}

#if __has_include("gfx_wsys.h")

#ifndef VK_NO_PROTOTYPES
#define VK_NO_PROTOTYPES
#endif

#if __has_include("vk_mem_alloc.h")
#include "gfx_wsys.h"
#else
#include <vulkan/vulkan.h>
int wsys_open(void);
VkSurfaceKHR wsys_surface(VkInstance inst);
void wsys_client_size(int *w, int *h);
int wsys_minimized(void);
void wsys_resize(int w, int h);
void wsys_probe_focus(int in);
void wsys_probe_escape(void);
int wsys_probe_click(int where);
void gfx_window_mark_dirty(void);
void gfx_window_focus_changed(int in);
void gfx_window_closed(void);
void gfx_window_set_refresh(double hz);
void gfx_cfg_window_size(int *w, int *h);
#endif

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

/*
 * Mark runtime & ICD callbacks weak so libportrt_headless_ps5.a links cleanly
 * when gfx_window.c and libvulkan_radeon.ps5.a are not present, while full
 * Phase 2/3 Vulkan builds resolve the strong runtime/ICD definitions.
 */
#pragma weak gfx_window_mark_dirty
#pragma weak gfx_window_focus_changed
#pragma weak gfx_window_closed
#pragma weak gfx_window_set_refresh
#pragma weak gfx_cfg_window_size

extern PFN_vkVoidFunction vk_icdGetInstanceProcAddr(VkInstance instance, const char *pName)
    __attribute__((weak));
extern void rt_log(const char *fmt, ...) __attribute__((weak, format(printf, 1, 2)));
extern const char *cfg_get(const char *name) __attribute__((weak));
extern int port_watchdog_start(void) __attribute__((weak));

static int g_width = 2560;
static int g_height = 1440;
static int g_mode_w = 0;
static int g_mode_h = 0;
static double g_refresh_hz = 60.0;
static int g_opened = 0;

static const char *ps5_cfg_lookup(const char *name) {
    if (cfg_get != NULL) {
        return cfg_get(name);
    }
    return getenv(name);
}

static int parse_res_string(const char *val, int *out_w, int *out_h) {
    int pw = 0;
    int ph = 0;
    if (val == NULL || *val == '\0') {
        return 0;
    }
    if (sscanf(val, "%dx%d", &pw, &ph) == 2 && pw >= 640 && ph >= 360 && pw <= 7680 && ph <= 4320) {
        *out_w = pw;
        *out_h = ph;
        return 1;
    }
    if (strstr(val, "2160") != NULL || strstr(val, "4k") != NULL || strstr(val, "4K") != NULL) {
        *out_w = 3840;
        *out_h = 2160;
        return 1;
    }
    if (strstr(val, "1440") != NULL) {
        *out_w = 2560;
        *out_h = 1440;
        return 1;
    }
    if (strstr(val, "1080") != NULL) {
        *out_w = 1920;
        *out_h = 1080;
        return 1;
    }
    return 0;
}

static void want_display_size(int *out_w, int *out_h) {
    int w = 2560;
    int h = 1440;

    if (gfx_cfg_window_size != NULL) {
        gfx_cfg_window_size(&w, &h);
    } else {
        const char *ws = ps5_cfg_lookup(PORT_ENV_PREFIX "_WINDOW_SIZE");
        (void)parse_res_string(ws, &w, &h);
    }

    const char *ps5_res = ps5_cfg_lookup(PORT_ENV_PREFIX "_PS5_RES");
    (void)parse_res_string(ps5_res, &w, &h);

    const char *disp_h = ps5_cfg_lookup(PORT_ENV_PREFIX "_DISPLAY_HEIGHT");
    if (disp_h != NULL && *disp_h != '\0') {
        int hv = atoi(disp_h);
        if (hv >= 2160) {
            w = 3840;
            h = 2160;
        } else if (hv >= 1440) {
            w = 2560;
            h = 1440;
        } else if (hv >= 1080) {
            w = 1920;
            h = 1080;
        }
    }

    *out_w = w;
    *out_h = h;
}

static int want_refresh_120hz(void) {
    const char *hz = ps5_cfg_lookup(PORT_ENV_PREFIX "_PS5_HZ");
    if (hz != NULL && *hz != '\0') {
        int v = atoi(hz);
        if (v >= 100) {
            return 1;
        }
        if (v > 0) {
            return 0;
        }
    }
    const char *lim = ps5_cfg_lookup(PORT_ENV_PREFIX "_FPS_LIMIT");
    if (lim != NULL && *lim != '\0' && atoi(lim) > 60) {
        return 1;
    }
    /* When Frame Generation (2x) is enabled without an explicit 30 FPS lock, prefer 119.88 Hz
     * HDMI so both interpolated + real FIFO flips fit comfortably inside an 8.34 ms vblank cadence
     * (falling back cleanly to 59.94 Hz if the display only exposes 60 Hz modes). */
    const char *fg = ps5_cfg_lookup(PORT_ENV_PREFIX "_FRAME_GEN");
    if (fg != NULL && *fg != '\0' && strcasecmp(fg, "off") != 0 &&
        !(lim != NULL && *lim != '\0' && atoi(lim) > 0 && atoi(lim) <= 30)) {
        return 1;
    }
    return 0;
}

static uint32_t mhz_abs_diff(uint32_t a, uint32_t b) {
    return (a >= b) ? (a - b) : (b - a);
}

static int is_rate_in_target_band(uint32_t refresh_mhz, int want_120) {
    if (want_120) {
        /* Covers 119.88 Hz (119880 mHz) and 120.00 Hz (120000 mHz). */
        return refresh_mhz >= 100000u && refresh_mhz <= 130000u;
    }
    /* Covers 59.94 Hz (59940 mHz) and 60.00 Hz (60000 mHz). */
    return refresh_mhz >= 55000u && refresh_mhz <= 65000u;
}

static int pick_mode_for(
    const VkDisplayModePropertiesKHR *modes,
    uint32_t mode_count,
    int match_w,
    int match_h,
    int want_120
) {
    const uint32_t target_mhz = want_120 ? 120000u : 60000u;
    int best = -1;

    for (uint32_t i = 0; i < mode_count; ++i) {
        const VkDisplayModeParametersKHR *p = &modes[i].parameters;
        if (match_w > 0 &&
            ((int)p->visibleRegion.width != match_w || (int)p->visibleRegion.height != match_h)) {
            continue;
        }
        if (best < 0) {
            best = (int)i;
            continue;
        }

        const VkDisplayModeParametersKHR *bp = &modes[best].parameters;
        const uint64_t area = (uint64_t)p->visibleRegion.width * p->visibleRegion.height;
        const uint64_t b_area = (uint64_t)bp->visibleRegion.width * bp->visibleRegion.height;

        if (match_w == 0 && area != b_area) {
            if (area > b_area) {
                best = (int)i;
            }
            continue;
        }

        const int in_band = is_rate_in_target_band(p->refreshRate, want_120);
        const int b_in_band = is_rate_in_target_band(bp->refreshRate, want_120);
        if (in_band != b_in_band) {
            if (in_band) {
                best = (int)i;
            }
            continue;
        }

        if (in_band) {
            if (mhz_abs_diff(p->refreshRate, target_mhz) <
                mhz_abs_diff(bp->refreshRate, target_mhz)) {
                best = (int)i;
            }
        } else if (p->refreshRate > bp->refreshRate) {
            best = (int)i;
        }
    }

    return best;
}

static void pick_display_plane(
    VkInstance inst,
    VkPhysicalDevice gpu,
    VkDisplayKHR target_display,
    uint32_t *out_plane_index,
    uint32_t *out_stack_index
) {
    *out_plane_index = 0u;
    *out_stack_index = 0u;

    if (vk_icdGetInstanceProcAddr == NULL) {
        return;
    }

    PFN_vkGetPhysicalDeviceDisplayPlanePropertiesKHR get_planes =
        (PFN_vkGetPhysicalDeviceDisplayPlanePropertiesKHR)vk_icdGetInstanceProcAddr(
            inst, "vkGetPhysicalDeviceDisplayPlanePropertiesKHR");
    PFN_vkGetDisplayPlaneSupportedDisplaysKHR get_supported =
        (PFN_vkGetDisplayPlaneSupportedDisplaysKHR)vk_icdGetInstanceProcAddr(
            inst, "vkGetDisplayPlaneSupportedDisplaysKHR");
    if (get_planes == NULL || get_supported == NULL) {
        return;
    }

    uint32_t plane_count = 0;
    if (get_planes(gpu, &plane_count, NULL) != VK_SUCCESS || plane_count == 0) {
        return;
    }

    VkDisplayPlanePropertiesKHR *planes =
        (VkDisplayPlanePropertiesKHR *)calloc(plane_count, sizeof(*planes));
    if (planes == NULL) {
        return;
    }

    if (get_planes(gpu, &plane_count, planes) != VK_SUCCESS || plane_count == 0) {
        free(planes);
        return;
    }

    int found_bound = 0;
    int found_unbound = 0;
    int found_any = 0;
    for (uint32_t pi = 0; pi < plane_count; ++pi) {
        uint32_t sup_count = 0;
        if (get_supported(gpu, pi, &sup_count, NULL) != VK_SUCCESS || sup_count == 0) {
            continue;
        }
        VkDisplayKHR *sup = (VkDisplayKHR *)calloc(sup_count, sizeof(*sup));
        if (sup == NULL) {
            continue;
        }
        int supports_target = 0;
        if (get_supported(gpu, pi, &sup_count, sup) == VK_SUCCESS) {
            for (uint32_t di = 0; di < sup_count; ++di) {
                if (sup[di] == target_display) {
                    supports_target = 1;
                    break;
                }
            }
        }
        free(sup);

        if (!supports_target) {
            continue;
        }
        if (planes[pi].currentDisplay == target_display) {
            *out_plane_index = pi;
            *out_stack_index = planes[pi].currentStackIndex;
            found_bound = 1;
            break;
        }
        if (!found_any || (!found_unbound && planes[pi].currentDisplay == VK_NULL_HANDLE)) {
            *out_plane_index = pi;
            *out_stack_index = planes[pi].currentStackIndex;
            found_any = 1;
            if (planes[pi].currentDisplay == VK_NULL_HANDLE) {
                found_unbound = 1;
            }
        }
    }

    if (!found_bound && !found_any && rt_log != NULL) {
        rt_log("ps5_wsys: no plane explicitly listed target display; defaulting to plane 0");
    }

    free(planes);
}

int wsys_open(void) {
    if (g_opened) {
        return 1;
    }
    want_display_size(&g_width, &g_height);
    g_opened = 1;
    if (port_watchdog_start != NULL) {
        (void)port_watchdog_start();
    }
    if (rt_log != NULL) {
        rt_log("ps5_wsys: wsys_open OK (%dx%d)", g_width, g_height);
    }
    return 1;
}

VkSurfaceKHR wsys_surface(VkInstance inst) {
    if (inst == VK_NULL_HANDLE || vk_icdGetInstanceProcAddr == NULL) {
        return VK_NULL_HANDLE;
    }

    PFN_vkEnumeratePhysicalDevices enum_gpus =
        (PFN_vkEnumeratePhysicalDevices)vk_icdGetInstanceProcAddr(
            inst, "vkEnumeratePhysicalDevices");
    PFN_vkGetPhysicalDeviceDisplayPropertiesKHR get_displays =
        (PFN_vkGetPhysicalDeviceDisplayPropertiesKHR)vk_icdGetInstanceProcAddr(
            inst, "vkGetPhysicalDeviceDisplayPropertiesKHR");
    PFN_vkGetDisplayModePropertiesKHR get_modes =
        (PFN_vkGetDisplayModePropertiesKHR)vk_icdGetInstanceProcAddr(
            inst, "vkGetDisplayModePropertiesKHR");
    PFN_vkCreateDisplayPlaneSurfaceKHR create_surf =
        (PFN_vkCreateDisplayPlaneSurfaceKHR)vk_icdGetInstanceProcAddr(
            inst, "vkCreateDisplayPlaneSurfaceKHR");

    if (enum_gpus == NULL || get_displays == NULL || get_modes == NULL || create_surf == NULL) {
        port_ps5_klog("[" PORT_DATA_SLUG "] wsys_surface: missing VK_KHR_display entry points\n");
        return VK_NULL_HANDLE;
    }

    uint32_t gpu_count = 0;
    VkResult vr = enum_gpus(inst, &gpu_count, NULL);
    if (vr < 0 || gpu_count == 0) {
        if (rt_log != NULL) {
            rt_log("ps5_wsys: vkEnumeratePhysicalDevices count failed (%d, count=%u)", (int)vr, gpu_count);
        }
        return VK_NULL_HANDLE;
    }
    VkPhysicalDevice *gpus = (VkPhysicalDevice *)calloc(gpu_count, sizeof(*gpus));
    if (gpus == NULL) {
        return VK_NULL_HANDLE;
    }
    vr = enum_gpus(inst, &gpu_count, gpus);
    VkPhysicalDevice gpu = (vr >= 0 && gpu_count > 0) ? gpus[0] : VK_NULL_HANDLE;
    free(gpus);
    if (gpu == VK_NULL_HANDLE) {
        if (rt_log != NULL) {
            rt_log("ps5_wsys: vkEnumeratePhysicalDevices failed (%d)", (int)vr);
        }
        return VK_NULL_HANDLE;
    }

    uint32_t disp_count = 0;
    vr = get_displays(gpu, &disp_count, NULL);
    if (vr < 0 || disp_count == 0) {
        if (rt_log != NULL) {
            rt_log("ps5_wsys: vkGetPhysicalDeviceDisplayPropertiesKHR count failed (%d, count=%u)", (int)vr, disp_count);
        }
        return VK_NULL_HANDLE;
    }
    VkDisplayPropertiesKHR *displays =
        (VkDisplayPropertiesKHR *)calloc(disp_count, sizeof(*displays));
    if (displays == NULL) {
        return VK_NULL_HANDLE;
    }
    vr = get_displays(gpu, &disp_count, displays);
    if (vr < 0 || disp_count == 0) {
        free(displays);
        return VK_NULL_HANDLE;
    }
    VkDisplayKHR target_display = displays[0].display;
    free(displays);

    uint32_t mode_count = 0;
    vr = get_modes(gpu, target_display, &mode_count, NULL);
    if (vr < 0 || mode_count == 0) {
        if (rt_log != NULL) {
            rt_log("ps5_wsys: vkGetDisplayModePropertiesKHR count failed (%d, count=%u)", (int)vr, mode_count);
        }
        return VK_NULL_HANDLE;
    }
    VkDisplayModePropertiesKHR *modes =
        (VkDisplayModePropertiesKHR *)calloc(mode_count, sizeof(*modes));
    if (modes == NULL) {
        return VK_NULL_HANDLE;
    }
    vr = get_modes(gpu, target_display, &mode_count, modes);
    if (vr < 0 || mode_count == 0) {
        free(modes);
        return VK_NULL_HANDLE;
    }

    int want_w = 1920;
    int want_h = 1080;
    want_display_size(&want_w, &want_h);
    const int want_120 = want_refresh_120hz();

    if (rt_log != NULL) {
        for (uint32_t i = 0; i < mode_count; ++i) {
            const VkDisplayModeParametersKHR *p = &modes[i].parameters;
            rt_log(
                "ps5_wsys: mode[%u] %ux%u @ %u mHz",
                i,
                p->visibleRegion.width,
                p->visibleRegion.height,
                p->refreshRate
            );
        }
    }

    int pick = pick_mode_for(modes, mode_count, want_w, want_h, want_120);
    if (pick < 0 && (want_w != 1920 || want_h != 1080)) {
        pick = pick_mode_for(modes, mode_count, 1920, 1080, want_120);
    }
    if (pick < 0) {
        pick = pick_mode_for(modes, mode_count, 0, 0, want_120);
    }
    if (pick < 0) {
        pick = 0;
    }

    const VkDisplayModeParametersKHR *mp = &modes[pick].parameters;
    g_mode_w = g_width = (int)mp->visibleRegion.width;
    g_mode_h = g_height = (int)mp->visibleRegion.height;
    g_refresh_hz = (mp->refreshRate > 0u) ? ((double)mp->refreshRate / 1000.0) : 60.0;
    if (gfx_window_set_refresh != NULL && mp->refreshRate > 0u) {
        gfx_window_set_refresh(g_refresh_hz);
    }

    uint32_t plane_index = 0u;
    uint32_t stack_index = 0u;
    pick_display_plane(inst, gpu, target_display, &plane_index, &stack_index);

    VkDisplaySurfaceCreateInfoKHR ci;
    memset(&ci, 0, sizeof(ci));
    ci.sType = VK_STRUCTURE_TYPE_DISPLAY_SURFACE_CREATE_INFO_KHR;
    ci.displayMode = modes[pick].displayMode;
    ci.planeIndex = plane_index;
    ci.planeStackIndex = stack_index;
    ci.transform = VK_SURFACE_TRANSFORM_IDENTITY_BIT_KHR;
    ci.globalAlpha = 1.0f;
    ci.alphaMode = VK_DISPLAY_PLANE_ALPHA_OPAQUE_BIT_KHR;
    ci.imageExtent = mp->visibleRegion;

    VkSurfaceKHR surface = VK_NULL_HANDLE;
    vr = create_surf(inst, &ci, NULL, &surface);
    free(modes);

    if (vr != VK_SUCCESS) {
        if (rt_log != NULL) {
            rt_log("ps5_wsys: vkCreateDisplayPlaneSurfaceKHR failed (%d)", (int)vr);
        }
        port_ps5_klog("[" PORT_DATA_SLUG "] vkCreateDisplayPlaneSurfaceKHR failed\n");
        return VK_NULL_HANDLE;
    }

    if (rt_log != NULL) {
        rt_log(
            "ps5_wsys: VK_KHR_display surface created (%dx%d @ %.3f Hz, plane %u)",
            g_width,
            g_height,
            g_refresh_hz,
            plane_index
        );
    }
    return surface;
}

void wsys_client_size(int *w, int *h) {
    if (w != NULL) {
        *w = g_width;
    }
    if (h != NULL) {
        *h = g_height;
    }
}

int wsys_minimized(void) {
    return 0;
}

void wsys_resize(int w, int h) {
    if (g_mode_w > 0 && g_mode_h > 0) {
        g_width = g_mode_w;
        g_height = g_mode_h;
        return;
    }
    if (w > 0 && h > 0) {
        g_width = w;
        g_height = h;
    }
}

void wsys_probe_focus(int in) {
    if (gfx_window_focus_changed != NULL) {
        gfx_window_focus_changed(in ? 1 : 0);
    }
}

void wsys_probe_escape(void) {
    /* Direct HDMI mode has no desktop window close / escape focus shortcut. */
}

int wsys_probe_click(int where) {
    (void)where;
    return 0;
}

unsigned gfx_window_dpi(void) {
    return 96u;
}

void gfx_window_apply_settings(void) {
    if (g_mode_w == 0 || g_mode_h == 0) {
        int nw = g_width;
        int nh = g_height;
        want_display_size(&nw, &nh);
        if (nw != g_width || nh != g_height) {
            g_width = nw;
            g_height = nh;
            if (gfx_window_mark_dirty != NULL) {
                gfx_window_mark_dirty();
            }
        }
    }
}

void gfx_window_toggle_fullscreen(void) {
    /* Direct VK_KHR_display output is always fullscreen. */
}

void gfx_window_request_close(void) {
    if (gfx_window_closed != NULL) {
        gfx_window_closed();
    }
}

int gfx_window_monitor_size(int *w, int *h) {
    if (w != NULL) {
        *w = g_width;
    }
    if (h != NULL) {
        *h = g_height;
    }
    return 1;
}

int gfx_window_vk_extensions(const char **out, int max) {
    int n = 0;
    if (out != NULL && n < max) {
        out[n++] = VK_KHR_SURFACE_EXTENSION_NAME;
    }
    if (out != NULL && n < max) {
        out[n++] = VK_KHR_DISPLAY_EXTENSION_NAME;
    }
    return n;
}

int gfx_window_vk_presentable(VkInstance inst, VkPhysicalDevice pd, uint32_t family) {
    (void)inst;
    (void)pd;
    (void)family;
    return 1;
}

#endif /* __has_include("gfx_wsys.h") */
