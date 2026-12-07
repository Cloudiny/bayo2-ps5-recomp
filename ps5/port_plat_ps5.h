/*
 * ps5-switch-recomp-template — PS5 platform contracts and memory/stack constants.
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef PORT_PLAT_PS5_H
#define PORT_PLAT_PS5_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#if defined(__cplusplus)
static_assert(sizeof(wchar_t) == 2, "PS5 x86_64-sie-ps5 ABI requires 16-bit wchar_t");
#else
_Static_assert(sizeof(wchar_t) == 2, "PS5 x86_64-sie-ps5 ABI requires 16-bit wchar_t");
#endif

#ifndef PORT_SLUG
#define PORT_SLUG "port"
#endif

#ifndef PORT_TITLE
#define PORT_TITLE "Switch Port Template"
#endif

#ifndef PORT_TITLE_ID
#define PORT_TITLE_ID "PPSA99299"
#endif

#ifndef PORT_DATA_SLUG
#define PORT_DATA_SLUG "port-ps5"
#endif

#ifndef PORT_INI_NAME
#define PORT_INI_NAME "port.ini"
#endif

#ifndef PORT_ENV_PREFIX
#define PORT_ENV_PREFIX "PORT"
#endif

#define PORT_PS5_PARAM_ATTR3 0x140040u
#define PORT_PS5_HAS_SWAP 0

#ifndef PORT_PS5_MEM_FLOOR_MB
#define PORT_PS5_MEM_FLOOR_MB 220u
#endif
#define PORT_PS5_DMEM_TOTAL_MB 12016u
#define PORT_PS5_FMEM_TOTAL_MB 1024u
#define PORT_PS5_FMEM_BUDGET_MB 700u

#define PORT_PS5_PAGE_SIZE 0x4000u
#define PORT_PS5_DIRECT_UNIT 0x10000u
#define PORT_PS5_GUEST_VA_LIMIT (1ULL << 39)
#define PORT_PS5_HOST_STACK_B (2u << 20)
#define PORT_PS5_GUEST_STACK_B (4u << 20)
#define PORT_PS5_MIN_STACK_B (256u << 10)

#define PORT_PS5_DATA_ROOT "/data/" PORT_DATA_SLUG
#define PORT_PS5_DATA_MARKER "/app0/" PORT_SLUG "_data_root.txt"
#define PORT_PS5_SAVES_ROOT "/data/" PORT_DATA_SLUG "/saves"
#define PORT_PS5_LOGS_DIR "/data/" PORT_DATA_SLUG "/logs"
#define PORT_PS5_LOG_PATH "/data/" PORT_DATA_SLUG "/logs/" PORT_SLUG ".log"
#define PORT_PS5_KLOG_PATH "/data/" PORT_DATA_SLUG "/logs/" PORT_SLUG "_ps5.log"
#define PORT_PS5_TMP_DIR "/data/" PORT_DATA_SLUG "/tmp"

/* Resolve the active PS5 data root at runtime (/app0/<slug>_data_root.txt marker,
 * <ENV_PREFIX>_PS5_DATA_ROOT env, or storage probe across /mnt/ext1, /mnt/ext0, /mnt/usb0, /data). */
const char *port_ps5_data_root(void);

typedef struct PortPs5Arena {
    uint64_t dmem_total_bytes;
    uint64_t dmem_free_bytes;
    uint64_t dmem_largest_bytes;
    uint64_t fmem_free_bytes;
    uint32_t free_ranges;
    uint32_t floor_mb;
    int floor_ok;
} PortPs5Arena;

typedef struct PortPs5HeapInfo {
    uint64_t mapped_bytes;
    uint64_t peak_bytes;
    uint64_t in_use_bytes;
    uint64_t libc_fallbacks;
    uint32_t arenas;
    uint32_t segments;
} PortPs5HeapInfo;

int port_mem_query_arena(PortPs5Arena *out);
int port_mem_avail_floor_ok(const PortPs5Arena *arena);
int port_mem_query_heap(PortPs5HeapInfo *out);

void port_ps5_init_platform(void);
void port_ps5_set_async_preempt(int enabled);
int port_ps5_get_async_preempt(void);
void port_ps5_set_demand_commit(int enabled);
int port_ps5_get_demand_commit(void);
int port_ps5_mem_back_range(uint64_t addr, uint64_t n, int require_rw);
int port_ps5_mem_back_import(uint64_t addr, uint64_t n);
size_t port_ps5_stack_cap_for_name(const char *name, size_t requested);
int port_ps5_user_save_dir(char *out, size_t cap);
void port_ps5_klog(const char *msg);
void port_ps5_klog_signal_safe(const char *msg);

int port_display_probe_init(void);
int port_input_probe_init(void);
int port_audio_probe_init(void);

#ifdef __cplusplus
}
#endif

#endif /* PORT_PLAT_PS5_H */
