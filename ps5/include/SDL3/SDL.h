/*
 * ps5-switch-recomp-template — PS5 SDL3 core shim header.
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef PORT_PS5_SDL_H
#define PORT_PS5_SDL_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifndef SDLCALL
#define SDLCALL
#endif

#include <SDL3/SDL_version.h>
#include <SDL3/SDL_clipboard.h>
#include <SDL3/SDL_gamepad.h>

#ifdef __cplusplus
extern "C" {
#endif

/* ---- Init, hints, errors, timers, memory, properties ---- */

#define SDL_INIT_AUDIO   0x00000010u
#define SDL_INIT_VIDEO   0x00000020u
#define SDL_INIT_GAMEPAD 0x00002000u

#define SDL_HINT_APP_ID                    "SDL_APP_ID"
#define SDL_HINT_VIDEO_ALLOW_SCREENSAVER   "SDL_VIDEO_ALLOW_SCREENSAVER"
#define SDL_HINT_AUDIO_DEVICE_SAMPLE_FRAMES "SDL_AUDIO_DEVICE_SAMPLE_FRAMES"

typedef enum SDL_HintPriority {
    SDL_HINT_DEFAULT = 0,
    SDL_HINT_NORMAL = 1,
    SDL_HINT_OVERRIDE = 2
} SDL_HintPriority;

#define SDL_STANDARD_GRAVITY 9.80665f

#define SDL_INIT_INTERFACE(iface)               \
    do {                                        \
        memset((iface), 0, sizeof(*(iface)));   \
        (iface)->version = (Uint32)sizeof(*(iface)); \
    } while (0)

bool SDLCALL SDL_Init(Uint32 flags);
bool SDLCALL SDL_InitSubSystem(Uint32 flags);
void SDLCALL SDL_QuitSubSystem(Uint32 flags);
Uint32 SDLCALL SDL_WasInit(Uint32 flags);
const char * SDLCALL SDL_GetError(void);
void SDLCALL SDL_free(void *mem);
bool SDLCALL SDL_SetHint(const char *name, const char *value);
bool SDLCALL SDL_SetHintWithPriority(const char *name, const char *value, SDL_HintPriority priority);
const char * SDLCALL SDL_GetHint(const char *name);
bool SDLCALL SDL_GetBooleanProperty(SDL_PropertiesID props, const char *name, bool default_value);
Uint64 SDLCALL SDL_GetTicksNS(void);
Uint32 SDLCALL SDL_rand_bits(void);
void SDLCALL SDL_GUIDToString(SDL_GUID guid, char *pszGUID, int cbGUID);

/* ---- Audio ---- */

typedef Uint32 SDL_AudioDeviceID;
typedef Uint32 SDL_AudioFormat;

#define SDL_AUDIO_DEVICE_DEFAULT_PLAYBACK ((SDL_AudioDeviceID)0xFFFFFFFFu)
#define SDL_AUDIO_F32 ((SDL_AudioFormat)0x8120u)

typedef struct SDL_AudioSpec {
    SDL_AudioFormat format;
    int channels;
    int freq;
} SDL_AudioSpec;

typedef struct SDL_AudioStream SDL_AudioStream;
typedef void (SDLCALL *SDL_AudioStreamCallback)(
    void *userdata,
    SDL_AudioStream *stream,
    int additional_amount,
    int total_amount
);

SDL_AudioDeviceID * SDLCALL SDL_GetAudioPlaybackDevices(int *count);
const char * SDLCALL SDL_GetAudioDeviceName(SDL_AudioDeviceID devid);
bool SDLCALL SDL_GetAudioDeviceFormat(SDL_AudioDeviceID devid, SDL_AudioSpec *spec, int *sample_frames);
SDL_AudioStream * SDLCALL SDL_OpenAudioDeviceStream(
    SDL_AudioDeviceID devid,
    const SDL_AudioSpec *spec,
    SDL_AudioStreamCallback callback,
    void *userdata
);
SDL_AudioDeviceID SDLCALL SDL_GetAudioStreamDevice(SDL_AudioStream *stream);
bool SDLCALL SDL_PutAudioStreamData(SDL_AudioStream *stream, const void *buf, int len);
bool SDLCALL SDL_ClearAudioStream(SDL_AudioStream *stream);
bool SDLCALL SDL_ResumeAudioStreamDevice(SDL_AudioStream *stream);
bool SDLCALL SDL_PauseAudioStreamDevice(SDL_AudioStream *stream);
void SDLCALL SDL_DestroyAudioStream(SDL_AudioStream *stream);

/* ---- Joystick and virtual joystick ---- */

#define SDL_JOYSTICK_AXIS_MAX  32767
#define SDL_JOYSTICK_AXIS_MIN -32768

typedef enum SDL_JoystickType {
    SDL_JOYSTICK_TYPE_UNKNOWN = 0,
    SDL_JOYSTICK_TYPE_GAMEPAD = 1
} SDL_JoystickType;

typedef struct SDL_VirtualJoystickSensorDesc {
    SDL_SensorType type;
    float rate;
} SDL_VirtualJoystickSensorDesc;

typedef struct SDL_VirtualJoystickDesc {
    Uint32 version;
    Uint16 type;
    Uint16 padding;
    Uint16 vendor_id;
    Uint16 product_id;
    Uint16 naxes;
    Uint16 nbuttons;
    Uint16 nballs;
    Uint16 nhats;
    Uint16 ntouchpads;
    Uint16 nsensors;
    Uint16 padding2[2];
    Uint32 button_mask;
    Uint32 axis_mask;
    const char *name;
    const void *touchpads;
    const SDL_VirtualJoystickSensorDesc *sensors;
    void *userdata;
    void (SDLCALL *Update)(void *userdata);
    void (SDLCALL *SetPlayerIndex)(void *userdata, int player_index);
    bool (SDLCALL *Rumble)(void *userdata, Uint16 low_frequency_rumble, Uint16 high_frequency_rumble);
    bool (SDLCALL *RumbleTriggers)(void *userdata, Uint16 left_rumble, Uint16 right_rumble);
    bool (SDLCALL *SetLED)(void *userdata, Uint8 red, Uint8 green, Uint8 blue);
    bool (SDLCALL *SendEffect)(void *userdata, const void *data, int size);
    bool (SDLCALL *SetSensorsEnabled)(void *userdata, bool enabled);
    void (SDLCALL *Cleanup)(void *userdata);
} SDL_VirtualJoystickDesc;

SDL_JoystickID SDLCALL SDL_AttachVirtualJoystick(const SDL_VirtualJoystickDesc *desc);
bool SDLCALL SDL_DetachVirtualJoystick(SDL_JoystickID instance_id);
SDL_Joystick * SDLCALL SDL_OpenJoystick(SDL_JoystickID instance_id);
void SDLCALL SDL_CloseJoystick(SDL_Joystick *joystick);
bool SDLCALL SDL_SetJoystickVirtualAxis(SDL_Joystick *joystick, int axis, Sint16 value);
bool SDLCALL SDL_SetJoystickVirtualButton(SDL_Joystick *joystick, int button, bool down);
bool SDLCALL SDL_SendJoystickVirtualSensorData(
    SDL_Joystick *joystick,
    SDL_SensorType type,
    Uint64 sensor_timestamp,
    const float *data,
    int num_values
);
const char * SDLCALL SDL_GetJoystickPath(SDL_Joystick *joystick);
SDL_PropertiesID SDLCALL SDL_GetJoystickProperties(SDL_Joystick *joystick);
bool SDLCALL SDL_RumbleJoystick(
    SDL_Joystick *joystick,
    Uint16 low_frequency_rumble,
    Uint16 high_frequency_rumble,
    Uint32 duration_ms
);
bool SDLCALL SDL_RumbleJoystickTriggers(
    SDL_Joystick *joystick,
    Uint16 left_rumble,
    Uint16 right_rumble,
    Uint32 duration_ms
);
bool SDLCALL SDL_SendJoystickEffect(SDL_Joystick *joystick, const void *data, int size);

/* ---- Video, window, display mode ---- */

typedef Uint32 SDL_DisplayID;
typedef Uint32 SDL_WindowID;
typedef Uint32 SDL_PixelFormat;
typedef Uint64 SDL_WindowFlags;

#ifndef PORT_PS5_SDL_WINDOW_DEFINED
#define PORT_PS5_SDL_WINDOW_DEFINED
typedef struct SDL_Window SDL_Window;
#endif

typedef struct SDL_DisplayModeData SDL_DisplayModeData;

typedef struct SDL_DisplayMode {
    SDL_DisplayID displayID;
    SDL_PixelFormat format;
    int w;
    int h;
    float pixel_density;
    float refresh_rate;
    int refresh_rate_numerator;
    int refresh_rate_denominator;
    SDL_DisplayModeData *internal;
} SDL_DisplayMode;

#define SDL_WINDOW_FULLSCREEN         0x0000000000000001ULL
#define SDL_WINDOW_HIDDEN             0x0000000000000008ULL
#define SDL_WINDOW_BORDERLESS         0x0000000000000010ULL
#define SDL_WINDOW_RESIZABLE          0x0000000000000020ULL
#define SDL_WINDOW_MINIMIZED          0x0000000000000040ULL
#define SDL_WINDOW_INPUT_FOCUS        0x0000000000000200ULL
#define SDL_WINDOW_HIGH_PIXEL_DENSITY 0x0000000000002000ULL
#define SDL_WINDOW_ALWAYS_ON_TOP      0x0000000000010000ULL
#define SDL_WINDOW_VULKAN             0x0000000010000000ULL

#define SDL_HINT_NO_SIGNAL_HANDLERS "SDL_NO_SIGNAL_HANDLERS"

typedef struct SDL_Rect {
    int x;
    int y;
    int w;
    int h;
} SDL_Rect;

const char * SDLCALL SDL_GetCurrentVideoDriver(void);
SDL_DisplayID SDLCALL SDL_GetDisplayForWindow(SDL_Window *window);
const SDL_DisplayMode * SDLCALL SDL_GetCurrentDisplayMode(SDL_DisplayID displayID);
const SDL_DisplayMode * SDLCALL SDL_GetDesktopDisplayMode(SDL_DisplayID displayID);
SDL_DisplayMode ** SDLCALL SDL_GetFullscreenDisplayModes(SDL_DisplayID displayID, int *count);
SDL_Window * SDLCALL SDL_CreateWindow(const char *title, int w, int h, SDL_WindowFlags flags);
void SDLCALL SDL_DestroyWindow(SDL_Window *window);
SDL_WindowID SDLCALL SDL_GetWindowID(SDL_Window *window);
SDL_WindowFlags SDLCALL SDL_GetWindowFlags(SDL_Window *window);
float SDLCALL SDL_GetWindowPixelDensity(SDL_Window *window);
float SDLCALL SDL_GetWindowDisplayScale(SDL_Window *window);
bool SDLCALL SDL_SetWindowSize(SDL_Window *window, int w, int h);
bool SDLCALL SDL_GetWindowSizeInPixels(SDL_Window *window, int *w, int *h);
bool SDLCALL SDL_SetWindowFullscreenMode(SDL_Window *window, const SDL_DisplayMode *mode);
bool SDLCALL SDL_SetWindowFullscreen(SDL_Window *window, bool fullscreen);
bool SDLCALL SDL_SyncWindow(SDL_Window *window);

static inline SDL_DisplayID SDL_GetPrimaryDisplay(void) { return (SDL_DisplayID)1u; }
static inline bool SDL_GetDisplayBounds(SDL_DisplayID displayID, SDL_Rect *rect) {
    if (!rect) return false;
    const SDL_DisplayMode *m = SDL_GetDesktopDisplayMode(displayID);
    rect->x = 0;
    rect->y = 0;
    rect->w = m ? m->w : 1920;
    rect->h = m ? m->h : 1080;
    return true;
}
static inline bool SDL_GetWindowPosition(SDL_Window *window, int *x, int *y) {
    (void)window;
    if (x) *x = 0;
    if (y) *y = 0;
    return true;
}
static inline bool SDL_GetWindowSize(SDL_Window *window, int *w, int *h) {
    return SDL_GetWindowSizeInPixels(window, w, h);
}
static inline bool SDL_SetWindowTitle(SDL_Window *window, const char *title) {
    (void)window; (void)title; return true;
}
static inline bool SDL_MinimizeWindow(SDL_Window *window) { (void)window; return true; }
static inline bool SDL_RestoreWindow(SDL_Window *window) { (void)window; return true; }

/* ---- Mouse, keyboard, scancodes ---- */

typedef Uint32 SDL_MouseID;
typedef Uint32 SDL_KeyboardID;
typedef Uint32 SDL_MouseButtonFlags;
typedef Uint32 SDL_MouseWheelDirection;
typedef Uint32 SDL_Keycode;
typedef Uint16 SDL_Keymod;

#define SDL_KMOD_NONE 0x0000u
#define SDLK_SCANCODE_MASK (1u << 30)
#define SDL_SCANCODE_TO_KEYCODE(X) ((X) | SDLK_SCANCODE_MASK)
#define SDLK_ESCAPE 0x0000001bu

#define SDL_BUTTON_LEFT   1
#define SDL_BUTTON_MIDDLE 2
#define SDL_BUTTON_RIGHT  3
#define SDL_BUTTON_X1     4
#define SDL_BUTTON_X2     5
#define SDL_BUTTON_MASK(X) (1u << ((X) - 1))

static inline const bool *SDL_GetKeyboardState(int *numkeys) {
    static const bool k_empty[512] = {0};
    if (numkeys) *numkeys = 512;
    return k_empty;
}
static inline SDL_MouseButtonFlags SDL_GetMouseState(float *x, float *y) {
    if (x) *x = 0.0f;
    if (y) *y = 0.0f;
    return 0u;
}

bool SDLCALL SDL_SetWindowRelativeMouseMode(SDL_Window *window, bool enabled);

typedef enum SDL_Scancode {
    SDL_SCANCODE_UNKNOWN = 0,
    SDL_SCANCODE_A = 4,
    SDL_SCANCODE_E = 8,
    SDL_SCANCODE_Q = 20,
    SDL_SCANCODE_1 = 30,
    SDL_SCANCODE_0 = 39,
    SDL_SCANCODE_RETURN = 40,
    SDL_SCANCODE_ESCAPE = 41,
    SDL_SCANCODE_BACKSPACE = 42,
    SDL_SCANCODE_TAB = 43,
    SDL_SCANCODE_SPACE = 44,
    SDL_SCANCODE_MINUS = 45,
    SDL_SCANCODE_EQUALS = 46,
    SDL_SCANCODE_LEFTBRACKET = 47,
    SDL_SCANCODE_RIGHTBRACKET = 48,
    SDL_SCANCODE_BACKSLASH = 49,
    SDL_SCANCODE_SEMICOLON = 51,
    SDL_SCANCODE_APOSTROPHE = 52,
    SDL_SCANCODE_GRAVE = 53,
    SDL_SCANCODE_COMMA = 54,
    SDL_SCANCODE_PERIOD = 55,
    SDL_SCANCODE_SLASH = 56,
    SDL_SCANCODE_CAPSLOCK = 57,
    SDL_SCANCODE_F1 = 58,
    SDL_SCANCODE_F2 = 59,
    SDL_SCANCODE_F3 = 60,
    SDL_SCANCODE_F4 = 61,
    SDL_SCANCODE_F5 = 62,
    SDL_SCANCODE_F6 = 63,
    SDL_SCANCODE_F7 = 64,
    SDL_SCANCODE_F8 = 65,
    SDL_SCANCODE_F9 = 66,
    SDL_SCANCODE_F10 = 67,
    SDL_SCANCODE_F11 = 68,
    SDL_SCANCODE_F12 = 69,
    SDL_SCANCODE_INSERT = 73,
    SDL_SCANCODE_HOME = 74,
    SDL_SCANCODE_PAGEUP = 75,
    SDL_SCANCODE_DELETE = 76,
    SDL_SCANCODE_END = 77,
    SDL_SCANCODE_PAGEDOWN = 78,
    SDL_SCANCODE_RIGHT = 79,
    SDL_SCANCODE_LEFT = 80,
    SDL_SCANCODE_DOWN = 81,
    SDL_SCANCODE_UP = 82,
    SDL_SCANCODE_KP_DIVIDE = 84,
    SDL_SCANCODE_KP_MULTIPLY = 85,
    SDL_SCANCODE_KP_MINUS = 86,
    SDL_SCANCODE_KP_PLUS = 87,
    SDL_SCANCODE_KP_ENTER = 88,
    SDL_SCANCODE_KP_1 = 89,
    SDL_SCANCODE_KP_0 = 98,
    SDL_SCANCODE_KP_PERIOD = 99,
    SDL_SCANCODE_LCTRL = 224,
    SDL_SCANCODE_LSHIFT = 225,
    SDL_SCANCODE_LALT = 226,
    SDL_SCANCODE_RCTRL = 228,
    SDL_SCANCODE_RSHIFT = 229,
    SDL_SCANCODE_RALT = 230,
    SDL_SCANCODE_COUNT = 512
} SDL_Scancode;

SDL_Keycode SDLCALL SDL_GetKeyFromScancode(SDL_Scancode scancode, SDL_Keymod modstate, bool key_event);

/* ---- Events ---- */

typedef enum SDL_EventType {
    SDL_EVENT_QUIT = 0x100,
    SDL_EVENT_DISPLAY_CURRENT_MODE_CHANGED = 0x156,
    SDL_EVENT_WINDOW_MOVED = 0x205,
    SDL_EVENT_WINDOW_RESIZED = 0x206,
    SDL_EVENT_WINDOW_PIXEL_SIZE_CHANGED = 0x207,
    SDL_EVENT_WINDOW_MINIMIZED = 0x209,
    SDL_EVENT_WINDOW_RESTORED = 0x20B,
    SDL_EVENT_WINDOW_FOCUS_GAINED = 0x20E,
    SDL_EVENT_WINDOW_FOCUS_LOST = 0x20F,
    SDL_EVENT_WINDOW_CLOSE_REQUESTED = 0x210,
    SDL_EVENT_WINDOW_DISPLAY_CHANGED = 0x213,
    SDL_EVENT_WINDOW_DISPLAY_SCALE_CHANGED = 0x214,
    SDL_EVENT_KEY_DOWN = 0x300,
    SDL_EVENT_KEY_UP = 0x301,
    SDL_EVENT_MOUSE_MOTION = 0x400,
    SDL_EVENT_MOUSE_BUTTON_DOWN = 0x401,
    SDL_EVENT_MOUSE_BUTTON_UP = 0x402,
    SDL_EVENT_MOUSE_WHEEL = 0x403,
    SDL_EVENT_GAMEPAD_SENSOR_UPDATE = 0x659,
    SDL_EVENT_USER = 0x8000
} SDL_EventType;

typedef struct SDL_CommonEvent {
    Uint32 type;
    Uint32 reserved;
    Uint64 timestamp;
} SDL_CommonEvent;

typedef struct SDL_WindowEvent {
    SDL_EventType type;
    Uint32 reserved;
    Uint64 timestamp;
    SDL_WindowID windowID;
    Sint32 data1;
    Sint32 data2;
} SDL_WindowEvent;

typedef struct SDL_KeyboardEvent {
    SDL_EventType type;
    Uint32 reserved;
    Uint64 timestamp;
    SDL_WindowID windowID;
    SDL_KeyboardID which;
    SDL_Scancode scancode;
    SDL_Keycode key;
    SDL_Keymod mod;
    Uint16 raw;
    bool down;
    bool repeat;
} SDL_KeyboardEvent;

typedef struct SDL_MouseMotionEvent {
    SDL_EventType type;
    Uint32 reserved;
    Uint64 timestamp;
    SDL_WindowID windowID;
    SDL_MouseID which;
    SDL_MouseButtonFlags state;
    float x;
    float y;
    float xrel;
    float yrel;
} SDL_MouseMotionEvent;

typedef struct SDL_MouseButtonEvent {
    SDL_EventType type;
    Uint32 reserved;
    Uint64 timestamp;
    SDL_WindowID windowID;
    SDL_MouseID which;
    Uint8 button;
    bool down;
    Uint8 clicks;
    Uint8 padding;
    float x;
    float y;
} SDL_MouseButtonEvent;

typedef struct SDL_MouseWheelEvent {
    SDL_EventType type;
    Uint32 reserved;
    Uint64 timestamp;
    SDL_WindowID windowID;
    SDL_MouseID which;
    float x;
    float y;
    SDL_MouseWheelDirection direction;
    float mouse_x;
    float mouse_y;
    Sint32 integer_x;
    Sint32 integer_y;
} SDL_MouseWheelEvent;

typedef struct SDL_UserEvent {
    Uint32 type;
    Uint32 reserved;
    Uint64 timestamp;
    SDL_WindowID windowID;
    Sint32 code;
    void *data1;
    void *data2;
} SDL_UserEvent;

typedef union SDL_Event {
    Uint32 type;
    SDL_CommonEvent common;
    SDL_WindowEvent window;
    SDL_KeyboardEvent key;
    SDL_MouseMotionEvent motion;
    SDL_MouseButtonEvent button;
    SDL_MouseWheelEvent wheel;
    SDL_UserEvent user;
    Uint8 padding[128];
} SDL_Event;

void SDLCALL SDL_SetEventEnabled(Uint32 type, bool enabled);
Uint32 SDLCALL SDL_RegisterEvents(int numevents);
bool SDLCALL SDL_PushEvent(SDL_Event *event);
bool SDLCALL SDL_WaitEventTimeout(SDL_Event *event, Sint32 timeoutMS);
void SDLCALL SDL_PumpEvents(void);

static inline bool SDL_PollEvent(SDL_Event *event) {
    return SDL_WaitEventTimeout(event, 0);
}

#define SDL_MESSAGEBOX_ERROR       0x00000010u
#define SDL_MESSAGEBOX_WARNING     0x00000020u
#define SDL_MESSAGEBOX_INFORMATION 0x00000040u
#define SDL_MESSAGEBOX_BUTTON_RETURNKEY_DEFAULT 0x00000001u
#define SDL_MESSAGEBOX_BUTTON_ESCAPEKEY_DEFAULT 0x00000002u

typedef struct SDL_MessageBoxButtonData {
    Uint32 flags;
    int buttonID;
    const char *text;
} SDL_MessageBoxButtonData;

typedef struct SDL_MessageBoxData {
    Uint32 flags;
    SDL_Window *window;
    const char *title;
    const char *message;
    int numbuttons;
    const SDL_MessageBoxButtonData *buttons;
    const void *colorScheme;
} SDL_MessageBoxData;

static inline bool SDL_ShowMessageBox(const SDL_MessageBoxData *messageboxdata, int *buttonid) {
    (void)messageboxdata;
    if (buttonid) *buttonid = 0;
    return true;
}

#ifdef __cplusplus
}
#endif

#endif /* PORT_PS5_SDL_H */
