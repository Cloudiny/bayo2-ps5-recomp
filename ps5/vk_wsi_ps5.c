/*
 * bayo2-ps5-recomp — PS5 VK_KHR_display WSI bridge & 64 MiB ASTC cache cap.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Bridges Bayo2 Vulkan initialization to PS5 RADV's direct HDMI VK_KHR_display
 * surface using vk_icdGetInstanceProcAddr, rounds mHz display rates via
 * (rate_mhz + 500u) / 1000u (59940 -> 60 Hz, 119880 -> 120 Hz), and provides
 * a 64 MiB ASTC/texture decode cache cap helper to preserve 4K FMEM headroom.
 */
#ifndef VK_NO_PROTOTYPES
#define VK_NO_PROTOTYPES
#endif
#include <vulkan/vulkan.h>

#include "port_plat_ps5.h"

#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

extern PFN_vkVoidFunction vk_icdGetInstanceProcAddr(VkInstance instance, const char *pName)
    __attribute__((weak));
extern void port_ps5_klog(const char *msg) __attribute__((weak));
extern int32_t sceSystemServiceHideSplashScreen(void) __attribute__((weak));
extern const char *port_ps5_data_root(void) __attribute__((weak));
extern void wsi_videoout_set_flip_rate(int rate) __attribute__((weak));

enum {
    BAYO2_PS5_DEFAULT_W = 2560u,
    BAYO2_PS5_DEFAULT_H = 1440u,
    BAYO2_PS5_DEFAULT_HZ = 60u,
    /* 64 MiB ASTC/texture decode cache cap to preserve PS5 4K FMEM headroom (1024 MiB total FMEM). */
    BAYO2_PS5_ASTC_CACHE_CAP_BYTES = 64u * 1024u * 1024u
};

static uint32_t g_display_w = BAYO2_PS5_DEFAULT_W;
static uint32_t g_display_h = BAYO2_PS5_DEFAULT_H;
static uint32_t g_display_hz = BAYO2_PS5_DEFAULT_HZ;
static _Atomic size_t g_astc_cache_bytes = 0u;

uint32_t bayo2_ps5_wsi_round_refresh_hz(uint32_t rate_mhz) {
    /* Round mHz so 59940 -> 60 Hz and 119880 -> 120 Hz. */
    return (rate_mhz + 500u) / 1000u;
}

void bayo2_ps5_wsi_get_extent(uint32_t *w, uint32_t *h) {
    if (w != NULL) {
        *w = g_display_w;
    }
    if (h != NULL) {
        *h = g_display_h;
    }
}

uint32_t bayo2_ps5_wsi_get_refresh_hz(void) {
    return g_display_hz;
}

const char *bayo2_ps5_wsi_surface_extension(void) {
    return VK_KHR_DISPLAY_EXTENSION_NAME;
}

void *bayo2_ps5_wsi_get_instance_proc_addr(void) {
    return (void *)(uintptr_t)vk_icdGetInstanceProcAddr;
}

size_t bayo2_ps5_astc_cache_cap_bytes(void) {
    return (size_t)BAYO2_PS5_ASTC_CACHE_CAP_BYTES;
}

size_t bayo2_ps5_astc_cache_used_bytes(void) {
    return atomic_load_explicit(&g_astc_cache_bytes, memory_order_acquire);
}

int bayo2_ps5_astc_cache_try_reserve(size_t bytes) {
    if (bytes == 0u) {
        return 1;
    }
    if (bytes > (size_t)BAYO2_PS5_ASTC_CACHE_CAP_BYTES) {
        return 0;
    }
    size_t cur = atomic_load_explicit(&g_astc_cache_bytes, memory_order_relaxed);
    for (;;) {
        if (bytes > (size_t)BAYO2_PS5_ASTC_CACHE_CAP_BYTES - cur) {
            return 0;
        }
        if (atomic_compare_exchange_weak_explicit(
                &g_astc_cache_bytes,
                &cur,
                cur + bytes,
                memory_order_acq_rel,
                memory_order_relaxed)) {
            return 1;
        }
    }
}

void bayo2_ps5_astc_cache_release(size_t bytes) {
    if (bytes == 0u) {
        return;
    }
    size_t cur = atomic_load_explicit(&g_astc_cache_bytes, memory_order_relaxed);
    for (;;) {
        const size_t next = (cur > bytes) ? (cur - bytes) : 0u;
        if (atomic_compare_exchange_weak_explicit(
                &g_astc_cache_bytes,
                &cur,
                next,
                memory_order_acq_rel,
                memory_order_relaxed)) {
            return;
        }
    }
}

static uint32_t parse_height_str(const char *s) {
    if (s == NULL || *s == '\0') {
        return 0u;
    }
    int pw = 0;
    int ph = 0;
    if (sscanf(s, "%dx%d", &pw, &ph) == 2 && ph >= 720 && ph <= 4320) {
        return (uint32_t)ph;
    }
    if (strstr(s, "2160") != NULL || strstr(s, "4k") != NULL || strstr(s, "4K") != NULL) {
        return 2160u;
    }
    if (strstr(s, "1440") != NULL) {
        return 1440u;
    }
    if (strstr(s, "1080") != NULL) {
        return 1080u;
    }
    return 0u;
}

static void read_ini_display_prefs(uint32_t *out_h, int *out_120) {
    char dyn_path[320];
    const char *paths[3] = {NULL, "/data/bayo2-ps5/bayo2.ini", "/app0/bayo2.ini"};
    if (port_ps5_data_root != NULL) {
        const char *root = port_ps5_data_root();
        if (root != NULL && *root != '\0') {
            snprintf(dyn_path, sizeof(dyn_path), "%s/bayo2.ini", root);
            paths[0] = dyn_path;
        }
    }
    for (int i = 0; i < 3; ++i) {
        if (paths[i] == NULL) {
            continue;
        }
        FILE *f = fopen(paths[i], "r");
        if (f == NULL) {
            continue;
        }
        char line[256];
        uint32_t found_h = 0u;
        int found_120 = -1;
        while (fgets(line, sizeof(line), f) != NULL) {
            char *p = line;
            while (*p == ' ' || *p == '\t') ++p;
            if (*p == '#' || *p == ';' || *p == '\0' || *p == '\n' || *p == '\r') {
                continue;
            }
            char *eq = strchr(p, '=');
            if (eq == NULL) {
                continue;
            }
            *eq = '\0';
            char *k_end = eq;
            while (k_end > p && (k_end[-1] == ' ' || k_end[-1] == '\t')) --k_end;
            *k_end = '\0';
            char *val = eq + 1;
            while (*val == ' ' || *val == '\t') ++val;
            if (strcmp(p, "render_res") == 0 || strcmp(p, "output_res") == 0 || strcmp(p, "res") == 0) {
                uint32_t h = parse_height_str(val);
                if (h != 0u) {
                    found_h = h;
                }
            } else if (strcmp(p, "fps_cap") == 0) {
                if (atoi(val) >= 100) {
                    found_120 = 1;
                } else if (atoi(val) > 0) {
                    found_120 = 0;
                }
            }
        }
        fclose(f);
        if (out_h != NULL && *out_h == 0u && found_h != 0u) {
            *out_h = found_h;
        }
        if (out_120 != NULL && *out_120 < 0 && found_120 >= 0) {
            *out_120 = found_120;
        }
        if ((out_h == NULL || *out_h != 0u) && (out_120 == NULL || *out_120 >= 0)) {
            break;
        }
    }
}

static uint32_t query_want_height(void) {
    const char *res_env = getenv("BAYO2_PS5_RES");
    if (res_env != NULL && *res_env != '\0') {
        uint32_t h = parse_height_str(res_env);
        if (h != 0u) {
            return h;
        }
    }
    const char *h_env = getenv("BAYO2_DISPLAY_HEIGHT");
    if (h_env != NULL && *h_env != '\0') {
        const int hv = atoi(h_env);
        if (hv >= 720 && hv <= 4320) {
            return (uint32_t)hv;
        }
    }
    uint32_t ini_h = 0u;
    read_ini_display_prefs(&ini_h, NULL);
    if (ini_h != 0u) {
        return ini_h;
    }
    return BAYO2_PS5_DEFAULT_H;
}

static int query_want_120hz(void) {
    const char *e120 = getenv("BAYO2_120HZ");
    if (e120 != NULL && e120[0] == '1') {
        return 1;
    }
    const char *ehz = getenv("BAYO2_PS5_HZ");
    if (ehz != NULL && *ehz != '\0' && atoi(ehz) >= 100) {
        return 1;
    }
    int ini_120 = -1;
    read_ini_display_prefs(NULL, &ini_120);
    if (ini_120 >= 0) {
        return ini_120;
    }
    return 0;
}

static const VkDisplayModePropertiesKHR *pick_display_mode(
    const VkDisplayModePropertiesKHR *modes,
    uint32_t mode_count,
    uint32_t want_h,
    int want_120
) {
    const VkDisplayModePropertiesKHR *best = &modes[0];
    int best_score = -1;

    for (uint32_t i = 0u; i < mode_count; ++i) {
        const VkDisplayModePropertiesKHR *m = &modes[i];
        const uint32_t hz = bayo2_ps5_wsi_round_refresh_hz(m->parameters.refreshRate);
        const uint32_t mh = m->parameters.visibleRegion.height;
        int score = 0;

        if (want_h == 2160u) {
            if (mh == 2160u) score += 100;
            else if (mh == 1440u) score += 80;
            else if (mh == 1080u) score += 60;
        } else if (want_h == 1440u) {
            if (mh == 1440u) score += 100;
            else if (mh == 2160u) score += 80;
            else if (mh == 1080u) score += 60;
        } else if (want_h == 1080u) {
            if (mh == 1080u) score += 100;
            else if (mh == 2160u) score += 80;
            else if (mh == 1440u) score += 40;
        } else {
            if (mh == want_h) score += 100;
            else if (mh == 1080u) score += 60;
        }

        if (want_120 && hz >= 119u) {
            score += 50;
        } else if (!want_120 && hz >= 59u && hz <= 61u) {
            score += 50;
        } else if (hz >= 59u) {
            score += 20;
        }

        if (score > best_score) {
            best_score = score;
            best = m;
        }
    }
    return best;
}

static void pick_display_plane(
    PFN_vkGetPhysicalDeviceDisplayPlanePropertiesKHR pfn_get_planes,
    PFN_vkGetDisplayPlaneSupportedDisplaysKHR pfn_get_supported,
    VkPhysicalDevice pd,
    VkDisplayKHR display,
    uint32_t *out_plane_idx,
    uint32_t *out_stack_idx
) {
    *out_plane_idx = 0u;
    *out_stack_idx = 0u;

    uint32_t plane_count = 0u;
    if (pfn_get_planes == NULL || pfn_get_planes(pd, &plane_count, NULL) != VK_SUCCESS ||
        plane_count == 0u) {
        return;
    }

    VkDisplayPlanePropertiesKHR *planes =
        (VkDisplayPlanePropertiesKHR *)calloc(plane_count, sizeof(*planes));
    if (planes == NULL) {
        return;
    }

    if (pfn_get_planes(pd, &plane_count, planes) == VK_SUCCESS) {
        int found_any = 0;
        int found_unbound = 0;
        for (uint32_t i = 0u; i < plane_count; ++i) {
            int supported = 1;
            if (pfn_get_supported != NULL) {
                uint32_t sup_count = 0u;
                supported = 0;
                if (pfn_get_supported(pd, i, &sup_count, NULL) == VK_SUCCESS && sup_count > 0u) {
                    VkDisplayKHR *sup = (VkDisplayKHR *)calloc(sup_count, sizeof(*sup));
                    if (sup != NULL) {
                        if (pfn_get_supported(pd, i, &sup_count, sup) == VK_SUCCESS) {
                            for (uint32_t j = 0u; j < sup_count; ++j) {
                                if (sup[j] == display) {
                                    supported = 1;
                                    break;
                                }
                            }
                        }
                        free(sup);
                    }
                }
            }
            if (!supported) {
                continue;
            }
            if (planes[i].currentDisplay == display) {
                *out_plane_idx = i;
                *out_stack_idx = planes[i].currentStackIndex;
                break;
            }
            if (!found_any || (!found_unbound && planes[i].currentDisplay == VK_NULL_HANDLE)) {
                *out_plane_idx = i;
                *out_stack_idx = planes[i].currentStackIndex;
                found_any = 1;
                if (planes[i].currentDisplay == VK_NULL_HANDLE) {
                    found_unbound = 1;
                }
            }
        }
    }

    free(planes);
}

int bayo2_ps5_wsi_create_surface(
    VkInstance instance,
    VkSurfaceKHR *surface_out,
    PFN_vkGetInstanceProcAddr gipa_override
) {
    if (instance == VK_NULL_HANDLE || surface_out == NULL) {
        return (int)VK_ERROR_INITIALIZATION_FAILED;
    }
    *surface_out = VK_NULL_HANDLE;

    PFN_vkGetInstanceProcAddr gipa =
        (gipa_override != NULL) ? gipa_override : vk_icdGetInstanceProcAddr;
    if (gipa == NULL) {
        return (int)VK_ERROR_EXTENSION_NOT_PRESENT;
    }

    PFN_vkEnumeratePhysicalDevices pfn_enum_pd =
        (PFN_vkEnumeratePhysicalDevices)gipa(instance, "vkEnumeratePhysicalDevices");
    PFN_vkGetPhysicalDeviceDisplayPropertiesKHR pfn_get_displays =
        (PFN_vkGetPhysicalDeviceDisplayPropertiesKHR)gipa(
            instance, "vkGetPhysicalDeviceDisplayPropertiesKHR");
    PFN_vkGetDisplayModePropertiesKHR pfn_get_modes =
        (PFN_vkGetDisplayModePropertiesKHR)gipa(instance, "vkGetDisplayModePropertiesKHR");
    PFN_vkGetPhysicalDeviceDisplayPlanePropertiesKHR pfn_get_planes =
        (PFN_vkGetPhysicalDeviceDisplayPlanePropertiesKHR)gipa(
            instance, "vkGetPhysicalDeviceDisplayPlanePropertiesKHR");
    PFN_vkGetDisplayPlaneSupportedDisplaysKHR pfn_get_supported =
        (PFN_vkGetDisplayPlaneSupportedDisplaysKHR)gipa(
            instance, "vkGetDisplayPlaneSupportedDisplaysKHR");
    PFN_vkCreateDisplayPlaneSurfaceKHR pfn_create_surface =
        (PFN_vkCreateDisplayPlaneSurfaceKHR)gipa(instance, "vkCreateDisplayPlaneSurfaceKHR");

    if (pfn_enum_pd == NULL || pfn_get_displays == NULL || pfn_get_modes == NULL ||
        pfn_get_planes == NULL || pfn_create_surface == NULL) {
        return (int)VK_ERROR_EXTENSION_NOT_PRESENT;
    }

    uint32_t pd_count = 0u;
    VkResult vr = pfn_enum_pd(instance, &pd_count, NULL);
    if (vr != VK_SUCCESS || pd_count == 0u) {
        return (int)VK_ERROR_INITIALIZATION_FAILED;
    }
    VkPhysicalDevice *pds = (VkPhysicalDevice *)calloc(pd_count, sizeof(*pds));
    if (pds == NULL) {
        return (int)VK_ERROR_OUT_OF_HOST_MEMORY;
    }
    vr = pfn_enum_pd(instance, &pd_count, pds);
    VkPhysicalDevice pd = (vr == VK_SUCCESS && pd_count > 0u) ? pds[0] : VK_NULL_HANDLE;
    free(pds);
    if (pd == VK_NULL_HANDLE) {
        return (int)VK_ERROR_INITIALIZATION_FAILED;
    }

    uint32_t disp_count = 0u;
    vr = pfn_get_displays(pd, &disp_count, NULL);
    if (vr != VK_SUCCESS || disp_count == 0u) {
        return (int)VK_ERROR_INITIALIZATION_FAILED;
    }
    VkDisplayPropertiesKHR *disps =
        (VkDisplayPropertiesKHR *)calloc(disp_count, sizeof(*disps));
    if (disps == NULL) {
        return (int)VK_ERROR_OUT_OF_HOST_MEMORY;
    }
    vr = pfn_get_displays(pd, &disp_count, disps);
    VkDisplayKHR display = (vr == VK_SUCCESS && disp_count > 0u) ? disps[0].display : VK_NULL_HANDLE;
    free(disps);
    if (display == VK_NULL_HANDLE) {
        return (int)VK_ERROR_INITIALIZATION_FAILED;
    }

    uint32_t mode_count = 0u;
    vr = pfn_get_modes(pd, display, &mode_count, NULL);
    if (vr != VK_SUCCESS || mode_count == 0u) {
        return (int)VK_ERROR_INITIALIZATION_FAILED;
    }
    VkDisplayModePropertiesKHR *modes =
        (VkDisplayModePropertiesKHR *)calloc(mode_count, sizeof(*modes));
    if (modes == NULL) {
        return (int)VK_ERROR_OUT_OF_HOST_MEMORY;
    }
    vr = pfn_get_modes(pd, display, &mode_count, modes);
    if (vr != VK_SUCCESS || mode_count == 0u) {
        free(modes);
        return (int)VK_ERROR_INITIALIZATION_FAILED;
    }

    const uint32_t want_h = query_want_height();
    const int want_120 = query_want_120hz();
    const VkDisplayModePropertiesKHR *best = pick_display_mode(modes, mode_count, want_h, want_120);

    uint32_t plane_idx = 0u;
    uint32_t plane_stack = 0u;
    pick_display_plane(pfn_get_planes, pfn_get_supported, pd, display, &plane_idx, &plane_stack);

    VkDisplaySurfaceCreateInfoKHR ci;
    memset(&ci, 0, sizeof(ci));
    ci.sType = VK_STRUCTURE_TYPE_DISPLAY_SURFACE_CREATE_INFO_KHR;
    ci.displayMode = best->displayMode;
    ci.planeIndex = plane_idx;
    ci.planeStackIndex = plane_stack;
    ci.transform = VK_SURFACE_TRANSFORM_IDENTITY_BIT_KHR;
    ci.globalAlpha = 1.0f;
    ci.alphaMode = VK_DISPLAY_PLANE_ALPHA_OPAQUE_BIT_KHR;
    ci.imageExtent = best->parameters.visibleRegion;

    /* On 120 Hz HDMI TVs running at 60 Hz target, pace flips to every other vblank. */
    if (wsi_videoout_set_flip_rate != NULL && !want_120 && best->parameters.refreshRate >= 100000u) {
        wsi_videoout_set_flip_rate(1);
    }

    VkSurfaceKHR surf = VK_NULL_HANDLE;
    vr = pfn_create_surface(instance, &ci, NULL, &surf);
    if (vr == VK_SUCCESS) {
        g_display_w = best->parameters.visibleRegion.width;
        g_display_h = best->parameters.visibleRegion.height;
        g_display_hz = bayo2_ps5_wsi_round_refresh_hz(best->parameters.refreshRate);
        *surface_out = surf;
        if (sceSystemServiceHideSplashScreen != NULL) {
            (void)sceSystemServiceHideSplashScreen();
        }
        if (port_ps5_klog != NULL) {
            char msg[160];
            snprintf(msg, sizeof(msg),
                     "[bayo2-ps5] VK_KHR_display surface %ux%u @ %u Hz (plane %u astc_cap=%zu MiB)\n",
                     g_display_w, g_display_h, g_display_hz, plane_idx,
                     bayo2_ps5_astc_cache_cap_bytes() / (1024u * 1024u));
            port_ps5_klog(msg);
        }
    }

    free(modes);
    return (int)vr;
}

/* ---- Bridge exports consumed by port_sdl_shim.c & display/window seams ---- */

VkSurfaceKHR wsys_surface(VkInstance inst) {
    VkSurfaceKHR surf = VK_NULL_HANDLE;
    if (bayo2_ps5_wsi_create_surface(inst, &surf, NULL) != (int)VK_SUCCESS) {
        return VK_NULL_HANDLE;
    }
    return surf;
}

void wsys_client_size(int *w, int *h) {
    if (w != NULL) {
        *w = (int)g_display_w;
    }
    if (h != NULL) {
        *h = (int)g_display_h;
    }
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
