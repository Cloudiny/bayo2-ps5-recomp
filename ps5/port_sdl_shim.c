/*
 * ps5-switch-recomp-template — PS5 native SDL3 shim routing to DualSense, libSceAudioOut, and VK_KHR_display.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Provides strong definitions for the SDL3 audio, gamepad, SixAxis sensor,
 * rumble, Vulkan WSI, event queue, clipboard, ikb_*, and text_entry_run seams
 * consumed by the upstream-pc-recomp runtime in PS5 Vulkan mode.
 */
#include <SDL3/SDL.h>
#include <SDL3/SDL_vulkan.h>

#include "port_plat_ps5.h"
#include "input.h"
#include "input_wsys.h"
#include "platform/platform.h"
#include "swkbd.h"

#include <pthread.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ---- Internal PS5 peripheral backend declarations (port_input_ps5.c / port_audio_ps5.c / port_display_ps5.c) ---- */

extern int port_pad_init(void);
extern void port_pad_rescan(void);
extern int port_pad_poll(void);
extern int port_pad_slot_open(int slot);
extern int port_pad_slot_connected(int slot);
extern uint32_t port_pad_buttons(int slot);
extern int16_t port_pad_axis(int slot, int axis);
extern int port_pad_set_motion(int slot, int enable);
extern int port_pad_get_sensor(int slot, int is_gyro, float out[3]);
extern int port_pad_set_rumble(int slot, uint16_t low_freq, uint16_t high_freq);
extern int port_pad_set_rumble_timed(
    int slot,
    uint8_t low_motor,
    uint8_t high_motor,
    uint32_t duration_ms
);

typedef struct PortAudioOutStream PortAudioOutStream;
typedef void (*PortAudioPullFn)(void *userdata, void *stream_handle, int additional_bytes, int total_bytes);

extern int port_audio_init(void);
extern int port_audio_reported_period(void);
extern PortAudioOutStream *port_audio_open(
    int channels,
    int freq,
    PortAudioPullFn pull_cb,
    void *userdata,
    void *stream_handle
);
extern int port_audio_push_f32(PortAudioOutStream *s, const void *buf, int len_bytes);
extern int port_audio_queued_bytes(PortAudioOutStream *s);
extern void port_audio_clear(PortAudioOutStream *s);
extern void port_audio_set_running(PortAudioOutStream *s, int running);
extern void port_audio_close(PortAudioOutStream *s);

extern VkSurfaceKHR wsys_surface(VkInstance inst) __attribute__((weak));
extern int gfx_window_vk_extensions(const char **out, int max) __attribute__((weak));
extern int gfx_window_vk_presentable(VkInstance inst, VkPhysicalDevice pd, uint32_t family) __attribute__((weak));

typedef void (*PortVkVoidFn)(void);
typedef void (*PortDestroySurfaceFn)(VkInstance, VkSurfaceKHR, const struct VkAllocationCallbacks *);
extern PortVkVoidFn vk_icdGetInstanceProcAddr(VkInstance instance, const char *pName) __attribute__((weak));

enum {
    PORT_SDL_PAD_SLOTS = 2,
    PORT_SDL_HINT_MAX = 16,
    PORT_SDL_EVENT_CAP = 64,

    PORT_PS5_BTN_CREATE   = 0x00000001u,
    PORT_PS5_BTN_L3       = 0x00000002u,
    PORT_PS5_BTN_R3       = 0x00000004u,
    PORT_PS5_BTN_OPTIONS  = 0x00000008u,
    PORT_PS5_BTN_UP       = 0x00000010u,
    PORT_PS5_BTN_RIGHT    = 0x00000020u,
    PORT_PS5_BTN_DOWN     = 0x00000040u,
    PORT_PS5_BTN_LEFT     = 0x00000080u,
    PORT_PS5_BTN_L1       = 0x00000400u,
    PORT_PS5_BTN_R1       = 0x00000800u,
    PORT_PS5_BTN_TRIANGLE = 0x00001000u,
    PORT_PS5_BTN_CIRCLE   = 0x00002000u,
    PORT_PS5_BTN_CROSS    = 0x00004000u,
    PORT_PS5_BTN_SQUARE   = 0x00008000u,
    PORT_PS5_BTN_TOUCHPAD = 0x00100000u
};

/* ---- Core SDL3 state, hints, RNG, properties ---- */

static pthread_mutex_t g_sdl_lock = PTHREAD_MUTEX_INITIALIZER;
static Uint32 g_sdl_inited = 0u;
static Uint32 g_rng_state = 0x5A17D8B3u;

typedef struct PortHintEntry {
    char name[64];
    char value[128];
    SDL_HintPriority priority;
    int used;
} PortHintEntry;

static PortHintEntry g_hints[PORT_SDL_HINT_MAX];

bool SDLCALL SDL_Init(Uint32 flags) {
    return SDL_InitSubSystem(flags);
}

bool SDLCALL SDL_InitSubSystem(Uint32 flags) {
    if ((flags & SDL_INIT_AUDIO) != 0u) {
        (void)port_audio_init();
    }
    if ((flags & SDL_INIT_GAMEPAD) != 0u) {
        (void)port_pad_init();
    }
    pthread_mutex_lock(&g_sdl_lock);
    g_sdl_inited |= flags;
    pthread_mutex_unlock(&g_sdl_lock);
    return true;
}

void SDLCALL SDL_QuitSubSystem(Uint32 flags) {
    pthread_mutex_lock(&g_sdl_lock);
    g_sdl_inited &= ~flags;
    pthread_mutex_unlock(&g_sdl_lock);
}

Uint32 SDLCALL SDL_WasInit(Uint32 flags) {
    pthread_mutex_lock(&g_sdl_lock);
    const Uint32 cur = g_sdl_inited;
    pthread_mutex_unlock(&g_sdl_lock);
    return (flags != 0u) ? (cur & flags) : cur;
}

const char * SDLCALL SDL_GetError(void) {
    return "";
}

void SDLCALL SDL_free(void *mem) {
    free(mem);
}

bool SDLCALL SDL_SetHintWithPriority(const char *name, const char *value, SDL_HintPriority priority) {
    if (name == NULL || *name == '\0') {
        return false;
    }
    pthread_mutex_lock(&g_sdl_lock);
    int free_idx = -1;
    for (int i = 0; i < PORT_SDL_HINT_MAX; ++i) {
        if (g_hints[i].used && strcmp(g_hints[i].name, name) == 0) {
            if (priority < g_hints[i].priority) {
                pthread_mutex_unlock(&g_sdl_lock);
                return false;
            }
            if (value == NULL) {
                g_hints[i].used = 0;
            } else {
                (void)snprintf(g_hints[i].value, sizeof(g_hints[i].value), "%s", value);
                g_hints[i].priority = priority;
            }
            pthread_mutex_unlock(&g_sdl_lock);
            return true;
        }
        if (!g_hints[i].used && free_idx < 0) {
            free_idx = i;
        }
    }
    if (value != NULL && free_idx >= 0) {
        g_hints[free_idx].used = 1;
        g_hints[free_idx].priority = priority;
        (void)snprintf(g_hints[free_idx].name, sizeof(g_hints[free_idx].name), "%s", name);
        (void)snprintf(g_hints[free_idx].value, sizeof(g_hints[free_idx].value), "%s", value);
    }
    pthread_mutex_unlock(&g_sdl_lock);
    return true;
}

bool SDLCALL SDL_SetHint(const char *name, const char *value) {
    return SDL_SetHintWithPriority(name, value, SDL_HINT_NORMAL);
}

const char * SDLCALL SDL_GetHint(const char *name) {
    if (name == NULL || *name == '\0') {
        return NULL;
    }
    const char *found = NULL;
    pthread_mutex_lock(&g_sdl_lock);
    for (int i = 0; i < PORT_SDL_HINT_MAX; ++i) {
        if (g_hints[i].used && strcmp(g_hints[i].name, name) == 0) {
            found = g_hints[i].value;
            break;
        }
    }
    pthread_mutex_unlock(&g_sdl_lock);
    return found;
}

bool SDLCALL SDL_GetBooleanProperty(SDL_PropertiesID props, const char *name, bool default_value) {
    if (props != 0u && name != NULL && strcmp(name, SDL_PROP_GAMEPAD_CAP_RUMBLE_BOOLEAN) == 0) {
        return true;
    }
    return default_value;
}

Uint64 SDLCALL SDL_GetTicksNS(void) {
    return plat_now_ns();
}

Uint32 SDLCALL SDL_rand_bits(void) {
    pthread_mutex_lock(&g_sdl_lock);
    Uint32 x = g_rng_state;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    g_rng_state = x;
    pthread_mutex_unlock(&g_sdl_lock);
    return x;
}

void SDLCALL SDL_GUIDToString(SDL_GUID guid, char *pszGUID, int cbGUID) {
    static const char hex[] = "0123456789abcdef";
    if (pszGUID == NULL || cbGUID <= 0) {
        return;
    }
    int pos = 0;
    for (int i = 0; i < 16 && pos + 2 < cbGUID; ++i) {
        pszGUID[pos++] = hex[(guid.data[i] >> 4) & 0xFu];
        pszGUID[pos++] = hex[guid.data[i] & 0xFu];
    }
    pszGUID[pos] = '\0';
}

int SDLCALL SDL_GetVersion(void) {
    return SDL_VERSION;
}

/* ---- SDL3 Audio -> port_audio_ps5.c (libSceAudioOut 240<->256 ring) ---- */

struct SDL_AudioStream {
    SDL_AudioDeviceID devid;
    SDL_AudioSpec spec;
    SDL_AudioStreamCallback callback;
    void *userdata;
    PortAudioOutStream *out;
};

static void port_sdl_audio_pull_bridge(
    void *userdata,
    void *stream_handle,
    int additional_bytes,
    int total_bytes
) {
    SDL_AudioStream *stream = (SDL_AudioStream *)stream_handle;
    if (stream != NULL && stream->callback != NULL) {
        stream->callback(userdata, stream, additional_bytes, total_bytes);
    }
}

SDL_AudioDeviceID * SDLCALL SDL_GetAudioPlaybackDevices(int *count) {
    SDL_AudioDeviceID *ids = (SDL_AudioDeviceID *)malloc(sizeof(SDL_AudioDeviceID) * 2u);
    if (ids == NULL) {
        if (count != NULL) *count = 0;
        return NULL;
    }
    ids[0] = 1u;
    ids[1] = 0u;
    if (count != NULL) {
        *count = 1;
    }
    return ids;
}

const char * SDLCALL SDL_GetAudioDeviceName(SDL_AudioDeviceID devid) {
    (void)devid;
    return "PS5 HDMI AudioOut";
}

bool SDLCALL SDL_GetAudioDeviceFormat(SDL_AudioDeviceID devid, SDL_AudioSpec *spec, int *sample_frames) {
    (void)devid;
    if (spec != NULL) {
        spec->format = SDL_AUDIO_F32;
        spec->channels = 2;
        spec->freq = 48000;
    }
    if (sample_frames != NULL) {
        *sample_frames = port_audio_reported_period();
    }
    return true;
}

SDL_AudioStream * SDLCALL SDL_OpenAudioDeviceStream(
    SDL_AudioDeviceID devid,
    const SDL_AudioSpec *spec,
    SDL_AudioStreamCallback callback,
    void *userdata
) {
    SDL_AudioStream *s = (SDL_AudioStream *)calloc(1, sizeof(*s));
    if (s == NULL) {
        return NULL;
    }
    s->devid = (devid != 0u && devid != SDL_AUDIO_DEVICE_DEFAULT_PLAYBACK) ? devid : 1u;
    if (spec != NULL) {
        s->spec = *spec;
    } else {
        s->spec.format = SDL_AUDIO_F32;
        s->spec.channels = 2;
        s->spec.freq = 48000;
    }
    s->callback = callback;
    s->userdata = userdata;
    s->out = port_audio_open(
        s->spec.channels,
        s->spec.freq,
        callback != NULL ? port_sdl_audio_pull_bridge : NULL,
        userdata,
        s
    );
    if (s->out == NULL) {
        free(s);
        return NULL;
    }
    return s;
}

SDL_AudioDeviceID SDLCALL SDL_GetAudioStreamDevice(SDL_AudioStream *stream) {
    return (stream != NULL) ? stream->devid : 0u;
}

bool SDLCALL SDL_PutAudioStreamData(SDL_AudioStream *stream, const void *buf, int len) {
    if (stream == NULL || stream->out == NULL || buf == NULL || len <= 0) {
        return false;
    }
    return port_audio_push_f32(stream->out, buf, len) != 0;
}

int SDLCALL SDL_GetAudioStreamQueued(SDL_AudioStream *stream);
int SDLCALL SDL_GetAudioStreamQueued(SDL_AudioStream *stream) {
    if (stream == NULL || stream->out == NULL) {
        return 0;
    }
    return port_audio_queued_bytes(stream->out);
}

bool SDLCALL SDL_ClearAudioStream(SDL_AudioStream *stream) {
    if (stream == NULL || stream->out == NULL) {
        return false;
    }
    port_audio_clear(stream->out);
    return true;
}

bool SDLCALL SDL_ResumeAudioStreamDevice(SDL_AudioStream *stream) {
    if (stream == NULL || stream->out == NULL) {
        return false;
    }
    port_audio_set_running(stream->out, 1);
    return true;
}

bool SDLCALL SDL_PauseAudioStreamDevice(SDL_AudioStream *stream) {
    if (stream == NULL || stream->out == NULL) {
        return false;
    }
    port_audio_set_running(stream->out, 0);
    return true;
}

void SDLCALL SDL_DestroyAudioStream(SDL_AudioStream *stream) {
    if (stream == NULL) {
        return;
    }
    if (stream->out != NULL) {
        port_audio_close(stream->out);
        stream->out = NULL;
    }
    free(stream);
}

/* ---- SDL3 Gamepad -> port_input_ps5.c (1P + 2P DualSense) ---- */

struct SDL_Gamepad {
    SDL_JoystickID id;
    int slot;
};

static struct SDL_Gamepad g_sdl_pads[PORT_SDL_PAD_SLOTS] = {
    {1u, 0},
    {2u, 1},
};

void SDLCALL SDL_UpdateGamepads(void) {
    (void)port_pad_poll();
}

SDL_JoystickID * SDLCALL SDL_GetGamepads(int *count) {
    port_pad_rescan();
    (void)port_pad_poll();

    SDL_JoystickID *ids = (SDL_JoystickID *)calloc(PORT_SDL_PAD_SLOTS + 1u, sizeof(SDL_JoystickID));
    if (ids == NULL) {
        if (count != NULL) *count = 0;
        return NULL;
    }
    int n = 0;
    for (int s = 0; s < PORT_SDL_PAD_SLOTS; ++s) {
        if (port_pad_slot_connected(s)) {
            ids[n++] = (SDL_JoystickID)(s + 1);
        }
    }
    ids[n] = 0u;
    if (count != NULL) {
        *count = n;
    }
    return ids;
}

SDL_Gamepad * SDLCALL SDL_OpenGamepad(SDL_JoystickID instance_id) {
    if (instance_id < 1u || instance_id > PORT_SDL_PAD_SLOTS) {
        return NULL;
    }
    (void)port_pad_init();
    const int slot = (int)(instance_id - 1u);
    if (!port_pad_slot_open(slot)) {
        port_pad_rescan();
    }
    if (!port_pad_slot_open(slot)) {
        return NULL;
    }
    return &g_sdl_pads[slot];
}

void SDLCALL SDL_CloseGamepad(SDL_Gamepad *gamepad) {
    (void)gamepad;
}

bool SDLCALL SDL_GamepadConnected(SDL_Gamepad *gamepad) {
    if (gamepad == NULL) {
        return false;
    }
    return port_pad_slot_connected(gamepad->slot) != 0;
}

SDL_JoystickID SDLCALL SDL_GetGamepadID(SDL_Gamepad *gamepad) {
    return (gamepad != NULL) ? gamepad->id : 0u;
}

const char * SDLCALL SDL_GetGamepadNameForID(SDL_JoystickID instance_id) {
    if (instance_id == 2u) {
        return "DualSense Wireless Controller (P2)";
    }
    return "DualSense Wireless Controller";
}

const char * SDLCALL SDL_GetGamepadName(SDL_Gamepad *gamepad) {
    return SDL_GetGamepadNameForID(gamepad != NULL ? gamepad->id : 1u);
}

const char * SDLCALL SDL_GetGamepadPath(SDL_Gamepad *gamepad) {
    if (gamepad == NULL) {
        return NULL;
    }
    return (gamepad->slot == 1) ? "ps5://dualsense/1" : "ps5://dualsense/0";
}

SDL_GamepadType SDLCALL SDL_GetGamepadType(SDL_Gamepad *gamepad) {
    return (gamepad != NULL) ? SDL_GAMEPAD_TYPE_PS5 : SDL_GAMEPAD_TYPE_UNKNOWN;
}

SDL_GamepadType SDLCALL SDL_GetGamepadTypeForID(SDL_JoystickID instance_id) {
    return (instance_id >= 1u && instance_id <= PORT_SDL_PAD_SLOTS)
               ? SDL_GAMEPAD_TYPE_PS5
               : SDL_GAMEPAD_TYPE_UNKNOWN;
}

Uint16 SDLCALL SDL_GetGamepadVendor(SDL_Gamepad *gamepad) {
    (void)gamepad;
    return 0x054Cu;
}

Uint16 SDLCALL SDL_GetGamepadProduct(SDL_Gamepad *gamepad) {
    (void)gamepad;
    return 0x0CE6u;
}

const char * SDLCALL SDL_GetGamepadSerial(SDL_Gamepad *gamepad) {
    if (gamepad == NULL) {
        return NULL;
    }
    return (gamepad->slot == 1) ? "PS5-DUALSENSE-P2" : "PS5-DUALSENSE-P1";
}

SDL_GUID SDLCALL SDL_GetGamepadGUIDForID(SDL_JoystickID instance_id) {
    SDL_GUID g;
    memset(&g, 0, sizeof(g));
    g.data[0] = 0x03u;
    g.data[4] = 0x4Cu;
    g.data[5] = 0x05u;
    g.data[8] = 0xE6u;
    g.data[9] = 0x0Cu;
    g.data[15] = (Uint8)(instance_id & 0xFFu);
    return g;
}

SDL_PropertiesID SDLCALL SDL_GetGamepadProperties(SDL_Gamepad *gamepad) {
    return (gamepad != NULL) ? (SDL_PropertiesID)gamepad->id : 0u;
}

SDL_Joystick * SDLCALL SDL_GetGamepadJoystick(SDL_Gamepad *gamepad) {
    (void)gamepad;
    return NULL;
}

bool SDLCALL SDL_GetGamepadButton(SDL_Gamepad *gamepad, SDL_GamepadButton button) {
    if (gamepad == NULL) {
        return false;
    }
    const uint32_t b = port_pad_buttons(gamepad->slot);
    switch (button) {
    case SDL_GAMEPAD_BUTTON_SOUTH:          return (b & PORT_PS5_BTN_CROSS) != 0u;
    case SDL_GAMEPAD_BUTTON_EAST:           return (b & PORT_PS5_BTN_CIRCLE) != 0u;
    case SDL_GAMEPAD_BUTTON_WEST:           return (b & PORT_PS5_BTN_SQUARE) != 0u;
    case SDL_GAMEPAD_BUTTON_NORTH:          return (b & PORT_PS5_BTN_TRIANGLE) != 0u;
    case SDL_GAMEPAD_BUTTON_BACK:           return (b & (PORT_PS5_BTN_CREATE | PORT_PS5_BTN_TOUCHPAD)) != 0u;
    case SDL_GAMEPAD_BUTTON_START:          return (b & PORT_PS5_BTN_OPTIONS) != 0u;
    case SDL_GAMEPAD_BUTTON_LEFT_STICK:     return (b & PORT_PS5_BTN_L3) != 0u;
    case SDL_GAMEPAD_BUTTON_RIGHT_STICK:    return (b & PORT_PS5_BTN_R3) != 0u;
    case SDL_GAMEPAD_BUTTON_LEFT_SHOULDER:  return (b & PORT_PS5_BTN_L1) != 0u;
    case SDL_GAMEPAD_BUTTON_RIGHT_SHOULDER: return (b & PORT_PS5_BTN_R1) != 0u;
    case SDL_GAMEPAD_BUTTON_DPAD_UP:        return (b & PORT_PS5_BTN_UP) != 0u;
    case SDL_GAMEPAD_BUTTON_DPAD_DOWN:      return (b & PORT_PS5_BTN_DOWN) != 0u;
    case SDL_GAMEPAD_BUTTON_DPAD_LEFT:      return (b & PORT_PS5_BTN_LEFT) != 0u;
    case SDL_GAMEPAD_BUTTON_DPAD_RIGHT:     return (b & PORT_PS5_BTN_RIGHT) != 0u;
    case SDL_GAMEPAD_BUTTON_TOUCHPAD:       return (b & PORT_PS5_BTN_TOUCHPAD) != 0u;
    default:                                return false;
    }
}

Sint16 SDLCALL SDL_GetGamepadAxis(SDL_Gamepad *gamepad, SDL_GamepadAxis axis) {
    if (gamepad == NULL) {
        return 0;
    }
    switch (axis) {
    case SDL_GAMEPAD_AXIS_LEFTX:         return port_pad_axis(gamepad->slot, 0);
    case SDL_GAMEPAD_AXIS_LEFTY:         return port_pad_axis(gamepad->slot, 1);
    case SDL_GAMEPAD_AXIS_RIGHTX:        return port_pad_axis(gamepad->slot, 2);
    case SDL_GAMEPAD_AXIS_RIGHTY:        return port_pad_axis(gamepad->slot, 3);
    case SDL_GAMEPAD_AXIS_LEFT_TRIGGER:  return port_pad_axis(gamepad->slot, 4);
    case SDL_GAMEPAD_AXIS_RIGHT_TRIGGER: return port_pad_axis(gamepad->slot, 5);
    default:                             return 0;
    }
}

SDL_GamepadButtonLabel SDLCALL SDL_GetGamepadButtonLabel(SDL_Gamepad *gamepad, SDL_GamepadButton button) {
    (void)gamepad;
    switch (button) {
    case SDL_GAMEPAD_BUTTON_SOUTH: return SDL_GAMEPAD_BUTTON_LABEL_CROSS;
    case SDL_GAMEPAD_BUTTON_EAST:  return SDL_GAMEPAD_BUTTON_LABEL_CIRCLE;
    case SDL_GAMEPAD_BUTTON_WEST:  return SDL_GAMEPAD_BUTTON_LABEL_SQUARE;
    case SDL_GAMEPAD_BUTTON_NORTH: return SDL_GAMEPAD_BUTTON_LABEL_TRIANGLE;
    default:                       return SDL_GAMEPAD_BUTTON_LABEL_UNKNOWN;
    }
}

bool SDLCALL SDL_GamepadHasSensor(SDL_Gamepad *gamepad, SDL_SensorType type) {
    if (gamepad == NULL) {
        return false;
    }
    return type == SDL_SENSOR_ACCEL || type == SDL_SENSOR_GYRO;
}

bool SDLCALL SDL_SetGamepadSensorEnabled(SDL_Gamepad *gamepad, SDL_SensorType type, bool enabled) {
    (void)type;
    if (gamepad == NULL) {
        return false;
    }
    return port_pad_set_motion(gamepad->slot, enabled ? 1 : 0) != 0;
}

float SDLCALL SDL_GetGamepadSensorDataRate(SDL_Gamepad *gamepad, SDL_SensorType type) {
    (void)gamepad;
    (void)type;
    return 250.0f;
}

bool SDLCALL SDL_GetGamepadSensorData(SDL_Gamepad *gamepad, SDL_SensorType type, float *data, int num_values) {
    if (gamepad == NULL || data == NULL || num_values < 3) {
        return false;
    }
    float raw[3] = {0.0f, 0.0f, 0.0f};
    if (type == SDL_SENSOR_ACCEL) {
        if (!port_pad_get_sensor(gamepad->slot, 0, raw)) {
            return false;
        }
        data[0] = raw[0] * SDL_STANDARD_GRAVITY;
        data[1] = raw[1] * SDL_STANDARD_GRAVITY;
        data[2] = raw[2] * SDL_STANDARD_GRAVITY;
        return true;
    }
    if (type == SDL_SENSOR_GYRO) {
        if (!port_pad_get_sensor(gamepad->slot, 1, raw)) {
            return false;
        }
        data[0] = raw[0];
        data[1] = raw[1];
        data[2] = raw[2];
        return true;
    }
    return false;
}

bool SDLCALL SDL_RumbleGamepad(
    SDL_Gamepad *gamepad,
    Uint16 low_frequency_rumble,
    Uint16 high_frequency_rumble,
    Uint32 duration_ms
) {
    if (gamepad == NULL) {
        return false;
    }
    return port_pad_set_rumble_timed(
               gamepad->slot,
               (uint8_t)(low_frequency_rumble >> 8),
               (uint8_t)(high_frequency_rumble >> 8),
               (uint32_t)duration_ms
           ) != 0;
}

bool SDLCALL SDL_RumbleGamepadTriggers(
    SDL_Gamepad *gamepad,
    Uint16 left_rumble,
    Uint16 right_rumble,
    Uint32 duration_ms
) {
    (void)gamepad;
    (void)left_rumble;
    (void)right_rumble;
    (void)duration_ms;
    return false;
}

bool SDLCALL SDL_SendGamepadEffect(SDL_Gamepad *gamepad, const void *data, int size) {
    (void)gamepad;
    (void)data;
    (void)size;
    return false;
}

/* ---- SDL3 Virtual Joystick (unsupported on console hardware) ---- */

SDL_JoystickID SDLCALL SDL_AttachVirtualJoystick(const SDL_VirtualJoystickDesc *desc) {
    (void)desc;
    return 0u;
}
bool SDLCALL SDL_DetachVirtualJoystick(SDL_JoystickID instance_id) {
    (void)instance_id;
    return false;
}
SDL_Joystick * SDLCALL SDL_OpenJoystick(SDL_JoystickID instance_id) {
    (void)instance_id;
    return NULL;
}
void SDLCALL SDL_CloseJoystick(SDL_Joystick *joystick) { (void)joystick; }
bool SDLCALL SDL_SetJoystickVirtualAxis(SDL_Joystick *joystick, int axis, Sint16 value) {
    (void)joystick; (void)axis; (void)value;
    return false;
}
bool SDLCALL SDL_SetJoystickVirtualButton(SDL_Joystick *joystick, int button, bool down) {
    (void)joystick; (void)button; (void)down;
    return false;
}
bool SDLCALL SDL_SendJoystickVirtualSensorData(
    SDL_Joystick *joystick,
    SDL_SensorType type,
    Uint64 sensor_timestamp,
    const float *data,
    int num_values
) {
    (void)joystick; (void)type; (void)sensor_timestamp; (void)data; (void)num_values;
    return false;
}
const char * SDLCALL SDL_GetJoystickPath(SDL_Joystick *joystick) { (void)joystick; return NULL; }
SDL_PropertiesID SDLCALL SDL_GetJoystickProperties(SDL_Joystick *joystick) { (void)joystick; return 0u; }
bool SDLCALL SDL_RumbleJoystick(
    SDL_Joystick *joystick,
    Uint16 low_frequency_rumble,
    Uint16 high_frequency_rumble,
    Uint32 duration_ms
) {
    (void)joystick; (void)low_frequency_rumble; (void)high_frequency_rumble; (void)duration_ms;
    return false;
}
bool SDLCALL SDL_RumbleJoystickTriggers(
    SDL_Joystick *joystick,
    Uint16 left_rumble,
    Uint16 right_rumble,
    Uint32 duration_ms
) {
    (void)joystick; (void)left_rumble; (void)right_rumble; (void)duration_ms;
    return false;
}
bool SDLCALL SDL_SendJoystickEffect(SDL_Joystick *joystick, const void *data, int size) {
    (void)joystick; (void)data; (void)size;
    return false;
}

/* ---- SDL3 Vulkan WSI -> port_display_ps5.c (VK_KHR_display direct HDMI) ---- */

bool SDLCALL SDL_Vulkan_LoadLibrary(const char *path) {
    (void)path;
    return true;
}

void SDLCALL SDL_Vulkan_UnloadLibrary(void) {}

char const * const * SDLCALL SDL_Vulkan_GetInstanceExtensions(Uint32 *count) {
    static const char *exts[4];
    int n = 0;
    if (gfx_window_vk_extensions != NULL) {
        n = gfx_window_vk_extensions(exts, 4);
    } else {
        exts[0] = "VK_KHR_surface";
        exts[1] = "VK_KHR_display";
        n = 2;
    }
    if (count != NULL) {
        *count = (Uint32)n;
    }
    return exts;
}

bool SDLCALL SDL_Vulkan_CreateSurface(
    SDL_Window *window,
    VkInstance instance,
    const struct VkAllocationCallbacks *allocator,
    VkSurfaceKHR *surface
) {
    (void)window;
    (void)allocator;
    if (surface == NULL || instance == NULL || wsys_surface == NULL) {
        return false;
    }
    *surface = wsys_surface(instance);
    return (*surface != NULL);
}

void SDLCALL SDL_Vulkan_DestroySurface(
    VkInstance instance,
    VkSurfaceKHR surface,
    const struct VkAllocationCallbacks *allocator
) {
    if (instance == NULL || surface == NULL || vk_icdGetInstanceProcAddr == NULL) {
        return;
    }
    PortDestroySurfaceFn destroy_fn =
        (PortDestroySurfaceFn)vk_icdGetInstanceProcAddr(instance, "vkDestroySurfaceKHR");
    if (destroy_fn != NULL) {
        destroy_fn(instance, surface, allocator);
    }
}

bool SDLCALL SDL_Vulkan_GetPresentationSupport(
    VkInstance instance,
    VkPhysicalDevice physicalDevice,
    Uint32 queueFamilyIndex
) {
    if (gfx_window_vk_presentable != NULL) {
        return gfx_window_vk_presentable(instance, physicalDevice, queueFamilyIndex) != 0;
    }
    return true;
}

/* ---- SDL3 Event Queue & Clipboard ---- */

static pthread_mutex_t g_event_lock = PTHREAD_MUTEX_INITIALIZER;
static SDL_Event g_event_ring[PORT_SDL_EVENT_CAP];
static Uint32 g_event_head = 0u;
static Uint32 g_event_tail = 0u;
static Uint32 g_next_user_event = (Uint32)SDL_EVENT_USER;

static pthread_mutex_t g_clip_lock = PTHREAD_MUTEX_INITIALIZER;
static char *g_clipboard_text = NULL;

void SDLCALL SDL_SetEventEnabled(Uint32 type, bool enabled) {
    (void)type;
    (void)enabled;
}

Uint32 SDLCALL SDL_RegisterEvents(int numevents) {
    if (numevents <= 0) {
        return 0xFFFFFFFFu;
    }
    pthread_mutex_lock(&g_event_lock);
    const Uint32 base = g_next_user_event;
    g_next_user_event += (Uint32)numevents;
    pthread_mutex_unlock(&g_event_lock);
    return base;
}

bool SDLCALL SDL_PushEvent(SDL_Event *event) {
    if (event == NULL) {
        return false;
    }
    pthread_mutex_lock(&g_event_lock);
    const Uint32 next_tail = (g_event_tail + 1u) % PORT_SDL_EVENT_CAP;
    if (next_tail == g_event_head) {
        pthread_mutex_unlock(&g_event_lock);
        return false;
    }
    g_event_ring[g_event_tail] = *event;
    g_event_tail = next_tail;
    pthread_mutex_unlock(&g_event_lock);
    return true;
}

bool SDLCALL SDL_PollEvent(SDL_Event *event);
bool SDLCALL SDL_PollEvent(SDL_Event *event) {
    pthread_mutex_lock(&g_event_lock);
    if (g_event_head == g_event_tail) {
        pthread_mutex_unlock(&g_event_lock);
        return false;
    }
    if (event != NULL) {
        *event = g_event_ring[g_event_head];
    }
    g_event_head = (g_event_head + 1u) % PORT_SDL_EVENT_CAP;
    pthread_mutex_unlock(&g_event_lock);
    return true;
}

bool SDLCALL SDL_WaitEventTimeout(SDL_Event *event, Sint32 timeoutMS) {
    if (SDL_PollEvent(event)) {
        return true;
    }
    if (timeoutMS > 0) {
        plat_sleep_ms((uint32_t)timeoutMS);
        return SDL_PollEvent(event);
    }
    return false;
}

void SDLCALL SDL_PumpEvents(void) {
    (void)port_pad_poll();
}

bool SDLCALL SDL_SetClipboardText(const char *text) {
    pthread_mutex_lock(&g_clip_lock);
    free(g_clipboard_text);
    g_clipboard_text = NULL;
    if (text != NULL) {
        const size_t len = strlen(text);
        g_clipboard_text = (char *)malloc(len + 1u);
        if (g_clipboard_text != NULL) {
            memcpy(g_clipboard_text, text, len + 1u);
        }
    }
    const bool ok = (text == NULL || g_clipboard_text != NULL);
    pthread_mutex_unlock(&g_clip_lock);
    return ok;
}

char * SDLCALL SDL_GetClipboardText(void) {
    pthread_mutex_lock(&g_clip_lock);
    const char *src = (g_clipboard_text != NULL) ? g_clipboard_text : "";
    const size_t len = strlen(src);
    char *copy = (char *)malloc(len + 1u);
    if (copy != NULL) {
        memcpy(copy, src, len + 1u);
    }
    pthread_mutex_unlock(&g_clip_lock);
    return copy;
}

bool SDLCALL SDL_HasClipboardText(void) {
    pthread_mutex_lock(&g_clip_lock);
    const bool has = (g_clipboard_text != NULL && g_clipboard_text[0] != '\0');
    pthread_mutex_unlock(&g_clip_lock);
    return has;
}

/* ---- Console keyboard / mouse front-end (input_wsys.h) ---- */

int ikb_foreground(void) {
    return 1;
}

int ikb_down(int key) {
    (void)key;
    return 0;
}

int ikb_escape(void) {
    return 0;
}

int ikb_captured(void) {
    return 0;
}

void ikb_mouse_take(int32_t *dx, int32_t *dy) {
    if (dx != NULL) *dx = 0;
    if (dy != NULL) *dy = 0;
}

void ikb_cursor_update(void) {}
void ikb_menu_closed(void) {}

uint32_t input_key_char(int key) {
    (void)key;
    return 0u;
}

int input_flight_key(void) {
    return 0;
}

/* ---- Software keyboard front-end (swkbd.h) ---- */

int text_entry_run(const SwkbdRequest *req, uint16_t *out, size_t cap, size_t *n) {
    if (out == NULL || cap == 0u || req == NULL) {
        if (n != NULL) *n = 0u;
        return 0;
    }

    size_t len = 0u;
    const size_t limit = (cap > 1u) ? (cap - 1u) : 0u;
    while (len < limit && len < KB_LIMIT && req->initial[len] != 0u) {
        out[len] = req->initial[len];
        len++;
    }
    out[len] = 0u;
    if (n != NULL) {
        *n = len;
    }
    return 1;
}
