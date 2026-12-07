/*
 * bayo2-ps5-recomp -- Optional PS5 RDNA 2 Coherent 2-Pass Motion-Compensated 2x Frame Generation.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 *   - Disabled by default (frame_gen = 0 in bayo2.ini and Control Deck).
 *   - Refresh gating via (rate_mhz + 500u) / 1000u (59940 -> 60 Hz, 119880 -> 120 Hz).
 *   - Pass 1 (RG16F 1/8 res): 8x8 block 16-tap hierarchical diamond motion estimation.
 *   - Pass 2 (RGBA8 full res): 5-tap spatially smoothed MV lookup + bidirectional warp
 *     with color-consistency disocclusion guard.
 */
#ifndef VK_NO_PROTOTYPES
#define VK_NO_PROTOTYPES
#endif
#include <vulkan/vulkan.h>

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <time.h>

#include "framegen_ps5_spv.h"

extern "C" {
void port_ps5_klog(const char *msg) __attribute__((weak));
uint32_t bayo2_ps5_wsi_get_refresh_hz(void) __attribute__((weak));
int bayo2_ps5_hud_framegen_mode(void) __attribute__((weak));
int bayo2_ps5_hud_fps_cap(void) __attribute__((weak));
int bayo2_ps5_settings_panel_open(void) __attribute__((weak));
void bayo2_ps5_hud_note_fg_frame(void) __attribute__((weak));
PFN_vkVoidFunction vk_icdGetInstanceProcAddr(VkInstance instance, const char *pName) __attribute__((weak));
}

namespace {

struct FgPush {
    float inv_w;
    float inv_h;
    float alpha;
    float cut_thresh;
};

struct FgVk {
    PFN_vkGetDeviceProcAddr gdpa = nullptr;
    PFN_vkGetPhysicalDeviceMemoryProperties GetPhysicalDeviceMemoryProperties = nullptr;
    PFN_vkCreateImage CreateImage = nullptr;
    PFN_vkDestroyImage DestroyImage = nullptr;
    PFN_vkGetImageMemoryRequirements GetImageMemoryRequirements = nullptr;
    PFN_vkAllocateMemory AllocateMemory = nullptr;
    PFN_vkFreeMemory FreeMemory = nullptr;
    PFN_vkBindImageMemory BindImageMemory = nullptr;
    PFN_vkCreateImageView CreateImageView = nullptr;
    PFN_vkDestroyImageView DestroyImageView = nullptr;
    PFN_vkCreateSampler CreateSampler = nullptr;
    PFN_vkDestroySampler DestroySampler = nullptr;
    PFN_vkCreateDescriptorSetLayout CreateDescriptorSetLayout = nullptr;
    PFN_vkDestroyDescriptorSetLayout DestroyDescriptorSetLayout = nullptr;
    PFN_vkCreatePipelineLayout CreatePipelineLayout = nullptr;
    PFN_vkDestroyPipelineLayout DestroyPipelineLayout = nullptr;
    PFN_vkCreateShaderModule CreateShaderModule = nullptr;
    PFN_vkDestroyShaderModule DestroyShaderModule = nullptr;
    PFN_vkCreateComputePipelines CreateComputePipelines = nullptr;
    PFN_vkDestroyPipeline DestroyPipeline = nullptr;
    PFN_vkCreateDescriptorPool CreateDescriptorPool = nullptr;
    PFN_vkDestroyDescriptorPool DestroyDescriptorPool = nullptr;
    PFN_vkAllocateDescriptorSets AllocateDescriptorSets = nullptr;
    PFN_vkUpdateDescriptorSets UpdateDescriptorSets = nullptr;
    PFN_vkCreateCommandPool CreateCommandPool = nullptr;
    PFN_vkDestroyCommandPool DestroyCommandPool = nullptr;
    PFN_vkAllocateCommandBuffers AllocateCommandBuffers = nullptr;
    PFN_vkResetCommandBuffer ResetCommandBuffer = nullptr;
    PFN_vkBeginCommandBuffer BeginCommandBuffer = nullptr;
    PFN_vkEndCommandBuffer EndCommandBuffer = nullptr;
    PFN_vkCreateSemaphore CreateSemaphore = nullptr;
    PFN_vkDestroySemaphore DestroySemaphore = nullptr;
    PFN_vkCreateFence CreateFence = nullptr;
    PFN_vkDestroyFence DestroyFence = nullptr;
    PFN_vkResetFences ResetFences = nullptr;
    PFN_vkWaitForFences WaitForFences = nullptr;
    PFN_vkAcquireNextImageKHR AcquireNextImageKHR = nullptr;
    PFN_vkQueueSubmit QueueSubmit = nullptr;
    PFN_vkQueuePresentKHR QueuePresentKHR = nullptr;
    PFN_vkCmdPipelineBarrier CmdPipelineBarrier = nullptr;
    PFN_vkCmdBlitImage CmdBlitImage = nullptr;
    PFN_vkCmdCopyImage CmdCopyImage = nullptr;
    PFN_vkCmdBindPipeline CmdBindPipeline = nullptr;
    PFN_vkCmdBindDescriptorSets CmdBindDescriptorSets = nullptr;
    PFN_vkCmdPushConstants CmdPushConstants = nullptr;
    PFN_vkCmdDispatch CmdDispatch = nullptr;
};

struct Ps5FrameGenState {
    bool initialized = false;
    bool failed = false;
    bool prev_valid = false;
    bool logged_active = false;
    VkDevice dev = VK_NULL_HANDLE;
    FgVk vk{};
    uint32_t width = 0;
    uint32_t height = 0;
    uint32_t mv_w = 0;
    uint32_t mv_h = 0;

    VkImage prev_img = VK_NULL_HANDLE;
    VkImage curr_img = VK_NULL_HANDLE;
    VkImage mv_img = VK_NULL_HANDLE;
    VkImage out_img = VK_NULL_HANDLE;
    VkDeviceMemory prev_mem = VK_NULL_HANDLE;
    VkDeviceMemory curr_mem = VK_NULL_HANDLE;
    VkDeviceMemory mv_mem = VK_NULL_HANDLE;
    VkDeviceMemory out_mem = VK_NULL_HANDLE;
    VkImageView prev_view = VK_NULL_HANDLE;
    VkImageView curr_view = VK_NULL_HANDLE;
    VkImageView mv_view = VK_NULL_HANDLE;
    VkImageView out_view = VK_NULL_HANDLE;
    VkSampler sampler = VK_NULL_HANDLE;

    VkDescriptorSetLayout dsl_mv = VK_NULL_HANDLE;
    VkDescriptorSetLayout dsl_warp = VK_NULL_HANDLE;
    VkPipelineLayout pl_mv = VK_NULL_HANDLE;
    VkPipelineLayout pl_warp = VK_NULL_HANDLE;
    VkShaderModule sm_mv = VK_NULL_HANDLE;
    VkShaderModule sm_warp = VK_NULL_HANDLE;
    VkPipeline pipe_mv = VK_NULL_HANDLE;
    VkPipeline pipe_warp = VK_NULL_HANDLE;
    VkDescriptorPool dpool = VK_NULL_HANDLE;
    VkDescriptorSet dset_mv = VK_NULL_HANDLE;
    VkDescriptorSet dset_warp = VK_NULL_HANDLE;

    VkCommandPool cmd_pool = VK_NULL_HANDLE;
    VkCommandBuffer cb = VK_NULL_HANDLE;
    VkSemaphore acq_sem = VK_NULL_HANDLE;
    VkSemaphore ren_sem = VK_NULL_HANDLE;
    VkFence fence = VK_NULL_HANDLE;

    uint64_t last_real_ns = 0;
    uint64_t fg_frames_presented = 0;
};

Ps5FrameGenState g_fg;
PFN_vkGetDeviceProcAddr g_fg_gdpa_override = nullptr;

uint64_t fg_monotonic_ns() {
    struct timespec ts;
    std::memset(&ts, 0, sizeof(ts));
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0;
    }
    return static_cast<uint64_t>(ts.tv_sec) * 1000000000ULL + static_cast<uint64_t>(ts.tv_nsec);
}

void fg_log(const char *msg) {
    if (port_ps5_klog && msg) {
        port_ps5_klog(msg);
    }
}

template <typename Fn>
bool load_dev_fn(VkDevice dev, PFN_vkGetDeviceProcAddr gdpa, const char *name, Fn &out) {
    out = reinterpret_cast<Fn>(gdpa(dev, name));
    return out != nullptr;
}

bool resolve_fg_vk(VkDevice dev) {
    PFN_vkGetDeviceProcAddr gdpa = g_fg_gdpa_override;
    if (!gdpa && vk_icdGetInstanceProcAddr) {
        gdpa = reinterpret_cast<PFN_vkGetDeviceProcAddr>(
            vk_icdGetInstanceProcAddr(VK_NULL_HANDLE, "vkGetDeviceProcAddr"));
    }
    if (!gdpa) {
        return false;
    }

    PFN_vkGetPhysicalDeviceMemoryProperties get_mp = nullptr;
    if (vk_icdGetInstanceProcAddr) {
        get_mp = reinterpret_cast<PFN_vkGetPhysicalDeviceMemoryProperties>(
            vk_icdGetInstanceProcAddr(VK_NULL_HANDLE, "vkGetPhysicalDeviceMemoryProperties"));
    }
    if (!get_mp) {
        get_mp = reinterpret_cast<PFN_vkGetPhysicalDeviceMemoryProperties>(
            gdpa(dev, "vkGetPhysicalDeviceMemoryProperties"));
    }
    if (!get_mp) {
        return false;
    }

    FgVk v{};
    v.gdpa = gdpa;
    v.GetPhysicalDeviceMemoryProperties = get_mp;
    const bool ok =
        load_dev_fn(dev, gdpa, "vkCreateImage", v.CreateImage) &&
        load_dev_fn(dev, gdpa, "vkDestroyImage", v.DestroyImage) &&
        load_dev_fn(dev, gdpa, "vkGetImageMemoryRequirements", v.GetImageMemoryRequirements) &&
        load_dev_fn(dev, gdpa, "vkAllocateMemory", v.AllocateMemory) &&
        load_dev_fn(dev, gdpa, "vkFreeMemory", v.FreeMemory) &&
        load_dev_fn(dev, gdpa, "vkBindImageMemory", v.BindImageMemory) &&
        load_dev_fn(dev, gdpa, "vkCreateImageView", v.CreateImageView) &&
        load_dev_fn(dev, gdpa, "vkDestroyImageView", v.DestroyImageView) &&
        load_dev_fn(dev, gdpa, "vkCreateSampler", v.CreateSampler) &&
        load_dev_fn(dev, gdpa, "vkDestroySampler", v.DestroySampler) &&
        load_dev_fn(dev, gdpa, "vkCreateDescriptorSetLayout", v.CreateDescriptorSetLayout) &&
        load_dev_fn(dev, gdpa, "vkDestroyDescriptorSetLayout", v.DestroyDescriptorSetLayout) &&
        load_dev_fn(dev, gdpa, "vkCreatePipelineLayout", v.CreatePipelineLayout) &&
        load_dev_fn(dev, gdpa, "vkDestroyPipelineLayout", v.DestroyPipelineLayout) &&
        load_dev_fn(dev, gdpa, "vkCreateShaderModule", v.CreateShaderModule) &&
        load_dev_fn(dev, gdpa, "vkDestroyShaderModule", v.DestroyShaderModule) &&
        load_dev_fn(dev, gdpa, "vkCreateComputePipelines", v.CreateComputePipelines) &&
        load_dev_fn(dev, gdpa, "vkDestroyPipeline", v.DestroyPipeline) &&
        load_dev_fn(dev, gdpa, "vkCreateDescriptorPool", v.CreateDescriptorPool) &&
        load_dev_fn(dev, gdpa, "vkDestroyDescriptorPool", v.DestroyDescriptorPool) &&
        load_dev_fn(dev, gdpa, "vkAllocateDescriptorSets", v.AllocateDescriptorSets) &&
        load_dev_fn(dev, gdpa, "vkUpdateDescriptorSets", v.UpdateDescriptorSets) &&
        load_dev_fn(dev, gdpa, "vkCreateCommandPool", v.CreateCommandPool) &&
        load_dev_fn(dev, gdpa, "vkDestroyCommandPool", v.DestroyCommandPool) &&
        load_dev_fn(dev, gdpa, "vkAllocateCommandBuffers", v.AllocateCommandBuffers) &&
        load_dev_fn(dev, gdpa, "vkResetCommandBuffer", v.ResetCommandBuffer) &&
        load_dev_fn(dev, gdpa, "vkBeginCommandBuffer", v.BeginCommandBuffer) &&
        load_dev_fn(dev, gdpa, "vkEndCommandBuffer", v.EndCommandBuffer) &&
        load_dev_fn(dev, gdpa, "vkCreateSemaphore", v.CreateSemaphore) &&
        load_dev_fn(dev, gdpa, "vkDestroySemaphore", v.DestroySemaphore) &&
        load_dev_fn(dev, gdpa, "vkCreateFence", v.CreateFence) &&
        load_dev_fn(dev, gdpa, "vkDestroyFence", v.DestroyFence) &&
        load_dev_fn(dev, gdpa, "vkResetFences", v.ResetFences) &&
        load_dev_fn(dev, gdpa, "vkWaitForFences", v.WaitForFences) &&
        load_dev_fn(dev, gdpa, "vkAcquireNextImageKHR", v.AcquireNextImageKHR) &&
        load_dev_fn(dev, gdpa, "vkQueueSubmit", v.QueueSubmit) &&
        load_dev_fn(dev, gdpa, "vkQueuePresentKHR", v.QueuePresentKHR) &&
        load_dev_fn(dev, gdpa, "vkCmdPipelineBarrier", v.CmdPipelineBarrier) &&
        load_dev_fn(dev, gdpa, "vkCmdBlitImage", v.CmdBlitImage) &&
        load_dev_fn(dev, gdpa, "vkCmdCopyImage", v.CmdCopyImage) &&
        load_dev_fn(dev, gdpa, "vkCmdBindPipeline", v.CmdBindPipeline) &&
        load_dev_fn(dev, gdpa, "vkCmdBindDescriptorSets", v.CmdBindDescriptorSets) &&
        load_dev_fn(dev, gdpa, "vkCmdPushConstants", v.CmdPushConstants) &&
        load_dev_fn(dev, gdpa, "vkCmdDispatch", v.CmdDispatch);
    if (!ok) {
        return false;
    }
    g_fg.vk = v;
    return true;
}

uint32_t find_device_local_mem_type(VkPhysicalDevice phys, uint32_t bits) {
    VkPhysicalDeviceMemoryProperties mp{};
    g_fg.vk.GetPhysicalDeviceMemoryProperties(phys, &mp);
    for (uint32_t i = 0; i < mp.memoryTypeCount; ++i) {
        if ((bits & (1u << i)) && (mp.memoryTypes[i].propertyFlags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT)) {
            return i;
        }
    }
    for (uint32_t i = 0; i < mp.memoryTypeCount; ++i) {
        if (bits & (1u << i)) {
            return i;
        }
    }
    return UINT32_MAX;
}

bool make_fg_image(VkPhysicalDevice phys, VkDevice dev, uint32_t w, uint32_t h, VkFormat fmt,
                   VkImage &img, VkDeviceMemory &mem, VkImageView &view) {
    VkImageCreateInfo ici{VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO};
    ici.imageType = VK_IMAGE_TYPE_2D;
    ici.format = fmt;
    ici.extent = {w, h, 1};
    ici.mipLevels = 1;
    ici.arrayLayers = 1;
    ici.samples = VK_SAMPLE_COUNT_1_BIT;
    ici.tiling = VK_IMAGE_TILING_OPTIMAL;
    ici.usage = VK_IMAGE_USAGE_TRANSFER_SRC_BIT | VK_IMAGE_USAGE_TRANSFER_DST_BIT |
                VK_IMAGE_USAGE_SAMPLED_BIT | VK_IMAGE_USAGE_STORAGE_BIT;
    ici.sharingMode = VK_SHARING_MODE_EXCLUSIVE;
    ici.initialLayout = VK_IMAGE_LAYOUT_UNDEFINED;
    if (g_fg.vk.CreateImage(dev, &ici, nullptr, &img) != VK_SUCCESS) {
        return false;
    }

    VkMemoryRequirements req{};
    g_fg.vk.GetImageMemoryRequirements(dev, img, &req);
    uint32_t mt = find_device_local_mem_type(phys, req.memoryTypeBits);
    if (mt == UINT32_MAX) {
        g_fg.vk.DestroyImage(dev, img, nullptr);
        img = VK_NULL_HANDLE;
        return false;
    }

    VkMemoryAllocateInfo mai{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
    mai.allocationSize = req.size;
    mai.memoryTypeIndex = mt;
    if (g_fg.vk.AllocateMemory(dev, &mai, nullptr, &mem) != VK_SUCCESS) {
        g_fg.vk.DestroyImage(dev, img, nullptr);
        img = VK_NULL_HANDLE;
        return false;
    }
    if (g_fg.vk.BindImageMemory(dev, img, mem, 0) != VK_SUCCESS) {
        g_fg.vk.FreeMemory(dev, mem, nullptr);
        g_fg.vk.DestroyImage(dev, img, nullptr);
        mem = VK_NULL_HANDLE;
        img = VK_NULL_HANDLE;
        return false;
    }

    VkImageViewCreateInfo vci{VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO};
    vci.image = img;
    vci.viewType = VK_IMAGE_VIEW_TYPE_2D;
    vci.format = fmt;
    vci.subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
    if (g_fg.vk.CreateImageView(dev, &vci, nullptr, &view) != VK_SUCCESS) {
        g_fg.vk.FreeMemory(dev, mem, nullptr);
        g_fg.vk.DestroyImage(dev, img, nullptr);
        mem = VK_NULL_HANDLE;
        img = VK_NULL_HANDLE;
        view = VK_NULL_HANDLE;
        return false;
    }
    return true;
}

void barrier_img(VkCommandBuffer cb, VkImage img, VkImageLayout old_l, VkImageLayout new_l) {
    VkImageMemoryBarrier b{VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER};
    b.srcAccessMask = VK_ACCESS_MEMORY_WRITE_BIT | VK_ACCESS_MEMORY_READ_BIT;
    b.dstAccessMask = VK_ACCESS_MEMORY_WRITE_BIT | VK_ACCESS_MEMORY_READ_BIT;
    b.oldLayout = old_l;
    b.newLayout = new_l;
    b.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    b.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    b.image = img;
    b.subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
    g_fg.vk.CmdPipelineBarrier(cb, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT,
                               0, 0, nullptr, 0, nullptr, 1, &b);
}

void destroy_fg() {
    if (!g_fg.dev || !g_fg.vk.gdpa) {
        g_fg.initialized = false;
        g_fg.prev_valid = false;
        return;
    }
    VkDevice d = g_fg.dev;
    auto kill_img = [&](VkImage &i, VkDeviceMemory &m, VkImageView &v) {
        if (v && g_fg.vk.DestroyImageView) g_fg.vk.DestroyImageView(d, v, nullptr), v = VK_NULL_HANDLE;
        if (i && g_fg.vk.DestroyImage) g_fg.vk.DestroyImage(d, i, nullptr), i = VK_NULL_HANDLE;
        if (m && g_fg.vk.FreeMemory) g_fg.vk.FreeMemory(d, m, nullptr), m = VK_NULL_HANDLE;
    };
    kill_img(g_fg.prev_img, g_fg.prev_mem, g_fg.prev_view);
    kill_img(g_fg.curr_img, g_fg.curr_mem, g_fg.curr_view);
    kill_img(g_fg.mv_img, g_fg.mv_mem, g_fg.mv_view);
    kill_img(g_fg.out_img, g_fg.out_mem, g_fg.out_view);
    if (g_fg.sampler && g_fg.vk.DestroySampler) g_fg.vk.DestroySampler(d, g_fg.sampler, nullptr), g_fg.sampler = VK_NULL_HANDLE;
    if (g_fg.pipe_mv && g_fg.vk.DestroyPipeline) g_fg.vk.DestroyPipeline(d, g_fg.pipe_mv, nullptr), g_fg.pipe_mv = VK_NULL_HANDLE;
    if (g_fg.pipe_warp && g_fg.vk.DestroyPipeline) g_fg.vk.DestroyPipeline(d, g_fg.pipe_warp, nullptr), g_fg.pipe_warp = VK_NULL_HANDLE;
    if (g_fg.sm_mv && g_fg.vk.DestroyShaderModule) g_fg.vk.DestroyShaderModule(d, g_fg.sm_mv, nullptr), g_fg.sm_mv = VK_NULL_HANDLE;
    if (g_fg.sm_warp && g_fg.vk.DestroyShaderModule) g_fg.vk.DestroyShaderModule(d, g_fg.sm_warp, nullptr), g_fg.sm_warp = VK_NULL_HANDLE;
    if (g_fg.pl_mv && g_fg.vk.DestroyPipelineLayout) g_fg.vk.DestroyPipelineLayout(d, g_fg.pl_mv, nullptr), g_fg.pl_mv = VK_NULL_HANDLE;
    if (g_fg.pl_warp && g_fg.vk.DestroyPipelineLayout) g_fg.vk.DestroyPipelineLayout(d, g_fg.pl_warp, nullptr), g_fg.pl_warp = VK_NULL_HANDLE;
    if (g_fg.dpool && g_fg.vk.DestroyDescriptorPool) g_fg.vk.DestroyDescriptorPool(d, g_fg.dpool, nullptr), g_fg.dpool = VK_NULL_HANDLE;
    if (g_fg.dsl_mv && g_fg.vk.DestroyDescriptorSetLayout) g_fg.vk.DestroyDescriptorSetLayout(d, g_fg.dsl_mv, nullptr), g_fg.dsl_mv = VK_NULL_HANDLE;
    if (g_fg.dsl_warp && g_fg.vk.DestroyDescriptorSetLayout) g_fg.vk.DestroyDescriptorSetLayout(d, g_fg.dsl_warp, nullptr), g_fg.dsl_warp = VK_NULL_HANDLE;
    if (g_fg.fence && g_fg.vk.DestroyFence) g_fg.vk.DestroyFence(d, g_fg.fence, nullptr), g_fg.fence = VK_NULL_HANDLE;
    if (g_fg.acq_sem && g_fg.vk.DestroySemaphore) g_fg.vk.DestroySemaphore(d, g_fg.acq_sem, nullptr), g_fg.acq_sem = VK_NULL_HANDLE;
    if (g_fg.ren_sem && g_fg.vk.DestroySemaphore) g_fg.vk.DestroySemaphore(d, g_fg.ren_sem, nullptr), g_fg.ren_sem = VK_NULL_HANDLE;
    if (g_fg.cmd_pool && g_fg.vk.DestroyCommandPool) g_fg.vk.DestroyCommandPool(d, g_fg.cmd_pool, nullptr), g_fg.cmd_pool = VK_NULL_HANDLE;
    g_fg.cb = VK_NULL_HANDLE;
    g_fg.dset_mv = VK_NULL_HANDLE;
    g_fg.dset_warp = VK_NULL_HANDLE;
    g_fg.initialized = false;
    g_fg.prev_valid = false;
    g_fg.width = 0;
    g_fg.height = 0;
}

bool make_compute_pipe(VkDevice dev, VkPipelineLayout pl, const uint32_t *spv, size_t spv_bytes,
                       VkShaderModule &sm, VkPipeline &pipe) {
    VkShaderModuleCreateInfo smci{VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO};
    smci.codeSize = spv_bytes;
    smci.pCode = spv;
    if (g_fg.vk.CreateShaderModule(dev, &smci, nullptr, &sm) != VK_SUCCESS) {
        return false;
    }
    VkComputePipelineCreateInfo cpci{VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO};
    cpci.stage.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
    cpci.stage.stage = VK_SHADER_STAGE_COMPUTE_BIT;
    cpci.stage.module = sm;
    cpci.stage.pName = "main";
    cpci.layout = pl;
    return g_fg.vk.CreateComputePipelines(dev, VK_NULL_HANDLE, 1, &cpci, nullptr, &pipe) == VK_SUCCESS;
}

bool init_fg(VkPhysicalDevice phys, VkDevice dev, uint32_t qfam, uint32_t w, uint32_t h) {
    if (g_fg.initialized && g_fg.dev == dev && g_fg.width == w && g_fg.height == h) {
        return true;
    }
    destroy_fg();
    g_fg.dev = dev;
    if (!resolve_fg_vk(dev)) {
        g_fg.failed = true;
        return false;
    }
    g_fg.width = w;
    g_fg.height = h;
    g_fg.mv_w = std::max(1u, (w + 7u) / 8u);
    g_fg.mv_h = std::max(1u, (h + 7u) / 8u);

    if (!make_fg_image(phys, dev, w, h, VK_FORMAT_R8G8B8A8_UNORM, g_fg.prev_img, g_fg.prev_mem, g_fg.prev_view) ||
        !make_fg_image(phys, dev, w, h, VK_FORMAT_R8G8B8A8_UNORM, g_fg.curr_img, g_fg.curr_mem, g_fg.curr_view) ||
        !make_fg_image(phys, dev, g_fg.mv_w, g_fg.mv_h, VK_FORMAT_R16G16_SFLOAT, g_fg.mv_img, g_fg.mv_mem, g_fg.mv_view) ||
        !make_fg_image(phys, dev, w, h, VK_FORMAT_R8G8B8A8_UNORM, g_fg.out_img, g_fg.out_mem, g_fg.out_view)) {
        destroy_fg();
        g_fg.failed = true;
        return false;
    }

    VkSamplerCreateInfo sci{VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO};
    sci.magFilter = VK_FILTER_LINEAR;
    sci.minFilter = VK_FILTER_LINEAR;
    sci.addressModeU = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
    sci.addressModeV = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
    sci.addressModeW = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
    if (g_fg.vk.CreateSampler(dev, &sci, nullptr, &g_fg.sampler) != VK_SUCCESS) {
        destroy_fg();
        g_fg.failed = true;
        return false;
    }

    VkDescriptorSetLayoutBinding b_mv[3] = {
        {0, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, nullptr},
        {1, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, nullptr},
        {2, VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, 1, VK_SHADER_STAGE_COMPUTE_BIT, nullptr},
    };
    VkDescriptorSetLayoutCreateInfo dsl_mv_ci{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO};
    dsl_mv_ci.bindingCount = 3;
    dsl_mv_ci.pBindings = b_mv;

    VkDescriptorSetLayoutBinding b_warp[4] = {
        {0, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, nullptr},
        {1, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, nullptr},
        {2, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, nullptr},
        {3, VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, 1, VK_SHADER_STAGE_COMPUTE_BIT, nullptr},
    };
    VkDescriptorSetLayoutCreateInfo dsl_warp_ci{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO};
    dsl_warp_ci.bindingCount = 4;
    dsl_warp_ci.pBindings = b_warp;

    if (g_fg.vk.CreateDescriptorSetLayout(dev, &dsl_mv_ci, nullptr, &g_fg.dsl_mv) != VK_SUCCESS ||
        g_fg.vk.CreateDescriptorSetLayout(dev, &dsl_warp_ci, nullptr, &g_fg.dsl_warp) != VK_SUCCESS) {
        destroy_fg();
        g_fg.failed = true;
        return false;
    }

    VkPushConstantRange pcr{VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(FgPush)};
    VkPipelineLayoutCreateInfo pl_mv_ci{VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO};
    pl_mv_ci.setLayoutCount = 1;
    pl_mv_ci.pSetLayouts = &g_fg.dsl_mv;
    pl_mv_ci.pushConstantRangeCount = 1;
    pl_mv_ci.pPushConstantRanges = &pcr;

    VkPipelineLayoutCreateInfo pl_warp_ci{VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO};
    pl_warp_ci.setLayoutCount = 1;
    pl_warp_ci.pSetLayouts = &g_fg.dsl_warp;
    pl_warp_ci.pushConstantRangeCount = 1;
    pl_warp_ci.pPushConstantRanges = &pcr;

    if (g_fg.vk.CreatePipelineLayout(dev, &pl_mv_ci, nullptr, &g_fg.pl_mv) != VK_SUCCESS ||
        g_fg.vk.CreatePipelineLayout(dev, &pl_warp_ci, nullptr, &g_fg.pl_warp) != VK_SUCCESS ||
        !make_compute_pipe(dev, g_fg.pl_mv, kBayo2Ps5FgMvSpv, sizeof(kBayo2Ps5FgMvSpv), g_fg.sm_mv, g_fg.pipe_mv) ||
        !make_compute_pipe(dev, g_fg.pl_warp, kBayo2Ps5FgWarpSpv, sizeof(kBayo2Ps5FgWarpSpv), g_fg.sm_warp, g_fg.pipe_warp)) {
        destroy_fg();
        g_fg.failed = true;
        return false;
    }

    VkDescriptorPoolSize ps[2] = {
        {VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 6},
        {VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, 2},
    };
    VkDescriptorPoolCreateInfo dpci{VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO};
    dpci.maxSets = 2;
    dpci.poolSizeCount = 2;
    dpci.pPoolSizes = ps;
    if (g_fg.vk.CreateDescriptorPool(dev, &dpci, nullptr, &g_fg.dpool) != VK_SUCCESS) {
        destroy_fg();
        g_fg.failed = true;
        return false;
    }

    VkDescriptorSetLayout layouts[2] = {g_fg.dsl_mv, g_fg.dsl_warp};
    VkDescriptorSet sets[2]{};
    VkDescriptorSetAllocateInfo dsai{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO};
    dsai.descriptorPool = g_fg.dpool;
    dsai.descriptorSetCount = 2;
    dsai.pSetLayouts = layouts;
    if (g_fg.vk.AllocateDescriptorSets(dev, &dsai, sets) != VK_SUCCESS) {
        destroy_fg();
        g_fg.failed = true;
        return false;
    }
    g_fg.dset_mv = sets[0];
    g_fg.dset_warp = sets[1];

    VkDescriptorImageInfo di_prev{g_fg.sampler, g_fg.prev_view, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL};
    VkDescriptorImageInfo di_curr{g_fg.sampler, g_fg.curr_view, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL};
    VkDescriptorImageInfo di_mv_rw{VK_NULL_HANDLE, g_fg.mv_view, VK_IMAGE_LAYOUT_GENERAL};
    VkDescriptorImageInfo di_mv_ro{g_fg.sampler, g_fg.mv_view, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL};
    VkDescriptorImageInfo di_out{VK_NULL_HANDLE, g_fg.out_view, VK_IMAGE_LAYOUT_GENERAL};

    VkWriteDescriptorSet ws[7]{};
    ws[0] = {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, nullptr, g_fg.dset_mv, 0, 0, 1,
             VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, &di_prev, nullptr, nullptr};
    ws[1] = {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, nullptr, g_fg.dset_mv, 1, 0, 1,
             VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, &di_curr, nullptr, nullptr};
    ws[2] = {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, nullptr, g_fg.dset_mv, 2, 0, 1,
             VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, &di_mv_rw, nullptr, nullptr};
    ws[3] = {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, nullptr, g_fg.dset_warp, 0, 0, 1,
             VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, &di_prev, nullptr, nullptr};
    ws[4] = {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, nullptr, g_fg.dset_warp, 1, 0, 1,
             VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, &di_curr, nullptr, nullptr};
    ws[5] = {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, nullptr, g_fg.dset_warp, 2, 0, 1,
             VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, &di_mv_ro, nullptr, nullptr};
    ws[6] = {VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, nullptr, g_fg.dset_warp, 3, 0, 1,
             VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, &di_out, nullptr, nullptr};
    g_fg.vk.UpdateDescriptorSets(dev, 7, ws, 0, nullptr);

    VkCommandPoolCreateInfo cp{VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
    cp.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    cp.queueFamilyIndex = qfam;
    if (g_fg.vk.CreateCommandPool(dev, &cp, nullptr, &g_fg.cmd_pool) != VK_SUCCESS) {
        destroy_fg();
        g_fg.failed = true;
        return false;
    }
    VkCommandBufferAllocateInfo cbai{VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
    cbai.commandPool = g_fg.cmd_pool;
    cbai.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    cbai.commandBufferCount = 1;
    if (g_fg.vk.AllocateCommandBuffers(dev, &cbai, &g_fg.cb) != VK_SUCCESS) {
        destroy_fg();
        g_fg.failed = true;
        return false;
    }

    VkSemaphoreCreateInfo semci{VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};
    VkFenceCreateInfo fci{VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    if (g_fg.vk.CreateSemaphore(dev, &semci, nullptr, &g_fg.acq_sem) != VK_SUCCESS ||
        g_fg.vk.CreateSemaphore(dev, &semci, nullptr, &g_fg.ren_sem) != VK_SUCCESS ||
        g_fg.vk.CreateFence(dev, &fci, nullptr, &g_fg.fence) != VK_SUCCESS) {
        destroy_fg();
        g_fg.failed = true;
        return false;
    }

    g_fg.initialized = true;
    g_fg.prev_valid = false;
    char msg[160];
    std::snprintf(msg, sizeof(msg), "[bayo2-ps5] FrameGen 2X Coherent 2-Pass RDNA2 ready (%ux%u, MV %ux%u)\n",
                  w, h, g_fg.mv_w, g_fg.mv_h);
    fg_log(msg);
    return true;
}

}  // namespace

extern "C" {

void bayo2_ps5_framegen_set_gdpa(PFN_vkGetDeviceProcAddr gdpa) {
    g_fg_gdpa_override = gdpa;
}

uint32_t bayo2_ps5_framegen_round_refresh_hz(uint32_t rate_mhz) {
    /* Round mHz so 59940 -> 60 Hz and 119880 -> 120 Hz. */
    return (rate_mhz + 500u) / 1000u;
}

int bayo2_ps5_framegen_refresh_allows_2x(uint32_t rate_mhz, int fps_cap) {
    const uint32_t hz = bayo2_ps5_framegen_round_refresh_hz(rate_mhz);
    if (fps_cap <= 30) {
        return hz >= 59u ? 1 : 0;
    }
    return hz >= 119u ? 1 : 0;
}

void bayo2_ps5_framegen_reset(void) {
    g_fg.prev_valid = false;
    g_fg.last_real_ns = 0;
}

void bayo2_ps5_framegen_maybe_present_mid(VkPhysicalDevice phys, VkDevice dev, VkQueue queue, uint32_t qfam,
                                          VkSwapchainKHR swapchain, const VkImage *sc_images, uint32_t sc_image_count,
                                          VkExtent2D sc_extent, VkImage src_img, uint32_t src_w, uint32_t src_h,
                                          VkImageLayout src_layout, const int32_t *crop, uint32_t display_rate_mhz) {
    if (g_fg.failed || !src_img || !swapchain || !sc_images || sc_image_count == 0 ||
        sc_extent.width == 0 || sc_extent.height == 0) {
        return;
    }
    if (src_layout == VK_IMAGE_LAYOUT_UNDEFINED) {
        return;
    }

    const int mode = bayo2_ps5_hud_framegen_mode ? bayo2_ps5_hud_framegen_mode() : 0;
    const int panel_open = bayo2_ps5_settings_panel_open ? bayo2_ps5_settings_panel_open() : 0;
    const int fps_cap = bayo2_ps5_hud_fps_cap ? bayo2_ps5_hud_fps_cap() : 60;
    uint32_t rate_mhz = display_rate_mhz;
    if (rate_mhz == 0u) {
        const uint32_t hz = bayo2_ps5_wsi_get_refresh_hz ? bayo2_ps5_wsi_get_refresh_hz() : 60u;
        rate_mhz = hz * 1000u;
    }

    if (mode == 0 || panel_open || !bayo2_ps5_framegen_refresh_allows_2x(rate_mhz, fps_cap)) {
        g_fg.prev_valid = false;
        g_fg.last_real_ns = fg_monotonic_ns();
        return;
    }

    if (!init_fg(phys, dev, qfam, sc_extent.width, sc_extent.height)) {
        return;
    }

    const uint64_t now_ns = fg_monotonic_ns();
    const uint64_t dt_ns = g_fg.last_real_ns ? (now_ns - g_fg.last_real_ns) : 0;
    g_fg.last_real_ns = now_ns;

    const uint64_t min_dt_ns = (fps_cap <= 30) ? 20500000ULL : 10000000ULL;
    const bool do_interp = g_fg.prev_valid && dt_ns > min_dt_ns && dt_ns < 250000000ULL;

    uint32_t fg_idx = 0;
    bool acquired_mid = false;
    if (do_interp) {
        VkResult ar = g_fg.vk.AcquireNextImageKHR(dev, swapchain, 5000000ULL, g_fg.acq_sem, VK_NULL_HANDLE, &fg_idx);
        if ((ar == VK_SUCCESS || ar == VK_SUBOPTIMAL_KHR) && fg_idx < sc_image_count) {
            acquired_mid = true;
        }
    }

    g_fg.vk.ResetCommandBuffer(g_fg.cb, 0);
    VkCommandBufferBeginInfo bi{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    bi.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    if (g_fg.vk.BeginCommandBuffer(g_fg.cb, &bi) != VK_SUCCESS) {
        return;
    }

    barrier_img(g_fg.cb, src_img, src_layout, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL);
    barrier_img(g_fg.cb, g_fg.curr_img, VK_IMAGE_LAYOUT_UNDEFINED, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL);

    VkImageBlit blit_in{};
    blit_in.srcSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
    blit_in.srcOffsets[1] = {static_cast<int32_t>(src_w), static_cast<int32_t>(src_h), 1};
    if (crop && crop[2] > 0 && crop[3] > 0 && crop[0] + crop[2] <= static_cast<int32_t>(src_w) &&
        crop[1] + crop[3] <= static_cast<int32_t>(src_h)) {
        blit_in.srcOffsets[0] = {crop[0], crop[1], 0};
        blit_in.srcOffsets[1] = {crop[0] + crop[2], crop[1] + crop[3], 1};
    }
    blit_in.dstSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
    blit_in.dstOffsets[1] = {static_cast<int32_t>(g_fg.width), static_cast<int32_t>(g_fg.height), 1};
    g_fg.vk.CmdBlitImage(g_fg.cb, src_img, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL, g_fg.curr_img,
                         VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, 1, &blit_in, VK_FILTER_NEAREST);
    barrier_img(g_fg.cb, src_img, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL, src_layout);

    if (acquired_mid) {
        barrier_img(g_fg.cb, g_fg.curr_img, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
        barrier_img(g_fg.cb, g_fg.mv_img, VK_IMAGE_LAYOUT_UNDEFINED, VK_IMAGE_LAYOUT_GENERAL);

        FgPush pc{1.0f / static_cast<float>(g_fg.width), 1.0f / static_cast<float>(g_fg.height), 0.5f, 0.20f};

        g_fg.vk.CmdBindPipeline(g_fg.cb, VK_PIPELINE_BIND_POINT_COMPUTE, g_fg.pipe_mv);
        g_fg.vk.CmdBindDescriptorSets(g_fg.cb, VK_PIPELINE_BIND_POINT_COMPUTE, g_fg.pl_mv, 0, 1, &g_fg.dset_mv, 0, nullptr);
        g_fg.vk.CmdPushConstants(g_fg.cb, g_fg.pl_mv, VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(pc), &pc);
        g_fg.vk.CmdDispatch(g_fg.cb, (g_fg.mv_w + 7u) / 8u, (g_fg.mv_h + 7u) / 8u, 1);

        barrier_img(g_fg.cb, g_fg.mv_img, VK_IMAGE_LAYOUT_GENERAL, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
        barrier_img(g_fg.cb, g_fg.out_img, VK_IMAGE_LAYOUT_UNDEFINED, VK_IMAGE_LAYOUT_GENERAL);

        g_fg.vk.CmdBindPipeline(g_fg.cb, VK_PIPELINE_BIND_POINT_COMPUTE, g_fg.pipe_warp);
        g_fg.vk.CmdBindDescriptorSets(g_fg.cb, VK_PIPELINE_BIND_POINT_COMPUTE, g_fg.pl_warp, 0, 1, &g_fg.dset_warp, 0, nullptr);
        g_fg.vk.CmdPushConstants(g_fg.cb, g_fg.pl_warp, VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(pc), &pc);
        g_fg.vk.CmdDispatch(g_fg.cb, (g_fg.width + 7u) / 8u, (g_fg.height + 7u) / 8u, 1);

        barrier_img(g_fg.cb, g_fg.out_img, VK_IMAGE_LAYOUT_GENERAL, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL);
        barrier_img(g_fg.cb, sc_images[fg_idx], VK_IMAGE_LAYOUT_UNDEFINED, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL);

        VkImageBlit blit_out{};
        blit_out.srcSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
        blit_out.srcOffsets[1] = {static_cast<int32_t>(g_fg.width), static_cast<int32_t>(g_fg.height), 1};
        blit_out.dstSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
        blit_out.dstOffsets[1] = {static_cast<int32_t>(sc_extent.width), static_cast<int32_t>(sc_extent.height), 1};
        g_fg.vk.CmdBlitImage(g_fg.cb, g_fg.out_img, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL, sc_images[fg_idx],
                             VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, 1, &blit_out, VK_FILTER_NEAREST);
        barrier_img(g_fg.cb, sc_images[fg_idx], VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, VK_IMAGE_LAYOUT_PRESENT_SRC_KHR);

        barrier_img(g_fg.cb, g_fg.curr_img, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL);
    } else {
        barrier_img(g_fg.cb, g_fg.curr_img, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL);
    }

    barrier_img(g_fg.cb, g_fg.prev_img,
                g_fg.prev_valid ? VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL : VK_IMAGE_LAYOUT_UNDEFINED,
                VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL);
    VkImageCopy cp_reg{};
    cp_reg.srcSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
    cp_reg.dstSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
    cp_reg.extent = {g_fg.width, g_fg.height, 1};
    g_fg.vk.CmdCopyImage(g_fg.cb, g_fg.curr_img, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL,
                         g_fg.prev_img, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, 1, &cp_reg);
    barrier_img(g_fg.cb, g_fg.prev_img, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);

    if (g_fg.vk.EndCommandBuffer(g_fg.cb) != VK_SUCCESS) {
        return;
    }

    if (g_fg.vk.ResetFences(dev, 1, &g_fg.fence) != VK_SUCCESS) {
        return;
    }
    VkPipelineStageFlags wait_stage = VK_PIPELINE_STAGE_TRANSFER_BIT;
    VkSubmitInfo si{VK_STRUCTURE_TYPE_SUBMIT_INFO};
    si.commandBufferCount = 1;
    si.pCommandBuffers = &g_fg.cb;
    if (acquired_mid) {
        si.waitSemaphoreCount = 1;
        si.pWaitSemaphores = &g_fg.acq_sem;
        si.pWaitDstStageMask = &wait_stage;
        si.signalSemaphoreCount = 1;
        si.pSignalSemaphores = &g_fg.ren_sem;
    }
    if (g_fg.vk.QueueSubmit(queue, 1, &si, g_fg.fence) == VK_SUCCESS) {
        (void)g_fg.vk.WaitForFences(dev, 1, &g_fg.fence, VK_TRUE, 100000000ULL);
        g_fg.prev_valid = true;
        if (acquired_mid) {
            VkPresentInfoKHR pi{VK_STRUCTURE_TYPE_PRESENT_INFO_KHR};
            pi.waitSemaphoreCount = 1;
            pi.pWaitSemaphores = &g_fg.ren_sem;
            pi.swapchainCount = 1;
            pi.pSwapchains = &swapchain;
            pi.pImageIndices = &fg_idx;
            (void)g_fg.vk.QueuePresentKHR(queue, &pi);
            ++g_fg.fg_frames_presented;
            if (bayo2_ps5_hud_note_fg_frame) {
                bayo2_ps5_hud_note_fg_frame();
            }
            if (!g_fg.logged_active) {
                g_fg.logged_active = true;
                fg_log("[bayo2-ps5] FrameGen 2X Coherent 2-Pass active\n");
            }
        }
    }
}

}  // extern "C"
