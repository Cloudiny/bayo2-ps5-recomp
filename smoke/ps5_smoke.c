/*
 * bayo2-ps5-recomp - Phase 0 Hardware & RADV Smoke Executable (Title ID: PPSA99205)
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Captures:
 *   1. PS5 firmware + DMEM (12,016 MiB) / FMEM (1,024 MiB) + floor 220 MiB + wchar_t==2
 *   2. Static RADV NAVI21 instance & GPU enumeration via vk_icdGetInstanceProcAddr
 *   3. Required extensions (VK_KHR_swapchain, VK_KHR_push_descriptor,
 *      VK_EXT_depth_clip_control, VK_EXT_external_memory_host) + diagnostic extensions
 *   4. Exact vk_caps tuple (float64, sbuf_align, subgroup[4], gather_bits)
 *   5. Live VK_EXT_external_memory_host probe on a 2 MiB DMEM allocation (type 12)
 *      (UMA_ZERO_COPY_OK vs FALLBACK_SHADOW_ON)
 *   6. Bayo2 39-bit VA probes: primary 0x71_0000_0000 and W3 [144 GiB, 256 GiB)
 */

#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define VK_NO_PROTOTYPES
#include <vulkan/vulkan.h>

#include <ps5platform/kernel.h>
#include <ps5platform/klog.h>

#include "port_plat_ps5.h"
#include "port_radv_fixes.h"
#include "bayo2_ps5_va.h"

_Static_assert(BAYO2_PS5_DIRECT_MEM_TYPE == PS5_KERNEL_DIRECT_TYPE_CPU,
               "Bayo2 DMEM type must match PS5_KERNEL_DIRECT_TYPE_CPU (12)");

extern int32_t sceSystemServiceHideSplashScreen(void);
extern int32_t sceKernelUsleep(uint32_t microseconds);
extern PFN_vkVoidFunction vk_icdGetInstanceProcAddr(VkInstance instance, const char *pName);

static FILE *g_log_fp = NULL;

static void close_log_file(void) {
    if (g_log_fp != NULL) {
        fclose(g_log_fp);
        g_log_fp = NULL;
    }
}

static void __attribute__((format(printf, 1, 2))) klog_printf(const char *fmt, ...) {
    char buf[1024];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    sceKernelDebugOutText(0, buf);
    if (g_log_fp != NULL) {
        fputs(buf, g_log_fp);
        fflush(g_log_fp);
    }
}

static bool has_ext_name(const VkExtensionProperties *exts, uint32_t count, const char *name) {
    for (uint32_t i = 0; i < count; ++i) {
        if (strcmp(exts[i].extensionName, name) == 0) {
            return true;
        }
    }
    return false;
}

static uint32_t find_graphics_queue_family(
    PFN_vkGetPhysicalDeviceQueueFamilyProperties pfn_qprops,
    VkPhysicalDevice gpu
) {
    uint32_t count = 0;
    pfn_qprops(gpu, &count, NULL);
    if (count == 0) {
        return UINT32_MAX;
    }
    VkQueueFamilyProperties *qprops =
        (VkQueueFamilyProperties *)calloc(count, sizeof(*qprops));
    if (!qprops) {
        return UINT32_MAX;
    }
    pfn_qprops(gpu, &count, qprops);
    uint32_t chosen = UINT32_MAX;
    for (uint32_t i = 0; i < count; ++i) {
        if ((qprops[i].queueFlags & VK_QUEUE_GRAPHICS_BIT) != 0) {
            chosen = i;
            break;
        }
    }
    free(qprops);
    return chosen;
}

static uint32_t pick_memory_type(uint32_t type_bits) {
    for (uint32_t i = 0; i < 32; ++i) {
        if ((type_bits & (1u << i)) != 0) {
            return i;
        }
    }
    return UINT32_MAX;
}

static bool probe_external_memory_host_dmem(
    VkInstance instance,
    VkPhysicalDevice gpu,
    uint32_t gfx_family,
    uint64_t dmem_total_bytes,
    uint64_t min_align
) {
    PFN_vkCreateDevice pfn_create_dev =
        (PFN_vkCreateDevice)vk_icdGetInstanceProcAddr(instance, "vkCreateDevice");
    PFN_vkGetDeviceProcAddr pfn_get_dev_proc =
        (PFN_vkGetDeviceProcAddr)vk_icdGetInstanceProcAddr(instance, "vkGetDeviceProcAddr");
    if (!pfn_create_dev || !pfn_get_dev_proc || gfx_family == UINT32_MAX) {
        klog_printf("[" PORT_DATA_SLUG "] ext_mem_host probe: FALLBACK_SHADOW_ON (missing device entry points)\n");
        return false;
    }

    const size_t probe_bytes = 2u << 20;
    int64_t phys_addr = 0;
    size_t map_align = (min_align > PS5_KERNEL_PAGE_SIZE) ? (size_t)min_align : PS5_KERNEL_PAGE_SIZE;
    int64_t search_end = (dmem_total_bytes > 0) ? (int64_t)dmem_total_bytes : sceKernelGetDirectMemorySize();

    int32_t rc = sceKernelAllocateDirectMemory(
        0, search_end, probe_bytes, PS5_KERNEL_DIRECT_ALIGNMENT,
        BAYO2_PS5_DIRECT_MEM_TYPE, &phys_addr
    );
    if (rc != 0) {
        klog_printf("[" PORT_DATA_SLUG "] ext_mem_host probe: FALLBACK_SHADOW_ON (alloc DMEM rc=0x%08x)\n", (unsigned)rc);
        return false;
    }

    void *dmem_ptr = NULL;
    rc = sceKernelMapDirectMemory(
        &dmem_ptr, probe_bytes,
        PS5_KERNEL_PROT_CPU_READ | PS5_KERNEL_PROT_CPU_WRITE,
        0, phys_addr, map_align
    );
    if (rc != 0 || !dmem_ptr) {
        klog_printf("[" PORT_DATA_SLUG "] ext_mem_host probe: FALLBACK_SHADOW_ON (map DMEM rc=0x%08x)\n", (unsigned)rc);
        sceKernelReleaseDirectMemory(phys_addr, probe_bytes);
        return false;
    }
    memset(dmem_ptr, 0xA5, 4096);

    float prio = 1.0f;
    VkDeviceQueueCreateInfo qci;
    memset(&qci, 0, sizeof(qci));
    qci.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO;
    qci.queueFamilyIndex = gfx_family;
    qci.queueCount = 1;
    qci.pQueuePriorities = &prio;

    const char *dev_exts[] = {VK_EXT_EXTERNAL_MEMORY_HOST_EXTENSION_NAME};
    VkDeviceCreateInfo dci;
    memset(&dci, 0, sizeof(dci));
    dci.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO;
    dci.queueCreateInfoCount = 1;
    dci.pQueueCreateInfos = &qci;
    dci.enabledExtensionCount = 1;
    dci.ppEnabledExtensionNames = dev_exts;

    VkDevice dev = VK_NULL_HANDLE;
    VkResult vr = pfn_create_dev(gpu, &dci, NULL, &dev);
    if (vr != VK_SUCCESS || dev == VK_NULL_HANDLE) {
        klog_printf("[" PORT_DATA_SLUG "] ext_mem_host probe: FALLBACK_SHADOW_ON (vkCreateDevice=%d)\n", (int)vr);
        sceKernelMunmap(dmem_ptr, probe_bytes);
        sceKernelReleaseDirectMemory(phys_addr, probe_bytes);
        return false;
    }

    PFN_vkGetMemoryHostPointerPropertiesEXT pfn_host_props =
        (PFN_vkGetMemoryHostPointerPropertiesEXT)pfn_get_dev_proc(dev, "vkGetMemoryHostPointerPropertiesEXT");
    PFN_vkCreateBuffer pfn_create_buf =
        (PFN_vkCreateBuffer)pfn_get_dev_proc(dev, "vkCreateBuffer");
    PFN_vkGetBufferMemoryRequirements pfn_buf_reqs =
        (PFN_vkGetBufferMemoryRequirements)pfn_get_dev_proc(dev, "vkGetBufferMemoryRequirements");
    PFN_vkAllocateMemory pfn_alloc_mem =
        (PFN_vkAllocateMemory)pfn_get_dev_proc(dev, "vkAllocateMemory");
    PFN_vkBindBufferMemory pfn_bind_buf =
        (PFN_vkBindBufferMemory)pfn_get_dev_proc(dev, "vkBindBufferMemory");
    PFN_vkDestroyBuffer pfn_destroy_buf =
        (PFN_vkDestroyBuffer)pfn_get_dev_proc(dev, "vkDestroyBuffer");
    PFN_vkFreeMemory pfn_free_mem =
        (PFN_vkFreeMemory)pfn_get_dev_proc(dev, "vkFreeMemory");
    PFN_vkDestroyDevice pfn_destroy_dev =
        (PFN_vkDestroyDevice)pfn_get_dev_proc(dev, "vkDestroyDevice");

    bool uma_ok = false;
    VkBuffer buf = VK_NULL_HANDLE;
    VkDeviceMemory mem = VK_NULL_HANDLE;

    if (pfn_host_props && pfn_create_buf && pfn_buf_reqs && pfn_alloc_mem && pfn_bind_buf) {
        VkMemoryHostPointerPropertiesEXT hp;
        memset(&hp, 0, sizeof(hp));
        hp.sType = VK_STRUCTURE_TYPE_MEMORY_HOST_POINTER_PROPERTIES_EXT;

        const char *fail_step = "vkGetMemoryHostPointerPropertiesEXT";
        vr = pfn_host_props(dev, VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT, dmem_ptr, &hp);
        if (vr == VK_SUCCESS && hp.memoryTypeBits != 0) {
            VkExternalMemoryBufferCreateInfo ext_buf_ci;
            memset(&ext_buf_ci, 0, sizeof(ext_buf_ci));
            ext_buf_ci.sType = VK_STRUCTURE_TYPE_EXTERNAL_MEMORY_BUFFER_CREATE_INFO;
            ext_buf_ci.handleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT;

            VkBufferCreateInfo bci;
            memset(&bci, 0, sizeof(bci));
            bci.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO;
            bci.pNext = &ext_buf_ci;
            bci.size = probe_bytes;
            bci.usage = VK_BUFFER_USAGE_TRANSFER_SRC_BIT | VK_BUFFER_USAGE_STORAGE_BUFFER_BIT;
            bci.sharingMode = VK_SHARING_MODE_EXCLUSIVE;

            fail_step = "vkCreateBuffer";
            vr = pfn_create_buf(dev, &bci, NULL, &buf);
            if (vr == VK_SUCCESS) {
                VkMemoryRequirements reqs;
                pfn_buf_reqs(dev, buf, &reqs);
                uint32_t mtype = pick_memory_type(reqs.memoryTypeBits & hp.memoryTypeBits);
                if (mtype != UINT32_MAX && reqs.size <= probe_bytes) {
                    VkImportMemoryHostPointerInfoEXT imp;
                    memset(&imp, 0, sizeof(imp));
                    imp.sType = VK_STRUCTURE_TYPE_IMPORT_MEMORY_HOST_POINTER_INFO_EXT;
                    imp.handleType = VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT;
                    imp.pHostPointer = dmem_ptr;

                    VkMemoryAllocateInfo mai;
                    memset(&mai, 0, sizeof(mai));
                    mai.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO;
                    mai.pNext = &imp;
                    mai.allocationSize = reqs.size;
                    mai.memoryTypeIndex = mtype;

                    fail_step = "vkAllocateMemory";
                    vr = pfn_alloc_mem(dev, &mai, NULL, &mem);
                    if (vr == VK_SUCCESS) {
                        fail_step = "vkBindBufferMemory";
                        vr = pfn_bind_buf(dev, buf, mem, 0);
                        if (vr == VK_SUCCESS) {
                            uma_ok = true;
                            klog_printf(
                                "[" PORT_DATA_SLUG "] ext_mem_host probe: UMA_ZERO_COPY_OK (ptr=%p align=%llu mtype=%u typeBits=0x%x)\n",
                                dmem_ptr, (unsigned long long)min_align, mtype, hp.memoryTypeBits
                            );
                        }
                    }
                } else {
                    fail_step = "memory_type_or_size";
                }
            }
        }
        if (!uma_ok) {
            klog_printf(
                "[" PORT_DATA_SLUG "] ext_mem_host probe: FALLBACK_SHADOW_ON (step=%s vr=%d typeBits=0x%x)\n",
                fail_step, (int)vr, hp.memoryTypeBits
            );
        }
    } else {
        klog_printf("[" PORT_DATA_SLUG "] ext_mem_host probe: FALLBACK_SHADOW_ON (device proc NULL)\n");
    }

    if (buf != VK_NULL_HANDLE && pfn_destroy_buf) pfn_destroy_buf(dev, buf, NULL);
    if (mem != VK_NULL_HANDLE && pfn_free_mem) pfn_free_mem(dev, mem, NULL);
    if (pfn_destroy_dev) pfn_destroy_dev(dev, NULL);
    sceKernelMunmap(dmem_ptr, probe_bytes);
    sceKernelReleaseDirectMemory(phys_addr, probe_bytes);
    return uma_ok;
}

int main(void) {
    (void)ps5_klog_capture_stderr("[" PORT_DATA_SLUG "] ");
    (void)sceSystemServiceHideSplashScreen();
    g_log_fp = fopen(PORT_PS5_LOG_PATH, "w");

    klog_printf("[" PORT_DATA_SLUG "] ==========================================================\n");
    klog_printf("[" PORT_DATA_SLUG "] ps5-switch-recomp-template Phase 0 Hardware & RADV Smoke (%s)\n", PORT_TITLE_ID);
    klog_printf("[" PORT_DATA_SLUG "] ==========================================================\n");
    klog_printf("[" PORT_DATA_SLUG "] wchar_t size: %zu bytes (UTF-16 expected=2)\n", sizeof(wchar_t));

    struct ps5_kernel_sw_version sw;
    memset(&sw, 0, sizeof(sw));
    sw.size = sizeof(sw);
    if (sceKernelGetSystemSwVersion(&sw) == 0) {
        sw.text[sizeof(sw.text) - 1] = '\0';
        klog_printf("[" PORT_DATA_SLUG "] PS5 Firmware: %s (0x%08x)\n", sw.text, sw.version);
    }

    PortPs5Arena arena;
    if (port_mem_query_arena(&arena)) {
        klog_printf(
            "[" PORT_DATA_SLUG "] Memory (attr3=0x%x swap=%d): direct_total=%llu MiB, direct_free=%llu MiB, "
            "largest=%llu MiB, flexible_free=%llu MiB, ranges=%u, floor_%uMiB=%s\n",
            PORT_PS5_PARAM_ATTR3, PORT_PS5_HAS_SWAP,
            (unsigned long long)(arena.dmem_total_bytes >> 20),
            (unsigned long long)(arena.dmem_free_bytes >> 20),
            (unsigned long long)(arena.dmem_largest_bytes >> 20),
            (unsigned long long)(arena.fmem_free_bytes >> 20),
            arena.free_ranges, arena.floor_mb,
            port_mem_avail_floor_ok(&arena) ? "OK" : "LOW"
        );
    } else {
        memset(&arena, 0, sizeof(arena));
        klog_printf("[" PORT_DATA_SLUG "] WARN: port_mem_query_arena() failed\n");
    }

    PortRadvConfig radv = port_radv_default_config();
    klog_printf(
        "[" PORT_DATA_SLUG "] RADV defaults: gpl=%d feedback_mode=%s replay_threads=%d astc_bc=%d astc_bc1=%d vk_subgroup_pin=%d wave_size=%u cache_dir=%s\n",
        radv.gpl, radv.feedback_mode, radv.replay_threads, radv.astc_bc, radv.astc_bc1,
        radv.vk_subgroup_pin, radv.wave_size, radv.cache_dir
    );
    klog_printf(
        "[" PORT_DATA_SLUG "] Scaffolding probes: display=%d input=%d audio=%d\n",
        port_display_probe_init(), port_input_probe_init(), port_audio_probe_init()
    );

    PFN_vkEnumerateInstanceExtensionProperties pfn_enum_inst_ext =
        (PFN_vkEnumerateInstanceExtensionProperties)vk_icdGetInstanceProcAddr(
            VK_NULL_HANDLE, "vkEnumerateInstanceExtensionProperties");
    PFN_vkCreateInstance pfn_create_inst =
        (PFN_vkCreateInstance)vk_icdGetInstanceProcAddr(VK_NULL_HANDLE, "vkCreateInstance");

    if (!pfn_enum_inst_ext || !pfn_create_inst) {
        klog_printf("[" PORT_DATA_SLUG "] FAIL: vk_icdGetInstanceProcAddr returned NULL\n");
        close_log_file();
        sceKernelUsleep(2000000);
        return 1;
    }

    uint32_t inst_ext_count = 0;
    pfn_enum_inst_ext(NULL, &inst_ext_count, NULL);
    VkExtensionProperties *inst_exts = NULL;
    if (inst_ext_count > 0) {
        inst_exts = (VkExtensionProperties *)calloc(inst_ext_count, sizeof(*inst_exts));
        if (inst_exts) {
            pfn_enum_inst_ext(NULL, &inst_ext_count, inst_exts);
        }
    }
    bool has_khr_surface = inst_exts && has_ext_name(inst_exts, inst_ext_count, VK_KHR_SURFACE_EXTENSION_NAME);
    bool has_khr_display = inst_exts && has_ext_name(inst_exts, inst_ext_count, VK_KHR_DISPLAY_EXTENSION_NAME);
    klog_printf(
        "[" PORT_DATA_SLUG "] Instance extensions=%u (%s=%s, %s=%s)\n",
        inst_ext_count,
        VK_KHR_SURFACE_EXTENSION_NAME, has_khr_surface ? "OK" : "missing",
        VK_KHR_DISPLAY_EXTENSION_NAME, has_khr_display ? "OK" : "missing"
    );

    const char *want_inst_exts[4];
    uint32_t enabled_inst_ext_count = 0;
    if (has_khr_surface) want_inst_exts[enabled_inst_ext_count++] = VK_KHR_SURFACE_EXTENSION_NAME;
    if (has_khr_display) want_inst_exts[enabled_inst_ext_count++] = VK_KHR_DISPLAY_EXTENSION_NAME;

    VkApplicationInfo app_info;
    memset(&app_info, 0, sizeof(app_info));
    app_info.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO;
    app_info.pApplicationName = PORT_SLUG "-ps5-smoke";
    app_info.applicationVersion = VK_MAKE_API_VERSION(0, 0, 5, 2);
    app_info.pEngineName = "ps5-switch-recomp-template";
    app_info.engineVersion = VK_MAKE_API_VERSION(0, 0, 5, 2);
    app_info.apiVersion = VK_API_VERSION_1_3;

    VkInstanceCreateInfo inst_ci;
    memset(&inst_ci, 0, sizeof(inst_ci));
    inst_ci.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO;
    inst_ci.pApplicationInfo = &app_info;
    inst_ci.enabledExtensionCount = enabled_inst_ext_count;
    inst_ci.ppEnabledExtensionNames = enabled_inst_ext_count ? want_inst_exts : NULL;

    VkInstance instance = VK_NULL_HANDLE;
    VkResult vr = pfn_create_inst(&inst_ci, NULL, &instance);
    if (vr != VK_SUCCESS || instance == VK_NULL_HANDLE) {
        klog_printf("[" PORT_DATA_SLUG "] FAIL: vkCreateInstance failed (%d)\n", (int)vr);
        free(inst_exts);
        close_log_file();
        sceKernelUsleep(2000000);
        return 2;
    }

    PFN_vkEnumeratePhysicalDevices pfn_enum_gpus =
        (PFN_vkEnumeratePhysicalDevices)vk_icdGetInstanceProcAddr(instance, "vkEnumeratePhysicalDevices");
    PFN_vkGetPhysicalDeviceProperties2 pfn_gpu_props2 =
        (PFN_vkGetPhysicalDeviceProperties2)vk_icdGetInstanceProcAddr(instance, "vkGetPhysicalDeviceProperties2");
    PFN_vkGetPhysicalDeviceFeatures2 pfn_gpu_feats2 =
        (PFN_vkGetPhysicalDeviceFeatures2)vk_icdGetInstanceProcAddr(instance, "vkGetPhysicalDeviceFeatures2");
    PFN_vkGetPhysicalDeviceQueueFamilyProperties pfn_qprops =
        (PFN_vkGetPhysicalDeviceQueueFamilyProperties)vk_icdGetInstanceProcAddr(instance, "vkGetPhysicalDeviceQueueFamilyProperties");
    PFN_vkEnumerateDeviceExtensionProperties pfn_enum_dev_ext =
        (PFN_vkEnumerateDeviceExtensionProperties)vk_icdGetInstanceProcAddr(instance, "vkEnumerateDeviceExtensionProperties");
    PFN_vkGetPhysicalDeviceDisplayPropertiesKHR pfn_get_displays =
        (PFN_vkGetPhysicalDeviceDisplayPropertiesKHR)vk_icdGetInstanceProcAddr(instance, "vkGetPhysicalDeviceDisplayPropertiesKHR");
    PFN_vkDestroyInstance pfn_destroy_inst =
        (PFN_vkDestroyInstance)vk_icdGetInstanceProcAddr(instance, "vkDestroyInstance");

    uint32_t gpu_count = 0;
    vr = pfn_enum_gpus ? pfn_enum_gpus(instance, &gpu_count, NULL) : VK_ERROR_INITIALIZATION_FAILED;
    int missing_required = 0;

    if (vr == VK_SUCCESS && gpu_count > 0 && pfn_gpu_props2 && pfn_gpu_feats2 && pfn_enum_dev_ext) {
        VkPhysicalDevice gpus[4];
        if (gpu_count > 4) gpu_count = 4;
        pfn_enum_gpus(instance, &gpu_count, gpus);

        VkPhysicalDeviceExternalMemoryHostPropertiesEXT ext_host_props;
        memset(&ext_host_props, 0, sizeof(ext_host_props));
        ext_host_props.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_EXTERNAL_MEMORY_HOST_PROPERTIES_EXT;

        VkPhysicalDeviceSubgroupProperties sg_props;
        memset(&sg_props, 0, sizeof(sg_props));
        sg_props.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_SUBGROUP_PROPERTIES;
        sg_props.pNext = &ext_host_props;

        VkPhysicalDeviceVulkan13Properties p13_props;
        memset(&p13_props, 0, sizeof(p13_props));
        p13_props.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_3_PROPERTIES;
        p13_props.pNext = &sg_props;

        VkPhysicalDeviceProperties2 p2;
        memset(&p2, 0, sizeof(p2));
        p2.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2;
        p2.pNext = &p13_props;
        pfn_gpu_props2(gpus[0], &p2);

        VkPhysicalDeviceVulkan13Features f13;
        memset(&f13, 0, sizeof(f13));
        f13.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_3_FEATURES;

        VkPhysicalDeviceFeatures2 f2;
        memset(&f2, 0, sizeof(f2));
        f2.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2;
        f2.pNext = &f13;
        pfn_gpu_feats2(gpus[0], &f2);

        klog_printf(
            "[" PORT_DATA_SLUG "] GPU[0]: %s (vendor=0x%04x device=0x%04x api=%u.%u.%u)\n",
            p2.properties.deviceName, p2.properties.vendorID, p2.properties.deviceID,
            VK_API_VERSION_MAJOR(p2.properties.apiVersion),
            VK_API_VERSION_MINOR(p2.properties.apiVersion),
            VK_API_VERSION_PATCH(p2.properties.apiVersion)
        );

        /* Compute exact vk_caps tuple matching upstream-pc-recomp's vk_caps.c + gfx_shader.c */
        int cap_float64 = f2.features.shaderFloat64 ? 1 : 0;
        uint32_t raw_sbuf = (uint32_t)p2.properties.limits.minStorageBufferOffsetAlignment;
        uint32_t cap_sbuf_align = (raw_sbuf > 4u) ? raw_sbuf : 0u;
        uint32_t want_sg = PORT_RADV_WAVE_SIZE;
        int pin = (f13.subgroupSizeControl && radv.vk_subgroup_pin &&
                   p13_props.minSubgroupSize <= want_sg && want_sg <= p13_props.maxSubgroupSize) ? 1 : 0;
        VkShaderStageFlags pin_stages = pin ? p13_props.requiredSubgroupSizeStages : 0;
        uint32_t subgroup[4];
        subgroup[0] = (pin_stages & VK_SHADER_STAGE_VERTEX_BIT) ? want_sg : sg_props.subgroupSize;
        subgroup[1] = (pin_stages & VK_SHADER_STAGE_FRAGMENT_BIT) ? want_sg : sg_props.subgroupSize;
        subgroup[2] = (pin_stages & VK_SHADER_STAGE_COMPUTE_BIT) ? want_sg : sg_props.subgroupSize;
        subgroup[3] = (pin_stages & VK_SHADER_STAGE_GEOMETRY_BIT) ? want_sg : sg_props.subgroupSize;
        uint32_t cap_gather_bits =
            (p2.properties.vendorID == 0x10de) ? 0u : p2.properties.limits.subTexelPrecisionBits;

        klog_printf(
            "[" PORT_DATA_SLUG "] vk_caps_json: {\"float64\": %d, \"sbuf_align\": %u, \"subgroup\": [%u, %u, %u, %u], \"gather_bits\": %u}\n",
            cap_float64, cap_sbuf_align, subgroup[0], subgroup[1], subgroup[2], subgroup[3], cap_gather_bits
        );

        uint32_t dev_ext_count = 0;
        pfn_enum_dev_ext(gpus[0], NULL, &dev_ext_count, NULL);
        VkExtensionProperties *dev_exts =
            (VkExtensionProperties *)calloc(dev_ext_count ? dev_ext_count : 1u, sizeof(*dev_exts));
        bool has_ext_mem_host = false;
        if (dev_exts) {
            pfn_enum_dev_ext(gpus[0], NULL, &dev_ext_count, dev_exts);
            klog_printf("[" PORT_DATA_SLUG "] GPU[0] device extensions: %u\n", dev_ext_count);

            static const char *const kRequired[] = {
                VK_KHR_SWAPCHAIN_EXTENSION_NAME,
                VK_KHR_PUSH_DESCRIPTOR_EXTENSION_NAME,
                VK_EXT_DEPTH_CLIP_CONTROL_EXTENSION_NAME,
                VK_EXT_EXTERNAL_MEMORY_HOST_EXTENSION_NAME,
            };
            static const char *const kInspect[] = {
                "VK_EXT_mesh_shader",
                VK_AMD_BUFFER_MARKER_EXTENSION_NAME,
                VK_EXT_DESCRIPTOR_BUFFER_EXTENSION_NAME,
                VK_EXT_MEMORY_BUDGET_EXTENSION_NAME,
                VK_KHR_COMPUTE_SHADER_DERIVATIVES_EXTENSION_NAME,
                VK_EXT_HDR_METADATA_EXTENSION_NAME,
                VK_EXT_GRAPHICS_PIPELINE_LIBRARY_EXTENSION_NAME,
            };

            for (size_t i = 0; i < sizeof(kRequired) / sizeof(kRequired[0]); ++i) {
                bool ok = has_ext_name(dev_exts, dev_ext_count, kRequired[i]);
                klog_printf("[" PORT_DATA_SLUG "]   REQUIRED %-44s : %s\n", kRequired[i], ok ? "OK" : "MISSING");
                if (!ok) ++missing_required;
            }
            for (size_t i = 0; i < sizeof(kInspect) / sizeof(kInspect[0]); ++i) {
                bool ok = has_ext_name(dev_exts, dev_ext_count, kInspect[i]);
                klog_printf("[" PORT_DATA_SLUG "]   INSPECT  %-44s : %s\n", kInspect[i], ok ? "OK" : "missing");
            }
            has_ext_mem_host = has_ext_name(dev_exts, dev_ext_count, VK_EXT_EXTERNAL_MEMORY_HOST_EXTENSION_NAME);
            free(dev_exts);
        } else {
            missing_required = 99;
        }

        if (pfn_get_displays) {
            uint32_t disp_count = 0;
            VkResult dr = pfn_get_displays(gpus[0], &disp_count, NULL);
            klog_printf("[" PORT_DATA_SLUG "] VK_KHR_display count=%u (vr=%d)\n", disp_count, (int)dr);
        }

        if (has_ext_mem_host && pfn_qprops) {
            uint32_t gfx_q = find_graphics_queue_family(pfn_qprops, gpus[0]);
            (void)probe_external_memory_host_dmem(
                instance, gpus[0], gfx_q, arena.dmem_total_bytes,
                (uint64_t)ext_host_props.minImportedHostPointerAlignment
            );
        } else {
            klog_printf("[" PORT_DATA_SLUG "] ext_mem_host probe: FALLBACK_SHADOW_ON (extension absent)\n");
        }
    } else {
        missing_required = 99;
    }

    if (pfn_destroy_inst) pfn_destroy_inst(instance, NULL);
    free(inst_exts);

    /* Probe Bayo2 primary 0x71_0000_0000 guest VA (informational) and W3 [144, 256) GiB layout */
    {
        void *prim_req = (void *)(uintptr_t)BAYO2_PS5_GUEST_BASE_PRIMARY;
        int prim_rc = sceKernelReserveVirtualRange(
            &prim_req, (size_t)BAYO2_PS5_GUEST_SIZE, 0, PORT_PS5_DIRECT_UNIT);
        bool prim_exact = (prim_rc == 0 && (uint64_t)(uintptr_t)prim_req == BAYO2_PS5_GUEST_BASE_PRIMARY);
        klog_printf(
            "[" PORT_DATA_SLUG "] BAYO2_VA primary  @ 0x%010llx (+%llu MiB) : %s (rc=0x%x got=0x%010llx)\n",
            (unsigned long long)BAYO2_PS5_GUEST_BASE_PRIMARY,
            (unsigned long long)(BAYO2_PS5_GUEST_SIZE >> 20),
            prim_exact ? "OK" : "UNAVAILABLE (using W3 fallback)",
            (unsigned)prim_rc,
            (unsigned long long)(uintptr_t)prim_req
        );
        if (prim_rc == 0 && prim_req != NULL) {
            (void)sceKernelMunmap(prim_req, (size_t)BAYO2_PS5_GUEST_SIZE);
        }

        static const struct {
            const char *name;
            uint64_t base;
            uint64_t size;
        } kBayo2W3Regions[] = {
            {"guest",  BAYO2_PS5_GUEST_BASE_W3,  BAYO2_PS5_GUEST_SIZE_W3},
            {"heap",   BAYO2_PS5_HEAP_BASE_W3,   BAYO2_PS5_HEAP_SIZE_W3},
            {"sdk",    BAYO2_PS5_SDK_BASE_W3,    BAYO2_PS5_SDK_SIZE_W3},
            {"alias",  BAYO2_PS5_ALIAS_BASE_W3,  BAYO2_PS5_ALIAS_SIZE_W3},
            {"import", BAYO2_PS5_IMPORT_BASE_W3, BAYO2_PS5_IMPORT_SIZE_W3},
            {"hostfn", BAYO2_PS5_HOSTFN_BASE_W3, BAYO2_PS5_HOSTFN_SIZE_W3},
            {"stack",  BAYO2_PS5_STACK_BASE_W3,  BAYO2_PS5_STACK_SIZE_W3},
        };
        int va_failures = 0;
        for (size_t i = 0; i < sizeof(kBayo2W3Regions) / sizeof(kBayo2W3Regions[0]); ++i) {
            void *req = (void *)(uintptr_t)kBayo2W3Regions[i].base;
            int rc = sceKernelReserveVirtualRange(
                &req, (size_t)kBayo2W3Regions[i].size, 0, PORT_PS5_DIRECT_UNIT);
            bool exact = (rc == 0 && (uint64_t)(uintptr_t)req == kBayo2W3Regions[i].base);
            klog_printf(
                "[" PORT_DATA_SLUG "] BAYO2_VA %-8s @ 0x%010llx (+%llu MiB) : %s (rc=0x%x got=0x%010llx)\n",
                kBayo2W3Regions[i].name,
                (unsigned long long)kBayo2W3Regions[i].base,
                (unsigned long long)(kBayo2W3Regions[i].size >> 20),
                exact ? "OK" : "FAIL",
                (unsigned)rc,
                (unsigned long long)(uintptr_t)req
            );
            if (rc == 0 && req != NULL) {
                (void)sceKernelMunmap(req, (size_t)kBayo2W3Regions[i].size);
            }
            if (!exact) ++va_failures;
        }
        if (va_failures == 0) {
            klog_printf("[" PORT_DATA_SLUG "] BAYO2_VA_LAYOUT_OK (7/7 regions reserved in W3 <=16 GiB)\n");
        } else {
            klog_printf("[" PORT_DATA_SLUG "] BAYO2_VA_LAYOUT_FAIL (failures=%d)\n", va_failures);
            missing_required += va_failures;
        }
    }

    if (missing_required == 0) {
        klog_printf("[" PORT_DATA_SLUG "] PHASE 0 SMOKE PASS: PS5 RADV + Bayo2 VA ready!\n");
    } else {
        klog_printf("[" PORT_DATA_SLUG "] PHASE 0 SMOKE FAIL: missing_required=%d\n", missing_required);
    }

    close_log_file();
    sceKernelUsleep(3000000);
    return missing_required == 0 ? 0 : 3;
}
