/*
 * bayo2-ps5-recomp — PS5 libSceAudioOut waveOut backend (48 kHz stereo S16).
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Implements the waveOut* subset of third_party/upstream/runtime/linux/mmsystem.h
 * consumed by nnaudio.c using PS5 libSceAudioOut:
 *   - Opens system user 0xFF, MAIN port, 256-sample grain @ 48 kHz stereo S16
 *   - Dedicated audio thread at scePthreadSetprio 600 with 5333 us error pacing
 *   - 4096-frame lock-free SPSC stereo ring buffer with continuous drain
 *   - 240-frame smooth linear underrun crossfade to eliminate clicks/pops
 */
#include <malloc_np.h>

#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wbuiltin-macro-redefined"
#pragma push_macro("__STDC__")
#undef __STDC__
#define __STDC__ 0
#include "mmsystem.h"
#pragma pop_macro("__STDC__")
#pragma clang diagnostic pop

#include <pthread.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum {
    BAYO2_AUDIO_USER_SYSTEM    = 0xFF,
    BAYO2_AUDIO_PORT_MAIN      = 0,
    BAYO2_AUDIO_FMT_S16_STEREO = 1u,
    BAYO2_AUDIO_THREAD_PRIO    = 600,
    BAYO2_AUDIO_ERR_PACE_US    = 5333u,
    BAYO2_AUDIO_RING_CAP       = 4096u,
    BAYO2_AUDIO_RING_MASK      = BAYO2_AUDIO_RING_CAP - 1u,
    BAYO2_AUDIO_GRAIN_FRAMES   = 256u,
    BAYO2_AUDIO_UNDERRUN_XFADE = 240u,
    BAYO2_AUDIO_SAMPLE_RATE    = 48000u
};

/* ---- PS5 libSceAudioOut & kernel ABI declarations ---- */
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

extern void port_ps5_klog(const char *msg) __attribute__((weak));
extern int bayo2_ps5_hud_audio_volume_pct(void) __attribute__((weak));

typedef struct Bayo2AudioRing {
    int16_t samples[BAYO2_AUDIO_RING_CAP * 2u];
    _Atomic uint64_t wr;
    _Atomic uint64_t rd;
} Bayo2AudioRing;

struct WaveOut {
    int32_t sce_handle;
    int channels;
    int block;
    HANDLE event;
    _Atomic int paused;
    _Atomic int stop;
    _Atomic int reset_pending;
    _Atomic uint32_t vol_l;
    _Atomic uint32_t vol_r;
    _Atomic uint64_t played_frames;
    pthread_mutex_t q_lock;
    WAVEHDR *head;
    WAVEHDR *tail;
    size_t off;
    WAVEHDR *inflight_head;
    WAVEHDR *inflight_tail;
    pthread_t thread;
    int has_thread;
    Bayo2AudioRing ring;
    _Alignas(64) int16_t grain_s16[BAYO2_AUDIO_GRAIN_FRAMES * 2u];
};

static _Atomic int g_sce_audio_inited = 0;
static _Atomic int g_hud_audio_paused = 0;

void bayo2_ps5_audio_pause_hook(int paused) {
    atomic_store_explicit(&g_hud_audio_paused, paused ? 1 : 0, memory_order_release);
}

static int read_hud_volume_pct(void) {
    if (atomic_load_explicit(&g_hud_audio_paused, memory_order_acquire) != 0) {
        return 0;
    }
    if (bayo2_ps5_hud_audio_volume_pct == NULL) {
        return 100;
    }
    int pct = bayo2_ps5_hud_audio_volume_pct();
    if (pct < 0) {
        return 0;
    }
    if (pct > 100) {
        return 100;
    }
    return pct;
}

static void ring_init(Bayo2AudioRing *r) {
    memset(r->samples, 0, sizeof(r->samples));
    atomic_store_explicit(&r->wr, 0u, memory_order_relaxed);
    atomic_store_explicit(&r->rd, 0u, memory_order_relaxed);
}

static uint32_t ring_available(const Bayo2AudioRing *r) {
    const uint64_t wr = atomic_load_explicit(&r->wr, memory_order_acquire);
    const uint64_t rd = atomic_load_explicit(&r->rd, memory_order_acquire);
    if (wr <= rd) {
        return 0u;
    }
    const uint64_t avail = wr - rd;
    return (avail > BAYO2_AUDIO_RING_CAP) ? BAYO2_AUDIO_RING_CAP : (uint32_t)avail;
}

static uint32_t ring_space(const Bayo2AudioRing *r) {
    const uint32_t avail = ring_available(r);
    return (avail >= BAYO2_AUDIO_RING_CAP) ? 0u : (BAYO2_AUDIO_RING_CAP - avail);
}

static uint32_t ring_push_pcm16(
    Bayo2AudioRing *r,
    const int16_t *in_frames,
    uint32_t frame_count,
    int channels
) {
    if (frame_count == 0u || in_frames == NULL) {
        return 0u;
    }
    const uint64_t wr = atomic_load_explicit(&r->wr, memory_order_relaxed);
    const uint64_t rd = atomic_load_explicit(&r->rd, memory_order_acquire);
    const uint64_t used = (wr >= rd) ? (wr - rd) : 0u;
    if (used >= BAYO2_AUDIO_RING_CAP) {
        return 0u;
    }
    uint32_t to_write = (uint32_t)(BAYO2_AUDIO_RING_CAP - used);
    if (to_write > frame_count) {
        to_write = frame_count;
    }

    if (channels == 2) {
        const uint32_t start = (uint32_t)(wr & BAYO2_AUDIO_RING_MASK);
        uint32_t first = BAYO2_AUDIO_RING_CAP - start;
        if (first > to_write) {
            first = to_write;
        }
        memcpy(&r->samples[start * 2u], in_frames, (size_t)first * 2u * sizeof(int16_t));
        if (to_write > first) {
            const uint32_t second = to_write - first;
            memcpy(&r->samples[0], &in_frames[first * 2u], (size_t)second * 2u * sizeof(int16_t));
        }
    } else {
        const int ch = (channels > 0) ? channels : 1;
        for (uint32_t i = 0u; i < to_write; ++i) {
            const int16_t l = in_frames[(size_t)i * (size_t)ch];
            const int16_t rt = (ch >= 2) ? in_frames[(size_t)i * (size_t)ch + 1u] : l;
            const uint32_t slot = (uint32_t)((wr + i) & BAYO2_AUDIO_RING_MASK);
            r->samples[slot * 2u + 0u] = l;
            r->samples[slot * 2u + 1u] = rt;
        }
    }

    atomic_store_explicit(&r->wr, wr + to_write, memory_order_release);
    return to_write;
}

static uint32_t ring_pop_s16(Bayo2AudioRing *r, int16_t *out_stereo, uint32_t frame_count) {
    if (frame_count == 0u || out_stereo == NULL) {
        return 0u;
    }
    const uint64_t rd = atomic_load_explicit(&r->rd, memory_order_relaxed);
    const uint64_t wr = atomic_load_explicit(&r->wr, memory_order_acquire);
    const uint64_t avail = (wr >= rd) ? (wr - rd) : 0u;
    if (avail == 0u) {
        return 0u;
    }
    uint32_t to_read = (avail > BAYO2_AUDIO_RING_CAP) ? BAYO2_AUDIO_RING_CAP : (uint32_t)avail;
    if (to_read > frame_count) {
        to_read = frame_count;
    }

    const uint32_t start = (uint32_t)(rd & BAYO2_AUDIO_RING_MASK);
    uint32_t first = BAYO2_AUDIO_RING_CAP - start;
    if (first > to_read) {
        first = to_read;
    }
    memcpy(out_stereo, &r->samples[start * 2u], (size_t)first * 2u * sizeof(int16_t));
    if (to_read > first) {
        const uint32_t second = to_read - first;
        memcpy(&out_stereo[first * 2u], &r->samples[0], (size_t)second * 2u * sizeof(int16_t));
    }

    atomic_store_explicit(&r->rd, rd + to_read, memory_order_release);
    return to_read;
}

static void pump_headers_to_ring(struct WaveOut *w) {
    pthread_mutex_lock(&w->q_lock);
    while (w->head != NULL) {
        const uint32_t space = ring_space(&w->ring);
        if (space == 0u) {
            break;
        }
        WAVEHDR *h = w->head;
        const size_t len = (size_t)h->dwBufferLength;
        const size_t left_bytes = (len > w->off) ? (len - w->off) : 0u;
        const uint32_t left_frames = (uint32_t)(left_bytes / (size_t)w->block);
        if (left_frames > 0u) {
            const uint32_t want = (left_frames < space) ? left_frames : space;
            const int16_t *src = (const int16_t *)(const void *)(h->lpData + w->off);
            const uint32_t pushed = ring_push_pcm16(&w->ring, src, want, w->channels);
            w->off += (size_t)pushed * (size_t)w->block;
            if (pushed < want) {
                break;
            }
        }
        if (w->off >= len || left_frames == 0u) {
            w->head = h->lpNext;
            if (w->head == NULL) {
                w->tail = NULL;
            }
            w->off = 0u;
            h->lpNext = NULL;
            h->reserved = (DWORD_PTR)atomic_load_explicit(&w->ring.wr, memory_order_relaxed);
            if (w->inflight_tail != NULL) {
                w->inflight_tail->lpNext = h;
            } else {
                w->inflight_head = h;
            }
            w->inflight_tail = h;
        }
    }
    pthread_mutex_unlock(&w->q_lock);
}

static void retire_inflight_headers(struct WaveOut *w, uint64_t rd_now) {
    int completed = 0;
    pthread_mutex_lock(&w->q_lock);
    while (w->inflight_head != NULL) {
        WAVEHDR *h = w->inflight_head;
        if ((uint64_t)h->reserved > rd_now) {
            break;
        }
        w->inflight_head = h->lpNext;
        if (w->inflight_head == NULL) {
            w->inflight_tail = NULL;
        }
        h->lpNext = NULL;
        h->dwFlags = (h->dwFlags & ~WHDR_INQUEUE) | WHDR_DONE;
        completed = 1;
    }
    pthread_mutex_unlock(&w->q_lock);
    if (completed && w->event != NULL) {
        SetEvent(w->event);
    }
}

static void apply_gain_and_xfade(
    struct WaveOut *w,
    uint32_t got,
    int16_t *last_l,
    int16_t *last_r,
    uint32_t *xfade_pos,
    uint32_t *prev_gl,
    uint32_t *prev_gr
) {
    const uint32_t vl = atomic_load_explicit(&w->vol_l, memory_order_relaxed);
    const uint32_t vr = atomic_load_explicit(&w->vol_r, memory_order_relaxed);
    const uint32_t hud_pct = (uint32_t)read_hud_volume_pct();
    const int32_t start_l = (int32_t)(*prev_gl);
    const int32_t start_r = (int32_t)(*prev_gr);
    const int32_t end_l = (int32_t)((vl * hud_pct) / 100u);
    const int32_t end_r = (int32_t)((vr * hud_pct) / 100u);
    if (got > 0u && (start_l != end_l || start_r != end_r || end_l != 0xFFFF || end_r != 0xFFFF)) {
        for (uint32_t i = 0u; i < got; ++i) {
            const int32_t gl = (start_l == end_l)
                ? end_l
                : start_l + ((end_l - start_l) * (int32_t)(i + 1u)) / (int32_t)got;
            const int32_t gr = (start_r == end_r)
                ? end_r
                : start_r + ((end_r - start_r) * (int32_t)(i + 1u)) / (int32_t)got;
            w->grain_s16[i * 2u + 0u] = (int16_t)(((int32_t)w->grain_s16[i * 2u + 0u] * gl) / 65535);
            w->grain_s16[i * 2u + 1u] = (int16_t)(((int32_t)w->grain_s16[i * 2u + 1u] * gr) / 65535);
        }
    }
    *prev_gl = (uint32_t)end_l;
    *prev_gr = (uint32_t)end_r;
    if (got > 0u) {
        *last_l = w->grain_s16[(got - 1u) * 2u + 0u];
        *last_r = w->grain_s16[(got - 1u) * 2u + 1u];
        *xfade_pos = 0u;
    }
    if (got < BAYO2_AUDIO_GRAIN_FRAMES) {
        for (uint32_t i = got; i < BAYO2_AUDIO_GRAIN_FRAMES; ++i) {
            if (*xfade_pos < BAYO2_AUDIO_UNDERRUN_XFADE && (*last_l != 0 || *last_r != 0)) {
                const int32_t rem = (int32_t)(BAYO2_AUDIO_UNDERRUN_XFADE - *xfade_pos);
                w->grain_s16[i * 2u + 0u] = (int16_t)(((int32_t)(*last_l) * rem) / (int32_t)BAYO2_AUDIO_UNDERRUN_XFADE);
                w->grain_s16[i * 2u + 1u] = (int16_t)(((int32_t)(*last_r) * rem) / (int32_t)BAYO2_AUDIO_UNDERRUN_XFADE);
                ++(*xfade_pos);
            } else {
                w->grain_s16[i * 2u + 0u] = 0;
                w->grain_s16[i * 2u + 1u] = 0;
            }
        }
        if (*xfade_pos >= BAYO2_AUDIO_UNDERRUN_XFADE) {
            *last_l = 0;
            *last_r = 0;
        }
    }
}

static void *waveout_thread_main(void *arg) {
    struct WaveOut *w = (struct WaveOut *)arg;
    (void)scePthreadSetprio(pthread_self(), 600);

    int16_t last_l = 0;
    int16_t last_r = 0;
    uint32_t xfade_pos = BAYO2_AUDIO_UNDERRUN_XFADE;
    const uint32_t init_pct = (uint32_t)read_hud_volume_pct();
    uint32_t prev_gl = (0xFFFFu * init_pct) / 100u;
    uint32_t prev_gr = prev_gl;

    while (!atomic_load_explicit(&w->stop, memory_order_acquire)) {
        if (atomic_exchange_explicit(&w->reset_pending, 0, memory_order_acq_rel) != 0) {
            const uint64_t wr = atomic_load_explicit(&w->ring.wr, memory_order_acquire);
            atomic_store_explicit(&w->ring.rd, wr, memory_order_release);
        }

        const int is_paused =
            atomic_load_explicit(&w->paused, memory_order_acquire);
        uint32_t got = 0u;
        if (!is_paused) {
            pump_headers_to_ring(w);
            got = ring_pop_s16(&w->ring, w->grain_s16, BAYO2_AUDIO_GRAIN_FRAMES);
            if (got > 0u) {
                const uint64_t rd_now = atomic_load_explicit(&w->ring.rd, memory_order_acquire);
                if (atomic_load_explicit(&w->reset_pending, memory_order_acquire) == 0) {
                    atomic_fetch_add_explicit(&w->played_frames, got, memory_order_relaxed);
                }
                retire_inflight_headers(w, rd_now);
            }
        }

        apply_gain_and_xfade(w, got, &last_l, &last_r, &xfade_pos, &prev_gl, &prev_gr);

        if (w->sce_handle < 0 || sceAudioOutOutput(w->sce_handle, w->grain_s16) < 0) {
            (void)sceKernelUsleep(BAYO2_AUDIO_ERR_PACE_US);
        }
    }
    return NULL;
}

MMRESULT waveOutOpen(
    HWAVEOUT *out,
    UINT dev,
    const WAVEFORMATEX *f,
    DWORD_PTR callback,
    DWORD_PTR inst,
    DWORD flags
) {
    (void)dev;
    (void)inst;
    if (out == NULL) {
        return MMSYSERR_ERROR;
    }
    *out = NULL;
    if (f == NULL || f->wFormatTag != WAVE_FORMAT_PCM || f->wBitsPerSample != 16 ||
        (f->nChannels != 1 && f->nChannels != 2)) {
        return MMSYSERR_ERROR;
    }

    void *raw = NULL;
    if (posix_memalign(&raw, 64u, sizeof(struct WaveOut)) != 0 || raw == NULL) {
        return MMSYSERR_ERROR;
    }
    struct WaveOut *w = (struct WaveOut *)raw;
    memset(w, 0, sizeof(*w));

    w->channels = f->nChannels;
    w->block = f->nBlockAlign ? f->nBlockAlign : (f->nChannels * 2);
    w->event = (flags & CALLBACK_EVENT) ? (HANDLE)callback : NULL;
    atomic_store_explicit(&w->paused, 0, memory_order_relaxed);
    atomic_store_explicit(&w->stop, 0, memory_order_relaxed);
    atomic_store_explicit(&w->reset_pending, 0, memory_order_relaxed);
    atomic_store_explicit(&w->vol_l, 0xFFFFu, memory_order_relaxed);
    atomic_store_explicit(&w->vol_r, 0xFFFFu, memory_order_relaxed);
    atomic_store_explicit(&w->played_frames, 0u, memory_order_relaxed);
    (void)pthread_mutex_init(&w->q_lock, NULL);
    ring_init(&w->ring);

    if (atomic_exchange_explicit(&g_sce_audio_inited, 1, memory_order_acq_rel) == 0) {
        (void)sceAudioOutInit();
    }

    w->sce_handle = sceAudioOutOpen(
        0xFF,
        BAYO2_AUDIO_PORT_MAIN,
        0,
        BAYO2_AUDIO_GRAIN_FRAMES,
        BAYO2_AUDIO_SAMPLE_RATE,
        BAYO2_AUDIO_FMT_S16_STEREO
    );

    if (pthread_create(&w->thread, NULL, waveout_thread_main, w) != 0) {
        if (w->sce_handle >= 0) {
            (void)sceAudioOutClose(w->sce_handle);
            w->sce_handle = -1;
        }
        (void)pthread_mutex_destroy(&w->q_lock);
        free(w);
        return MMSYSERR_NODRIVER;
    }
    w->has_thread = 1;

    if (port_ps5_klog != NULL) {
        char msg[160];
        snprintf(msg, sizeof(msg),
                 "[bayo2-ps5] waveOutOpen handle=%d ch=%d req_hz=%u ps5_hz=%u\n",
                 (int)w->sce_handle, w->channels, (unsigned)f->nSamplesPerSec,
                 (unsigned)BAYO2_AUDIO_SAMPLE_RATE);
        port_ps5_klog(msg);
    }

    *out = w;
    return MMSYSERR_NOERROR;
}

MMRESULT waveOutClose(HWAVEOUT w) {
    if (w == NULL) {
        return MMSYSERR_INVALHANDLE;
    }
    atomic_store_explicit(&w->stop, 1, memory_order_release);
    if (w->has_thread) {
        (void)pthread_join(w->thread, NULL);
        w->has_thread = 0;
    }
    if (w->sce_handle >= 0) {
        (void)sceAudioOutClose(w->sce_handle);
        w->sce_handle = -1;
    }
    (void)pthread_mutex_destroy(&w->q_lock);
    free(w);
    return MMSYSERR_NOERROR;
}

MMRESULT waveOutPrepareHeader(HWAVEOUT w, WAVEHDR *h, UINT size) {
    (void)w;
    (void)size;
    if (h == NULL) {
        return MMSYSERR_ERROR;
    }
    h->dwFlags |= WHDR_PREPARED;
    return MMSYSERR_NOERROR;
}

MMRESULT waveOutUnprepareHeader(HWAVEOUT w, WAVEHDR *h, UINT size) {
    (void)size;
    if (h == NULL) {
        return MMSYSERR_ERROR;
    }
    if (w != NULL) {
        pthread_mutex_lock(&w->q_lock);
    }
    const int busy = (h->dwFlags & WHDR_INQUEUE) != 0;
    if (!busy) {
        h->dwFlags &= ~WHDR_PREPARED;
    }
    if (w != NULL) {
        pthread_mutex_unlock(&w->q_lock);
    }
    return busy ? WAVERR_STILLPLAYING : MMSYSERR_NOERROR;
}

MMRESULT waveOutWrite(HWAVEOUT w, WAVEHDR *h, UINT size) {
    (void)size;
    if (w == NULL) {
        return MMSYSERR_INVALHANDLE;
    }
    if (h == NULL || !(h->dwFlags & WHDR_PREPARED)) {
        return WAVERR_UNPREPARED;
    }
    pthread_mutex_lock(&w->q_lock);
    h->dwFlags = (h->dwFlags & ~WHDR_DONE) | WHDR_INQUEUE;
    h->lpNext = NULL;
    if (w->tail != NULL) {
        w->tail->lpNext = h;
    } else {
        w->head = h;
    }
    w->tail = h;
    pthread_mutex_unlock(&w->q_lock);
    return MMSYSERR_NOERROR;
}

MMRESULT waveOutPause(HWAVEOUT w) {
    if (w == NULL) {
        return MMSYSERR_INVALHANDLE;
    }
    atomic_store_explicit(&w->paused, 1, memory_order_release);
    return MMSYSERR_NOERROR;
}

MMRESULT waveOutRestart(HWAVEOUT w) {
    if (w == NULL) {
        return MMSYSERR_INVALHANDLE;
    }
    atomic_store_explicit(&w->paused, 0, memory_order_release);
    return MMSYSERR_NOERROR;
}

MMRESULT waveOutReset(HWAVEOUT w) {
    if (w == NULL) {
        return MMSYSERR_INVALHANDLE;
    }
    atomic_store_explicit(&w->reset_pending, 1, memory_order_release);
    pthread_mutex_lock(&w->q_lock);
    for (WAVEHDR *h = w->inflight_head; h != NULL;) {
        WAVEHDR *next = h->lpNext;
        h->lpNext = NULL;
        h->dwFlags = (h->dwFlags & ~WHDR_INQUEUE) | WHDR_DONE;
        h = next;
    }
    for (WAVEHDR *h = w->head; h != NULL;) {
        WAVEHDR *next = h->lpNext;
        h->lpNext = NULL;
        h->dwFlags = (h->dwFlags & ~WHDR_INQUEUE) | WHDR_DONE;
        h = next;
    }
    w->inflight_head = NULL;
    w->inflight_tail = NULL;
    w->head = NULL;
    w->tail = NULL;
    w->off = 0u;
    atomic_store_explicit(&w->played_frames, 0u, memory_order_release);
    pthread_mutex_unlock(&w->q_lock);

    if (w->event != NULL) {
        SetEvent(w->event);
    }
    return MMSYSERR_NOERROR;
}

MMRESULT waveOutGetPosition(HWAVEOUT w, MMTIME *t, UINT size) {
    (void)size;
    if (w == NULL) {
        return MMSYSERR_INVALHANDLE;
    }
    if (t == NULL) {
        return MMSYSERR_ERROR;
    }
    const uint64_t frames = atomic_load_explicit(&w->played_frames, memory_order_acquire);
    if (t->wType == TIME_BYTES) {
        t->u.cb = (DWORD)(frames * (uint64_t)w->block);
    } else if (t->wType == TIME_MS) {
        t->u.ms = (DWORD)((frames * 1000u) / BAYO2_AUDIO_SAMPLE_RATE);
    } else {
        t->wType = TIME_SAMPLES;
        t->u.sample = (DWORD)frames;
    }
    return MMSYSERR_NOERROR;
}

MMRESULT waveOutSetVolume(HWAVEOUT w, DWORD volume) {
    if (w == NULL) {
        return MMSYSERR_INVALHANDLE;
    }
    atomic_store_explicit(&w->vol_l, volume & 0xFFFFu, memory_order_relaxed);
    atomic_store_explicit(&w->vol_r, (volume >> 16) & 0xFFFFu, memory_order_relaxed);
    return MMSYSERR_NOERROR;
}
