/*
 * bayo2-ps5-recomp — PS5 DualSense libScePad backend for nn::hid (nnpad.h).
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Implements the nnpad.h interface consumed by nnhid.c and nnfs.c using
 * libSceUserService + libScePad:
 *   - Calls sceUserServiceInitialize(NULL) before sceUserServiceGetInitialUser()
 *   - Verifies PS5 ScePadData binary layout (connected @ 0x4C, connected_count @ 0x68, 120 bytes)
 *   - Maps DualSense buttons/sticks/triggers/SixAxis/rumble to Pro Controller NnPadState
 *   - L1 + R1 + Options menu chord with 450 ms debounce, masked from the game
 *   - L3 + R3 HUD/perf overlay toggle
 *   - 100 ms rumble stop retry and 500 ms motion sensor enable retry
 */
#include "nnpad.h"

#include <math.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

/* ---- PS5 libSceUserService & libScePad ABI declarations ---- */

typedef struct Bayo2Ps5UserIdList {
    int32_t user_id[4];
} Bayo2Ps5UserIdList;

typedef struct ScePadVec3 {
    float x;
    float y;
    float z;
} ScePadVec3;

typedef struct ScePadQuat {
    float x;
    float y;
    float z;
    float w;
} ScePadQuat;

/* Verified PS5 libScePad ScePadData layout (120 bytes):
 *   orientation @ 0x0C, acceleration @ 0x1C, angular_velocity @ 0x28,
 *   touch_data @ 0x34, connected @ 0x4C, timestamp_us @ 0x50,
 *   connected_count @ 0x68. */
typedef struct ScePadData {
    uint32_t buttons;
    uint8_t lx;
    uint8_t ly;
    uint8_t rx;
    uint8_t ry;
    uint8_t l2;
    uint8_t r2;
    uint8_t pad0[2];
    ScePadQuat orientation;
    ScePadVec3 acceleration;
    ScePadVec3 angular_velocity;
    uint8_t touch_data[24];
    int32_t connected;
    uint64_t timestamp_us;
    uint8_t extension[16];
    uint8_t connected_count;
    uint8_t reserved[15];
} ScePadData;

_Static_assert(offsetof(ScePadData, orientation) == 0x0C, "ScePadData.orientation @ 0x0C");
_Static_assert(offsetof(ScePadData, acceleration) == 0x1C, "ScePadData.acceleration @ 0x1C");
_Static_assert(offsetof(ScePadData, angular_velocity) == 0x28, "ScePadData.angularVelocity @ 0x28");
_Static_assert(offsetof(ScePadData, touch_data) == 0x34, "ScePadData.touchData @ 0x34");
_Static_assert(offsetof(ScePadData, connected) == 0x4C, "ScePadData.connected @ 0x4C");
_Static_assert(offsetof(ScePadData, timestamp_us) == 0x50, "ScePadData.timestamp @ 0x50");
_Static_assert(offsetof(ScePadData, connected_count) == 0x68, "ScePadData.connectedCount @ 0x68");
_Static_assert(sizeof(ScePadData) == 120, "ScePadData size == 120 bytes");

typedef struct ScePadVibrationParam {
    uint8_t large_motor;
    uint8_t small_motor;
} ScePadVibrationParam;

extern int32_t sceUserServiceInitialize(const void *params);
extern int32_t sceUserServiceGetInitialUser(int32_t *user_id);
extern int32_t sceUserServiceGetLoginUserIdList(Bayo2Ps5UserIdList *list);
extern int32_t scePadInit(void);
extern int32_t scePadOpen(int32_t user_id, int32_t type, int32_t index, const void *param);
extern int32_t scePadGetHandle(int32_t user_id, int32_t type, int32_t index);
extern int32_t scePadClose(int32_t handle);
extern int32_t scePadReadState(int32_t handle, void *data);
extern int32_t scePadSetVibration(int32_t handle, const void *param);
extern int32_t scePadSetVibrationMode(int32_t handle, int32_t mode);
extern int32_t scePadSetMotionSensorState(int32_t handle, bool enable);

extern void menu_toggle(void) __attribute__((weak));
extern void menu_perf_cycle(void) __attribute__((weak));
extern int menu_is_open(void) __attribute__((weak));
extern int bayo2_ps5_hud_process_pad(uint32_t buttons, uint64_t now_ns) __attribute__((weak));
extern int bayo2_ps5_hud_swap_confirm(void) __attribute__((weak));
extern int bayo2_ps5_consume_native_pause(void) __attribute__((weak));
extern void port_ps5_klog(const char *msg) __attribute__((weak));

enum {
    BAYO2_PAD_MAX_SLOTS = 4,
    BAYO2_PAD_VIBRATION_COMPATIBLE = 2,

    SCE_PAD_BTN_CREATE   = 0x00000001u,
    SCE_PAD_BTN_L3       = 0x00000002u,
    SCE_PAD_BTN_R3       = 0x00000004u,
    SCE_PAD_BTN_OPTIONS  = 0x00000008u,
    SCE_PAD_BTN_UP       = 0x00000010u,
    SCE_PAD_BTN_RIGHT    = 0x00000020u,
    SCE_PAD_BTN_DOWN     = 0x00000040u,
    SCE_PAD_BTN_LEFT     = 0x00000080u,
    SCE_PAD_BTN_L2       = 0x00000100u,
    SCE_PAD_BTN_R2       = 0x00000200u,
    SCE_PAD_BTN_L1       = 0x00000400u,
    SCE_PAD_BTN_R1       = 0x00000800u,
    SCE_PAD_BTN_TRIANGLE = 0x00001000u,
    SCE_PAD_BTN_CIRCLE   = 0x00002000u,
    SCE_PAD_BTN_CROSS    = 0x00004000u,
    SCE_PAD_BTN_SQUARE   = 0x00008000u,
    SCE_PAD_BTN_TOUCHPAD = 0x00100000u,

    /* Touchpad + Options menu chord and L3 + R3 HUD toggle chord */
    BAYO2_MENU_CHORD_MASK = SCE_PAD_BTN_TOUCHPAD | SCE_PAD_BTN_OPTIONS,
    BAYO2_HUD_CHORD_MASK  = SCE_PAD_BTN_L3 | SCE_PAD_BTN_R3,

    BAYO2_PRO_A       = 0,
    BAYO2_PRO_B       = 1,
    BAYO2_PRO_X       = 2,
    BAYO2_PRO_Y       = 3,
    BAYO2_PRO_STICK_L = 4,
    BAYO2_PRO_STICK_R = 5,
    BAYO2_PRO_L       = 6,
    BAYO2_PRO_R       = 7,
    BAYO2_PRO_ZL      = 8,
    BAYO2_PRO_ZR      = 9,
    BAYO2_PRO_PLUS    = 10,
    BAYO2_PRO_MINUS   = 11,
    BAYO2_PRO_LEFT    = 12,
    BAYO2_PRO_UP      = 13,
    BAYO2_PRO_RIGHT   = 14,
    BAYO2_PRO_DOWN    = 15
};

#define BAYO2_NS_PER_MS          1000000ULL
#define BAYO2_MENU_DEBOUNCE_NS   (450ULL * BAYO2_NS_PER_MS)
#define BAYO2_HUD_DEBOUNCE_NS    (300ULL * BAYO2_NS_PER_MS)
#define BAYO2_RUMBLE_RETRY_NS    (100ULL * BAYO2_NS_PER_MS)
#define BAYO2_MOTION_RETRY_NS    (500ULL * BAYO2_NS_PER_MS)
#define BAYO2_POLL_INTERVAL_NS   (1ULL * BAYO2_NS_PER_MS)

typedef struct Bayo2PadSlot {
    int32_t user_id;
    int32_t handle;
    int slot_player;
    int connected;
    int dropped;
    int motion_enabled;
    uint64_t motion_retry_ns;
    int rumble_stop_pending;
    uint64_t rumble_stop_retry_ns;
    uint8_t last_large;
    uint8_t last_small;
    int menu_chord_held;
    uint64_t menu_last_trigger_ns;
    int hud_chord_held;
    uint64_t hud_last_trigger_ns;
    ScePadData state;
} Bayo2PadSlot;

static pthread_mutex_t g_pad_lock = PTHREAD_MUTEX_INITIALIZER;
static _Atomic int g_pad_inited = 0;
static _Atomic int g_hud_enabled = 1;
static uint64_t g_last_poll_ns = 0u;
static Bayo2PadSlot g_slots[BAYO2_PAD_MAX_SLOTS];

static uint64_t pad_now_ns(void) {
    struct timespec ts;
    memset(&ts, 0, sizeof(ts));
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0u;
    }
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static void slot_reset(Bayo2PadSlot *slot, int player) {
    memset(slot, 0, sizeof(*slot));
    slot->user_id = -1;
    slot->handle = -1;
    slot->slot_player = player;
    slot->state.lx = 128u;
    slot->state.ly = 128u;
    slot->state.rx = 128u;
    slot->state.ry = 128u;
}

static int slot_open_locked(int idx, int32_t uid) {
    if (idx < 0 || idx >= BAYO2_PAD_MAX_SLOTS || uid < 0) {
        return 0;
    }
    Bayo2PadSlot *slot = &g_slots[idx];
    const int player = slot->slot_player;
    slot_reset(slot, player);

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
    (void)scePadSetVibrationMode(handle, BAYO2_PAD_VIBRATION_COMPATIBLE);
    if (scePadSetMotionSensorState(handle, true) == 0) {
        slot->motion_enabled = 1;
    } else {
        slot->motion_retry_ns = pad_now_ns() + BAYO2_MOTION_RETRY_NS;
    }

    ScePadData initial;
    memset(&initial, 0, sizeof(initial));
    if (scePadReadState(handle, &initial) == 0) {
        slot->state = initial;
        slot->connected = (initial.connected != 0);
    }

    if (port_ps5_klog != NULL) {
        char msg[160];
        snprintf(msg, sizeof(msg),
                 "[bayo2-ps5] libScePad opened player=%d user=%d handle=%#x motion=%d\n",
                 player + 1, (int)uid, (unsigned)handle, slot->motion_enabled);
        port_ps5_klog(msg);
    }
    return 1;
}

static void slot_close_locked(int idx) {
    if (idx < 0 || idx >= BAYO2_PAD_MAX_SLOTS) {
        return;
    }
    Bayo2PadSlot *slot = &g_slots[idx];
    if (slot->handle >= 0) {
        ScePadVibrationParam zero = {0u, 0u};
        (void)scePadSetVibration(slot->handle, &zero);
        (void)scePadClose(slot->handle);
    }
    slot_reset(slot, slot->slot_player);
}

static void rescan_users_locked(void) {
    Bayo2Ps5UserIdList list;
    list.user_id[0] = -1;
    list.user_id[1] = -1;
    list.user_id[2] = -1;
    list.user_id[3] = -1;
    if (sceUserServiceGetLoginUserIdList(&list) < 0) {
        return;
    }

    for (int s = 1; s < BAYO2_PAD_MAX_SLOTS; ++s) {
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
            slot_close_locked(s);
        }
    }

    for (int i = 0; i < 4; ++i) {
        const int32_t uid = list.user_id[i];
        if (uid < 0) {
            continue;
        }
        int assigned = 0;
        for (int s = 0; s < BAYO2_PAD_MAX_SLOTS; ++s) {
            if (g_slots[s].handle >= 0 && g_slots[s].user_id == uid) {
                assigned = 1;
                break;
            }
        }
        if (assigned) {
            continue;
        }
        for (int s = 0; s < BAYO2_PAD_MAX_SLOTS; ++s) {
            if (g_slots[s].handle < 0) {
                (void)slot_open_locked(s, uid);
                break;
            }
        }
    }
}

static Bayo2PadSlot *find_player_slot_locked(int player) {
    if (player < 0 || player > 7) {
        return NULL;
    }
    for (int i = 0; i < BAYO2_PAD_MAX_SLOTS; ++i) {
        if (g_slots[i].slot_player == player) {
            return &g_slots[i];
        }
    }
    return NULL;
}

static void process_chords_locked(Bayo2PadSlot *slot, uint64_t now_ns, uint32_t *raw_buttons_io) {
    const uint32_t raw = *raw_buttons_io;

    /* L1 + R1 + Options menu chord with 450 ms debounce, masked from game. */
    const int menu_held = ((raw & BAYO2_MENU_CHORD_MASK) == BAYO2_MENU_CHORD_MASK);
    if (menu_held) {
        *raw_buttons_io &= ~BAYO2_MENU_CHORD_MASK;
        if (!slot->menu_chord_held &&
            (slot->menu_last_trigger_ns == 0u || (now_ns - slot->menu_last_trigger_ns) >= BAYO2_MENU_DEBOUNCE_NS)) {
            slot->menu_last_trigger_ns = now_ns;
            if (menu_toggle != NULL) {
                menu_toggle();
            }
        }
    }
    slot->menu_chord_held = menu_held;

    /* L3 + R3 HUD toggle chord, masked from game while both sticks are clicked together. */
    const int hud_held = ((raw & BAYO2_HUD_CHORD_MASK) == BAYO2_HUD_CHORD_MASK);
    if (hud_held) {
        *raw_buttons_io &= ~BAYO2_HUD_CHORD_MASK;
        if (!slot->hud_chord_held &&
            (slot->hud_last_trigger_ns == 0u || (now_ns - slot->hud_last_trigger_ns) >= BAYO2_HUD_DEBOUNCE_NS)) {
            slot->hud_last_trigger_ns = now_ns;
            const int prev = atomic_load_explicit(&g_hud_enabled, memory_order_relaxed);
            atomic_store_explicit(&g_hud_enabled, prev ? 0 : 1, memory_order_release);
            if (menu_perf_cycle != NULL) {
                menu_perf_cycle();
            }
        }
    }
    slot->hud_chord_held = hud_held;
}

static uint64_t map_dualsense_buttons(uint32_t raw, uint8_t l2, uint8_t r2, int swap_confirm) {
    uint64_t b = 0u;
    if (swap_confirm) {
        /* Swapped PS5 confirm layout: Cross = A (confirm), Circle = B (cancel). */
        if (raw & SCE_PAD_BTN_CROSS)  b |= 1ULL << BAYO2_PRO_A;
        if (raw & SCE_PAD_BTN_CIRCLE) b |= 1ULL << BAYO2_PRO_B;
    } else {
        /* Positional mapping: Circle = A (right), Cross = B (bottom). */
        if (raw & SCE_PAD_BTN_CIRCLE) b |= 1ULL << BAYO2_PRO_A;
        if (raw & SCE_PAD_BTN_CROSS)  b |= 1ULL << BAYO2_PRO_B;
    }
    if (raw & SCE_PAD_BTN_TRIANGLE) b |= 1ULL << BAYO2_PRO_X;
    if (raw & SCE_PAD_BTN_SQUARE)   b |= 1ULL << BAYO2_PRO_Y;
    if (raw & SCE_PAD_BTN_L3)       b |= 1ULL << BAYO2_PRO_STICK_L;
    if (raw & SCE_PAD_BTN_R3)       b |= 1ULL << BAYO2_PRO_STICK_R;
    if (raw & SCE_PAD_BTN_L1)       b |= 1ULL << BAYO2_PRO_L;
    if (raw & SCE_PAD_BTN_R1)       b |= 1ULL << BAYO2_PRO_R;
    if ((raw & SCE_PAD_BTN_L2) || l2 >= 85u) b |= 1ULL << BAYO2_PRO_ZL;
    if ((raw & SCE_PAD_BTN_R2) || r2 >= 85u) b |= 1ULL << BAYO2_PRO_ZR;
    if (raw & SCE_PAD_BTN_OPTIONS)  b |= 1ULL << BAYO2_PRO_PLUS;
    if (raw & (SCE_PAD_BTN_CREATE | SCE_PAD_BTN_TOUCHPAD)) b |= 1ULL << BAYO2_PRO_MINUS;
    if (raw & SCE_PAD_BTN_LEFT)     b |= 1ULL << BAYO2_PRO_LEFT;
    if (raw & SCE_PAD_BTN_UP)       b |= 1ULL << BAYO2_PRO_UP;
    if (raw & SCE_PAD_BTN_RIGHT)    b |= 1ULL << BAYO2_PRO_RIGHT;
    if (raw & SCE_PAD_BTN_DOWN)     b |= 1ULL << BAYO2_PRO_DOWN;
    return b;
}

static void normalize_stick(uint8_t raw_x, uint8_t raw_y, int *out_x, int *out_y) {
    float x = ((float)raw_x - 128.0f) / 127.0f;
    float y = -(((float)raw_y - 128.0f) / 127.0f); /* PS5 Y=0 is up; NnPadState +Y is up. */
    if (x > 1.0f) x = 1.0f;
    if (x < -1.0f) x = -1.0f;
    if (y > 1.0f) y = 1.0f;
    if (y < -1.0f) y = -1.0f;

    const float dz = 0.10f;
    const float outer = 0.98f;
    const float mag = sqrtf(x * x + y * y);
    float k = 0.0f;
    if (mag > dz && mag > 0.0f) {
        const float mm = (mag - dz) / (outer - dz);
        k = (mm > 1.0f ? 1.0f : mm) / mag;
    }
    const float sx = x * k * 32767.0f;
    const float sy = y * k * 32767.0f;
    *out_x = (int)(sx + (sx >= 0.0f ? 0.5f : -0.5f));
    *out_y = (int)(sy + (sy >= 0.0f ? 0.5f : -0.5f));
}

static void build_pad_state_locked(Bayo2PadSlot *slot, uint64_t now_ns, NnPadState *out) {
    memset(out, 0, sizeof(*out));
    uint32_t raw_buttons = slot->state.buttons;
    process_chords_locked(slot, now_ns, &raw_buttons);

    static uint64_t g_auto_pause_until_ns = 0u;
    if (slot->slot_player == 0 && bayo2_ps5_consume_native_pause != NULL &&
        bayo2_ps5_consume_native_pause() != 0) {
        g_auto_pause_until_ns = now_ns + (100ULL * BAYO2_NS_PER_MS);
    }

    if (menu_is_open != NULL && menu_is_open()) {
        if (slot->slot_player == 0 && bayo2_ps5_hud_process_pad != NULL) {
            (void)bayo2_ps5_hud_process_pad(raw_buttons, now_ns);
        }
        raw_buttons = 0u;
        out->buttons = (slot->slot_player == 0 && now_ns < g_auto_pause_until_ns)
                           ? (1ULL << BAYO2_PRO_PLUS)
                           : 0u;
        out->lx = 0;
        out->ly = 0;
        out->rx = 0;
        out->ry = 0;
    } else {
        g_auto_pause_until_ns = 0u;
        const int swap_confirm = (bayo2_ps5_hud_swap_confirm != NULL) ? (bayo2_ps5_hud_swap_confirm() != 0) : 0;
        out->buttons = map_dualsense_buttons(raw_buttons, slot->state.l2, slot->state.r2, swap_confirm);
        normalize_stick(slot->state.lx, slot->state.ly, &out->lx, &out->ly);
        normalize_stick(slot->state.rx, slot->state.ry, &out->rx, &out->ry);
    }
    out->wired = 0;
    out->has_motion = slot->motion_enabled ? 1 : 0;

    if (slot->motion_enabled) {
        out->accel[0] = -slot->state.acceleration.x;
        out->accel[1] = slot->state.acceleration.y;
        out->accel[2] = -slot->state.acceleration.z;
        out->gyro[0] = -slot->state.angular_velocity.x / 6.2831853f;
        out->gyro[1] = slot->state.angular_velocity.y / 6.2831853f;
        out->gyro[2] = -slot->state.angular_velocity.z / 6.2831853f;
    } else {
        out->accel[2] = -1.0f;
    }
}

static void poll_slots_locked(uint64_t now_ns) {
    if (g_slots[0].handle < 0) {
        int32_t initial_uid = -1;
        if (sceUserServiceGetInitialUser(&initial_uid) >= 0 && initial_uid >= 0) {
            (void)slot_open_locked(0, initial_uid);
        }
    }
    rescan_users_locked();

    for (int s = 0; s < BAYO2_PAD_MAX_SLOTS; ++s) {
        Bayo2PadSlot *slot = &g_slots[s];
        if (slot->handle < 0) {
            continue;
        }

        /* Retry failed rumble stops every 100 ms so vibration motors never stay stuck on. */
        if (slot->rumble_stop_pending && now_ns >= slot->rumble_stop_retry_ns) {
            ScePadVibrationParam zero = {0u, 0u};
            if (scePadSetVibration(slot->handle, &zero) == 0) {
                slot->rumble_stop_pending = 0;
                slot->rumble_stop_retry_ns = 0u;
                slot->last_large = 0u;
                slot->last_small = 0u;
            } else {
                slot->rumble_stop_retry_ns = now_ns + BAYO2_RUMBLE_RETRY_NS;
            }
        }

        ScePadData data;
        memset(&data, 0, sizeof(data));
        if (scePadReadState(slot->handle, &data) == 0) {
            slot->state = data;
            slot->connected = (data.connected != 0);
            if (slot->connected && !slot->motion_enabled &&
                (slot->motion_retry_ns == 0u || now_ns >= slot->motion_retry_ns)) {
                slot->motion_retry_ns = now_ns + BAYO2_MOTION_RETRY_NS;
                if (scePadSetMotionSensorState(slot->handle, true) == 0) {
                    slot->motion_enabled = 1;
                }
            }
        } else {
            slot->connected = 0;
        }
    }
}

/* ---- Public nnpad.h API ---- */

int nnpad_button_prompts(void) {
    return 2; /* PlayStation prompts */
}

int nnpad_prompts_by_letter(void) {
    return 0; /* Positional face layout (Circle = A, Cross = B) */
}

int nnpad_init(void) {
    pthread_mutex_lock(&g_pad_lock);
    if (!atomic_load_explicit(&g_pad_inited, memory_order_acquire)) {
        for (int s = 0; s < BAYO2_PAD_MAX_SLOTS; ++s) {
            slot_reset(&g_slots[s], s);
        }
        (void)sceUserServiceInitialize(NULL);
        (void)scePadInit();

        int32_t initial_uid = -1;
        if (sceUserServiceGetInitialUser(&initial_uid) >= 0 && initial_uid >= 0) {
            (void)slot_open_locked(0, initial_uid);
        }
        rescan_users_locked();
        g_last_poll_ns = pad_now_ns();
        atomic_store_explicit(&g_pad_inited, 1, memory_order_release);
    }
    pthread_mutex_unlock(&g_pad_lock);
    return 1;
}

void nnpad_poll(int force) {
    if (!atomic_load_explicit(&g_pad_inited, memory_order_acquire)) {
        (void)nnpad_init();
    }
    const uint64_t now_ns = pad_now_ns();
    pthread_mutex_lock(&g_pad_lock);
    if (force || g_last_poll_ns == 0u || (now_ns - g_last_poll_ns) >= BAYO2_POLL_INTERVAL_NS) {
        g_last_poll_ns = now_ns;
        poll_slots_locked(now_ns);
    }
    pthread_mutex_unlock(&g_pad_lock);
}

int nnpad_present(int player) {
    if (player < 0 || player > 7) {
        return 0;
    }
    nnpad_poll(0);
    const uint64_t now_ns = pad_now_ns();
    pthread_mutex_lock(&g_pad_lock);
    Bayo2PadSlot *slot = find_player_slot_locked(player);
    int present = 0;
    if (slot != NULL && slot->handle >= 0 && slot->connected) {
        if (slot->dropped) {
            NnPadState tmp;
            build_pad_state_locked(slot, now_ns, &tmp);
            if (tmp.buttons != 0u) {
                slot->dropped = 0;
            }
        }
        present = !slot->dropped;
    }
    pthread_mutex_unlock(&g_pad_lock);
    return present;
}

int nnpad_get(int player, NnPadState *out) {
    if (out == NULL || player < 0 || player > 7) {
        return 0;
    }
    nnpad_poll(0);
    const uint64_t now_ns = pad_now_ns();
    pthread_mutex_lock(&g_pad_lock);
    Bayo2PadSlot *slot = find_player_slot_locked(player);
    int ok = 0;
    if (slot != NULL && slot->handle >= 0 && slot->connected && !slot->dropped) {
        build_pad_state_locked(slot, now_ns, out);
        ok = 1;
    } else {
        memset(out, 0, sizeof(*out));
    }
    pthread_mutex_unlock(&g_pad_lock);
    return ok;
}

void nnpad_rumble(int player, float low, float high) {
    if (player < 0 || player > 7) {
        return;
    }
    if (!atomic_load_explicit(&g_pad_inited, memory_order_acquire)) {
        return;
    }
    const uint8_t large = (low >= 1.0f) ? 255u : (low <= 0.0f ? 0u : (uint8_t)(low * 255.0f));
    const uint8_t small = (high >= 1.0f) ? 255u : (high <= 0.0f ? 0u : (uint8_t)(high * 255.0f));
    const uint64_t now_ns = pad_now_ns();

    pthread_mutex_lock(&g_pad_lock);
    Bayo2PadSlot *slot = find_player_slot_locked(player);
    if (slot != NULL && slot->handle >= 0) {
        if (large != slot->last_large || small != slot->last_small ||
            (large == 0u && small == 0u && slot->rumble_stop_pending)) {
            ScePadVibrationParam vib = {large, small};
            if (scePadSetVibration(slot->handle, &vib) == 0) {
                slot->last_large = large;
                slot->last_small = small;
                slot->rumble_stop_pending = 0;
                slot->rumble_stop_retry_ns = 0u;
            } else if (large == 0u && small == 0u) {
                slot->rumble_stop_pending = 1;
                slot->rumble_stop_retry_ns = now_ns + BAYO2_RUMBLE_RETRY_NS;
            }
        }
    }
    pthread_mutex_unlock(&g_pad_lock);
}

void nnpad_disconnect(int player) {
    if (player < 0 || player > 7) {
        return;
    }
    const uint64_t now_ns = pad_now_ns();
    pthread_mutex_lock(&g_pad_lock);
    Bayo2PadSlot *slot = find_player_slot_locked(player);
    if (slot != NULL && slot->handle >= 0) {
        slot->dropped = 1;
        ScePadVibrationParam zero = {0u, 0u};
        if (scePadSetVibration(slot->handle, &zero) == 0) {
            slot->last_large = 0u;
            slot->last_small = 0u;
            slot->rumble_stop_pending = 0;
            slot->rumble_stop_retry_ns = 0u;
        } else {
            slot->rumble_stop_pending = 1;
            slot->rumble_stop_retry_ns = now_ns + BAYO2_RUMBLE_RETRY_NS;
        }
    }
    pthread_mutex_unlock(&g_pad_lock);
}

void nnpad_swap(int a, int b) {
    if (a < 0 || a > 7 || b < 0 || b > 7 || a == b) {
        return;
    }
    pthread_mutex_lock(&g_pad_lock);
    Bayo2PadSlot *sa = find_player_slot_locked(a);
    Bayo2PadSlot *sb = find_player_slot_locked(b);
    if (sa != NULL) {
        sa->slot_player = b;
    }
    if (sb != NULL) {
        sb->slot_player = a;
    }
    pthread_mutex_unlock(&g_pad_lock);
}

int nnpad_keyboard_player(void) {
    return -1; /* No keyboard player on PS5 console. */
}

int nnpad_kb_vk(int idx) {
    (void)idx;
    return 0;
}

int nnpad_mouse_cfg(float *sens, int *invert) {
    if (sens != NULL) {
        *sens = 1.0f;
    }
    if (invert != NULL) {
        *invert = 0;
    }
    return 0;
}

int nnpad_tool(int argc, char **argv) {
    (void)argc;
    (void)argv;
    return -1;
}

int nnpad_selftest(const NnHidHooks *h) {
    (void)h;
    return 0;
}

int bayo2_ps5_pad_menu_open(void) {
    return (menu_is_open != NULL && menu_is_open()) ? 1 : 0;
}

int bayo2_ps5_pad_hud_enabled(void) {
    return atomic_load_explicit(&g_hud_enabled, memory_order_acquire);
}
