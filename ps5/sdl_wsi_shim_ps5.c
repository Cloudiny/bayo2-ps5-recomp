/*
 * bayo2-ps5-recomp — Minimal SDL3 window/Vulkan surface shim over ps5/vk_wsi_ps5.c.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Bridges upstream runtime/display.c and runtime/nvn_vk.c SDL3 window/surface
 * calls onto bayo2_ps5_wsi_create_surface() without linking host libSDL3.
 */
#include <stdbool.h>
#include <stdint.h>
#include <unistd.h>

#define VK_NO_PROTOTYPES 1
#include <vulkan/vulkan.h>

#include <SDL3/SDL.h>
#include <SDL3/SDL_vulkan.h>

extern int bayo2_ps5_wsi_create_surface(VkInstance instance, VkSurfaceKHR *out_surface, VkExtent2D *out_extent);
extern void bayo2_ps5_wsi_get_extent(uint32_t *out_w, uint32_t *out_h);
extern uint32_t bayo2_ps5_wsi_get_refresh_hz(void);

static struct SDL_Window {
    int dummy;
} g_ps5_sdl_win = {1};

static SDL_DisplayMode g_ps5_sdl_mode = {0};
static uint32_t g_win_w = 1920u;
static uint32_t g_win_h = 1080u;

bool SDLCALL SDL_SetHint(const char *name, const char *value) {
    (void)name;
    (void)value;
    return true;
}

bool SDLCALL SDL_InitSubSystem(Uint32 flags) {
    (void)flags;
    return true;
}

const char * SDLCALL SDL_GetError(void) {
    return "";
}

const char * SDLCALL SDL_GetCurrentVideoDriver(void) {
    return "ps5_khr_display";
}

SDL_DisplayID SDLCALL SDL_GetDisplayForWindow(SDL_Window *window) {
    (void)window;
    return (SDL_DisplayID)1u;
}

const SDL_DisplayMode * SDLCALL SDL_GetDesktopDisplayMode(SDL_DisplayID displayID) {
    (void)displayID;
    uint32_t w = 0, h = 0;
    bayo2_ps5_wsi_get_extent(&w, &h);
    uint32_t hz = bayo2_ps5_wsi_get_refresh_hz();
    g_ps5_sdl_mode.displayID = (SDL_DisplayID)1u;
    g_ps5_sdl_mode.w = (int)(w ? w : g_win_w);
    g_ps5_sdl_mode.h = (int)(h ? h : g_win_h);
    g_ps5_sdl_mode.pixel_density = 1.0f;
    g_ps5_sdl_mode.refresh_rate = (float)(hz ? hz : 60u);
    return &g_ps5_sdl_mode;
}

SDL_Window * SDLCALL SDL_CreateWindow(const char *title, int w, int h, SDL_WindowFlags flags) {
    (void)title;
    (void)flags;
    if (w > 0) g_win_w = (uint32_t)w;
    if (h > 0) g_win_h = (uint32_t)h;
    return &g_ps5_sdl_win;
}

SDL_WindowFlags SDLCALL SDL_GetWindowFlags(SDL_Window *window) {
    (void)window;
    return SDL_WINDOW_FULLSCREEN | SDL_WINDOW_INPUT_FOCUS | SDL_WINDOW_VULKAN;
}

bool SDLCALL SDL_GetWindowSizeInPixels(SDL_Window *window, int *w, int *h) {
    (void)window;
    uint32_t dw = 0, dh = 0;
    bayo2_ps5_wsi_get_extent(&dw, &dh);
    if (w) *w = (int)(dw ? dw : g_win_w);
    if (h) *h = (int)(dh ? dh : g_win_h);
    return true;
}

bool SDLCALL SDL_SetWindowRelativeMouseMode(SDL_Window *window, bool enabled) {
    (void)window;
    (void)enabled;
    return true;
}

bool SDLCALL SDL_WaitEventTimeout(SDL_Event *event, Sint32 timeoutMS) {
    (void)event;
    if (timeoutMS > 0) {
        int ms = timeoutMS > 16 ? 16 : timeoutMS;
        usleep((useconds_t)ms * 1000u);
    }
    return false;
}

const char * const * SDLCALL SDL_Vulkan_GetInstanceExtensions(Uint32 *count) {
    static const char * const k_exts[2] = {
        VK_KHR_SURFACE_EXTENSION_NAME,
        VK_KHR_DISPLAY_EXTENSION_NAME,
    };
    if (count) *count = 2u;
    return k_exts;
}

bool SDLCALL SDL_Vulkan_CreateSurface(SDL_Window *window, VkInstance instance,
                                      const struct VkAllocationCallbacks *allocator,
                                      VkSurfaceKHR *surface) {
    (void)window;
    (void)allocator;
    return bayo2_ps5_wsi_create_surface(instance, surface, NULL) == (int)VK_SUCCESS;
}
