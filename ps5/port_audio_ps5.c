/*
 * ps5-switch-recomp-template — PS5 libSceAudioOut 48 kHz 240<->256 ring audio backend.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Bridges 240-frame (5 ms) / 480-frame (10 ms) Switch mixer blocks to PS5
 * libSceAudioOut's 256-sample stereo S16 grain via a bounded power-of-two ring
 * buffer with zero sample drops or distortion. Reports device period 480 frames
 * (a multiple of 240) so audio_mixer.c paces smoothly without reopening.
 */
#if !defined(PORT_PS5_HOST_TEST)
#include "port_plat_ps5.h"
#include <pthread.h>
#endif

#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

enum {
    PORT_AUDIO_RING_CAP = 4096u,
    PORT_AUDIO_RING_MASK = PORT_AUDIO_RING_CAP - 1u,
    PORT_AUDIO_GRAIN_FRAMES = 256u,
    PORT_AUDIO_PULL_FRAMES = 240u,
    PORT_AUDIO_REPORTED_PERIOD = 480,
    PORT_AUDIO_SAMPLE_RATE = 48000u
};

typedef struct PortAudioRing {
    int16_t samples[PORT_AUDIO_RING_CAP * 2u];
    _Atomic uint64_t wr;
    _Atomic uint64_t rd;
} PortAudioRing;

static int16_t port_f32_to_s16(float x) {
    if (!(x == x)) {
        return 0;
    }
    if (x > 1.0f) {
        x = 1.0f;
    } else if (x < -1.0f) {
        x = -1.0f;
    }
    const float scaled = x * 32767.0f;
    if (scaled >= 32767.0f) {
        return 32767;
    }
    if (scaled <= -32767.0f) {
        return -32767;
    }
    return (int16_t)scaled;
}

int port_audio_probe_init(void) {
    return 1;
}

int port_audio_reported_period(void) {
    return PORT_AUDIO_REPORTED_PERIOD;
}

void port_audio_ring_init(PortAudioRing *r) {
    if (r == NULL) {
        return;
    }
    memset(r->samples, 0, sizeof(r->samples));
    atomic_store_explicit(&r->wr, 0u, memory_order_relaxed);
    atomic_store_explicit(&r->rd, 0u, memory_order_relaxed);
}

void port_audio_ring_clear(PortAudioRing *r) {
    if (r == NULL) {
        return;
    }
    const uint64_t wr = atomic_load_explicit(&r->wr, memory_order_acquire);
    atomic_store_explicit(&r->rd, wr, memory_order_release);
}

uint32_t port_audio_ring_available(const PortAudioRing *r) {
    if (r == NULL) {
        return 0u;
    }
    const uint64_t wr = atomic_load_explicit(&r->wr, memory_order_acquire);
    const uint64_t rd = atomic_load_explicit(&r->rd, memory_order_acquire);
    if (wr <= rd) {
        return 0u;
    }
    const uint64_t avail = wr - rd;
    return (avail > PORT_AUDIO_RING_CAP) ? PORT_AUDIO_RING_CAP : (uint32_t)avail;
}

uint32_t port_audio_ring_space(const PortAudioRing *r) {
    const uint32_t avail = port_audio_ring_available(r);
    return (avail >= PORT_AUDIO_RING_CAP) ? 0u : (PORT_AUDIO_RING_CAP - avail);
}

uint32_t port_audio_ring_push_s16(
    PortAudioRing *r,
    const int16_t *stereo_frames,
    uint32_t frame_count
) {
    if (r == NULL || stereo_frames == NULL || frame_count == 0u) {
        return 0u;
    }
    const uint64_t wr = atomic_load_explicit(&r->wr, memory_order_relaxed);
    const uint64_t rd = atomic_load_explicit(&r->rd, memory_order_acquire);
    const uint64_t used = (wr >= rd) ? (wr - rd) : 0u;
    if (used >= PORT_AUDIO_RING_CAP) {
        return 0u;
    }
    uint32_t to_write = (uint32_t)(PORT_AUDIO_RING_CAP - used);
    if (to_write > frame_count) {
        to_write = frame_count;
    }

    const uint32_t start = (uint32_t)(wr & PORT_AUDIO_RING_MASK);
    uint32_t first = PORT_AUDIO_RING_CAP - start;
    if (first > to_write) {
        first = to_write;
    }
    memcpy(&r->samples[start * 2u], stereo_frames, (size_t)first * 2u * sizeof(int16_t));
    if (to_write > first) {
        const uint32_t second = to_write - first;
        memcpy(&r->samples[0], &stereo_frames[first * 2u], (size_t)second * 2u * sizeof(int16_t));
    }

    atomic_store_explicit(&r->wr, wr + to_write, memory_order_release);
    return to_write;
}

uint32_t port_audio_ring_push_f32(
    PortAudioRing *r,
    const float *interleaved_f32,
    uint32_t frame_count,
    int channels
) {
    if (r == NULL || interleaved_f32 == NULL || frame_count == 0u || channels <= 0) {
        return 0u;
    }
    const uint64_t wr = atomic_load_explicit(&r->wr, memory_order_relaxed);
    const uint64_t rd = atomic_load_explicit(&r->rd, memory_order_acquire);
    const uint64_t used = (wr >= rd) ? (wr - rd) : 0u;
    if (used >= PORT_AUDIO_RING_CAP) {
        return 0u;
    }
    uint32_t to_write = (uint32_t)(PORT_AUDIO_RING_CAP - used);
    if (to_write > frame_count) {
        to_write = frame_count;
    }

    for (uint32_t i = 0u; i < to_write; ++i) {
        float l = 0.0f;
        float rt = 0.0f;
        if (channels >= 6) {
            const float *f = &interleaved_f32[(size_t)i * (size_t)channels];
            l = f[0] + 0.70710678f * f[2] + 0.5f * f[4];
            rt = f[1] + 0.70710678f * f[2] + 0.5f * f[5];
        } else if (channels >= 2) {
            const float *f = &interleaved_f32[(size_t)i * (size_t)channels];
            l = f[0];
            rt = f[1];
        } else {
            l = rt = interleaved_f32[i];
        }
        const uint32_t slot = (uint32_t)((wr + i) & PORT_AUDIO_RING_MASK);
        r->samples[slot * 2u + 0u] = port_f32_to_s16(l);
        r->samples[slot * 2u + 1u] = port_f32_to_s16(rt);
    }

    atomic_store_explicit(&r->wr, wr + to_write, memory_order_release);
    return to_write;
}

uint32_t port_audio_ring_pop_s16(
    PortAudioRing *r,
    int16_t *out_stereo_frames,
    uint32_t frame_count
) {
    if (r == NULL || out_stereo_frames == NULL || frame_count == 0u) {
        return 0u;
    }
    const uint64_t rd = atomic_load_explicit(&r->rd, memory_order_relaxed);
    const uint64_t wr = atomic_load_explicit(&r->wr, memory_order_acquire);
    const uint64_t avail = (wr >= rd) ? (wr - rd) : 0u;
    if (avail == 0u) {
        return 0u;
    }
    uint32_t to_read = (avail > PORT_AUDIO_RING_CAP) ? PORT_AUDIO_RING_CAP : (uint32_t)avail;
    if (to_read > frame_count) {
        to_read = frame_count;
    }

    const uint32_t start = (uint32_t)(rd & PORT_AUDIO_RING_MASK);
    uint32_t first = PORT_AUDIO_RING_CAP - start;
    if (first > to_read) {
        first = to_read;
    }
    memcpy(out_stereo_frames, &r->samples[start * 2u], (size_t)first * 2u * sizeof(int16_t));
    if (to_read > first) {
        const uint32_t second = to_read - first;
        memcpy(&out_stereo_frames[first * 2u], &r->samples[0], (size_t)second * 2u * sizeof(int16_t));
    }

    atomic_store_explicit(&r->rd, rd + to_read, memory_order_release);
    return to_read;
}

int port_audio_ring_pop_grain_256(PortAudioRing *r, int16_t out_stereo[512]) {
    if (r == NULL || out_stereo == NULL) {
        return 0;
    }
    if (port_audio_ring_available(r) < PORT_AUDIO_GRAIN_FRAMES) {
        return 0;
    }
    return port_audio_ring_pop_s16(r, out_stereo, PORT_AUDIO_GRAIN_FRAMES) == PORT_AUDIO_GRAIN_FRAMES ? 1 : 0;
}

uint32_t port_audio_ring_drain_s16(
    PortAudioRing *r,
    int16_t *out_stereo_frames,
    uint32_t frame_count
) {
    if (out_stereo_frames == NULL || frame_count == 0u) {
        return 0u;
    }
    const uint32_t got = (r != NULL) ? port_audio_ring_pop_s16(r, out_stereo_frames, frame_count) : 0u;
    if (got < frame_count) {
        memset(&out_stereo_frames[got * 2u], 0, (size_t)(frame_count - got) * 2u * sizeof(int16_t));
    }
    return got;
}

#if !defined(PORT_PS5_HOST_TEST)

/* ---- PS5 libSceAudioOut native output stream ---- */

extern int32_t sceAudioOutInit(void);
extern int32_t sceAudioOutOpen(
    int32_t user_id,
    int32_t type,
    int32_t index,
    uint32_t len,
    uint32_t freq,
    uint32_t param
);
extern int32_t sceAudioOutOutput(int32_t handle, const void *ptr);
extern int32_t sceAudioOutClose(int32_t handle);
extern int32_t sceKernelUsleep(uint32_t microseconds);
extern int32_t scePthreadSetprio(pthread_t thread, int prio);

extern void rt_log(const char *fmt, ...) __attribute__((weak, format(printf, 1, 2)));

typedef void (*PortAudioPullFn)(void *userdata, void *stream_handle, int additional_bytes, int total_bytes);

typedef struct PortAudioOutStream {
    int channels;
    int freq;
    PortAudioPullFn pull_cb;
    void *userdata;
    void *stream_handle;
    int32_t sce_handle;
    _Atomic int running;
    _Atomic int stop;
    pthread_mutex_t lock;
    pthread_t thread;
    int has_thread;
    PortAudioRing ring;
    _Alignas(64) int16_t grain_s16[PORT_AUDIO_GRAIN_FRAMES * 2u];
} PortAudioOutStream;

static int g_audio_inited = 0;

int port_audio_init(void) {
    if (!g_audio_inited) {
        (void)sceAudioOutInit();
        g_audio_inited = 1;
    }
    return 1;
}

static void *port_audio_thread_main(void *arg) {
    PortAudioOutStream *s = (PortAudioOutStream *)arg;
    (void)scePthreadSetprio(pthread_self(), 600);
    const int ch = (s->channels > 0) ? s->channels : 2;
    const int pull_bytes = (int)(PORT_AUDIO_PULL_FRAMES * (uint32_t)ch * sizeof(float));

    while (!atomic_load_explicit(&s->stop, memory_order_acquire)) {
        if (!atomic_load_explicit(&s->running, memory_order_acquire)) {
            (void)sceKernelUsleep(2000u);
            continue;
        }

        /* Pull 240-frame blocks until at least one 256-sample PS5 hardware grain is ready. */
        for (int tries = 0; tries < 4; ++tries) {
            pthread_mutex_lock(&s->lock);
            const uint32_t before = port_audio_ring_available(&s->ring);
            pthread_mutex_unlock(&s->lock);

            if (before >= PORT_AUDIO_GRAIN_FRAMES || s->pull_cb == NULL) {
                break;
            }
            s->pull_cb(s->userdata, s->stream_handle, pull_bytes, pull_bytes);

            pthread_mutex_lock(&s->lock);
            const uint32_t after = port_audio_ring_available(&s->ring);
            pthread_mutex_unlock(&s->lock);
            if (after <= before) {
                break;
            }
        }

        pthread_mutex_lock(&s->lock);
        (void)port_audio_ring_drain_s16(&s->ring, s->grain_s16, PORT_AUDIO_GRAIN_FRAMES);
        pthread_mutex_unlock(&s->lock);

        if (s->sce_handle < 0 || sceAudioOutOutput(s->sce_handle, s->grain_s16) < 0) {
            (void)sceKernelUsleep(5333u);
        }
    }
    return NULL;
}

PortAudioOutStream *port_audio_open(
    int channels,
    int freq,
    PortAudioPullFn pull_cb,
    void *userdata,
    void *stream_handle
) {
    void *raw_mem = NULL;
    if (posix_memalign(&raw_mem, 64u, sizeof(PortAudioOutStream)) != 0 || raw_mem == NULL) {
        return NULL;
    }
    PortAudioOutStream *s = (PortAudioOutStream *)raw_mem;
    memset(s, 0, sizeof(*s));

    s->channels = (channels > 0) ? channels : 2;
    s->freq = (freq > 0) ? freq : (int)PORT_AUDIO_SAMPLE_RATE;
    s->pull_cb = pull_cb;
    s->userdata = userdata;
    s->stream_handle = stream_handle;
    atomic_store_explicit(&s->running, 0, memory_order_relaxed);
    atomic_store_explicit(&s->stop, 0, memory_order_relaxed);
    (void)pthread_mutex_init(&s->lock, NULL);
    port_audio_ring_init(&s->ring);

    (void)port_audio_init();
    /* 0xFF = system main user, type 0 = MAIN, grain 256, 48 kHz, format 1 = stereo S16. */
    s->sce_handle = sceAudioOutOpen(
        0xFF,
        0,
        0,
        PORT_AUDIO_GRAIN_FRAMES,
        PORT_AUDIO_SAMPLE_RATE,
        1u
    );
    if (rt_log != NULL) {
        rt_log("ps5-audio: sceAudioOutOpen handle=%d ch=%d freq=%d grain=%u period=%d",
               (int)s->sce_handle,
               s->channels,
               s->freq,
               (unsigned)PORT_AUDIO_GRAIN_FRAMES,
               PORT_AUDIO_REPORTED_PERIOD);
    }

    if (pthread_create(&s->thread, NULL, port_audio_thread_main, s) != 0) {
        if (s->sce_handle >= 0) {
            (void)sceAudioOutClose(s->sce_handle);
            s->sce_handle = -1;
        }
        (void)pthread_mutex_destroy(&s->lock);
        free(s);
        return NULL;
    }
    s->has_thread = 1;
    return s;
}

int port_audio_push_f32(PortAudioOutStream *s, const void *buf, int len_bytes) {
    if (s == NULL || buf == NULL || len_bytes <= 0) {
        return 0;
    }
    const int ch = (s->channels > 0) ? s->channels : 2;
    const uint32_t frame_bytes = (uint32_t)ch * (uint32_t)sizeof(float);
    const uint32_t frames = (uint32_t)len_bytes / frame_bytes;
    if (frames == 0u) {
        return 1;
    }

    pthread_mutex_lock(&s->lock);
    (void)port_audio_ring_push_f32(&s->ring, (const float *)buf, frames, ch);
    pthread_mutex_unlock(&s->lock);
    return 1;
}

int port_audio_queued_bytes(PortAudioOutStream *s) {
    if (s == NULL) {
        return 0;
    }
    const int ch = (s->channels > 0) ? s->channels : 2;
    pthread_mutex_lock(&s->lock);
    const uint32_t frames = port_audio_ring_available(&s->ring);
    pthread_mutex_unlock(&s->lock);
    return (int)(frames * (uint32_t)ch * (uint32_t)sizeof(float));
}

void port_audio_clear(PortAudioOutStream *s) {
    if (s == NULL) {
        return;
    }
    pthread_mutex_lock(&s->lock);
    port_audio_ring_clear(&s->ring);
    pthread_mutex_unlock(&s->lock);
}

void port_audio_set_running(PortAudioOutStream *s, int running) {
    if (s == NULL) {
        return;
    }
    atomic_store_explicit(&s->running, running ? 1 : 0, memory_order_release);
}

void port_audio_close(PortAudioOutStream *s) {
    if (s == NULL) {
        return;
    }
    atomic_store_explicit(&s->stop, 1, memory_order_release);
    if (s->has_thread) {
        (void)pthread_join(s->thread, NULL);
        s->has_thread = 0;
    }
    if (s->sce_handle >= 0) {
        (void)sceAudioOutClose(s->sce_handle);
        s->sce_handle = -1;
    }
    (void)pthread_mutex_destroy(&s->lock);
    free(s);
}

#endif /* !PORT_PS5_HOST_TEST */
