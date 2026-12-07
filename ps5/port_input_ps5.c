/*
 * ps5-switch-recomp-template — PS5 DualSense 1P/2P + SixAxis input backend (libScePad).
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Drives up to 2 DualSense controllers via libSceUserService + libScePad:
 *   - Slot 0 (Player 1): initial signed-in PS5 user
 *   - Slot 1 (Player 2): second signed-in PS5 user for local co-op
 * Exposes verified PS5 ScePadData SixAxis offsets (acceleration @ 0x1C,
 * angularVelocity @ 0x28), Touchpad + Options menu combo, L3 + R3 overlay
 * combo, analog sticks/triggers, and two-motor rumble.
 */
#include "port_plat_ps5.h"

#include <fcntl.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

/* ---- PS5 libSceUserService & libScePad ABI declarations (in exported.txt) ---- */

typedef struct PortPs5UserIdList {
    int32_t user_id[4];
} PortPs5UserIdList;

typedef struct PortPs5PadVec3 {
    float x;
    float y;
    float z;
} PortPs5PadVec3;

typedef struct PortPs5PadQuat {
    float x;
    float y;
    float z;
    float w;
} PortPs5PadQuat;

/* Verified PS5 libScePad ScePadData binary layout (120 bytes):
 *   orientation @ 0x0C, acceleration @ 0x1C, angular_velocity @ 0x28,
 *   touch_data @ 0x34, connected @ 0x4C, timestamp_us @ 0x50. */
typedef struct PortPs5PadData {
    uint32_t buttons;
    uint8_t lx;
    uint8_t ly;
    uint8_t rx;
    uint8_t ry;
    uint8_t l2;
    uint8_t r2;
    uint8_t pad0[2];
    PortPs5PadQuat orientation;
    PortPs5PadVec3 acceleration;
    PortPs5PadVec3 angular_velocity;
    uint8_t touch_data[24];
    int32_t connected;
    uint64_t timestamp_us;
    uint8_t extension[16];
    uint8_t connected_count;
    uint8_t reserved[15];
} PortPs5PadData;

_Static_assert(offsetof(PortPs5PadData, orientation) == 0x0C, "ScePadData.orientation @ 0x0C");
_Static_assert(offsetof(PortPs5PadData, acceleration) == 0x1C, "ScePadData.acceleration @ 0x1C");
_Static_assert(offsetof(PortPs5PadData, angular_velocity) == 0x28, "ScePadData.angularVelocity @ 0x28");
_Static_assert(offsetof(PortPs5PadData, touch_data) == 0x34, "ScePadData.touchData @ 0x34");
_Static_assert(offsetof(PortPs5PadData, connected) == 0x4C, "ScePadData.connected @ 0x4C");
_Static_assert(offsetof(PortPs5PadData, timestamp_us) == 0x50, "ScePadData.timestamp @ 0x50");
_Static_assert(offsetof(PortPs5PadData, connected_count) == 0x68, "ScePadData.connectedCount @ 0x68");
_Static_assert(sizeof(PortPs5PadData) == 120, "ScePadData size == 120 bytes");

typedef struct PortPs5PadVibration {
    uint8_t large_motor;
    uint8_t small_motor;
} PortPs5PadVibration;

extern int32_t sceUserServiceInitialize(const void *params);
extern int32_t sceUserServiceGetInitialUser(int32_t *user_id);
extern int32_t sceUserServiceGetLoginUserIdList(PortPs5UserIdList *list);
extern int32_t scePadInit(void);
extern int32_t scePadOpen(int32_t user_id, int32_t type, int32_t index, const void *param);
extern int32_t scePadGetHandle(int32_t user_id, int32_t type, int32_t index);
extern int32_t scePadClose(int32_t handle);
extern int32_t scePadReadState(int32_t handle, void *data);
extern int32_t scePadSetVibration(int32_t handle, const void *param);
extern int32_t scePadSetVibrationMode(int32_t handle, int32_t mode);
extern int32_t scePadSetMotionSensorState(int32_t handle, bool enable);

extern void rt_log(const char *fmt, ...) __attribute__((weak, format(printf, 1, 2)));
static void pad_log_line(const char *msg) {
    if (rt_log != NULL && msg != NULL) {
        rt_log("%s", msg);
    }
}

enum {
    PORT_PAD_MAX_PLAYERS = 2,
    PORT_PAD_VIBRATION_COMPATIBLE = 2,

    PORT_PS5_BTN_CREATE   = 0x00000001u,
    PORT_PS5_BTN_L3       = 0x00000002u,
    PORT_PS5_BTN_R3       = 0x00000004u,
    PORT_PS5_BTN_OPTIONS  = 0x00000008u,
    PORT_PS5_BTN_UP       = 0x00000010u,
    PORT_PS5_BTN_RIGHT    = 0x00000020u,
    PORT_PS5_BTN_DOWN     = 0x00000040u,
    PORT_PS5_BTN_LEFT     = 0x00000080u,
    PORT_PS5_BTN_L2       = 0x00000100u,
    PORT_PS5_BTN_R2       = 0x00000200u,
    PORT_PS5_BTN_L1       = 0x00000400u,
    PORT_PS5_BTN_R1       = 0x00000800u,
    PORT_PS5_BTN_TRIANGLE = 0x00001000u,
    PORT_PS5_BTN_CIRCLE   = 0x00002000u,
    PORT_PS5_BTN_CROSS    = 0x00004000u,
    PORT_PS5_BTN_SQUARE   = 0x00008000u,
    PORT_PS5_BTN_TOUCHPAD = 0x00100000u
};

typedef struct PortPadSlot {
    int32_t user_id;
    int32_t handle;
    int connected;
    int motion_enabled;
    uint64_t motion_retry_ns;
    int rumble_active;
    uint64_t rumble_end_ns;
    PortPs5PadData state;
} PortPadSlot;

static pthread_mutex_t g_pad_lock = PTHREAD_MUTEX_INITIALIZER;
static _Atomic int g_pad_initialized = 0;
static PortPadSlot g_slots[PORT_PAD_MAX_PLAYERS];

/* Optional live test input injection via /data/port-ps5/cmd_input.txt (no-op when absent). */
static uint32_t g_inject_buttons = 0u;
static int16_t g_inject_axes[6] = {0, 0, 0, 0, 0, 0};
static int g_inject_axes_active = 0;
static uint64_t g_inject_until_ns = 0u;
static uint64_t g_inject_keepalive_ns = 0u;
static uint64_t g_inject_last_check_ns = 0u;

static uint32_t pad_parse_btn_token(const char *tok) {
    if (!tok || !*tok) return 0u;
    if (strcmp(tok, "CROSS") == 0 || strcmp(tok, "X") == 0) return PORT_PS5_BTN_CROSS;
    if (strcmp(tok, "CIRCLE") == 0 || strcmp(tok, "O") == 0) return PORT_PS5_BTN_CIRCLE;
    if (strcmp(tok, "SQUARE") == 0) return PORT_PS5_BTN_SQUARE;
    if (strcmp(tok, "TRIANGLE") == 0) return PORT_PS5_BTN_TRIANGLE;
    if (strcmp(tok, "UP") == 0) return PORT_PS5_BTN_UP;
    if (strcmp(tok, "DOWN") == 0) return PORT_PS5_BTN_DOWN;
    if (strcmp(tok, "LEFT") == 0) return PORT_PS5_BTN_LEFT;
    if (strcmp(tok, "RIGHT") == 0) return PORT_PS5_BTN_RIGHT;
    if (strcmp(tok, "OPTIONS") == 0 || strcmp(tok, "START") == 0) return PORT_PS5_BTN_OPTIONS;
    if (strcmp(tok, "CREATE") == 0 || strcmp(tok, "SELECT") == 0) return PORT_PS5_BTN_CREATE;
    if (strcmp(tok, "TOUCHPAD") == 0) return PORT_PS5_BTN_TOUCHPAD;
    if (strcmp(tok, "L1") == 0) return PORT_PS5_BTN_L1;
    if (strcmp(tok, "R1") == 0) return PORT_PS5_BTN_R1;
    if (strcmp(tok, "L2") == 0) return PORT_PS5_BTN_L2;
    if (strcmp(tok, "R2") == 0) return PORT_PS5_BTN_R2;
    if (strcmp(tok, "L3") == 0) return PORT_PS5_BTN_L3;
    if (strcmp(tok, "R3") == 0) return PORT_PS5_BTN_R3;
    return (uint32_t)strtoul(tok, NULL, 0);
}

extern const char *port_ps5_data_root(void) __attribute__((weak));

static const char *ps5_input_data_root(void) {
    return port_ps5_data_root ? port_ps5_data_root() : PORT_PS5_DATA_ROOT;
}

static void pad_poll_cmd_input_locked(uint64_t now_ns) {
    if (g_inject_until_ns != 0u && now_ns >= g_inject_until_ns) {
        g_inject_buttons = 0u;
        memset(g_inject_axes, 0, sizeof(g_inject_axes));
        g_inject_axes_active = 0;
        g_inject_until_ns = 0u;
    }
    if (now_ns < g_inject_last_check_ns + 150000000ULL) {
        return;
    }
    g_inject_last_check_ns = now_ns;
    char cmd_path[320];
    snprintf(cmd_path, sizeof(cmd_path), "%s/cmd_input.txt", ps5_input_data_root());
    int fd = open(cmd_path, O_RDONLY);
    if (fd < 0) {
        return;
    }
    char buf[128];
    ssize_t n = read(fd, buf, sizeof(buf) - 1u);
    (void)close(fd);
    (void)unlink(cmd_path);
    if (n <= 0) {
        return;
    }
    buf[n] = '\0';
    char tok[64] = {0};
    int a1 = 0, a2 = 0;
    unsigned hold_ms = 250u;
    if (sscanf(buf, "%63s %d %d %u", tok, &a1, &a2, &hold_ms) >= 3 &&
        (strcmp(tok, "STICK_L") == 0 || strcmp(tok, "STICK_R") == 0)) {
        if (hold_ms < 30u) hold_ms = 30u;
        if (hold_ms > 10000u) hold_ms = 10000u;
        memset(g_inject_axes, 0, sizeof(g_inject_axes));
        if (strcmp(tok, "STICK_L") == 0) {
            g_inject_axes[0] = (int16_t)a1;
            g_inject_axes[1] = (int16_t)a2;
        } else {
            g_inject_axes[2] = (int16_t)a1;
            g_inject_axes[3] = (int16_t)a2;
        }
        g_inject_buttons = 0u;
        g_inject_axes_active = 1;
        g_inject_until_ns = now_ns + (uint64_t)hold_ms * 1000000ULL;
        g_inject_keepalive_ns = g_inject_until_ns + 15000000000ULL;
        char msg[160];
        (void)snprintf(msg, sizeof(msg), "ps5-pad: injected %s (%d,%d) for %ums",
                       tok, a1, a2, hold_ms);
        pad_log_line(msg);
        return;
    }
    hold_ms = 250u;
    if (sscanf(buf, "%63s %u", tok, &hold_ms) >= 1) {
        uint32_t mask = pad_parse_btn_token(tok);
        if (hold_ms < 30u) hold_ms = 30u;
        if (hold_ms > 5000u) hold_ms = 5000u;
        if (mask != 0u) {
            memset(g_inject_axes, 0, sizeof(g_inject_axes));
            g_inject_axes_active = 0;
            g_inject_buttons = mask;
            g_inject_until_ns = now_ns + (uint64_t)hold_ms * 1000000ULL;
            g_inject_keepalive_ns = g_inject_until_ns + 15000000000ULL;
            char msg[128];
            (void)snprintf(msg, sizeof(msg), "ps5-pad: injected %s (0x%x) for %ums",
                           tok, mask, hold_ms);
            pad_log_line(msg);
        }
    }
}

static uint64_t pad_now_ns(void) {
    struct timespec ts;
    memset(&ts, 0, sizeof(ts));
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0u;
    }
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static void pad_slot_reset(PortPadSlot *slot) {
    memset(slot, 0, sizeof(*slot));
    slot->user_id = -1;
    slot->handle = -1;
    slot->state.lx = 128u;
    slot->state.ly = 128u;
    slot->state.rx = 128u;
    slot->state.ry = 128u;
}

static int pad_open_slot_locked(int idx, int32_t uid) {
    if (idx < 0 || idx >= PORT_PAD_MAX_PLAYERS || uid < 0) {
        return 0;
    }
    PortPadSlot *slot = &g_slots[idx];
    pad_slot_reset(slot);

    int32_t handle = scePadOpen(uid, 0, 0, NULL);
    if (handle < 0) {
        handle = scePadGetHandle(uid, 0, 0);
    }
    if (handle < 0) {
        return 0;
    }

    slot->user_id = uid;
    slot->handle = handle;
    slot->connected = 1;
    (void)scePadSetVibrationMode(handle, PORT_PAD_VIBRATION_COMPATIBLE);
    if (scePadSetMotionSensorState(handle, true) == 0) {
        slot->motion_enabled = 1;
    }

    PortPs5PadData initial;
    memset(&initial, 0, sizeof(initial));
    if (scePadReadState(handle, &initial) == 0) {
        slot->state = initial;
        slot->connected = initial.connected != 0;
    }

    if (rt_log != NULL) {
        rt_log("ps5-pad: opened DualSense slot %d (user=%d handle=%#x motion=%d)",
               idx, (int)uid, (unsigned)handle, slot->motion_enabled);
    }
    return 1;
}

static void pad_close_slot_locked(int idx) {
    if (idx < 0 || idx >= PORT_PAD_MAX_PLAYERS) {
        return;
    }
    PortPadSlot *slot = &g_slots[idx];
    if (slot->handle >= 0) {
        PortPs5PadVibration zero = {0u, 0u};
        (void)scePadSetVibration(slot->handle, &zero);
        (void)scePadClose(slot->handle);
    }
    pad_slot_reset(slot);
}

static void pad_rescan_locked(void) {
    PortPs5UserIdList list;
    list.user_id[0] = -1;
    list.user_id[1] = -1;
    list.user_id[2] = -1;
    list.user_id[3] = -1;

    if (sceUserServiceGetLoginUserIdList(&list) < 0) {
        return;
    }

    /* Release secondary player slots whose users signed out. */
    for (int s = 1; s < PORT_PAD_MAX_PLAYERS; ++s) {
        if (g_slots[s].handle < 0) {
            continue;
        }
        int present = 0;
        for (int i = 0; i < 4; ++i) {
            if (list.user_id[i] >= 0 && list.user_id[i] == g_slots[s].user_id) {
                present = 1;
                break;
            }
        }
        if (!present) {
            pad_close_slot_locked(s);
        }
    }

    /* Assign newly logged-in users to free slots (Player 1 fallback + Player 2 co-op). */
    for (int i = 0; i < 4; ++i) {
        const int32_t uid = list.user_id[i];
        if (uid < 0) {
            continue;
        }
        int assigned = 0;
        for (int s = 0; s < PORT_PAD_MAX_PLAYERS; ++s) {
            if (g_slots[s].handle >= 0 && g_slots[s].user_id == uid) {
                assigned = 1;
                break;
            }
        }
        if (assigned) {
            continue;
        }
        for (int s = 0; s < PORT_PAD_MAX_PLAYERS; ++s) {
            if (g_slots[s].handle < 0) {
                (void)pad_open_slot_locked(s, uid);
                break;
            }
        }
    }
}

int port_input_probe_init(void) {
    return 1;
}

int port_pad_init(void) {
    pthread_mutex_lock(&g_pad_lock);
    if (!atomic_load_explicit(&g_pad_initialized, memory_order_acquire)) {
        for (int s = 0; s < PORT_PAD_MAX_PLAYERS; ++s) {
            pad_slot_reset(&g_slots[s]);
        }
        (void)sceUserServiceInitialize(NULL);
        (void)scePadInit();

        int32_t initial_uid = -1;
        if (sceUserServiceGetInitialUser(&initial_uid) >= 0 && initial_uid >= 0) {
            (void)pad_open_slot_locked(0, initial_uid);
        }
        pad_rescan_locked();
        atomic_store_explicit(&g_pad_initialized, 1, memory_order_release);
    }
    const int ok = (g_slots[0].handle >= 0 || g_slots[1].handle >= 0) ? 1 : 0;
    pthread_mutex_unlock(&g_pad_lock);
    return ok;
}

void port_pad_rescan(void) {
    pthread_mutex_lock(&g_pad_lock);
    if (!atomic_load_explicit(&g_pad_initialized, memory_order_acquire)) {
        pthread_mutex_unlock(&g_pad_lock);
        (void)port_pad_init();
        return;
    }
    if (g_slots[0].handle < 0) {
        int32_t initial_uid = -1;
        if (sceUserServiceGetInitialUser(&initial_uid) >= 0 && initial_uid >= 0) {
            (void)pad_open_slot_locked(0, initial_uid);
        }
    }
    pad_rescan_locked();
    pthread_mutex_unlock(&g_pad_lock);
}

int port_pad_poll(void) {
    if (!atomic_load_explicit(&g_pad_initialized, memory_order_acquire)) {
        (void)port_pad_init();
    }

    const uint64_t now_ns = pad_now_ns();
    int connected_count = 0;
    pthread_mutex_lock(&g_pad_lock);
    pad_poll_cmd_input_locked(now_ns);
    for (int s = 0; s < PORT_PAD_MAX_PLAYERS; ++s) {
        if (g_slots[s].handle < 0) {
            continue;
        }
        if (g_slots[s].rumble_active &&
            g_slots[s].rumble_end_ns != 0u &&
            now_ns >= g_slots[s].rumble_end_ns) {
            PortPs5PadVibration zero = {0u, 0u};
            if (scePadSetVibration(g_slots[s].handle, &zero) == 0) {
                g_slots[s].rumble_active = 0;
                g_slots[s].rumble_end_ns = 0u;
            } else {
                /* Retry failed rumble stops every 100 ms so motors cannot stay stuck on. */
                g_slots[s].rumble_end_ns = now_ns + 100000000ULL;
            }
        }
        PortPs5PadData data;
        memset(&data, 0, sizeof(data));
        if (scePadReadState(g_slots[s].handle, &data) == 0) {
            g_slots[s].state = data;
            g_slots[s].connected = data.connected != 0;
            if (g_slots[s].connected && !g_slots[s].motion_enabled &&
                (g_slots[s].motion_retry_ns == 0u || now_ns >= g_slots[s].motion_retry_ns)) {
                g_slots[s].motion_retry_ns = now_ns + 500000000ULL;
                if (scePadSetMotionSensorState(g_slots[s].handle, true) == 0) {
                    g_slots[s].motion_enabled = 1;
                }
            }
        } else {
            g_slots[s].connected = 0;
        }
        if (g_slots[s].connected) {
            connected_count++;
        }
    }
    pthread_mutex_unlock(&g_pad_lock);
    return connected_count;
}

int port_pad_slot_open(int slot) {
    if (slot < 0 || slot >= PORT_PAD_MAX_PLAYERS) {
        return 0;
    }
    pthread_mutex_lock(&g_pad_lock);
    const int open = g_slots[slot].handle >= 0;
    pthread_mutex_unlock(&g_pad_lock);
    return open;
}

int port_pad_slot_connected(int slot) {
    if (slot < 0 || slot >= PORT_PAD_MAX_PLAYERS) {
        return 0;
    }
    const uint64_t now_ns = pad_now_ns();
    pthread_mutex_lock(&g_pad_lock);
    const int inj = (slot == 0 && (g_inject_until_ns != 0u || now_ns < g_inject_keepalive_ns)) ? 1 : 0;
    const int conn = (g_slots[slot].handle >= 0 && (g_slots[slot].connected || inj)) ? 1 : 0;
    pthread_mutex_unlock(&g_pad_lock);
    return conn;
}

uint32_t port_pad_buttons(int slot) {
    if (slot < 0 || slot >= PORT_PAD_MAX_PLAYERS) {
        return 0u;
    }
    pthread_mutex_lock(&g_pad_lock);
    uint32_t buttons = (g_slots[slot].handle >= 0 && g_slots[slot].connected)
                           ? g_slots[slot].state.buttons
                           : 0u;
    if (slot == 0 && g_inject_buttons != 0u) {
        buttons |= g_inject_buttons;
    }
    pthread_mutex_unlock(&g_pad_lock);
    return buttons;
}

static int16_t u8_stick_to_s16(uint8_t v) {
    int32_t scaled = ((int32_t)v - 128) * 256;
    if (v == 255u) {
        scaled = 32767;
    }
    if (scaled < -32768) {
        scaled = -32768;
    }
    if (scaled > 32767) {
        scaled = 32767;
    }
    return (int16_t)scaled;
}

static int16_t u8_trigger_to_s16(uint8_t v) {
    return (int16_t)(((int32_t)v * 32767) / 255);
}

int16_t port_pad_axis(int slot, int axis) {
    if (slot < 0 || slot >= PORT_PAD_MAX_PLAYERS) {
        return 0;
    }
    pthread_mutex_lock(&g_pad_lock);
    int16_t out = 0;
    if (slot == 0 && g_inject_axes_active && axis >= 0 && axis < 6) {
        out = g_inject_axes[axis];
    } else if (g_slots[slot].handle >= 0 && g_slots[slot].connected) {
        const PortPs5PadData *d = &g_slots[slot].state;
        switch (axis) {
        case 0: out = u8_stick_to_s16(d->lx); break;
        case 1: out = u8_stick_to_s16(d->ly); break;
        case 2: out = u8_stick_to_s16(d->rx); break;
        case 3: out = u8_stick_to_s16(d->ry); break;
        case 4: out = u8_trigger_to_s16(d->l2); break;
        case 5: out = u8_trigger_to_s16(d->r2); break;
        default: out = 0; break;
        }
    }
    pthread_mutex_unlock(&g_pad_lock);
    return out;
}

int port_pad_set_motion(int slot, int enable) {
    if (slot < 0 || slot >= PORT_PAD_MAX_PLAYERS) {
        return 0;
    }
    pthread_mutex_lock(&g_pad_lock);
    int ok = 0;
    if (g_slots[slot].handle >= 0) {
        if (scePadSetMotionSensorState(g_slots[slot].handle, enable != 0) == 0) {
            g_slots[slot].motion_enabled = enable != 0;
            ok = 1;
        }
    }
    pthread_mutex_unlock(&g_pad_lock);
    return ok;
}

int port_pad_get_sensor(int slot, int is_gyro, float out[3]) {
    if (slot < 0 || slot >= PORT_PAD_MAX_PLAYERS || out == NULL) {
        return 0;
    }
    pthread_mutex_lock(&g_pad_lock);
    int ok = 0;
    if (g_slots[slot].handle >= 0 && g_slots[slot].connected) {
        if (is_gyro) {
            out[0] = g_slots[slot].state.angular_velocity.x;
            out[1] = g_slots[slot].state.angular_velocity.y;
            out[2] = g_slots[slot].state.angular_velocity.z;
        } else {
            out[0] = g_slots[slot].state.acceleration.x;
            out[1] = g_slots[slot].state.acceleration.y;
            out[2] = g_slots[slot].state.acceleration.z;
        }
        ok = 1;
    }
    pthread_mutex_unlock(&g_pad_lock);
    return ok;
}

int port_pad_set_rumble_timed(
    int slot,
    uint8_t low_motor,
    uint8_t high_motor,
    uint32_t duration_ms
) {
    if (slot < 0 || slot >= PORT_PAD_MAX_PLAYERS) {
        return 0;
    }
    pthread_mutex_lock(&g_pad_lock);
    int ok = 0;
    if (g_slots[slot].handle >= 0) {
        PortPs5PadVibration vib;
        vib.large_motor = low_motor;
        vib.small_motor = high_motor;
        ok = (scePadSetVibration(g_slots[slot].handle, &vib) == 0) ? 1 : 0;
        if (ok) {
            if (low_motor != 0u || high_motor != 0u) {
                g_slots[slot].rumble_active = 1;
                if (duration_ms > 0u) {
                    const uint64_t now_ns = pad_now_ns();
                    g_slots[slot].rumble_end_ns = now_ns + (uint64_t)duration_ms * 1000000ULL;
                } else {
                    g_slots[slot].rumble_end_ns = 0u;
                }
            } else {
                g_slots[slot].rumble_active = 0;
                g_slots[slot].rumble_end_ns = 0u;
            }
        }
    }
    pthread_mutex_unlock(&g_pad_lock);
    return ok;
}

int port_pad_set_rumble(int slot, uint16_t low_freq, uint16_t high_freq) {
    return port_pad_set_rumble_timed(
        slot,
        (uint8_t)(low_freq >> 8),
        (uint8_t)(high_freq >> 8),
        0u
    );
}

int port_pad_menu_combo(int slot) {
    const uint32_t b = port_pad_buttons(slot);
    return ((b & PORT_PS5_BTN_TOUCHPAD) != 0u && (b & PORT_PS5_BTN_OPTIONS) != 0u) ? 1 : 0;
}

int port_pad_overlay_combo(int slot) {
    const uint32_t b = port_pad_buttons(slot);
    return ((b & PORT_PS5_BTN_L3) != 0u && (b & PORT_PS5_BTN_R3) != 0u) ? 1 : 0;
}

void port_pad_shutdown(void) {
    pthread_mutex_lock(&g_pad_lock);
    for (int s = 0; s < PORT_PAD_MAX_PLAYERS; ++s) {
        pad_close_slot_locked(s);
    }
    atomic_store_explicit(&g_pad_initialized, 0, memory_order_release);
    pthread_mutex_unlock(&g_pad_lock);
}
