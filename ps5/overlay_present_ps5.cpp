/*
 * bayo2-ps5-recomp -- Vulkan Present Overlay Hook for Sapphire/Gold HUD, Control Deck & Boot Toast.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Intercepts vkCreateDevice / vkCreateSwapchainKHR / vkQueuePresentKHR from
 * ps5/port_vk_dispatch.c (without mutating third_party/upstream/) and composites:
 *   - Slot 0: Centered Sapphire/Gold Control Deck (L1+R1+Options) or 5-pos FPS HUD (L3+R3)
 *   - Slot 1: 4.5 s Boot Toast (GITHUB.COM/CLOUDINY)
 * using bayo2_ps5_panel_alpha_blend_slot() (LOAD_OP_LOAD SRC_ALPHA graphics pass).
 */
#ifndef VK_NO_PROTOTYPES
#define VK_NO_PROTOTYPES
#endif
#include <vulkan/vulkan.h>

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <mutex>
#include <vector>

extern "C" {
PFN_vkVoidFunction vk_icdGetInstanceProcAddr(VkInstance instance, const char *pName) __attribute__((weak));
void *port_vk_get_cached_instance(void) __attribute__((weak));

const uint8_t *bayo2_ps5_settings_panel(uint32_t target_h, uint32_t *w, uint32_t *h, uint64_t *version);
int bayo2_ps5_settings_panel_open(void);
int bayo2_ps5_hud_position(void);
const uint8_t *bayo2_ps5_boot_toast(uint32_t *out_w, uint32_t *out_h, uint64_t *out_version);

bool bayo2_ps5_panel_alpha_blend_slot(VkDevice dev, VkCommandBuffer cb, VkImage dst_img, VkFormat sc_fmt,
                                      VkExtent2D sc_ext, VkImage panel_img, VkFormat panel_fmt,
                                      uint32_t panel_w, uint32_t panel_h, int32_t x, int32_t y,
                                      int32_t bw, int32_t bh, int slot_idx);
void bayo2_ps5_panel_release_slot(int slot_idx);
void bayo2_ps5_panel_blend_set_gdpa(PFN_vkGetDeviceProcAddr gdpa);
}

namespace {

constexpr uint32_t kRingSlots = 3u;

struct OverlayTex {
    VkImage img = VK_NULL_HANDLE;
    VkDeviceMemory img_mem = VK_NULL_HANDLE;
    VkBuffer stg_buf = VK_NULL_HANDLE;
    VkDeviceMemory stg_mem = VK_NULL_HANDLE;
    void *stg_ptr = nullptr;
    uint32_t w = 0;
    uint32_t h = 0;
    size_t stg_bytes = 0;
    uint64_t uploaded_ver = 0;
    bool initialized_layout = false;
};

struct OverlayVk {
    PFN_vkGetDeviceProcAddr gdpa = nullptr;
    PFN_vkGetPhysicalDeviceMemoryProperties GetPhysMemProps = nullptr;
    PFN_vkGetSwapchainImagesKHR GetSwapchainImagesKHR = nullptr;
    PFN_vkCreateCommandPool CreateCommandPool = nullptr;
    PFN_vkDestroyCommandPool DestroyCommandPool = nullptr;
    PFN_vkAllocateCommandBuffers AllocateCommandBuffers = nullptr;
    PFN_vkResetCommandBuffer ResetCommandBuffer = nullptr;
    PFN_vkBeginCommandBuffer BeginCommandBuffer = nullptr;
    PFN_vkEndCommandBuffer EndCommandBuffer = nullptr;
    PFN_vkCreateFence CreateFence = nullptr;
    PFN_vkDestroyFence DestroyFence = nullptr;
    PFN_vkWaitForFences WaitForFences = nullptr;
    PFN_vkResetFences ResetFences = nullptr;
    PFN_vkCreateSemaphore CreateSemaphore = nullptr;
    PFN_vkDestroySemaphore DestroySemaphore = nullptr;
    PFN_vkQueueSubmit QueueSubmit = nullptr;
    PFN_vkDeviceWaitIdle DeviceWaitIdle = nullptr;
    PFN_vkCreateImage CreateImage = nullptr;
    PFN_vkDestroyImage DestroyImage = nullptr;
    PFN_vkGetImageMemoryRequirements GetImageMemReq = nullptr;
    PFN_vkCreateBuffer CreateBuffer = nullptr;
    PFN_vkDestroyBuffer DestroyBuffer = nullptr;
    PFN_vkGetBufferMemoryRequirements GetBufferMemReq = nullptr;
    PFN_vkAllocateMemory AllocateMemory = nullptr;
    PFN_vkFreeMemory FreeMemory = nullptr;
    PFN_vkBindImageMemory BindImageMemory = nullptr;
    PFN_vkBindBufferMemory BindBufferMemory = nullptr;
    PFN_vkMapMemory MapMemory = nullptr;
    PFN_vkUnmapMemory UnmapMemory = nullptr;
    PFN_vkCmdPipelineBarrier CmdPipelineBarrier = nullptr;
    PFN_vkCmdCopyBufferToImage CmdCopyBufferToImage = nullptr;
};

struct OverlayState {
    std::mutex mtx;
    VkPhysicalDevice phys = VK_NULL_HANDLE;
    VkDevice dev = VK_NULL_HANDLE;
    uint32_t qfam = 0;
    VkSwapchainKHR sc = VK_NULL_HANDLE;
    VkFormat sc_fmt = VK_FORMAT_UNDEFINED;
    VkExtent2D sc_ext{0, 0};
    std::vector<VkImage> sc_imgs;
    OverlayVk vk{};
    bool vk_ok = false;

    VkCommandPool pool = VK_NULL_HANDLE;
    VkCommandBuffer cbs[kRingSlots]{};
    VkFence fences[kRingSlots]{};
    VkSemaphore sems[kRingSlots]{};
    uint32_t ring_idx = 0;
    bool ring_ok = false;

    OverlayTex tex[2]{};
};

OverlayState g_ov;

template <typename Fn>
bool load_dev(VkDevice dev, PFN_vkGetDeviceProcAddr gdpa, const char *name, Fn &out) {
    out = reinterpret_cast<Fn>(gdpa(dev, name));
    return out != nullptr;
}

uint32_t find_mem_type(uint32_t type_bits, VkMemoryPropertyFlags req) {
    VkPhysicalDeviceMemoryProperties mp{};
    g_ov.vk.GetPhysMemProps(g_ov.phys, &mp);
    for (uint32_t i = 0; i < mp.memoryTypeCount; ++i) {
        if ((type_bits & (1u << i)) && (mp.memoryTypes[i].propertyFlags & req) == req) {
            return i;
        }
    }
    return UINT32_MAX;
}

void destroy_overlay_tex_locked(int slot) {
    OverlayTex &t = g_ov.tex[slot];
    if (!g_ov.dev || !g_ov.vk_ok) {
        t = OverlayTex{};
        return;
    }
    bayo2_ps5_panel_release_slot(slot);
    if (t.stg_ptr && t.stg_mem) {
        g_ov.vk.UnmapMemory(g_ov.dev, t.stg_mem);
    }
    if (t.stg_buf) g_ov.vk.DestroyBuffer(g_ov.dev, t.stg_buf, nullptr);
    if (t.stg_mem) g_ov.vk.FreeMemory(g_ov.dev, t.stg_mem, nullptr);
    if (t.img) g_ov.vk.DestroyImage(g_ov.dev, t.img, nullptr);
    if (t.img_mem) g_ov.vk.FreeMemory(g_ov.dev, t.img_mem, nullptr);
    t = OverlayTex{};
}

void destroy_ring_locked() {
    if (!g_ov.dev || !g_ov.vk_ok) {
        g_ov.ring_ok = false;
        return;
    }
    if (g_ov.vk.DeviceWaitIdle) {
        g_ov.vk.DeviceWaitIdle(g_ov.dev);
    }
    destroy_overlay_tex_locked(0);
    destroy_overlay_tex_locked(1);
    for (uint32_t i = 0; i < kRingSlots; ++i) {
        if (g_ov.fences[i]) g_ov.vk.DestroyFence(g_ov.dev, g_ov.fences[i], nullptr);
        if (g_ov.sems[i]) g_ov.vk.DestroySemaphore(g_ov.dev, g_ov.sems[i], nullptr);
        g_ov.fences[i] = VK_NULL_HANDLE;
        g_ov.sems[i] = VK_NULL_HANDLE;
        g_ov.cbs[i] = VK_NULL_HANDLE;
    }
    if (g_ov.pool) {
        g_ov.vk.DestroyCommandPool(g_ov.dev, g_ov.pool, nullptr);
        g_ov.pool = VK_NULL_HANDLE;
    }
    g_ov.ring_ok = false;
}

bool ensure_ring_locked() {
    if (g_ov.ring_ok) return true;
    if (!g_ov.dev || !g_ov.vk_ok) return false;

    VkCommandPoolCreateInfo cpci{VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
    cpci.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    cpci.queueFamilyIndex = g_ov.qfam;
    if (g_ov.vk.CreateCommandPool(g_ov.dev, &cpci, nullptr, &g_ov.pool) != VK_SUCCESS) {
        return false;
    }

    VkCommandBufferAllocateInfo cbai{VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
    cbai.commandPool = g_ov.pool;
    cbai.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    cbai.commandBufferCount = kRingSlots;
    if (g_ov.vk.AllocateCommandBuffers(g_ov.dev, &cbai, g_ov.cbs) != VK_SUCCESS) {
        destroy_ring_locked();
        return false;
    }

    VkFenceCreateInfo fci{VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    fci.flags = VK_FENCE_CREATE_SIGNALED_BIT;
    VkSemaphoreCreateInfo sci{VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};
    for (uint32_t i = 0; i < kRingSlots; ++i) {
        if (g_ov.vk.CreateFence(g_ov.dev, &fci, nullptr, &g_ov.fences[i]) != VK_SUCCESS ||
            g_ov.vk.CreateSemaphore(g_ov.dev, &sci, nullptr, &g_ov.sems[i]) != VK_SUCCESS) {
            destroy_ring_locked();
            return false;
        }
    }
    g_ov.ring_ok = true;
    return true;
}

bool ensure_overlay_tex_locked(int slot, uint32_t w, uint32_t h) {
    OverlayTex &t = g_ov.tex[slot];
    if (t.img && t.w == w && t.h == h) {
        return true;
    }
    if (g_ov.vk.DeviceWaitIdle) {
        g_ov.vk.DeviceWaitIdle(g_ov.dev);
    }
    destroy_overlay_tex_locked(slot);

    const size_t bytes = static_cast<size_t>(w) * static_cast<size_t>(h) * 4u;

    VkBufferCreateInfo bci{VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO};
    bci.size = bytes;
    bci.usage = VK_BUFFER_USAGE_TRANSFER_SRC_BIT;
    bci.sharingMode = VK_SHARING_MODE_EXCLUSIVE;
    if (g_ov.vk.CreateBuffer(g_ov.dev, &bci, nullptr, &t.stg_buf) != VK_SUCCESS) {
        destroy_overlay_tex_locked(slot);
        return false;
    }
    VkMemoryRequirements breq{};
    g_ov.vk.GetBufferMemReq(g_ov.dev, t.stg_buf, &breq);
    uint32_t btype = find_mem_type(breq.memoryTypeBits,
                                   VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT);
    if (btype == UINT32_MAX) {
        destroy_overlay_tex_locked(slot);
        return false;
    }
    VkMemoryAllocateInfo bai{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
    bai.allocationSize = breq.size;
    bai.memoryTypeIndex = btype;
    if (g_ov.vk.AllocateMemory(g_ov.dev, &bai, nullptr, &t.stg_mem) != VK_SUCCESS ||
        g_ov.vk.BindBufferMemory(g_ov.dev, t.stg_buf, t.stg_mem, 0) != VK_SUCCESS ||
        g_ov.vk.MapMemory(g_ov.dev, t.stg_mem, 0, bytes, 0, &t.stg_ptr) != VK_SUCCESS) {
        destroy_overlay_tex_locked(slot);
        return false;
    }

    VkImageCreateInfo ici{VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO};
    ici.imageType = VK_IMAGE_TYPE_2D;
    ici.format = VK_FORMAT_R8G8B8A8_UNORM;
    ici.extent = {w, h, 1};
    ici.mipLevels = 1;
    ici.arrayLayers = 1;
    ici.samples = VK_SAMPLE_COUNT_1_BIT;
    ici.tiling = VK_IMAGE_TILING_OPTIMAL;
    ici.usage = VK_IMAGE_USAGE_TRANSFER_DST_BIT | VK_IMAGE_USAGE_TRANSFER_SRC_BIT | VK_IMAGE_USAGE_SAMPLED_BIT;
    ici.sharingMode = VK_SHARING_MODE_EXCLUSIVE;
    ici.initialLayout = VK_IMAGE_LAYOUT_UNDEFINED;
    if (g_ov.vk.CreateImage(g_ov.dev, &ici, nullptr, &t.img) != VK_SUCCESS) {
        destroy_overlay_tex_locked(slot);
        return false;
    }
    VkMemoryRequirements ireq{};
    g_ov.vk.GetImageMemReq(g_ov.dev, t.img, &ireq);
    uint32_t itype = find_mem_type(ireq.memoryTypeBits, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
    if (itype == UINT32_MAX) {
        itype = find_mem_type(ireq.memoryTypeBits, VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT);
    }
    if (itype == UINT32_MAX) {
        destroy_overlay_tex_locked(slot);
        return false;
    }
    VkMemoryAllocateInfo iai{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
    iai.allocationSize = ireq.size;
    iai.memoryTypeIndex = itype;
    if (g_ov.vk.AllocateMemory(g_ov.dev, &iai, nullptr, &t.img_mem) != VK_SUCCESS ||
        g_ov.vk.BindImageMemory(g_ov.dev, t.img, t.img_mem, 0) != VK_SUCCESS) {
        destroy_overlay_tex_locked(slot);
        return false;
    }

    t.w = w;
    t.h = h;
    t.stg_bytes = bytes;
    t.uploaded_ver = 0;
    t.initialized_layout = false;
    return true;
}

void record_upload_locked(VkCommandBuffer cb, int slot, const uint8_t *rgba, uint32_t w, uint32_t h, uint64_t ver) {
    OverlayTex &t = g_ov.tex[slot];
    if (t.initialized_layout && t.uploaded_ver == ver) {
        return;
    }
    std::memcpy(t.stg_ptr, rgba, static_cast<size_t>(w) * static_cast<size_t>(h) * 4u);

    VkImageMemoryBarrier to_dst{VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER};
    to_dst.srcAccessMask = t.initialized_layout ? VK_ACCESS_SHADER_READ_BIT : 0;
    to_dst.dstAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT;
    to_dst.oldLayout = t.initialized_layout ? VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL : VK_IMAGE_LAYOUT_UNDEFINED;
    to_dst.newLayout = VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL;
    to_dst.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    to_dst.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    to_dst.image = t.img;
    to_dst.subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
    g_ov.vk.CmdPipelineBarrier(cb, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_PIPELINE_STAGE_TRANSFER_BIT,
                               0, 0, nullptr, 0, nullptr, 1, &to_dst);

    VkBufferImageCopy reg{};
    reg.imageSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
    reg.imageExtent = {w, h, 1};
    g_ov.vk.CmdCopyBufferToImage(cb, t.stg_buf, t.img, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, 1, &reg);

    VkImageMemoryBarrier to_src{VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER};
    to_src.srcAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT;
    to_src.dstAccessMask = VK_ACCESS_SHADER_READ_BIT;
    to_src.oldLayout = VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL;
    to_src.newLayout = VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL;
    to_src.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    to_src.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    to_src.image = t.img;
    to_src.subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
    g_ov.vk.CmdPipelineBarrier(cb, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT,
                               0, 0, nullptr, 0, nullptr, 1, &to_src);

    t.uploaded_ver = ver;
    t.initialized_layout = true;
}

}  // namespace

extern "C" {

void bayo2_ps5_overlay_on_create_device(VkPhysicalDevice phys, VkDevice dev, const VkDeviceCreateInfo *ci) {
    std::lock_guard<std::mutex> lk(g_ov.mtx);
    g_ov.phys = phys;
    g_ov.dev = dev;
    g_ov.qfam = (ci && ci->queueCreateInfoCount > 0 && ci->pQueueCreateInfos)
                    ? ci->pQueueCreateInfos[0].queueFamilyIndex
                    : 0u;
    g_ov.vk_ok = false;

    VkInstance inst = port_vk_get_cached_instance
                          ? reinterpret_cast<VkInstance>(port_vk_get_cached_instance())
                          : VK_NULL_HANDLE;
    if (!vk_icdGetInstanceProcAddr || !inst || !dev) {
        return;
    }
    auto gdpa = reinterpret_cast<PFN_vkGetDeviceProcAddr>(vk_icdGetInstanceProcAddr(inst, "vkGetDeviceProcAddr"));
    auto gmp = reinterpret_cast<PFN_vkGetPhysicalDeviceMemoryProperties>(
        vk_icdGetInstanceProcAddr(inst, "vkGetPhysicalDeviceMemoryProperties"));
    if (!gdpa || !gmp) {
        return;
    }
    g_ov.vk.gdpa = gdpa;
    g_ov.vk.GetPhysMemProps = gmp;
    bayo2_ps5_panel_blend_set_gdpa(gdpa);

    bool ok = true;
    ok &= load_dev(dev, gdpa, "vkGetSwapchainImagesKHR", g_ov.vk.GetSwapchainImagesKHR);
    ok &= load_dev(dev, gdpa, "vkCreateCommandPool", g_ov.vk.CreateCommandPool);
    ok &= load_dev(dev, gdpa, "vkDestroyCommandPool", g_ov.vk.DestroyCommandPool);
    ok &= load_dev(dev, gdpa, "vkAllocateCommandBuffers", g_ov.vk.AllocateCommandBuffers);
    ok &= load_dev(dev, gdpa, "vkResetCommandBuffer", g_ov.vk.ResetCommandBuffer);
    ok &= load_dev(dev, gdpa, "vkBeginCommandBuffer", g_ov.vk.BeginCommandBuffer);
    ok &= load_dev(dev, gdpa, "vkEndCommandBuffer", g_ov.vk.EndCommandBuffer);
    ok &= load_dev(dev, gdpa, "vkCreateFence", g_ov.vk.CreateFence);
    ok &= load_dev(dev, gdpa, "vkDestroyFence", g_ov.vk.DestroyFence);
    ok &= load_dev(dev, gdpa, "vkWaitForFences", g_ov.vk.WaitForFences);
    ok &= load_dev(dev, gdpa, "vkResetFences", g_ov.vk.ResetFences);
    ok &= load_dev(dev, gdpa, "vkCreateSemaphore", g_ov.vk.CreateSemaphore);
    ok &= load_dev(dev, gdpa, "vkDestroySemaphore", g_ov.vk.DestroySemaphore);
    ok &= load_dev(dev, gdpa, "vkQueueSubmit", g_ov.vk.QueueSubmit);
    ok &= load_dev(dev, gdpa, "vkDeviceWaitIdle", g_ov.vk.DeviceWaitIdle);
    ok &= load_dev(dev, gdpa, "vkCreateImage", g_ov.vk.CreateImage);
    ok &= load_dev(dev, gdpa, "vkDestroyImage", g_ov.vk.DestroyImage);
    ok &= load_dev(dev, gdpa, "vkGetImageMemoryRequirements", g_ov.vk.GetImageMemReq);
    ok &= load_dev(dev, gdpa, "vkCreateBuffer", g_ov.vk.CreateBuffer);
    ok &= load_dev(dev, gdpa, "vkDestroyBuffer", g_ov.vk.DestroyBuffer);
    ok &= load_dev(dev, gdpa, "vkGetBufferMemoryRequirements", g_ov.vk.GetBufferMemReq);
    ok &= load_dev(dev, gdpa, "vkAllocateMemory", g_ov.vk.AllocateMemory);
    ok &= load_dev(dev, gdpa, "vkFreeMemory", g_ov.vk.FreeMemory);
    ok &= load_dev(dev, gdpa, "vkBindImageMemory", g_ov.vk.BindImageMemory);
    ok &= load_dev(dev, gdpa, "vkBindBufferMemory", g_ov.vk.BindBufferMemory);
    ok &= load_dev(dev, gdpa, "vkMapMemory", g_ov.vk.MapMemory);
    ok &= load_dev(dev, gdpa, "vkUnmapMemory", g_ov.vk.UnmapMemory);
    ok &= load_dev(dev, gdpa, "vkCmdPipelineBarrier", g_ov.vk.CmdPipelineBarrier);
    ok &= load_dev(dev, gdpa, "vkCmdCopyBufferToImage", g_ov.vk.CmdCopyBufferToImage);
    g_ov.vk_ok = ok;
}

void bayo2_ps5_overlay_on_destroy_device(VkDevice dev) {
    std::lock_guard<std::mutex> lk(g_ov.mtx);
    if (dev != g_ov.dev) return;
    bayo2_ps5_panel_release_slot(0);
    bayo2_ps5_panel_release_slot(1);
    destroy_ring_locked();
    g_ov.sc = VK_NULL_HANDLE;
    g_ov.sc_imgs.clear();
    g_ov.dev = VK_NULL_HANDLE;
    g_ov.vk_ok = false;
}

void bayo2_ps5_overlay_on_create_swapchain(VkDevice dev, const VkSwapchainCreateInfoKHR *ci, VkSwapchainKHR sc) {
    std::lock_guard<std::mutex> lk(g_ov.mtx);
    if (!ci || !sc || dev != g_ov.dev || !g_ov.vk_ok) return;
    bayo2_ps5_panel_release_slot(0);
    bayo2_ps5_panel_release_slot(1);
    g_ov.sc = sc;
    g_ov.sc_fmt = ci->imageFormat;
    g_ov.sc_ext = ci->imageExtent;
    g_ov.sc_imgs.clear();
    uint32_t cnt = 0;
    if (g_ov.vk.GetSwapchainImagesKHR(dev, sc, &cnt, nullptr) == VK_SUCCESS && cnt > 0) {
        g_ov.sc_imgs.resize(cnt);
        if (g_ov.vk.GetSwapchainImagesKHR(dev, sc, &cnt, g_ov.sc_imgs.data()) != VK_SUCCESS) {
            g_ov.sc_imgs.clear();
        }
    }
}

void bayo2_ps5_overlay_on_destroy_swapchain(VkDevice dev, VkSwapchainKHR sc) {
    std::lock_guard<std::mutex> lk(g_ov.mtx);
    if (dev == g_ov.dev && sc == g_ov.sc) {
        bayo2_ps5_panel_release_slot(0);
    bayo2_ps5_panel_release_slot(1);
        g_ov.sc = VK_NULL_HANDLE;
        g_ov.sc_imgs.clear();
    }
}

VkResult bayo2_ps5_overlay_present(VkQueue queue, const VkPresentInfoKHR *pPresentInfo,
                                   PFN_vkQueuePresentKHR real_present) {
    if (!pPresentInfo || !real_present) {
        return VK_ERROR_INITIALIZATION_FAILED;
    }

    std::unique_lock<std::mutex> lk(g_ov.mtx);
    if (!g_ov.vk_ok || !g_ov.dev || g_ov.sc == VK_NULL_HANDLE || g_ov.sc_imgs.empty() ||
        pPresentInfo->swapchainCount == 0 || !pPresentInfo->pSwapchains || !pPresentInfo->pImageIndices ||
        pPresentInfo->pSwapchains[0] != g_ov.sc) {
        lk.unlock();
        return real_present(queue, pPresentInfo);
    }

    const uint32_t img_idx = pPresentInfo->pImageIndices[0];
    if (img_idx >= g_ov.sc_imgs.size()) {
        lk.unlock();
        return real_present(queue, pPresentInfo);
    }

    uint32_t pw = 0, ph = 0, tw = 0, th = 0;
    uint64_t pver = 0, tver = 0;
    const uint8_t *panel_rgba = bayo2_ps5_settings_panel(g_ov.sc_ext.height, &pw, &ph, &pver);
    const uint8_t *toast_rgba = bayo2_ps5_boot_toast(&tw, &th, &tver);

    if ((!panel_rgba || pw == 0 || ph == 0) && (!toast_rgba || tw == 0 || th == 0)) {
        lk.unlock();
        return real_present(queue, pPresentInfo);
    }

    if (!ensure_ring_locked()) {
        lk.unlock();
        return real_present(queue, pPresentInfo);
    }

    const uint32_t slot_r = g_ov.ring_idx;
    g_ov.ring_idx = (g_ov.ring_idx + 1u) % kRingSlots;

    g_ov.vk.WaitForFences(g_ov.dev, 1, &g_ov.fences[slot_r], VK_TRUE, UINT64_MAX);
    g_ov.vk.ResetFences(g_ov.dev, 1, &g_ov.fences[slot_r]);

    VkCommandBuffer cb = g_ov.cbs[slot_r];
    g_ov.vk.ResetCommandBuffer(cb, 0);
    VkCommandBufferBeginInfo bi{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    bi.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    if (g_ov.vk.BeginCommandBuffer(cb, &bi) != VK_SUCCESS) {
        lk.unlock();
        return real_present(queue, pPresentInfo);
    }

    const VkImage dst_img = g_ov.sc_imgs[img_idx];
    const float ui_scale = static_cast<float>(g_ov.sc_ext.height) / 1080.0f;
    const int32_t margin = static_cast<int32_t>(22.0f * ui_scale + 0.5f);
    bool blended_any = false;

    if (panel_rgba && pw > 0 && ph > 0 && ensure_overlay_tex_locked(0, pw, ph)) {
        record_upload_locked(cb, 0, panel_rgba, pw, ph, pver);
        int32_t bw = static_cast<int32_t>(static_cast<float>(pw) * ui_scale + 0.5f);
        int32_t bh = static_cast<int32_t>(static_cast<float>(ph) * ui_scale + 0.5f);
        int32_t x = 0, y = 0;
        if (bayo2_ps5_settings_panel_open()) {
            x = (static_cast<int32_t>(g_ov.sc_ext.width) - bw) / 2;
            y = (static_cast<int32_t>(g_ov.sc_ext.height) - bh) / 2;
        } else {
            const int pos = bayo2_ps5_hud_position();
            if (pos == 1) { /* TL */
                x = margin;
                y = margin;
            } else if (pos == 2) { /* TC (Top Center) */
                x = (static_cast<int32_t>(g_ov.sc_ext.width) - bw) / 2;
                y = margin;
            } else if (pos == 4) { /* BL */
                x = margin;
                y = static_cast<int32_t>(g_ov.sc_ext.height) - bh - margin;
            } else if (pos == 5) { /* BR */
                x = static_cast<int32_t>(g_ov.sc_ext.width) - bw - margin;
                y = static_cast<int32_t>(g_ov.sc_ext.height) - bh - margin;
            } else { /* TR (default = 3) */
                x = static_cast<int32_t>(g_ov.sc_ext.width) - bw - margin;
                y = margin;
            }
        }
        if (bayo2_ps5_panel_alpha_blend_slot(g_ov.dev, cb, dst_img, g_ov.sc_fmt, g_ov.sc_ext,
                                             g_ov.tex[0].img, VK_FORMAT_R8G8B8A8_UNORM, pw, ph,
                                             x, y, bw, bh, 0)) {
            blended_any = true;
        }
    }

    if (toast_rgba && tw > 0 && th > 0 && ensure_overlay_tex_locked(1, tw, th)) {
        record_upload_locked(cb, 1, toast_rgba, tw, th, tver);
        int32_t bw = static_cast<int32_t>(static_cast<float>(tw) * ui_scale + 0.5f);
        int32_t bh = static_cast<int32_t>(static_cast<float>(th) * ui_scale + 0.5f);
        int32_t x = static_cast<int32_t>(g_ov.sc_ext.width) - bw - margin;
        int32_t y = static_cast<int32_t>(g_ov.sc_ext.height) - bh - margin;
        if (bayo2_ps5_panel_alpha_blend_slot(g_ov.dev, cb, dst_img, g_ov.sc_fmt, g_ov.sc_ext,
                                             g_ov.tex[1].img, VK_FORMAT_R8G8B8A8_UNORM, tw, th,
                                             x, y, bw, bh, 1)) {
            blended_any = true;
        }
    }

    if (!blended_any || g_ov.vk.EndCommandBuffer(cb) != VK_SUCCESS) {
        lk.unlock();
        return real_present(queue, pPresentInfo);
    }

    std::vector<VkPipelineStageFlags> wait_stages(pPresentInfo->waitSemaphoreCount,
                                                  VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT |
                                                      VK_PIPELINE_STAGE_TRANSFER_BIT);
    VkSubmitInfo si{VK_STRUCTURE_TYPE_SUBMIT_INFO};
    si.waitSemaphoreCount = pPresentInfo->waitSemaphoreCount;
    si.pWaitSemaphores = pPresentInfo->pWaitSemaphores;
    si.pWaitDstStageMask = wait_stages.empty() ? nullptr : wait_stages.data();
    si.commandBufferCount = 1;
    si.pCommandBuffers = &cb;
    si.signalSemaphoreCount = 1;
    si.pSignalSemaphores = &g_ov.sems[slot_r];

    if (g_ov.vk.QueueSubmit(queue, 1, &si, g_ov.fences[slot_r]) != VK_SUCCESS) {
        lk.unlock();
        return real_present(queue, pPresentInfo);
    }

    VkPresentInfoKHR mod = *pPresentInfo;
    mod.waitSemaphoreCount = 1;
    mod.pWaitSemaphores = &g_ov.sems[slot_r];
    lk.unlock();
    return real_present(queue, &mod);
}

}  // extern "C"
