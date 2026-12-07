/*
 * ps5-switch-recomp-template — Frame Generation (FSR 3.1 HUDLess / Neural FG) & FSR4-Lite bridge + watchdog.
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef PORT_FG_BRIDGE_H
#define PORT_FG_BRIDGE_H

#include <stddef.h>
#include <stdint.h>

#ifndef PORT_PS5_ENABLE_NEURAL_FG
#define PORT_PS5_ENABLE_NEURAL_FG 0
#endif

#ifndef PORT_PS5_ENABLE_FSR4_LITE
#define PORT_PS5_ENABLE_FSR4_LITE 0
#endif

#define PORT_WATCHDOG_POLL_MS 2000u
#define PORT_WATCHDOG_STALL_MS 8000u

#ifdef __cplusplus
extern "C" {
#endif

enum PortPs5FgMode {
    PORT_PS5_FG_OFF = 0,
    PORT_PS5_FG_FSR3_HUDLESS = 1,
    PORT_PS5_FG_NEURAL_2X = 2,
    PORT_PS5_FG_NEURAL_3X = 3,
};

enum PortPs5UpscalerMode {
    PORT_PS5_UPSCALE_FSR3 = 0,
    PORT_PS5_UPSCALE_FSR4_LITE = 1,
};

typedef struct PortPs5FgCaps {
    int compute_shader_derivatives;
    int neural_fg_compiled;
    int fsr4_lite_compiled;
    int fsr3_hudless_ready;
    enum PortPs5FgMode default_fg_mode;
    enum PortPs5UpscalerMode default_upscaler;
} PortPs5FgCaps;

typedef struct PortWatchdogState {
    uint64_t last_frame;
    uint64_t last_change_ms;
    int initialized;
    int stalled_reported;
} PortWatchdogState;

int port_fg_bridge_caps(PortPs5FgCaps *out, int compute_shader_derivatives);
enum PortPs5FgMode port_fg_bridge_select_mode(
    enum PortPs5FgMode requested,
    const PortPs5FgCaps *caps
);
enum PortPs5UpscalerMode port_fg_bridge_select_upscaler(
    enum PortPs5UpscalerMode requested,
    const PortPs5FgCaps *caps
);

const char *port_fg_bridge_mode_name(enum PortPs5FgMode mode);
const char *port_fg_bridge_upscaler_name(enum PortPs5UpscalerMode mode);

void port_fg_bridge_set_active_mode(enum PortPs5FgMode mode);
enum PortPs5FgMode port_fg_bridge_get_active_mode(void);
void port_fg_bridge_set_active_upscaler(enum PortPs5UpscalerMode mode);
enum PortPs5UpscalerMode port_fg_bridge_get_active_upscaler(void);

void port_fg_bridge_note_frame(uint64_t frame_count);
uint64_t port_fg_bridge_current_frame(void);

int port_fg_bridge_neural_dispatch(
    uint64_t frame_index,
    enum PortPs5FgMode mode,
    const void *motion_vecs,
    const void *depth_buf,
    const void *color_in,
    void *color_out
);
int port_fg_bridge_fsr4_lite_dispatch(
    uint64_t frame_index,
    const void *color_in,
    const void *depth_buf,
    const void *motion_vecs,
    void *color_out
);

void port_watchdog_init(PortWatchdogState *state);
int port_watchdog_step(PortWatchdogState *state, uint64_t frame_count, uint64_t now_ms);

#if !defined(PORT_PS5_HOST_TEST)
int port_watchdog_start(void);
void port_watchdog_stop(void);
#endif

#ifdef __cplusplus
}
#endif

#endif /* PORT_FG_BRIDGE_H */
