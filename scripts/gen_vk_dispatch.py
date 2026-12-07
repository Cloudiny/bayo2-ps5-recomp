#!/usr/bin/env python3
# ps5-switch-recomp-template — Generate ps5/port_vk_dispatch.c static Vulkan ICD dispatch layer.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Generate ps5/port_vk_dispatch.c with generation-invalidated static Vulkan trampolines."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from builder import UPSTREAM_REPO_NAME  # noqa: E402

DEFAULT_VK_CORE_H = PROJECT_ROOT / "build" / "ps5-headers" / "vulkan" / "vulkan_core.h"
DEFAULT_VMA_H = PROJECT_ROOT / "build" / "ps5-headers" / "vma" / "vk_mem_alloc.h"
DEFAULT_RUNTIME_DIR = PROJECT_ROOT.parent / UPSTREAM_REPO_NAME / "runtime"
DEFAULT_OUT_C = PROJECT_ROOT / "ps5" / "port_vk_dispatch.c"

ESSENTIAL_VK_SYMBOLS: tuple[str, ...] = (
    "vkGetInstanceProcAddr",
    "vkGetDeviceProcAddr",
    "vkCreateInstance",
    "vkDestroyInstance",
    "vkCreateDevice",
    "vkDestroyDevice",
    "vkEnumerateInstanceVersion",
    "vkEnumerateInstanceExtensionProperties",
    "vkEnumerateInstanceLayerProperties",
    "vkGetPhysicalDeviceDisplayPropertiesKHR",
    "vkGetDisplayModePropertiesKHR",
    "vkCreateDisplayPlaneSurfaceKHR",
    "vkGetPhysicalDeviceDisplayPlanePropertiesKHR",
    "vkGetDisplayPlaneSupportedDisplaysKHR",
    "vkGetDisplayPlaneCapabilitiesKHR",
    "vkCreateSwapchainKHR",
    "vkDestroySwapchainKHR",
    "vkGetSwapchainImagesKHR",
    "vkAcquireNextImageKHR",
    "vkAcquireNextImage2KHR",
    "vkQueuePresentKHR",
    "vkGetPhysicalDeviceSurfaceSupportKHR",
    "vkGetPhysicalDeviceSurfaceCapabilitiesKHR",
    "vkGetPhysicalDeviceSurfaceFormatsKHR",
    "vkGetPhysicalDeviceSurfacePresentModesKHR",
    "vkGetPhysicalDeviceSurfaceCapabilities2KHR",
    "vkGetPhysicalDeviceSurfaceFormats2KHR",
    "vkDestroySurfaceKHR",
    "vkCmdPushDescriptorSetKHR",
    "vkGetMemoryHostPointerPropertiesEXT",
    "vkCmdWriteBufferMarkerAMD",
)

VK_PROTO_RE = re.compile(
    r"VKAPI_ATTR\s+([A-Za-z0-9_*\s]+?)\s+VKAPI_CALL\s+(vk[A-Z][A-Za-z0-9_]*)\s*\(([^;]*?)\)\s*;",
    re.MULTILINE | re.DOTALL,
)
VK_IDENT_RE = re.compile(r"\b(vk[A-Z][A-Za-z0-9_]*)\b")
VK_REC_MACRO_RE = re.compile(r"(?:FIXED|IMG_CMD|XFER_CMD|F)\s*\(\s*([A-Z][A-Za-z0-9_]*)\s*,")
PARAM_NAME_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\s*\[[^\]]*\])?$")


def parse_vk_prototypes(header_text: str) -> dict[str, tuple[str, list[tuple[str, str]]]]:
    protos: dict[str, tuple[str, list[tuple[str, str]]]] = {}
    for match in VK_PROTO_RE.finditer(header_text):
        ret = " ".join(match.group(1).split())
        name = match.group(2)
        raw_params = " ".join(match.group(3).split())
        params: list[tuple[str, str]] = []
        if raw_params and raw_params != "void":
            for part in raw_params.split(","):
                decl = part.strip()
                name_match = PARAM_NAME_RE.search(decl)
                if not name_match:
                    raise ValueError(f"Cannot parse parameter {decl!r} in {name}")
                params.append((decl, name_match.group(1)))
        protos[name] = (ret, params)
    return protos


def classify_dispatch_scope(params: list[tuple[str, str]]) -> str:
    if not params:
        return "global"
    first_decl = params[0][0]
    if first_decl.startswith(("VkDevice", "VkQueue", "VkCommandBuffer")):
        return "device"
    if first_decl.startswith(("VkInstance", "VkPhysicalDevice")):
        return "instance"
    return "global"


def collect_needed_vk_symbols(runtime_dir: Path, vma_header: Path, valid_protos: set[str]) -> list[str]:
    needed: set[str] = set(ESSENTIAL_VK_SYMBOLS)
    scan_files: list[Path] = []
    if runtime_dir.is_dir():
        scan_files.extend(sorted(runtime_dir.glob("vk_*.c")))
        scan_files.extend(sorted(runtime_dir.glob("vk_*.cpp")))
        ui_dir = runtime_dir / "ui"
        if ui_dir.is_dir():
            scan_files.extend(sorted(ui_dir.glob("*.cpp")))
        imgui_vk = runtime_dir / "third_party" / "imgui" / "backends" / "imgui_impl_vulkan.cpp"
        if imgui_vk.is_file():
            scan_files.append(imgui_vk)
    if vma_header.is_file():
        scan_files.append(vma_header)

    for path in scan_files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for sym in VK_IDENT_RE.findall(text):
            if sym in valid_protos:
                needed.add(sym)
        if path.name == "vk_rec.c":
            for macro_match in VK_REC_MACRO_RE.finditer(text):
                cmd_sym = "vkCmd" + macro_match.group(1)
                if cmd_sym in valid_protos:
                    needed.add(cmd_sym)

    missing = sorted(s for s in needed if s not in valid_protos)
    if missing:
        raise RuntimeError(f"Requested Vulkan symbols missing from vulkan_core.h: {missing}")
    return sorted(needed)


def _emit_preamble(lines: list[str], cached_syms: list[str]) -> None:
    lines += [
        "/*",
        " * ps5-switch-recomp-template — Auto-generated static Vulkan RADV ICD dispatch layer.",
        " * Generated by scripts/gen_vk_dispatch.py — do not hand-edit.",
        " * SPDX-License-Identifier: GPL-3.0-or-later",
        " */",
        "",
        "#include <stddef.h>",
        "#include <stdint.h>",
        "#include <string.h>",
        "#include <vulkan/vulkan.h>",
        "",
        "extern PFN_vkVoidFunction vk_icdGetInstanceProcAddr(VkInstance instance, const char *pName);",
        "extern void port_fg_bridge_note_frame(uint64_t frame_count) __attribute__((weak));",
        "extern int port_ps5_mem_back_import(uint64_t addr, uint64_t n) __attribute__((weak));",
        "",
        "static VkInstance g_port_vk_instance = VK_NULL_HANDLE;",
        "static VkDevice g_port_vk_device = VK_NULL_HANDLE;",
        "static PFN_vkGetDeviceProcAddr g_port_vk_get_dev_proc = NULL;",
        "",
        "static uint64_t g_port_vk_global_gen = 1u;",
        "static uint64_t g_port_vk_inst_gen = 1u;",
        "static uint64_t g_port_vk_dev_gen = 1u;",
        "static uint64_t g_port_vk_present_frames = 0u;",
        "",
    ]
    for name in cached_syms:
        lines.append(f"static PFN_{name} s_pfn_{name} = NULL;")
        lines.append(f"static uint64_t s_gen_{name} = 0u;")
    lines.append("")
    lines += [
        "void port_vk_dispatch_reset(void);",
        "void port_vk_dispatch_reset(void) {",
        "    __atomic_store_n(&g_port_vk_device, VK_NULL_HANDLE, __ATOMIC_RELEASE);",
        "    __atomic_store_n(&g_port_vk_get_dev_proc, NULL, __ATOMIC_RELEASE);",
        "    __atomic_store_n(&g_port_vk_instance, VK_NULL_HANDLE, __ATOMIC_RELEASE);",
        "    __atomic_add_fetch(&g_port_vk_dev_gen, 1u, __ATOMIC_ACQ_REL);",
        "    __atomic_add_fetch(&g_port_vk_inst_gen, 1u, __ATOMIC_ACQ_REL);",
        "    __atomic_add_fetch(&g_port_vk_global_gen, 1u, __ATOMIC_ACQ_REL);",
        "}",
        "",
        "__attribute__((noinline, cold, unused))",
        "static PFN_vkVoidFunction port_vk_resolve_global(const char *name) {",
        "    return vk_icdGetInstanceProcAddr(VK_NULL_HANDLE, name);",
        "}",
        "",
        "__attribute__((noinline, cold, unused))",
        "static PFN_vkVoidFunction port_vk_resolve_instance(const char *name, VkInstance explicit_inst) {",
        "    VkInstance inst = (explicit_inst != VK_NULL_HANDLE)",
        "                          ? explicit_inst",
        "                          : __atomic_load_n(&g_port_vk_instance, __ATOMIC_ACQUIRE);",
        "    if (inst == VK_NULL_HANDLE) { return NULL; }",
        "    return vk_icdGetInstanceProcAddr(inst, name);",
        "}",
        "",
        "__attribute__((noinline, cold, unused))",
        "static PFN_vkVoidFunction port_vk_resolve_device(const char *name, VkDevice explicit_dev) {",
        "    VkInstance inst = __atomic_load_n(&g_port_vk_instance, __ATOMIC_ACQUIRE);",
        "    VkDevice dev = (explicit_dev != VK_NULL_HANDLE)",
        "                       ? explicit_dev",
        "                       : __atomic_load_n(&g_port_vk_device, __ATOMIC_ACQUIRE);",
        "    PFN_vkGetDeviceProcAddr gdpa = __atomic_load_n(&g_port_vk_get_dev_proc, __ATOMIC_ACQUIRE);",
        "    if (!gdpa && inst != VK_NULL_HANDLE) {",
        '        gdpa = (PFN_vkGetDeviceProcAddr)vk_icdGetInstanceProcAddr(inst, "vkGetDeviceProcAddr");',
        "        if (gdpa) { __atomic_store_n(&g_port_vk_get_dev_proc, gdpa, __ATOMIC_RELEASE); }",
        "    }",
        "    PFN_vkVoidFunction fn = NULL;",
        "    if (gdpa && dev != VK_NULL_HANDLE) { fn = gdpa(dev, name); }",
        "    if (!fn && inst != VK_NULL_HANDLE) { fn = vk_icdGetInstanceProcAddr(inst, name); }",
        "    return fn;",
        "}",
        "",
    ]


def _emit_special_trampoline(lines: list[str], name: str, ret: str, params: list[tuple[str, str]]) -> bool:
    param_decl = ", ".join(p for p, _ in params) if params else "void"
    arg_pass = ", ".join(pn for _, pn in params)

    if name == "vkGetInstanceProcAddr":
        lines += [f"VKAPI_ATTR {ret} VKAPI_CALL {name}({param_decl}) {{", f"    return vk_icdGetInstanceProcAddr({arg_pass});", "}", ""]
        return True
    if name == "vkGetDeviceProcAddr":
        lines += [
            f"VKAPI_ATTR {ret} VKAPI_CALL {name}({param_decl}) {{",
            '    if (pName && strcmp(pName, "vkGetMemoryHostPointerPropertiesEXT") == 0) { return (PFN_vkVoidFunction)&vkGetMemoryHostPointerPropertiesEXT; }',
            '    if (pName && strcmp(pName, "vkAllocateMemory") == 0) { return (PFN_vkVoidFunction)&vkAllocateMemory; }',
            "    PFN_vkGetDeviceProcAddr gdpa = __atomic_load_n(&g_port_vk_get_dev_proc, __ATOMIC_ACQUIRE);",
            "    if (__builtin_expect(!gdpa, 0)) {",
            "        VkInstance inst = __atomic_load_n(&g_port_vk_instance, __ATOMIC_ACQUIRE);",
            "        if (inst != VK_NULL_HANDLE) {",
            '            gdpa = (PFN_vkGetDeviceProcAddr)vk_icdGetInstanceProcAddr(inst, "vkGetDeviceProcAddr");',
            "            if (gdpa) { __atomic_store_n(&g_port_vk_get_dev_proc, gdpa, __ATOMIC_RELEASE); }",
            "        }",
            "    }",
            f"    return gdpa ? gdpa({arg_pass}) : NULL;",
            "}",
            "",
        ]
        return True
    if name == "vkGetMemoryHostPointerPropertiesEXT":
        lines += [
            f"VKAPI_ATTR {ret} VKAPI_CALL {name}({param_decl}) {{",
            "    if (port_ps5_mem_back_import && pHostPointer) {",
            "        if (!port_ps5_mem_back_import((uint64_t)(uintptr_t)pHostPointer, 0x10000ULL)) { return VK_ERROR_INVALID_EXTERNAL_HANDLE; }",
            "    }",
            "    uint64_t cur_gen = __atomic_load_n(&g_port_vk_dev_gen, __ATOMIC_ACQUIRE);",
            "    uint64_t cached_gen = __atomic_load_n(&s_gen_vkGetMemoryHostPointerPropertiesEXT, __ATOMIC_ACQUIRE);",
            "    PFN_vkGetMemoryHostPointerPropertiesEXT fn = (__builtin_expect(cached_gen == cur_gen, 1)) ? __atomic_load_n(&s_pfn_vkGetMemoryHostPointerPropertiesEXT, __ATOMIC_ACQUIRE) : NULL;",
            "    if (__builtin_expect(!fn, 0)) {",
            '        fn = (PFN_vkGetMemoryHostPointerPropertiesEXT)port_vk_resolve_device("vkGetMemoryHostPointerPropertiesEXT", device);',
            "        if (fn && __atomic_load_n(&g_port_vk_dev_gen, __ATOMIC_ACQUIRE) == cur_gen) {",
            "            __atomic_store_n(&s_pfn_vkGetMemoryHostPointerPropertiesEXT, fn, __ATOMIC_RELEASE);",
            "            __atomic_store_n(&s_gen_vkGetMemoryHostPointerPropertiesEXT, cur_gen, __ATOMIC_RELEASE);",
            "        }",
            "    }",
            f"    return fn ? fn({arg_pass}) : VK_ERROR_EXTENSION_NOT_PRESENT;",
            "}",
            "",
        ]
        return True
    if name == "vkAllocateMemory":
        lines += [
            f"VKAPI_ATTR {ret} VKAPI_CALL {name}({param_decl}) {{",
            "    if (port_ps5_mem_back_import && pAllocateInfo) {",
            "        for (const VkBaseInStructure *ext = (const VkBaseInStructure *)pAllocateInfo->pNext; ext; ext = ext->pNext) {",
            "            if (ext->sType == VK_STRUCTURE_TYPE_IMPORT_MEMORY_HOST_POINTER_INFO_EXT) {",
            "                const VkImportMemoryHostPointerInfoEXT *imp = (const VkImportMemoryHostPointerInfoEXT *)ext;",
            "                if (imp->pHostPointer && !port_ps5_mem_back_import((uint64_t)(uintptr_t)imp->pHostPointer, (uint64_t)pAllocateInfo->allocationSize)) {",
            "                    return VK_ERROR_OUT_OF_HOST_MEMORY;",
            "                }",
            "            }",
            "        }",
            "    }",
            "    uint64_t cur_gen = __atomic_load_n(&g_port_vk_dev_gen, __ATOMIC_ACQUIRE);",
            "    uint64_t cached_gen = __atomic_load_n(&s_gen_vkAllocateMemory, __ATOMIC_ACQUIRE);",
            "    PFN_vkAllocateMemory fn = (__builtin_expect(cached_gen == cur_gen, 1)) ? __atomic_load_n(&s_pfn_vkAllocateMemory, __ATOMIC_ACQUIRE) : NULL;",
            "    if (__builtin_expect(!fn, 0)) {",
            '        fn = (PFN_vkAllocateMemory)port_vk_resolve_device("vkAllocateMemory", device);',
            "        if (fn && __atomic_load_n(&g_port_vk_dev_gen, __ATOMIC_ACQUIRE) == cur_gen) {",
            "            __atomic_store_n(&s_pfn_vkAllocateMemory, fn, __ATOMIC_RELEASE);",
            "            __atomic_store_n(&s_gen_vkAllocateMemory, cur_gen, __ATOMIC_RELEASE);",
            "        }",
            "    }",
            f"    return fn ? fn({arg_pass}) : VK_ERROR_EXTENSION_NOT_PRESENT;",
            "}",
            "",
        ]
        return True
    if name == "vkCreateInstance":
        lines += [
            f"VKAPI_ATTR {ret} VKAPI_CALL {name}({param_decl}) {{",
            "    uint64_t cur_gen = __atomic_load_n(&g_port_vk_global_gen, __ATOMIC_ACQUIRE);",
            "    uint64_t cached_gen = __atomic_load_n(&s_gen_vkCreateInstance, __ATOMIC_ACQUIRE);",
            "    PFN_vkCreateInstance fn = (__builtin_expect(cached_gen == cur_gen, 1)) ? __atomic_load_n(&s_pfn_vkCreateInstance, __ATOMIC_ACQUIRE) : NULL;",
            "    if (__builtin_expect(!fn, 0)) {",
            '        fn = (PFN_vkCreateInstance)port_vk_resolve_global("vkCreateInstance");',
            "        if (fn && __atomic_load_n(&g_port_vk_global_gen, __ATOMIC_ACQUIRE) == cur_gen) {",
            "            __atomic_store_n(&s_pfn_vkCreateInstance, fn, __ATOMIC_RELEASE);",
            "            __atomic_store_n(&s_gen_vkCreateInstance, cur_gen, __ATOMIC_RELEASE);",
            "        }",
            "    }",
            "    if (!fn) { return VK_ERROR_INITIALIZATION_FAILED; }",
            f"    VkResult vr = fn({arg_pass});",
            "    if (vr == VK_SUCCESS && pInstance && *pInstance != VK_NULL_HANDLE) {",
            '        PFN_vkGetDeviceProcAddr gdpa = (PFN_vkGetDeviceProcAddr)vk_icdGetInstanceProcAddr(*pInstance, "vkGetDeviceProcAddr");',
            "        __atomic_store_n(&g_port_vk_instance, *pInstance, __ATOMIC_RELEASE);",
            "        __atomic_store_n(&g_port_vk_get_dev_proc, gdpa, __ATOMIC_RELEASE);",
            "        __atomic_add_fetch(&g_port_vk_inst_gen, 1u, __ATOMIC_ACQ_REL);",
            "    }",
            "    return vr;",
            "}",
            "",
        ]
        return True
    if name == "vkDestroyInstance":
        lines += [
            f"VKAPI_ATTR {ret} VKAPI_CALL {name}({param_decl}) {{",
            "    if (instance == VK_NULL_HANDLE) { return; }",
            "    VkInstance cur_inst = __atomic_load_n(&g_port_vk_instance, __ATOMIC_ACQUIRE);",
            "    uint64_t cur_gen = __atomic_load_n(&g_port_vk_inst_gen, __ATOMIC_ACQUIRE);",
            "    uint64_t cached_gen = __atomic_load_n(&s_gen_vkDestroyInstance, __ATOMIC_ACQUIRE);",
            "    PFN_vkDestroyInstance fn = (__builtin_expect(cur_inst == instance && cached_gen == cur_gen, 1)) ? __atomic_load_n(&s_pfn_vkDestroyInstance, __ATOMIC_ACQUIRE) : NULL;",
            '    if (__builtin_expect(!fn, 0)) { fn = (PFN_vkDestroyInstance)port_vk_resolve_instance("vkDestroyInstance", instance); }',
            "    if (fn) { fn(instance, pAllocator); }",
            "    if (__atomic_load_n(&g_port_vk_instance, __ATOMIC_ACQUIRE) == instance) {",
            "        __atomic_store_n(&g_port_vk_device, VK_NULL_HANDLE, __ATOMIC_RELEASE);",
            "        __atomic_store_n(&g_port_vk_get_dev_proc, NULL, __ATOMIC_RELEASE);",
            "        __atomic_store_n(&g_port_vk_instance, VK_NULL_HANDLE, __ATOMIC_RELEASE);",
            "        __atomic_add_fetch(&g_port_vk_dev_gen, 1u, __ATOMIC_ACQ_REL);",
            "        __atomic_add_fetch(&g_port_vk_inst_gen, 1u, __ATOMIC_ACQ_REL);",
            "    }",
            "}",
            "",
        ]
        return True
    if name == "vkCreateDevice":
        lines += [
            f"VKAPI_ATTR {ret} VKAPI_CALL {name}({param_decl}) {{",
            "    uint64_t cur_gen = __atomic_load_n(&g_port_vk_inst_gen, __ATOMIC_ACQUIRE);",
            "    uint64_t cached_gen = __atomic_load_n(&s_gen_vkCreateDevice, __ATOMIC_ACQUIRE);",
            "    PFN_vkCreateDevice fn = (__builtin_expect(cached_gen == cur_gen, 1)) ? __atomic_load_n(&s_pfn_vkCreateDevice, __ATOMIC_ACQUIRE) : NULL;",
            "    if (__builtin_expect(!fn, 0)) {",
            '        fn = (PFN_vkCreateDevice)port_vk_resolve_instance("vkCreateDevice", VK_NULL_HANDLE);',
            "        if (fn && __atomic_load_n(&g_port_vk_inst_gen, __ATOMIC_ACQUIRE) == cur_gen) {",
            "            __atomic_store_n(&s_pfn_vkCreateDevice, fn, __ATOMIC_RELEASE);",
            "            __atomic_store_n(&s_gen_vkCreateDevice, cur_gen, __ATOMIC_RELEASE);",
            "        }",
            "    }",
            "    if (!fn) { return VK_ERROR_INITIALIZATION_FAILED; }",
            f"    VkResult vr = fn({arg_pass});",
            "    if (vr == VK_SUCCESS && pDevice && *pDevice != VK_NULL_HANDLE) {",
            "        VkInstance inst = __atomic_load_n(&g_port_vk_instance, __ATOMIC_ACQUIRE);",
            '        PFN_vkGetDeviceProcAddr gdpa = (inst != VK_NULL_HANDLE) ? (PFN_vkGetDeviceProcAddr)vk_icdGetInstanceProcAddr(inst, "vkGetDeviceProcAddr") : NULL;',
            "        __atomic_store_n(&g_port_vk_get_dev_proc, gdpa, __ATOMIC_RELEASE);",
            "        __atomic_store_n(&g_port_vk_device, *pDevice, __ATOMIC_RELEASE);",
            "        __atomic_add_fetch(&g_port_vk_dev_gen, 1u, __ATOMIC_ACQ_REL);",
            "    }",
            "    return vr;",
            "}",
            "",
        ]
        return True
    if name == "vkDestroyDevice":
        lines += [
            f"VKAPI_ATTR {ret} VKAPI_CALL {name}({param_decl}) {{",
            "    if (device == VK_NULL_HANDLE) { return; }",
            "    VkDevice cur_dev = __atomic_load_n(&g_port_vk_device, __ATOMIC_ACQUIRE);",
            "    uint64_t cur_gen = __atomic_load_n(&g_port_vk_dev_gen, __ATOMIC_ACQUIRE);",
            "    uint64_t cached_gen = __atomic_load_n(&s_gen_vkDestroyDevice, __ATOMIC_ACQUIRE);",
            "    PFN_vkDestroyDevice fn = (__builtin_expect(cur_dev == device && cached_gen == cur_gen, 1)) ? __atomic_load_n(&s_pfn_vkDestroyDevice, __ATOMIC_ACQUIRE) : NULL;",
            '    if (__builtin_expect(!fn, 0)) { fn = (PFN_vkDestroyDevice)port_vk_resolve_device("vkDestroyDevice", device); }',
            "    if (fn) { fn(device, pAllocator); }",
            "    if (__atomic_load_n(&g_port_vk_device, __ATOMIC_ACQUIRE) == device) {",
            "        __atomic_store_n(&g_port_vk_device, VK_NULL_HANDLE, __ATOMIC_RELEASE);",
            "        __atomic_store_n(&g_port_vk_get_dev_proc, NULL, __ATOMIC_RELEASE);",
            "        __atomic_add_fetch(&g_port_vk_dev_gen, 1u, __ATOMIC_ACQ_REL);",
            "    }",
            "}",
            "",
        ]
        return True
    if name == "vkQueuePresentKHR":
        lines += [
            f"VKAPI_ATTR {ret} VKAPI_CALL {name}({param_decl}) {{",
            "    uint64_t cur_gen = __atomic_load_n(&g_port_vk_dev_gen, __ATOMIC_ACQUIRE);",
            "    uint64_t cached_gen = __atomic_load_n(&s_gen_vkQueuePresentKHR, __ATOMIC_ACQUIRE);",
            "    PFN_vkQueuePresentKHR fn = (__builtin_expect(cached_gen == cur_gen, 1)) ? __atomic_load_n(&s_pfn_vkQueuePresentKHR, __ATOMIC_ACQUIRE) : NULL;",
            "    if (__builtin_expect(!fn, 0)) {",
            '        fn = (PFN_vkQueuePresentKHR)port_vk_resolve_device("vkQueuePresentKHR", VK_NULL_HANDLE);',
            "        if (fn && __atomic_load_n(&g_port_vk_dev_gen, __ATOMIC_ACQUIRE) == cur_gen) {",
            "            __atomic_store_n(&s_pfn_vkQueuePresentKHR, fn, __ATOMIC_RELEASE);",
            "            __atomic_store_n(&s_gen_vkQueuePresentKHR, cur_gen, __ATOMIC_RELEASE);",
            "        }",
            "    }",
            f"    VkResult res = fn ? fn({arg_pass}) : VK_ERROR_EXTENSION_NOT_PRESENT;",
            "    if ((res == VK_SUCCESS || res == VK_SUBOPTIMAL_KHR) && port_fg_bridge_note_frame) {",
            "        port_fg_bridge_note_frame(__atomic_add_fetch(&g_port_vk_present_frames, 1u, __ATOMIC_RELAXED));",
            "    }",
            "    return res;",
            "}",
            "",
        ]
        return True
    return False


def _emit_generic_trampoline(lines: list[str], name: str, ret: str, params: list[tuple[str, str]]) -> None:
    param_decl = ", ".join(p for p, _ in params) if params else "void"
    arg_pass = ", ".join(pn for _, pn in params)
    scope = classify_dispatch_scope(params)
    pfn_type = f"PFN_{name}"
    if scope == "device":
        gen_var = "g_port_vk_dev_gen"
        explicit_dev = params[0][1] if params[0][0].startswith("VkDevice ") else "VK_NULL_HANDLE"
        resolve_call = f'({pfn_type})port_vk_resolve_device("{name}", {explicit_dev})'
    elif scope == "instance":
        gen_var = "g_port_vk_inst_gen"
        explicit_inst = params[0][1] if params[0][0].startswith("VkInstance ") else "VK_NULL_HANDLE"
        resolve_call = f'({pfn_type})port_vk_resolve_instance("{name}", {explicit_inst})'
    else:
        gen_var = "g_port_vk_global_gen"
        resolve_call = f'({pfn_type})port_vk_resolve_global("{name}")'

    lines += [
        f"VKAPI_ATTR {ret} VKAPI_CALL {name}({param_decl}) {{",
        f"    uint64_t cur_gen = __atomic_load_n(&{gen_var}, __ATOMIC_ACQUIRE);",
        f"    uint64_t cached_gen = __atomic_load_n(&s_gen_{name}, __ATOMIC_ACQUIRE);",
        f"    {pfn_type} fn = (__builtin_expect(cached_gen == cur_gen, 1)) ? __atomic_load_n(&s_pfn_{name}, __ATOMIC_ACQUIRE) : NULL;",
        "    if (__builtin_expect(!fn, 0)) {",
        f"        fn = {resolve_call};",
        f"        if (fn && __atomic_load_n(&{gen_var}, __ATOMIC_ACQUIRE) == cur_gen) {{",
        f"            __atomic_store_n(&s_pfn_{name}, fn, __ATOMIC_RELEASE);",
        f"            __atomic_store_n(&s_gen_{name}, cur_gen, __ATOMIC_RELEASE);",
        "        }",
        "    }",
    ]
    if ret == "void":
        lines.append(f"    if (fn) {{ fn({arg_pass}); }}")
    elif ret == "VkResult":
        lines.append(f"    return fn ? fn({arg_pass}) : VK_ERROR_EXTENSION_NOT_PRESENT;")
    else:
        lines.append(f"    return fn ? fn({arg_pass}) : ({ret})0;")
    lines += ["}", ""]


def generate_dispatch_c(
    vk_core_h: Path = DEFAULT_VK_CORE_H,
    vma_h: Path = DEFAULT_VMA_H,
    runtime_dir: Path = DEFAULT_RUNTIME_DIR,
    out_c: Path = DEFAULT_OUT_C,
) -> tuple[Path, int]:
    if not vk_core_h.is_file():
        raise FileNotFoundError(f"Missing vulkan_core.h at {vk_core_h}")
    protos = parse_vk_prototypes(vk_core_h.read_text(encoding="utf-8"))
    needed = collect_needed_vk_symbols(runtime_dir, vma_h, set(protos))
    cached_syms = [name for name in needed if name not in ("vkGetInstanceProcAddr", "vkGetDeviceProcAddr")]
    lines: list[str] = []
    _emit_preamble(lines, cached_syms)
    for name in needed:
        ret, params = protos[name]
        if not _emit_special_trampoline(lines, name, ret, params):
            _emit_generic_trampoline(lines, name, ret, params)
    out_c.parent.mkdir(parents=True, exist_ok=True)
    out_c.write_text("\n".join(lines), encoding="utf-8")
    return out_c, len(needed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate ps5/port_vk_dispatch.c static Vulkan ICD dispatch.")
    parser.add_argument("--vk-core", type=Path, default=DEFAULT_VK_CORE_H)
    parser.add_argument("--vma-header", type=Path, default=DEFAULT_VMA_H)
    parser.add_argument("--runtime-dir", type=Path, default=DEFAULT_RUNTIME_DIR)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_C)
    args = parser.parse_args(argv)
    out_path, count = generate_dispatch_c(
        vk_core_h=args.vk_core,
        vma_h=args.vma_header,
        runtime_dir=args.runtime_dir,
        out_c=args.out,
    )
    print(f"[ok] Generated {count} Vulkan ICD trampolines -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
