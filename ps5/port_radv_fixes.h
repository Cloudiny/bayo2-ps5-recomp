/*
 * ps5-switch-recomp-template — RADV NAVI21 default configuration guards for PS5.
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef PORT_RADV_FIXES_H
#define PORT_RADV_FIXES_H

#include <stdint.h>
#include "port_plat_ps5.h"

#ifdef __cplusplus
extern "C" {
#endif

#define PORT_RADV_GPL 0
#define PORT_RADV_FEEDBACK_MODE "restart"
#define PORT_RADV_REPLAY_THREADS 0
#define PORT_RADV_ASTC_BC 1
#define PORT_RADV_ASTC_BC1 1
#define PORT_RADV_VK_SUBGROUP_PIN 1
#define PORT_RADV_WAVE_SIZE 32u
#define PORT_RADV_CACHE_DIR "/data/" PORT_DATA_SLUG "/mesa-cache"

typedef struct PortRadvConfig {
    int gpl;
    const char *feedback_mode;
    int replay_threads;
    int astc_bc;
    int astc_bc1;
    int vk_subgroup_pin;
    uint32_t wave_size;
    const char *cache_dir;
} PortRadvConfig;

static inline PortRadvConfig port_radv_default_config(void) {
    PortRadvConfig cfg = {
        .gpl = PORT_RADV_GPL,
        .feedback_mode = PORT_RADV_FEEDBACK_MODE,
        .replay_threads = PORT_RADV_REPLAY_THREADS,
        .astc_bc = PORT_RADV_ASTC_BC,
        .astc_bc1 = PORT_RADV_ASTC_BC1,
        .vk_subgroup_pin = PORT_RADV_VK_SUBGROUP_PIN,
        .wave_size = PORT_RADV_WAVE_SIZE,
        .cache_dir = PORT_RADV_CACHE_DIR,
    };
    return cfg;
}

#ifdef __cplusplus
}
#endif

#endif /* PORT_RADV_FIXES_H */
