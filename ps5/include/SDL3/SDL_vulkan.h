/*
 * ps5-switch-recomp-template — PS5 SDL3 Vulkan WSI shim header.
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef PORT_PS5_SDL_VULKAN_H
#define PORT_PS5_SDL_VULKAN_H

#include <stdbool.h>
#include <stdint.h>

#ifndef SDLCALL
#define SDLCALL
#endif

#ifdef __cplusplus
extern "C" {
#endif

#ifndef PORT_PS5_SDL_BASE_TYPES_DEFINED
#define PORT_PS5_SDL_BASE_TYPES_DEFINED
typedef uint8_t Uint8;
typedef int16_t Sint16;
typedef uint16_t Uint16;
typedef int32_t Sint32;
typedef uint32_t Uint32;
typedef int64_t Sint64;
typedef uint64_t Uint64;
#endif

#ifndef PORT_PS5_SDL_WINDOW_DEFINED
#define PORT_PS5_SDL_WINDOW_DEFINED
typedef struct SDL_Window SDL_Window;
#endif

#ifndef VULKAN_CORE_H_
typedef struct VkInstance_T *VkInstance;
typedef struct VkPhysicalDevice_T *VkPhysicalDevice;
typedef struct VkSurfaceKHR_T *VkSurfaceKHR;
struct VkAllocationCallbacks;
#endif

bool SDLCALL SDL_Vulkan_LoadLibrary(const char *path);
void SDLCALL SDL_Vulkan_UnloadLibrary(void);
char const * const * SDLCALL SDL_Vulkan_GetInstanceExtensions(Uint32 *count);
bool SDLCALL SDL_Vulkan_CreateSurface(
    SDL_Window *window,
    VkInstance instance,
    const struct VkAllocationCallbacks *allocator,
    VkSurfaceKHR *surface
);
void SDLCALL SDL_Vulkan_DestroySurface(
    VkInstance instance,
    VkSurfaceKHR surface,
    const struct VkAllocationCallbacks *allocator
);
bool SDLCALL SDL_Vulkan_GetPresentationSupport(
    VkInstance instance,
    VkPhysicalDevice physicalDevice,
    Uint32 queueFamilyIndex
);

#ifdef __cplusplus
}
#endif

#endif /* PORT_PS5_SDL_VULKAN_H */
