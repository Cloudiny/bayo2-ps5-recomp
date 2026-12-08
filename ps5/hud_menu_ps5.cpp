/*
 * bayo2-ps5-recomp -- Sapphire PS5 Control Deck, 5-Pos FPS HUD & Boot Toast.
 * SPDX-License-Identifier: GPL-3.0-or-later
 *
 * Rendered natively as RGBA8 alpha-blended overlays via bayo2_ps5_panel_alpha_blend():
 *   - Compact chamfered Sapphire glass FPS HUD pill (5-position: OFF / TL / TR / BL / BR, default TR)
 *     showing active resolution badge, FPS, and frame time (zero attribution text).
 *   - Centered Sapphire PS5 Control Deck (toggle: L1+R1+Options; close: Circle or L1+R1+Options):
 *       * Twin-crescent Sapphire Lunar Seal emblem with subtle cyan/sapphire nebula bloom
 *       * Beveled double-frame border with moonlit silver filigree & corner jewels
 *       * 100% English ASCII labels, auto-saves bayo2.ini on every setting change
 *       * Discreet bottom-right port signature (GITHUB.COM/CLOUDINY)
 *   - Discrete 4.5 s boot toast (3.5 s solid + 1.0 s fade) with GITHUB.COM/CLOUDINY.
 */
#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <vector>

#include "port_plat_ps5.h"

extern "C" {
uint64_t sceKernelReadTsc(void);
uint64_t sceKernelGetTscFrequency(void);
void ExitProcess(unsigned int code) __attribute__((noreturn));
void port_ps5_klog(const char *msg) __attribute__((weak));
void bayo2_ps5_audio_pause_hook(int paused) __attribute__((weak));
}

namespace {

/* Live PS5 Control Deck settings */
std::atomic<int> g_bayo2_ps5_audio_volume_pct{100};
std::atomic<int> g_bayo2_ps5_swap_confirm{0};   /* 0: Circle=A (NX), 1: Cross=A (PS5) */
std::atomic<float> g_bayo2_ps5_render_scale{2.00f}; /* Default 2560x1440 (2.0x over 720p) */
std::atomic<int> g_bayo2_ps5_fps_cap{60};        /* 60 = default, 30 = locked 30 FPS */
std::atomic<int> g_bayo2_ps5_framegen_mode{0};   /* 0 = OFF (default), 1 = 2X RDNA2 */
std::atomic<int> g_bayo2_ps5_hud_pos{3};         /* 0=OFF, 1=TL, 2=TC, 3=TR (default), 4=BL, 5=BR */
std::atomic<int> g_bayo2_ps5_request_native_pause{0};

/* PS5 ScePad button masks */
constexpr uint32_t kBtnL3 = 0x00000002u;
constexpr uint32_t kBtnR3 = 0x00000004u;
constexpr uint32_t kBtnOptions = 0x00000008u;
constexpr uint32_t kBtnUp = 0x00000010u;
constexpr uint32_t kBtnRight = 0x00000020u;
constexpr uint32_t kBtnDown = 0x00000040u;
constexpr uint32_t kBtnLeft = 0x00000080u;
constexpr uint32_t kBtnCircle = 0x00002000u;
constexpr uint32_t kBtnCross = 0x00004000u;
constexpr uint32_t kBtnTouchPad = 0x00100000u;

/* BAYO2 Sapphire Blue, Moonlit Gold & Silver palette (RGBA8) */
struct Rgba {
    uint8_t r, g, b, a;
};

constexpr Rgba kSapphireDarkTop{0x06, 0x10, 0x28, 0xec};
constexpr Rgba kSapphireDarkBot{0x02, 0x06, 0x14, 0xf2};
constexpr Rgba kSapphireBright{0x4b, 0xa8, 0xff, 0xff};
constexpr Rgba kSapphireCore{0x1a, 0x75, 0xff, 0xff};
constexpr Rgba kSapphireDeep{0x0e, 0x33, 0x75, 0xff};
constexpr Rgba kCyanAura{0x00, 0xc8, 0xff, 0xff};
constexpr Rgba kMoonGoldBright{0xff, 0xe0, 0x7d, 0xff};
constexpr Rgba kMoonGoldCore{0xf5, 0xc5, 0x42, 0xff};
constexpr Rgba kMoonGoldDeep{0xb8, 0x86, 0x1b, 0xff};
constexpr Rgba kSilverBright{0xf0, 0xf6, 0xff, 0xff};
constexpr Rgba kSilverMoonlit{0xb8, 0xcc, 0xe6, 0xff};
constexpr Rgba kSilverFrost{0xd4, 0xe2, 0xf5, 0xff};
constexpr Rgba kCrimson{0xe8, 0x3f, 0x6f, 0xff};
constexpr Rgba kMutedSig{0x88, 0x9e, 0xc0, 0xd4};

inline float clamp01(float v) { return v < 0.0f ? 0.0f : (v > 1.0f ? 1.0f : v); }

inline Rgba lerp_rgba(Rgba a, Rgba b, float t) {
    t = clamp01(t);
    return {
        static_cast<uint8_t>(a.r + (b.r - a.r) * t + 0.5f),
        static_cast<uint8_t>(a.g + (b.g - a.g) * t + 0.5f),
        static_cast<uint8_t>(a.b + (b.b - a.b) * t + 0.5f),
        static_cast<uint8_t>(a.a + (b.a - a.a) * t + 0.5f),
    };
}

inline void blend_px(std::vector<uint8_t> &buf, uint32_t bw, uint32_t bh, int x, int y, Rgba src) {
    if (x < 0 || y < 0 || x >= static_cast<int>(bw) || y >= static_cast<int>(bh) || src.a == 0) return;
    uint8_t *dst = &buf[(static_cast<size_t>(y) * bw + static_cast<size_t>(x)) * 4u];
    if (src.a == 255) {
        dst[0] = src.r;
        dst[1] = src.g;
        dst[2] = src.b;
        dst[3] = 255;
        return;
    }
    const float sa = src.a / 255.0f;
    const float da = dst[3] / 255.0f;
    const float oa = sa + da * (1.0f - sa);
    if (oa <= 1e-5f) return;
    const float inv_oa = 1.0f / oa;
    dst[0] = static_cast<uint8_t>(std::min(255.0f, (src.r * sa + dst[0] * da * (1.0f - sa)) * inv_oa + 0.5f));
    dst[1] = static_cast<uint8_t>(std::min(255.0f, (src.g * sa + dst[1] * da * (1.0f - sa)) * inv_oa + 0.5f));
    dst[2] = static_cast<uint8_t>(std::min(255.0f, (src.b * sa + dst[2] * da * (1.0f - sa)) * inv_oa + 0.5f));
    dst[3] = static_cast<uint8_t>(std::min(255.0f, oa * 255.0f + 0.5f));
}

inline void add_glow_px(std::vector<uint8_t> &buf, uint32_t bw, uint32_t bh, int x, int y, Rgba src, float intensity) {
    if (x < 0 || y < 0 || x >= static_cast<int>(bw) || y >= static_cast<int>(bh) || intensity <= 0.0f) return;
    uint8_t *dst = &buf[(static_cast<size_t>(y) * bw + static_cast<size_t>(x)) * 4u];
    const float k = clamp01(intensity) * (src.a / 255.0f);
    dst[0] = static_cast<uint8_t>(std::min(255.0f, dst[0] + src.r * k));
    dst[1] = static_cast<uint8_t>(std::min(255.0f, dst[1] + src.g * k));
    dst[2] = static_cast<uint8_t>(std::min(255.0f, dst[2] + src.b * k));
    dst[3] = static_cast<uint8_t>(std::min(255.0f, dst[3] + src.a * k * 0.65f));
}

inline float sd_chamfer_box(float px, float py, float cx, float cy, float hw, float hh, float ch) {
    float dx = std::fabs(px - cx) - hw;
    float dy = std::fabs(py - cy) - hh;
    float d_box = std::max(dx, dy);
    float d_ch = (std::fabs(px - cx) + std::fabs(py - cy) - (hw + hh - ch)) * 0.70710678f;
    return std::max(d_box, d_ch);
}

inline float sd_round_box(float px, float py, float cx, float cy, float hw, float hh, float r) {
    float qx = std::fabs(px - cx) - (hw - r);
    float qy = std::fabs(py - cy) - (hh - r);
    float ox = std::max(qx, 0.0f);
    float oy = std::max(qy, 0.0f);
    return std::sqrt(ox * ox + oy * oy) + std::min(std::max(qx, qy), 0.0f) - r;
}

inline float sd_segment(float px, float py, float ax, float ay, float bx, float by) {
    float pax = px - ax, pay = py - ay;
    float bax = bx - ax, bay = by - ay;
    float denom = bax * bax + bay * bay;
    float h = denom > 1e-6f ? clamp01((pax * bax + pay * bay) / denom) : 0.0f;
    float dx = pax - bax * h;
    float dy = pay - bay * h;
    return std::sqrt(dx * dx + dy * dy);
}

void fill_rect_blend(std::vector<uint8_t> &buf, uint32_t bw, uint32_t bh,
                     int x0, int y0, int w, int h, Rgba col) {
    int x1 = std::min<int>(static_cast<int>(bw), x0 + w);
    int y1 = std::min<int>(static_cast<int>(bh), y0 + h);
    x0 = std::max(0, x0);
    y0 = std::max(0, y0);
    for (int y = y0; y < y1; ++y) {
        for (int x = x0; x < x1; ++x) {
            blend_px(buf, bw, bh, x, y, col);
        }
    }
}

void draw_round_pill(std::vector<uint8_t> &buf, uint32_t bw, uint32_t bh,
                     float x0, float y0, float w, float h, float r,
                     Rgba fill_l, Rgba fill_r, Rgba border, float border_w) {
    const float cx = x0 + w * 0.5f;
    const float cy = y0 + h * 0.5f;
    const float hw = w * 0.5f;
    const float hh = h * 0.5f;
    int ix0 = std::max(0, static_cast<int>(std::floor(x0 - 2.0f)));
    int iy0 = std::max(0, static_cast<int>(std::floor(y0 - 2.0f)));
    int ix1 = std::min<int>(static_cast<int>(bw), static_cast<int>(std::ceil(x0 + w + 2.0f)));
    int iy1 = std::min<int>(static_cast<int>(bh), static_cast<int>(std::ceil(y0 + h + 2.0f)));
    for (int y = iy0; y < iy1; ++y) {
        for (int x = ix0; x < ix1; ++x) {
            float d = sd_round_box(x + 0.5f, y + 0.5f, cx, cy, hw, hh, r);
            if (d > 1.2f) continue;
            float cov = clamp01(0.5f - d);
            if (cov > 0.0f) {
                float t = clamp01((x + 0.5f - x0) / std::max(1.0f, w));
                Rgba f = lerp_rgba(fill_l, fill_r, t);
                f.a = static_cast<uint8_t>(f.a * cov);
                blend_px(buf, bw, bh, x, y, f);
            }
            if (border_w > 0.0f && border.a > 0) {
                float bd = std::fabs(d + border_w * 0.5f) - border_w * 0.5f;
                float bcov = clamp01(0.6f - bd);
                if (bcov > 0.0f) {
                    Rgba b = border;
                    b.a = static_cast<uint8_t>(b.a * bcov);
                    blend_px(buf, bw, bh, x, y, b);
                }
            }
        }
    }
}

void draw_diamond(std::vector<uint8_t> &buf, uint32_t bw, uint32_t bh,
                  float cx, float cy, float radius, Rgba fill, Rgba glow) {
    int ix0 = std::max(0, static_cast<int>(std::floor(cx - radius - 5.0f)));
    int iy0 = std::max(0, static_cast<int>(std::floor(cy - radius - 5.0f)));
    int ix1 = std::min<int>(static_cast<int>(bw), static_cast<int>(std::ceil(cx + radius + 5.0f)));
    int iy1 = std::min<int>(static_cast<int>(bh), static_cast<int>(std::ceil(cy + radius + 5.0f)));
    for (int y = iy0; y < iy1; ++y) {
        for (int x = ix0; x < ix1; ++x) {
            float d = (std::fabs(x + 0.5f - cx) + std::fabs(y + 0.5f - cy)) - radius;
            if (d < 4.0f && glow.a > 0) {
                float g = std::exp(-std::max(0.0f, d) * 0.55f) * 0.55f;
                add_glow_px(buf, bw, bh, x, y, glow, g);
            }
            float cov = clamp01(0.55f - d);
            if (cov > 0.0f) {
                Rgba c = fill;
                c.a = static_cast<uint8_t>(c.a * cov);
                blend_px(buf, bw, bh, x, y, c);
            }
        }
    }
}

/* Sapphire Twin-Crescent Lunar Seal (central clockwork moon disc + flanking crescents + luminous '2' crest) */
void draw_sapphire_lunar_seal(std::vector<uint8_t> &buf, uint32_t bw, uint32_t bh,
                              float cx, float cy, float R, float alpha_scale) {
    const float span_x = R * 2.45f;
    const float span_y = R * 1.45f;
    int ix0 = std::max(0, static_cast<int>(std::floor(cx - span_x)));
    int iy0 = std::max(0, static_cast<int>(std::floor(cy - span_y)));
    int ix1 = std::min<int>(static_cast<int>(bw), static_cast<int>(std::ceil(cx + span_x)));
    int iy1 = std::min<int>(static_cast<int>(bh), static_cast<int>(std::ceil(cy + span_y)));

    const float side_dx = R * 1.18f;
    const float side_r = R * 0.72f;
    const float cut_off = R * 0.42f;
    const float cut_r = R * 0.62f;

    /* Stylized luminous '2' chevron crest inside the central sapphire disc */
    const float s0x = cx - R * 0.30f, s0y = cy - R * 0.46f;
    const float s1x = cx + R * 0.28f, s1y = cy - R * 0.52f;
    const float s2x = cx + R * 0.30f, s2y = cy - R * 0.10f;
    const float s3x = cx - R * 0.30f, s3y = cy + R * 0.50f;
    const float s4x = cx + R * 0.34f, s4y = cy + R * 0.50f;

    for (int y = iy0; y < iy1; ++y) {
        for (int x = ix0; x < ix1; ++x) {
            const float px = x + 0.5f;
            const float py = y + 0.5f;
            const float dx = px - cx;
            const float dy = py - cy;
            const float dist = std::sqrt(dx * dx + dy * dy);
            const float ang = std::atan2(dy, dx);

            if (dist < R * 1.65f) {
                float aura = std::exp(-(dist * dist) / (R * R * 1.35f)) * 0.32f * alpha_scale;
                Rgba glow = lerp_rgba(kSapphireCore, kCyanAura, clamp01(0.5f + dy / (2.0f * R)));
                add_glow_px(buf, bw, bh, x, y, glow, aura);
            }

            for (int side : {-1, 1}) {
                float sx = cx + side * side_dx;
                float d_outer = std::hypot(px - sx, py - cy) - side_r;
                float d_cut = std::hypot(px - (sx + side * cut_off), py - cy) - cut_r;
                float d_cresc = std::max(d_outer, -d_cut);
                if (d_cresc < 1.2f) {
                    float cov = clamp01(0.5f - d_cresc);
                    float rim = clamp01(1.35f - std::fabs(d_cresc));
                    Rgba fill = {0x10, 0x2b, 0x5c, static_cast<uint8_t>(115 * cov * alpha_scale)};
                    blend_px(buf, bw, bh, x, y, fill);
                    if (rim > 0.0f) {
                        Rgba edge = lerp_rgba(kSapphireBright, kCyanAura, clamp01(0.5f + dy / (2.0f * side_r)));
                        edge.a = static_cast<uint8_t>(220 * rim * alpha_scale);
                        blend_px(buf, bw, bh, x, y, edge);
                    }
                    float arc_d = std::fabs(std::hypot(px - sx, py - cy) - side_r * 0.80f);
                    if (d_cresc < -1.0f && arc_d < 0.85f) {
                        Rgba rune = kSilverMoonlit;
                        rune.a = static_cast<uint8_t>(115 * (1.0f - arc_d / 0.85f) * alpha_scale);
                        blend_px(buf, bw, bh, x, y, rune);
                    }
                }
            }

            if (dist <= R + 1.5f) {
                float disc_cov = clamp01(0.5f - (dist - R));
                if (disc_cov > 0.0f) {
                    Rgba disc = lerp_rgba({0x0b, 0x22, 0x4d, 180}, {0x05, 0x10, 0x29, 205}, clamp01(dist / R));
                    disc.a = static_cast<uint8_t>(disc.a * disc_cov * alpha_scale);
                    blend_px(buf, bw, bh, x, y, disc);
                }

                float r_out = std::fabs(dist - R);
                if (r_out < 1.6f) {
                    Rgba ring = lerp_rgba(kSapphireBright, kCyanAura, clamp01(0.5f + dy / (2.0f * R)));
                    ring.a = static_cast<uint8_t>(240 * clamp01(1.0f - r_out / 1.6f) * alpha_scale);
                    blend_px(buf, bw, bh, x, y, ring);
                }

                float r_mid = std::fabs(dist - R * 0.78f);
                if (r_mid < 1.0f) {
                    Rgba ring = kSilverMoonlit;
                    ring.a = static_cast<uint8_t>(150 * (1.0f - r_mid) * alpha_scale);
                    blend_px(buf, bw, bh, x, y, ring);
                }
                if (dist > R * 0.81f && dist < R * 0.96f) {
                    float sector = std::fmod((ang + 3.14159265f) * (24.0f / 6.2831853f), 1.0f);
                    if (sector < 0.24f) {
                        Rgba tick = kSilverBright;
                        tick.a = static_cast<uint8_t>(130 * alpha_scale);
                        blend_px(buf, bw, bh, x, y, tick);
                    }
                }

                float sub_d = std::fabs(std::hypot(dx + R * 0.26f, dy + R * 0.22f) - R * 0.34f);
                if (sub_d < 1.0f) {
                    Rgba sub = kSapphireBright;
                    sub.a = static_cast<uint8_t>(135 * (1.0f - sub_d) * alpha_scale);
                    blend_px(buf, bw, bh, x, y, sub);
                }
            }

            float d_sl = std::min({
                sd_segment(px, py, s0x, s0y, s1x, s1y),
                sd_segment(px, py, s1x, s1y, s2x, s2y),
                sd_segment(px, py, s2x, s2y, s3x, s3y),
                sd_segment(px, py, s3x, s3y, s4x, s4y),
            });
            if (d_sl < 6.0f) {
                float glow = std::exp(-d_sl * 0.55f) * 0.85f * alpha_scale;
                add_glow_px(buf, bw, bh, x, y, kCyanAura, glow);
                float core = clamp01(1.35f - d_sl);
                if (core > 0.0f) {
                    Rgba w = kSilverBright;
                    w.a = static_cast<uint8_t>(255 * core * alpha_scale);
                    blend_px(buf, bw, bh, x, y, w);
                }
            }
        }
    }
}

struct Glyph {
    char ch;
    uint8_t rows[7];
};

constexpr Glyph kFont[] = {
    {' ', {0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00}},
    {'A', {0x0e, 0x11, 0x11, 0x1f, 0x11, 0x11, 0x11}},
    {'B', {0x1e, 0x11, 0x11, 0x1e, 0x11, 0x11, 0x1e}},
    {'C', {0x0e, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0e}},
    {'D', {0x1c, 0x12, 0x11, 0x11, 0x11, 0x12, 0x1c}},
    {'E', {0x1f, 0x10, 0x10, 0x1e, 0x10, 0x10, 0x1f}},
    {'F', {0x1f, 0x10, 0x10, 0x1e, 0x10, 0x10, 0x10}},
    {'G', {0x0e, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0f}},
    {'H', {0x11, 0x11, 0x11, 0x1f, 0x11, 0x11, 0x11}},
    {'I', {0x0e, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0e}},
    {'J', {0x07, 0x02, 0x02, 0x02, 0x12, 0x12, 0x0c}},
    {'K', {0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11}},
    {'L', {0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1f}},
    {'M', {0x11, 0x1b, 0x15, 0x15, 0x11, 0x11, 0x11}},
    {'N', {0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11}},
    {'O', {0x0e, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0e}},
    {'P', {0x1e, 0x11, 0x11, 0x1e, 0x10, 0x10, 0x10}},
    {'Q', {0x0e, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0d}},
    {'R', {0x1e, 0x11, 0x11, 0x1e, 0x14, 0x12, 0x11}},
    {'S', {0x0f, 0x10, 0x10, 0x0e, 0x01, 0x01, 0x1e}},
    {'T', {0x1f, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04}},
    {'U', {0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0e}},
    {'V', {0x11, 0x11, 0x11, 0x11, 0x11, 0x0a, 0x04}},
    {'W', {0x11, 0x11, 0x11, 0x15, 0x15, 0x1b, 0x11}},
    {'X', {0x11, 0x11, 0x0a, 0x04, 0x0a, 0x11, 0x11}},
    {'Y', {0x11, 0x11, 0x0a, 0x04, 0x04, 0x04, 0x04}},
    {'Z', {0x1f, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1f}},
    {'0', {0x0e, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0e}},
    {'1', {0x04, 0x0c, 0x04, 0x04, 0x04, 0x04, 0x0e}},
    {'2', {0x0e, 0x11, 0x01, 0x06, 0x08, 0x10, 0x1f}},
    {'3', {0x1e, 0x01, 0x01, 0x0e, 0x01, 0x01, 0x1e}},
    {'4', {0x02, 0x06, 0x0a, 0x12, 0x1f, 0x02, 0x02}},
    {'5', {0x1f, 0x10, 0x1e, 0x01, 0x01, 0x11, 0x0e}},
    {'6', {0x06, 0x08, 0x10, 0x1e, 0x11, 0x11, 0x0e}},
    {'7', {0x1f, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08}},
    {'8', {0x0e, 0x11, 0x11, 0x0e, 0x11, 0x11, 0x0e}},
    {'9', {0x0e, 0x11, 0x11, 0x0f, 0x01, 0x02, 0x0c}},
    {'.', {0x00, 0x00, 0x00, 0x00, 0x00, 0x0c, 0x0c}},
    {':', {0x00, 0x0c, 0x0c, 0x00, 0x0c, 0x0c, 0x00}},
    {'-', {0x00, 0x00, 0x00, 0x1f, 0x00, 0x00, 0x00}},
    {'+', {0x00, 0x04, 0x04, 0x1f, 0x04, 0x04, 0x00}},
    {'/', {0x01, 0x02, 0x02, 0x04, 0x08, 0x08, 0x10}},
    {'%', {0x18, 0x19, 0x02, 0x04, 0x08, 0x13, 0x03}},
    {'|', {0x04, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04}},
    {'(', {0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02}},
    {')', {0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08}},
    {'>', {0x10, 0x08, 0x04, 0x02, 0x04, 0x08, 0x10}},
    {'<', {0x02, 0x04, 0x08, 0x10, 0x08, 0x04, 0x02}},
    {'=', {0x00, 0x00, 0x1f, 0x00, 0x1f, 0x00, 0x00}},
    {'&', {0x0c, 0x12, 0x14, 0x08, 0x15, 0x12, 0x0d}},
};

const uint8_t *find_glyph(char c) {
    if (c >= 'a' && c <= 'z') c = static_cast<char>(c - 'a' + 'A');
    for (const auto &g : kFont) {
        if (g.ch == c) return g.rows;
    }
    return kFont[0].rows;
}

int measure_text(const char *text, int scale, int letter_gap) {
    if (!text || !*text) return 0;
    int len = static_cast<int>(std::strlen(text));
    return len * (5 * scale + letter_gap) - letter_gap;
}

void draw_text(std::vector<uint8_t> &buf, uint32_t bw, uint32_t bh,
               int x, int y, int scale, const char *text, Rgba col,
               int letter_gap = -1, bool shadow = true) {
    if (letter_gap < 0) letter_gap = scale;
    int cx = x;
    const Rgba sh{0x02, 0x06, 0x12, static_cast<uint8_t>(col.a * 0.72f)};
    for (const char *p = text; *p; ++p) {
        const uint8_t *rows = find_glyph(*p);
        for (int ry = 0; ry < 7; ++ry) {
            uint8_t bits = rows[ry];
            for (int rx = 0; rx < 5; ++rx) {
                if (bits & (0x10u >> rx)) {
                    if (shadow) {
                        fill_rect_blend(buf, bw, bh, cx + rx * scale + 1, y + ry * scale + 1, scale, scale, sh);
                    }
                    fill_rect_blend(buf, bw, bh, cx + rx * scale, y + ry * scale, scale, scale, col);
                }
            }
        }
        cx += 5 * scale + letter_gap;
    }
}

void draw_filigree_divider(std::vector<uint8_t> &buf, uint32_t bw, uint32_t bh,
                           int x0, int x1, int y, bool center_jewel) {
    const int mid = (x0 + x1) / 2;
    const float half = std::max(1.0f, static_cast<float>(x1 - x0) * 0.5f);
    for (int x = x0; x <= x1; ++x) {
        float t = 1.0f - std::fabs(static_cast<float>(x - mid)) / half;
        float fade = t * t;
        Rgba c = lerp_rgba(kSapphireCore, kSilverBright, fade);
        c.a = static_cast<uint8_t>(210.0f * fade);
        blend_px(buf, bw, bh, x, y, c);
        if (fade > 0.35f) {
            Rgba c2 = kSapphireBright;
            c2.a = static_cast<uint8_t>(70.0f * fade);
            blend_px(buf, bw, bh, x, y + 1, c2);
        }
    }
    if (center_jewel) {
        draw_diamond(buf, bw, bh, static_cast<float>(mid), static_cast<float>(y) + 0.5f, 4.5f, kSilverBright, kCyanAura);
    }
}

int measure_text_f(const char *text, float scale, int letter_gap) {
    if (!text || !*text) return 0;
    int len = static_cast<int>(std::strlen(text));
    int gw = static_cast<int>(std::round(5.0f * scale));
    return len * (gw + letter_gap) - letter_gap;
}

void draw_text_f(std::vector<uint8_t> &buf, uint32_t bw, uint32_t bh,
                 int x, int y, float scale, const char *text, Rgba col,
                 int letter_gap = 1, bool shadow = true) {
    int cx = x;
    int gw = static_cast<int>(std::round(5.0f * scale));
    int gh = static_cast<int>(std::round(7.0f * scale));
    const Rgba sh{0x02, 0x06, 0x12, static_cast<uint8_t>(col.a * 0.72f)};
    for (const char *p = text; *p; ++p) {
        const uint8_t *rows = find_glyph(*p);
        for (int py = 0; py < gh; ++py) {
            int ry = std::min(6, static_cast<int>(py / scale));
            uint8_t bits = rows[ry];
            for (int px = 0; px < gw; ++px) {
                int rx = std::min(4, static_cast<int>(px / scale));
                if (bits & (0x10u >> rx)) {
                    if (shadow) blend_px(buf, bw, bh, cx + px + 1, y + py + 1, sh);
                    blend_px(buf, bw, bh, cx + px, y + py, col);
                }
            }
        }
        cx += gw + letter_gap;
    }
}

/* Menu & HUD state */
std::mutex g_ui_mtx;
bool g_menu_open = false;
bool g_hud_enabled = true;
bool g_ini_synced = false;
int g_selected_row = 0;
int g_last_active_hud_pos = 3; /* Default TR when toggled back ON via L3+R3 */
constexpr int kMenuRows = 8;

const int kVolSteps[] = {100, 75, 50, 25, 0};
int g_vol_idx = 0;

struct ResOpt {
    const char *label;
    const char *hud_label;
    const char *value;
    float scale;
};
constexpr ResOpt kResOpts[] = {
    {"4K (EXP)", "4K", "3840x2160", 3.00f},   /* 3 bars (Experimental 4K over 720p) */
    {"1440P", "1440P", "2560x1440", 2.00f},   /* 2 bars (Standard Default) */
    {"1080P", "1080P", "1920x1080", 1.50f},   /* 1 bar (1080p) */
};
constexpr int kResCount = 3;
int g_res_idx = 1;      /* Default 2560x1440 (1440P) */
int g_boot_res_idx = 1; /* Resolution active at boot for RESTART badge */

/* 6-position FPS HUD: OFF / TL / TC / TR (default) / BL / BR */
constexpr int kHudPosCount = 6;
constexpr const char *kHudPosKeys[kHudPosCount] = {
    "off", "top_left", "top_center", "top_right", "bottom_left", "bottom_right",
};
constexpr const char *kHudPosLabels[kHudPosCount] = {
    "OFF", "TL", "TC", "TR", "BL", "BR",
};

struct LangOpt {
    const char *label;
    const char *code;
};
constexpr LangOpt kLangOpts[] = {
    {"EN-US", "en-US"},
    {"JA-JP", "ja"},
    {"ES-ES", "es"},
    {"FR-FR", "fr"},
    {"DE-DE", "de"},
    {"IT-IT", "it"},
    {"KO-KR", "ko"},
    {"ZH-CN", "zh-Hans"},
};
constexpr int kLangCount = 8;
int g_lang_idx = 0; /* default EN-US */

constexpr uint32_t kHudW = 440;
constexpr uint32_t kHudH = 44;
constexpr uint32_t kMenuW = 680;
constexpr uint32_t kMenuH = 626;
constexpr size_t kMaxPanelBytes = static_cast<size_t>(kMenuW) * kMenuH * 4u;
static_assert(static_cast<size_t>(kHudW) * kHudH * 4u <= kMaxPanelBytes, "HUD fits inside panel cap");

uint32_t g_prev_btns = 0;
uint64_t g_ui_version = 1;
uint64_t g_pub_version = 0;
std::vector<uint8_t> g_rgba_draw;
std::vector<uint8_t> g_rgba_pub;
uint32_t g_draw_w = 0;
uint32_t g_draw_h = 0;
uint32_t g_pub_w = 0;
uint32_t g_pub_h = 0;

int g_fps_mode_idx = 0; /* 0 = 60 FPS (default), 1 = 30 FPS */
constexpr const char *kFpsModeLabels[2] = {"60 FPS", "30 FPS"};
int g_framegen_idx = 0; /* 0 = OFF (default frame_gen = 0) */

uint64_t g_fps_last_tsc = 0;
uint64_t g_fps_frames = 0;
std::atomic<uint64_t> g_fg_extra_frames{0};
float g_fps_value = 0.0f;
float g_ms_value = 0.0f;
uint64_t g_tsc_freq_cached = 0;

void hud_log_line(const char *msg) {
    if (port_ps5_klog && msg) {
        port_ps5_klog(msg);
    }
}

void hud_audio_pause(bool paused) {
    if (bayo2_ps5_audio_pause_hook) {
        bayo2_ps5_audio_pause_hook(paused ? 1 : 0);
    }
}

void load_ps5_ini_once_locked() {
    if (g_ini_synced) return;
    g_ini_synced = true;
    int loaded_cap = 60;
    int loaded_fg = 0;
    char path[320];
    std::snprintf(path, sizeof(path), "%s/bayo2.ini", port_ps5_data_root());
    FILE *f = std::fopen(path, "rb");
    if (!f) {
        f = std::fopen("/app0/bayo2.ini", "rb");
    }
    if (f) {
        char line[256];
        while (std::fgets(line, sizeof(line), f)) {
            char key[64] = {0}, val[128] = {0};
            if (std::sscanf(line, " %63[^= \t] = %127s", key, val) != 2) continue;
            if (std::strcmp(key, "fps_hud") == 0) {
                const bool en = (std::atoi(val) != 0);
                g_hud_enabled = en;
                if (!en) {
                    g_bayo2_ps5_hud_pos.store(0, std::memory_order_release);
                } else if (g_bayo2_ps5_hud_pos.load(std::memory_order_relaxed) == 0) {
                    g_bayo2_ps5_hud_pos.store(g_last_active_hud_pos, std::memory_order_release);
                }
            } else if (std::strcmp(key, "fps_hud_pos") == 0) {
                if (std::strcmp(val, "off") == 0 || std::strcmp(val, "OFF") == 0) {
                    g_hud_enabled = false;
                    g_bayo2_ps5_hud_pos.store(0, std::memory_order_release);
                } else if (std::strcmp(val, "top_left") == 0 || std::strcmp(val, "tl") == 0 ||
                           std::strcmp(val, "TL") == 0) {
                    g_hud_enabled = true;
                    g_last_active_hud_pos = 1;
                    g_bayo2_ps5_hud_pos.store(1, std::memory_order_release);
                } else if (std::strcmp(val, "top_center") == 0 || std::strcmp(val, "tc") == 0 ||
                           std::strcmp(val, "TC") == 0) {
                    g_hud_enabled = true;
                    g_last_active_hud_pos = 2;
                    g_bayo2_ps5_hud_pos.store(2, std::memory_order_release);
                } else if (std::strcmp(val, "top_right") == 0 || std::strcmp(val, "tr") == 0 ||
                           std::strcmp(val, "TR") == 0) {
                    g_hud_enabled = true;
                    g_last_active_hud_pos = 3;
                    g_bayo2_ps5_hud_pos.store(3, std::memory_order_release);
                } else if (std::strcmp(val, "bottom_left") == 0 || std::strcmp(val, "bl") == 0 ||
                           std::strcmp(val, "BL") == 0) {
                    g_hud_enabled = true;
                    g_last_active_hud_pos = 4;
                    g_bayo2_ps5_hud_pos.store(4, std::memory_order_release);
                } else if (std::strcmp(val, "bottom_right") == 0 || std::strcmp(val, "br") == 0 ||
                           std::strcmp(val, "BR") == 0) {
                    g_hud_enabled = true;
                    g_last_active_hud_pos = 5;
                    g_bayo2_ps5_hud_pos.store(5, std::memory_order_release);
                }
            } else if (std::strcmp(key, "audio_volume") == 0) {
                int v = std::atoi(val);
                for (int i = 0; i < 5; ++i) {
                    if (kVolSteps[i] == v) {
                        g_vol_idx = i;
                        g_bayo2_ps5_audio_volume_pct.store(v, std::memory_order_release);
                        break;
                    }
                }
            } else if (std::strcmp(key, "render_res") == 0 || std::strcmp(key, "output_res") == 0) {
                for (int i = 0; i < kResCount; ++i) {
                    if (std::strcmp(kResOpts[i].value, val) == 0) {
                        g_res_idx = i;
                        g_bayo2_ps5_render_scale.store(kResOpts[i].scale, std::memory_order_release);
                        break;
                    }
                }
            } else if (std::strcmp(key, "language") == 0) {
                for (int i = 0; i < kLangCount; ++i) {
                    if (std::strcmp(kLangOpts[i].code, val) == 0) {
                        g_lang_idx = i;
                        break;
                    }
                }
            } else if (std::strcmp(key, "swap_confirm") == 0) {
                g_bayo2_ps5_swap_confirm.store(std::atoi(val) != 0 ? 1 : 0, std::memory_order_release);
            } else if (std::strcmp(key, "fps_cap") == 0 || std::strcmp(key, "fps_limit") == 0) {
                loaded_cap = (std::atoi(val) == 30) ? 30 : 60;
            } else if (std::strcmp(key, "frame_gen") == 0) {
                if (std::strcmp(val, "1") == 0 || std::strcmp(val, "2") == 0 ||
                    std::strcmp(val, "2x") == 0 || std::strcmp(val, "fsr3") == 0) {
                    loaded_fg = 1;
                } else {
                    loaded_fg = 0;
                }
            }
        }
        std::fclose(f);
    }
    g_fps_mode_idx = (loaded_cap == 30) ? 1 : 0;
    g_bayo2_ps5_fps_cap.store(loaded_cap, std::memory_order_release);
    g_framegen_idx = loaded_fg;
    g_bayo2_ps5_framegen_mode.store(loaded_fg, std::memory_order_release);
    g_boot_res_idx = g_res_idx;

    std::snprintf(path, sizeof(path), "%s/language.txt", port_ps5_data_root());
    FILE *lf = std::fopen(path, "rb");
    if (!lf) {
        lf = std::fopen("/app0/language.txt", "rb");
    }
    if (lf) {
        char lbuf[64] = {0};
        if (std::fscanf(lf, " %63s", lbuf) == 1) {
            for (int i = 0; i < kLangCount; ++i) {
                if (std::strcmp(kLangOpts[i].code, lbuf) == 0) {
                    g_lang_idx = i;
                    break;
                }
            }
        }
        std::fclose(lf);
    }
}

void save_ps5_ini_locked() {
    char path[320];
    std::snprintf(path, sizeof(path), "%s/bayo2.ini", port_ps5_data_root());
    const int hud_pos = std::clamp(g_bayo2_ps5_hud_pos.load(std::memory_order_relaxed), 0, kHudPosCount - 1);
    if (FILE *f = std::fopen(path, "wb")) {
        std::fprintf(f, "# BAYO2 PS5 (PPSA99205) Control Deck settings\n");
        std::fprintf(f, "fps_hud = %d\n", (g_hud_enabled && hud_pos != 0) ? 1 : 0);
        std::fprintf(f, "fps_hud_pos = %s\n", kHudPosKeys[hud_pos]);
        std::fprintf(f, "audio_volume = %d\n", kVolSteps[g_vol_idx]);
        std::fprintf(f, "render_res = %s\n", kResOpts[g_res_idx].value);
        std::fprintf(f, "language = %s\n", kLangOpts[g_lang_idx].code);
        std::fprintf(f, "fps_cap = %d\n", (g_fps_mode_idx == 0) ? 60 : 30);
        std::fprintf(f, "frame_gen = %d\n", g_framegen_idx);
        std::fprintf(f, "swap_confirm = %d\n", g_bayo2_ps5_swap_confirm.load(std::memory_order_relaxed) ? 1 : 0);
        std::fclose(f);
    }
    std::snprintf(path, sizeof(path), "%s/language.txt", port_ps5_data_root());
    if (FILE *lf = std::fopen(path, "wb")) {
        std::fprintf(lf, "%s\n", kLangOpts[g_lang_idx].code);
        std::fclose(lf);
    }
}

void render_hud_locked() {
    constexpr uint32_t W = kHudW;
    constexpr uint32_t H = kHudH;
    if (g_rgba_draw.capacity() < kMaxPanelBytes) {
        g_rgba_draw.reserve(kMaxPanelBytes);
    }
    g_rgba_draw.assign(static_cast<size_t>(W) * H * 4u, 0);
    g_draw_w = W;
    g_draw_h = H;

    const float cx = W * 0.5f;
    const float cy = H * 0.5f;
    const float hw = (W - 6.0f) * 0.5f;
    const float hh = (H - 6.0f) * 0.5f;
    const float ch = 10.0f;

    /* Chamfered sapphire glass HUD pill with silver-to-sapphire rim (zero attribution) */
    for (uint32_t y = 0; y < H; ++y) {
        const float ty = static_cast<float>(y) / static_cast<float>(H);
        for (uint32_t x = 0; x < W; ++x) {
            const float px = x + 0.5f;
            const float py = y + 0.5f;
            const float d = sd_chamfer_box(px, py, cx, cy, hw, hh, ch);
            if (d > 2.5f) continue;
            if (d > 0.0f) {
                float aura = std::exp(-d * 1.1f) * 0.35f;
                add_glow_px(g_rgba_draw, W, H, static_cast<int>(x), static_cast<int>(y), kSapphireCore, aura);
            }
            float cov = clamp01(0.5f - d);
            if (cov > 0.0f) {
                Rgba bg = lerp_rgba(kSapphireDarkTop, kSapphireDarkBot, ty);
                bg.a = static_cast<uint8_t>(224.0f * cov);
                blend_px(g_rgba_draw, W, H, static_cast<int>(x), static_cast<int>(y), bg);
            }
            float bd = std::fabs(d + 0.8f) - 0.8f;
            float bcov = clamp01(0.55f - bd);
            if (bcov > 0.0f) {
                float tx = static_cast<float>(x) / static_cast<float>(W);
                Rgba edge = lerp_rgba(kMoonGoldBright, kSapphireBright, clamp01(tx * 1.25f));
                edge.a = static_cast<uint8_t>(235.0f * bcov);
                blend_px(g_rgba_draw, W, H, static_cast<int>(x), static_cast<int>(y), edge);
            }
        }
    }

    draw_diamond(g_rgba_draw, W, H, 20.0f, cy, 5.5f, kMoonGoldBright, kSapphireCore);

    draw_text(g_rgba_draw, W, H, 34, 15, 2, "BAYO2", kMoonGoldBright, 2);
    fill_rect_blend(g_rgba_draw, W, H, 104, 12, 1, 20, {0xf5, 0xc5, 0x42, 0x88});

    const char *res_tag = kResOpts[std::clamp(g_boot_res_idx, 0, kResCount - 1)].hud_label;
    draw_text(g_rgba_draw, W, H, 114, 15, 2, res_tag, kSilverMoonlit, 2);
    fill_rect_blend(g_rgba_draw, W, H, 184, 12, 1, 20, {0x4d, 0xa6, 0xff, 0x88});

    char ftxt[24];
    std::snprintf(ftxt, sizeof(ftxt), "%4.1f FPS", g_fps_value);
    Rgba fcol = (g_fps_value > 0.1f && g_fps_value < 25.0f) ? kCrimson : kSilverBright;
    draw_text(g_rgba_draw, W, H, 196, 15, 2, ftxt, fcol, 2);

    char mtxt[24];
    std::snprintf(mtxt, sizeof(mtxt), "%4.1f MS", g_ms_value);
    draw_text(g_rgba_draw, W, H, 314, 15, 2, mtxt, kSilverMoonlit, 1);

    ++g_ui_version;
}

void render_menu_locked() {
    load_ps5_ini_once_locked();
    constexpr uint32_t W = kMenuW;
    constexpr uint32_t H = kMenuH;
    if (g_rgba_draw.capacity() < kMaxPanelBytes) {
        g_rgba_draw.reserve(kMaxPanelBytes);
    }
    g_rgba_draw.assign(static_cast<size_t>(W) * H * 4u, 0);
    g_draw_w = W;
    g_draw_h = H;

    const float cx = W * 0.5f;
    const float cy = H * 0.5f;
    const float pad = 14.0f;
    const float hw = (W - pad * 2.0f) * 0.5f;
    const float hh = (H - pad * 2.0f) * 0.5f;
    const float ch = 22.0f;

    /* 1. Outer soft sapphire/cyan aura + chamfered sapphire glass panel + double silver frame */
    for (uint32_t y = 0; y < H; ++y) {
        const float py = y + 0.5f;
        const float ty = clamp01((py - pad) / (H - pad * 2.0f));
        for (uint32_t x = 0; x < W; ++x) {
            const float px = x + 0.5f;
            const float tx = clamp01((px - pad) / (W - pad * 2.0f));
            const float d = sd_chamfer_box(px, py, cx, cy, hw, hh, ch);

            if (d > 14.0f) continue;

            if (d > 0.0f) {
                float glow = std::exp(-d * 0.24f) * 0.52f;
                Rgba aura = lerp_rgba(kSapphireCore, kCyanAura, std::fabs(tx - 0.5f) * 1.6f);
                add_glow_px(g_rgba_draw, W, H, static_cast<int>(x), static_cast<int>(y), aura, glow);
                continue;
            }

            float cov = clamp01(0.5f - d);
            Rgba bg = lerp_rgba(kSapphireDarkTop, kSapphireDarkBot, ty);
            float nd = std::hypot((px - cx) / 260.0f, (py - 84.0f) / 110.0f);
            float neb = std::exp(-nd * nd * 1.8f) * 0.42f;
            bg = lerp_rgba(bg, {0x12, 0x38, 0x78, 0xf0}, neb);
            bg.a = static_cast<uint8_t>(bg.a * cov);
            blend_px(g_rgba_draw, W, H, static_cast<int>(x), static_cast<int>(y), bg);

            float r_out = std::fabs(d + 1.1f) - 1.1f;
            if (r_out < 0.8f) {
                float rcov = clamp01(0.6f - r_out);
                Rgba rim = lerp_rgba(kSapphireBright, kCyanAura, 0.5f + 0.5f * std::sin((tx + ty) * 3.14159f));
                rim.a = static_cast<uint8_t>(245.0f * rcov);
                blend_px(g_rgba_draw, W, H, static_cast<int>(x), static_cast<int>(y), rim);
            }

            const float d_in = sd_chamfer_box(px, py, cx, cy, hw - 8.0f, hh - 8.0f, ch - 4.0f);
            float r_in = std::fabs(d_in + 0.55f) - 0.55f;
            if (r_in < 0.7f) {
                float icov = clamp01(0.55f - r_in);
                Rgba gold_fil = lerp_rgba(kMoonGoldDeep, kMoonGoldBright, 1.0f - std::fabs(tx - 0.5f) * 1.4f);
                gold_fil.a = static_cast<uint8_t>(205.0f * icov);
                blend_px(g_rgba_draw, W, H, static_cast<int>(x), static_cast<int>(y), gold_fil);
            }
        }
    }

    draw_diamond(g_rgba_draw, W, H, pad + 20.0f, pad + 20.0f, 3.8f, kMoonGoldBright, kSapphireBright);
    draw_diamond(g_rgba_draw, W, H, W - pad - 20.0f, pad + 20.0f, 3.8f, kMoonGoldBright, kSapphireBright);
    draw_diamond(g_rgba_draw, W, H, pad + 20.0f, H - pad - 20.0f, 3.8f, kMoonGoldBright, kSapphireBright);
    draw_diamond(g_rgba_draw, W, H, W - pad - 20.0f, H - pad - 20.0f, 3.8f, kMoonGoldBright, kSapphireBright);

    /* 2. Sapphire & Moonlit Gold Twin-Crescent Seal Header Crest */
    draw_sapphire_lunar_seal(g_rgba_draw, W, H, cx, 72.0f, 36.0f, 0.92f);

    const char *title = "BAYO2";
    int tw = measure_text(title, 3, 6);
    draw_text(g_rgba_draw, W, H, static_cast<int>(cx) - tw / 2, 114, 3, title, kSilverBright, 6, true);

    const char *sub = "SAPPHIRE PS5 CONTROL DECK";
    int sw = measure_text(sub, 1, 3);
    draw_text(g_rgba_draw, W, H, static_cast<int>(cx) - sw / 2, 142, 1, sub, kMoonGoldBright, 3, true);

    char perf[24];
    std::snprintf(perf, sizeof(perf), "%.1f FPS", g_fps_value);
    draw_round_pill(g_rgba_draw, W, H, W - 134.0f, 32.0f, 98.0f, 24.0f, 11.0f,
                    {0x0c, 0x22, 0x48, 0xcc}, {0x14, 0x34, 0x6b, 0xcc}, kSilverMoonlit, 1.0f);
    int pw = measure_text(perf, 1, 2);
    draw_text(g_rgba_draw, W, H, static_cast<int>(W - 134.0f + (98.0f - pw) * 0.5f), 40, 1, perf, kSilverBright, 2, false);

    draw_filigree_divider(g_rgba_draw, W, H, 44, static_cast<int>(W) - 44, 158, true);

    /* 3. Interactive 100% English ASCII Control Deck Rows */
    const char *labels[kMenuRows] = {
        "FPS HUD",
        "AUDIO VOLUME",
        "RESOLUTION",
        "FPS MODE",
        "LANGUAGE",
        "CONFIRM BUTTON",
        "SAVE & RESUME",
        "EXIT TO PS5 HOME",
    };

    for (int i = 0; i < kMenuRows; ++i) {
        const int ry = 172 + i * 48;
        const bool sel = (i == g_selected_row);
        const bool is_exit = (i == 7);
        const bool is_save = (i == 6);

        if (sel) {
            Rgba row_l = is_exit ? Rgba{0x4b, 0x10, 0x2a, 0xd8} : Rgba{0x13, 0x3b, 0x7d, 0xdc};
            Rgba row_r = is_exit ? Rgba{0x22, 0x08, 0x16, 0x90} : Rgba{0x0b, 0x1f, 0x45, 0x90};
            Rgba row_b = is_exit ? kCrimson : kMoonGoldCore;
            draw_round_pill(g_rgba_draw, W, H, 38.0f, static_cast<float>(ry), static_cast<float>(W - 76), 40.0f, 8.0f,
                            row_l, row_r, row_b, 1.3f);
            draw_diamond(g_rgba_draw, W, H, 52.0f, static_cast<float>(ry + 20), 4.8f,
                         is_exit ? kCrimson : kMoonGoldBright, is_exit ? kCrimson : kSapphireCore);
        } else {
            draw_round_pill(g_rgba_draw, W, H, 38.0f, static_cast<float>(ry), static_cast<float>(W - 76), 40.0f, 8.0f,
                            {0x09, 0x18, 0x36, 0x66}, {0x06, 0x10, 0x24, 0x44}, {0x38, 0x6f, 0xb8, 0x38}, 1.0f);
        }

        Rgba lcol = is_exit ? (sel ? kCrimson : kSilverMoonlit)
                            : (is_save && sel ? kSilverBright : (sel ? kSilverBright : kSilverFrost));
        draw_text(g_rgba_draw, W, H, 68, ry + 13, 2, labels[i], lcol, 2, true);

        const float ctrl_x = 396.0f;
        if (i == 0) {
            const int cur_slot = g_hud_enabled
                                     ? std::clamp(g_bayo2_ps5_hud_pos.load(std::memory_order_relaxed), 0, kHudPosCount - 1)
                                     : 0;
            const bool on = (cur_slot > 0);
            char htxt[32];
            std::snprintf(htxt, sizeof(htxt), "< %s >", kHudPosLabels[cur_slot]);
            draw_round_pill(g_rgba_draw, W, H, ctrl_x + 24.0f, static_cast<float>(ry + 8), 184.0f, 24.0f, 11.0f,
                            on ? Rgba{0x12, 0x45, 0x99, 0xee} : Rgba{0x0d, 0x1a, 0x33, 0xdd},
                            on ? Rgba{0x1e, 0x6b, 0xd8, 0xee} : Rgba{0x13, 0x23, 0x42, 0xdd},
                            sel ? kSilverBright : (on ? kSilverMoonlit : kSapphireDeep), 1.0f);
            int hw_t = measure_text(htxt, 2, 1);
            draw_text(g_rgba_draw, W, H, static_cast<int>(ctrl_x + 24.0f + (184.0f - hw_t) * 0.5f), ry + 13, 2, htxt,
                      on ? kSilverBright : kSilverMoonlit, 1, false);
        } else if (i == 1) {
            const int vol = kVolSteps[g_vol_idx];
            const float bar_x = ctrl_x;
            const float bar_w = 136.0f;
            const float bar_y = static_cast<float>(ry + 14);
            draw_round_pill(g_rgba_draw, W, H, bar_x, bar_y, bar_w, 12.0f, 6.0f,
                            {0x0b, 0x19, 0x33, 0xe0}, {0x0e, 0x22, 0x44, 0xe0}, kSapphireDeep, 1.0f);
            if (vol > 0) {
                float fw = std::max(12.0f, bar_w * (vol / 100.0f));
                draw_round_pill(g_rgba_draw, W, H, bar_x, bar_y, fw, 12.0f, 6.0f,
                                kSapphireCore, kCyanAura, kSilverBright, 0.8f);
                draw_diamond(g_rgba_draw, W, H, bar_x + fw - 4.0f, bar_y + 6.0f, 4.5f, kSilverBright, kCyanAura);
            }
            char vtxt[16];
            if (vol == 0) std::snprintf(vtxt, sizeof(vtxt), "MUTE");
            else std::snprintf(vtxt, sizeof(vtxt), "%3d%%", vol);
            draw_text(g_rgba_draw, W, H, static_cast<int>(bar_x + bar_w + 14.0f), ry + 13, 2, vtxt,
                      sel ? kSilverBright : kSilverMoonlit, 2, false);
        } else if (i == 2) {
            const int active_segs = kResCount - g_res_idx;
            const float bar_x = ctrl_x;
            for (int s = 0; s < 3; ++s) {
                bool lit = (s < active_segs);
                draw_round_pill(g_rgba_draw, W, H, bar_x + s * 24.0f, static_cast<float>(ry + 14), 20.0f, 12.0f, 5.0f,
                                lit ? kSapphireCore : Rgba{0x0b, 0x19, 0x33, 0xd0},
                                lit ? kCyanAura : Rgba{0x0d, 0x20, 0x40, 0xd0},
                                lit ? kSilverBright : kSapphireDeep, 0.9f);
            }
            const char *rtxt = kResOpts[g_res_idx].label;
            draw_text(g_rgba_draw, W, H, static_cast<int>(bar_x + 76.0f), ry + 13, 2, rtxt,
                      sel ? kSilverBright : kSilverMoonlit, 1, false);
            if (g_res_idx != g_boot_res_idx) {
                const float rpx = 568.0f;
                const float rpw = 56.0f;
                draw_round_pill(g_rgba_draw, W, H, rpx, static_cast<float>(ry + 11), rpw, 18.0f, 8.0f,
                                {0x5b, 0x16, 0x35, 0xe8}, {0x8a, 0x22, 0x4f, 0xe8}, kSilverBright, 1.0f);
                const char *rst = "RESTART";
                int rsw = measure_text(rst, 1, 1);
                draw_text(g_rgba_draw, W, H, static_cast<int>(rpx + (rpw - rsw) * 0.5f), ry + 17, 1, rst, kSilverBright, 1, false);
            }
        } else if (i == 3) {
            char mtxt[32];
            std::snprintf(mtxt, sizeof(mtxt), "< %s >", kFpsModeLabels[g_fps_mode_idx]);
            draw_round_pill(g_rgba_draw, W, H, ctrl_x + 24.0f, static_cast<float>(ry + 8), 184.0f, 24.0f, 11.0f,
                            Rgba{0x10, 0x27, 0x52, 0xd8}, Rgba{0x18, 0x3b, 0x78, 0xd8},
                            sel ? kSilverBright : kSapphireCore, 1.0f);
            int mw_t = measure_text(mtxt, 2, 1);
            draw_text(g_rgba_draw, W, H, static_cast<int>(ctrl_x + 24.0f + (184.0f - mw_t) * 0.5f), ry + 13, 2, mtxt,
                      sel ? kSilverBright : kSilverMoonlit, 1, false);
        } else if (i == 4) {
            char ltxt[32];
            std::snprintf(ltxt, sizeof(ltxt), "< %s >", kLangOpts[g_lang_idx].label);
            draw_round_pill(g_rgba_draw, W, H, ctrl_x + 48.0f, static_cast<float>(ry + 8), 160.0f, 24.0f, 11.0f,
                            {0x10, 0x27, 0x52, 0xd8}, {0x18, 0x3b, 0x78, 0xd8},
                            sel ? kSilverBright : kSapphireCore, 1.0f);
            int lw_t = measure_text(ltxt, 2, 1);
            draw_text(g_rgba_draw, W, H, static_cast<int>(ctrl_x + 48.0f + (160.0f - lw_t) * 0.5f), ry + 13, 2, ltxt,
                      sel ? kSilverBright : kSilverMoonlit, 1, false);
        } else if (i == 5) {
            const bool swap = (g_bayo2_ps5_swap_confirm.load(std::memory_order_relaxed) != 0);
            const char *btxt = swap ? "CROSS (PS5)" : "CIRCLE (NX)";
            draw_round_pill(g_rgba_draw, W, H, ctrl_x + 48.0f, static_cast<float>(ry + 8), 160.0f, 24.0f, 11.0f,
                            {0x10, 0x27, 0x52, 0xd8}, {0x18, 0x3b, 0x78, 0xd8},
                            sel ? kSilverBright : kSapphireCore, 1.0f);
            int bw_t = measure_text(btxt, 2, 1);
            draw_text(g_rgba_draw, W, H, static_cast<int>(ctrl_x + 48.0f + (160.0f - bw_t) * 0.5f), ry + 13, 2, btxt,
                      sel ? kSilverBright : kSilverMoonlit, 1, false);
        } else if (i == 6) {
            draw_round_pill(g_rgba_draw, W, H, ctrl_x + 80.0f, static_cast<float>(ry + 8), 128.0f, 24.0f, 11.0f,
                            sel ? Rgba{0x19, 0x4f, 0x9e, 0xe8} : Rgba{0x10, 0x27, 0x52, 0xc0},
                            sel ? Rgba{0x28, 0x76, 0xc9, 0xe8} : Rgba{0x16, 0x34, 0x6b, 0xc0},
                            sel ? kSilverBright : kSilverMoonlit, 1.1f);
            const char *atxt = "APPLY";
            int aw = measure_text(atxt, 2, 2);
            draw_text(g_rgba_draw, W, H, static_cast<int>(ctrl_x + 80.0f + (128.0f - aw) * 0.5f), ry + 13, 2, atxt,
                      kSilverBright, 2, false);
        } else if (i == 7) {
            draw_round_pill(g_rgba_draw, W, H, ctrl_x + 80.0f, static_cast<float>(ry + 8), 128.0f, 24.0f, 11.0f,
                            sel ? Rgba{0x7a, 0x16, 0x3d, 0xe8} : Rgba{0x24, 0x0c, 0x1d, 0xc0},
                            sel ? Rgba{0xb8, 0x26, 0x5c, 0xe8} : Rgba{0x30, 0x10, 0x26, 0xc0},
                            sel ? kCrimson : Rgba{0x8a, 0x2c, 0x52, 0xaa}, 1.1f);
            const char *qtxt = "QUIT";
            int qw = measure_text(qtxt, 2, 2);
            draw_text(g_rgba_draw, W, H, static_cast<int>(ctrl_x + 80.0f + (128.0f - qw) * 0.5f), ry + 13, 2, qtxt,
                      sel ? kSilverBright : kCrimson, 2, false);
        }
    }

    /* 4. Footer Bar + Discreet Bottom-Right Port Signature */
    draw_filigree_divider(g_rgba_draw, W, H, 44, static_cast<int>(W) - 44, H - 62, false);
    draw_text_f(g_rgba_draw, W, H, 48, H - 46, 1.4f, "TOUCHPAD+OPT  D-PAD  X:SET  O:CLOSE", kSilverMoonlit, 2, true);

    const char *sig = "GITHUB.COM/CLOUDINY";
    int sig_w = measure_text_f(sig, 1.4f, 2);
    draw_text_f(g_rgba_draw, W, H, static_cast<int>(W) - 48 - sig_w, H - 46, 1.4f, sig, kMutedSig, 2, true);

    ++g_ui_version;
}

/* Discrete 4.5 s boot toast (3.5 s solid + 1.0 s fade) */
constexpr double kBootToastHoldSec = 3.5;
constexpr double kBootToastTotalSec = 4.5;
constexpr uint32_t kBootToastW = 392;
constexpr uint32_t kBootToastH = 34;

std::mutex g_toast_mtx;
bool g_toast_done = false;
uint64_t g_toast_start_tsc = 0;
uint64_t g_toast_version = 0;
uint32_t g_toast_last_step = 0;
std::vector<uint8_t> g_toast_rgba;

inline Rgba scale_rgba_alpha(Rgba c, float alpha_scale) {
    c.a = static_cast<uint8_t>(std::clamp(c.a * alpha_scale, 0.0f, 255.0f));
    return c;
}

void render_boot_toast_locked(float alpha_scale) {
    const uint32_t W = kBootToastW;
    const uint32_t H = kBootToastH;
    g_toast_rgba.assign(static_cast<size_t>(W) * H * 4u, 0);

    const float cx = W * 0.5f;
    const float cy = H * 0.5f;
    const float hw = (W - 4.0f) * 0.5f;
    const float hh = (H - 4.0f) * 0.5f;
    const float ch = 8.0f;

    for (uint32_t y = 0; y < H; ++y) {
        const float ty = static_cast<float>(y) / static_cast<float>(H);
        for (uint32_t x = 0; x < W; ++x) {
            const float px = x + 0.5f;
            const float py = y + 0.5f;
            const float d = sd_chamfer_box(px, py, cx, cy, hw, hh, ch);
            if (d > 2.2f) continue;
            if (d > 0.0f) {
                float aura = std::exp(-d * 1.15f) * 0.30f * alpha_scale;
                add_glow_px(g_toast_rgba, W, H, static_cast<int>(x), static_cast<int>(y), kSapphireCore, aura);
            }
            float cov = clamp01(0.5f - d);
            if (cov > 0.0f) {
                Rgba bg = lerp_rgba(kSapphireDarkTop, kSapphireDarkBot, ty);
                bg.a = static_cast<uint8_t>(218.0f * cov * alpha_scale);
                blend_px(g_toast_rgba, W, H, static_cast<int>(x), static_cast<int>(y), bg);
            }
            float bd = std::fabs(d + 0.7f) - 0.7f;
            float bcov = clamp01(0.55f - bd);
            if (bcov > 0.0f) {
                float tx = static_cast<float>(x) / static_cast<float>(W);
                Rgba edge = lerp_rgba(kSapphireBright, kSilverMoonlit, clamp01(tx * 1.2f));
                edge.a = static_cast<uint8_t>(215.0f * bcov * alpha_scale);
                blend_px(g_toast_rgba, W, H, static_cast<int>(x), static_cast<int>(y), edge);
            }
        }
    }

    draw_diamond(g_toast_rgba, W, H, 16.0f, cy, 4.2f,
                 scale_rgba_alpha(kSilverBright, alpha_scale),
                 scale_rgba_alpha(kCyanAura, alpha_scale));
    const char *label = "BAYO2 PS5 // GITHUB.COM/CLOUDINY";
    draw_text_f(g_toast_rgba, W, H, 29, 12, 1.5f, label,
                scale_rgba_alpha(kSilverBright, alpha_scale), 2, true);
    ++g_toast_version;
}

}  // namespace

extern "C" {

int bayo2_ps5_hud_process_pad(uint32_t buttons, uint64_t now_ns) {
    (void)now_ns;
    std::lock_guard<std::mutex> lk(g_ui_mtx);
    load_ps5_ini_once_locked();
    const uint32_t pressed = buttons & ~g_prev_btns;
    g_prev_btns = buttons;

    const bool combo_opt = ((buttons & (kBtnTouchPad | kBtnOptions)) == (kBtnTouchPad | kBtnOptions)) &&
                           ((pressed & (kBtnTouchPad | kBtnOptions)) != 0);
    if (combo_opt) {
        g_menu_open = !g_menu_open;
        hud_audio_pause(g_menu_open);
        if (g_menu_open) {
            g_bayo2_ps5_request_native_pause.store(1, std::memory_order_release);
            render_menu_locked();
        } else if (g_hud_enabled) {
            render_hud_locked();
        }
        return 1;
    }

    const bool combo_l3r3 = ((buttons & (kBtnL3 | kBtnR3)) == (kBtnL3 | kBtnR3)) &&
                            ((pressed & (kBtnL3 | kBtnR3)) != 0);
    if (combo_l3r3 && !g_menu_open) {
        if (g_hud_enabled) {
            int cur_pos = g_bayo2_ps5_hud_pos.load(std::memory_order_relaxed);
            if (cur_pos > 0 && cur_pos < kHudPosCount) {
                g_last_active_hud_pos = cur_pos;
            }
            g_hud_enabled = false;
            g_bayo2_ps5_hud_pos.store(0, std::memory_order_release);
        } else {
            g_hud_enabled = true;
            int restore_pos = (g_last_active_hud_pos > 0 && g_last_active_hud_pos < kHudPosCount)
                                  ? g_last_active_hud_pos
                                  : 3;
            g_bayo2_ps5_hud_pos.store(restore_pos, std::memory_order_release);
            render_hud_locked();
        }
        save_ps5_ini_locked();
        return 1;
    }

    if (!g_menu_open) {
        return 0;
    }

    /* Circle closes Control Deck cleanly (never closes on Options alone) */
    if (pressed & kBtnCircle) {
        save_ps5_ini_locked();
        g_menu_open = false;
        hud_audio_pause(false);
        if (g_hud_enabled) {
            render_hud_locked();
        }
        return 1;
    }

    bool dirty = false;
    if (pressed & kBtnUp) {
        g_selected_row = (g_selected_row + kMenuRows - 1) % kMenuRows;
        render_menu_locked();
        return 1;
    } else if (pressed & kBtnDown) {
        g_selected_row = (g_selected_row + 1) % kMenuRows;
        render_menu_locked();
        return 1;
    } else if (pressed & (kBtnLeft | kBtnRight | kBtnCross)) {
        const int dir = (pressed & kBtnLeft) ? -1 : 1;
        switch (g_selected_row) {
            case 0: {
                const int cur_slot = g_hud_enabled
                                         ? std::clamp(g_bayo2_ps5_hud_pos.load(std::memory_order_relaxed), 0, kHudPosCount - 1)
                                         : 0;
                const int next_slot = (cur_slot + (dir > 0 ? 1 : (kHudPosCount - 1))) % kHudPosCount;
                if (next_slot > 0) {
                    g_last_active_hud_pos = next_slot;
                }
                g_bayo2_ps5_hud_pos.store(next_slot, std::memory_order_release);
                g_hud_enabled = (next_slot != 0);
                dirty = true;
                break;
            }
            case 1:
                g_vol_idx = (g_vol_idx + (dir > 0 ? 1 : 4)) % 5;
                g_bayo2_ps5_audio_volume_pct.store(kVolSteps[g_vol_idx], std::memory_order_release);
                dirty = true;
                break;
            case 2:
                g_res_idx = (g_res_idx + (dir > 0 ? 1 : (kResCount - 1))) % kResCount;
                g_bayo2_ps5_render_scale.store(kResOpts[g_res_idx].scale, std::memory_order_release);
                dirty = true;
                break;
            case 3:
                g_fps_mode_idx = (g_fps_mode_idx + 1) % 2;
                g_bayo2_ps5_fps_cap.store((g_fps_mode_idx == 0) ? 60 : 30, std::memory_order_release);
                dirty = true;
                break;
            case 4:
                g_lang_idx = (g_lang_idx + (dir > 0 ? 1 : (kLangCount - 1))) % kLangCount;
                dirty = true;
                break;
            case 5:
                g_bayo2_ps5_swap_confirm.store(
                    g_bayo2_ps5_swap_confirm.load(std::memory_order_relaxed) ? 0 : 1,
                    std::memory_order_release);
                dirty = true;
                break;
            case 6:
                if (pressed & kBtnCross) {
                    save_ps5_ini_locked();
                    g_menu_open = false;
                    hud_audio_pause(false);
                    if (g_hud_enabled) render_hud_locked();
                    return 1;
                }
                break;
            case 7:
                if (pressed & kBtnCross) {
                    save_ps5_ini_locked();
                    hud_log_line("[bayo2-ps5] Exit to PS5 Home selected from Control Deck\n");
                    ExitProcess(0);
                }
                break;
            default:
                break;
        }
    }

    if (dirty) {
        save_ps5_ini_locked();
        render_menu_locked();
    }
    return 1;
}

void bayo2_ps5_hud_note_fg_frame(void) {
    g_fg_extra_frames.fetch_add(1, std::memory_order_relaxed);
}

const uint8_t *bayo2_ps5_settings_panel(uint32_t target_h, uint32_t *w, uint32_t *h, uint64_t *version) {
    (void)target_h;
    std::lock_guard<std::mutex> lk(g_ui_mtx);
    load_ps5_ini_once_locked();

    if (g_tsc_freq_cached == 0) {
        g_tsc_freq_cached = sceKernelGetTscFrequency();
        if (g_tsc_freq_cached == 0) g_tsc_freq_cached = 1000000000ULL;
    }
    uint64_t now_tsc = sceKernelReadTsc();
    ++g_fps_frames;
    if (g_fps_last_tsc == 0) {
        g_fps_last_tsc = now_tsc;
    } else if (now_tsc - g_fps_last_tsc >= g_tsc_freq_cached / 2u) {
        double secs = static_cast<double>(now_tsc - g_fps_last_tsc) / static_cast<double>(g_tsc_freq_cached);
        uint64_t fg_extra = g_fg_extra_frames.exchange(0, std::memory_order_relaxed);
        double total_frames = static_cast<double>(g_fps_frames + fg_extra);
        g_fps_value = static_cast<float>(total_frames / secs);
        g_ms_value = g_fps_value > 0.01f ? (1000.0f / g_fps_value) : 0.0f;
        g_fps_last_tsc = now_tsc;
        g_fps_frames = 0;
        if (g_menu_open) {
            render_menu_locked();
        } else if (g_hud_enabled) {
            render_hud_locked();
        }
    }

    if (!g_menu_open && !g_hud_enabled) {
        if (w) *w = 0;
        if (h) *h = 0;
        if (version) *version = 0;
        return nullptr;
    }
    if (g_rgba_draw.empty()) {
        if (g_menu_open) render_menu_locked();
        else render_hud_locked();
    }
    if (g_pub_version != g_ui_version || g_rgba_pub.empty()) {
        if (g_rgba_pub.capacity() < kMaxPanelBytes) {
            g_rgba_pub.reserve(kMaxPanelBytes);
        }
        g_rgba_pub.assign(g_rgba_draw.begin(), g_rgba_draw.end());
        g_pub_w = g_draw_w;
        g_pub_h = g_draw_h;
        g_pub_version = g_ui_version;
    }
    if (w) *w = g_pub_w;
    if (h) *h = g_pub_h;
    if (version) *version = g_pub_version;
    return g_rgba_pub.data();
}

int bayo2_ps5_settings_panel_open(void) {
    std::lock_guard<std::mutex> lk(g_ui_mtx);
    return g_menu_open ? 1 : 0;
}

int bayo2_ps5_hud_position(void) {
    return g_bayo2_ps5_hud_pos.load(std::memory_order_acquire);
}

int bayo2_ps5_hud_audio_volume_pct(void) {
    return g_bayo2_ps5_audio_volume_pct.load(std::memory_order_acquire);
}

float bayo2_ps5_hud_render_scale(void) {
    return g_bayo2_ps5_render_scale.load(std::memory_order_acquire);
}

int bayo2_ps5_hud_fps_cap(void) {
    return g_bayo2_ps5_fps_cap.load(std::memory_order_acquire);
}

int bayo2_ps5_hud_framegen_mode(void) {
    return g_bayo2_ps5_framegen_mode.load(std::memory_order_acquire);
}

int bayo2_ps5_hud_swap_confirm(void) {
    return g_bayo2_ps5_swap_confirm.load(std::memory_order_acquire);
}

void menu_toggle(void) {
    std::lock_guard<std::mutex> lk(g_ui_mtx);
    load_ps5_ini_once_locked();
    g_menu_open = !g_menu_open;
    hud_audio_pause(g_menu_open);
    if (g_menu_open) {
        g_bayo2_ps5_request_native_pause.store(1, std::memory_order_release);
        render_menu_locked();
    } else if (g_hud_enabled) {
        render_hud_locked();
    }
}

int bayo2_ps5_consume_native_pause(void) {
    return g_bayo2_ps5_request_native_pause.exchange(0, std::memory_order_acq_rel);
}

void menu_perf_cycle(void) {
    std::lock_guard<std::mutex> lk(g_ui_mtx);
    load_ps5_ini_once_locked();
    if (g_hud_enabled) {
        const int cur_pos = g_bayo2_ps5_hud_pos.load(std::memory_order_relaxed);
        if (cur_pos > 0 && cur_pos < kHudPosCount) {
            g_last_active_hud_pos = cur_pos;
        }
        g_hud_enabled = false;
        g_bayo2_ps5_hud_pos.store(0, std::memory_order_release);
    } else {
        g_hud_enabled = true;
        const int restore_pos = (g_last_active_hud_pos > 0 && g_last_active_hud_pos < kHudPosCount)
                                    ? g_last_active_hud_pos
                                    : 3;
        g_bayo2_ps5_hud_pos.store(restore_pos, std::memory_order_release);
    }
    save_ps5_ini_locked();
    if (g_menu_open) {
        render_menu_locked();
    } else if (g_hud_enabled) {
        render_hud_locked();
    }
}

int menu_is_open(void) {
    std::lock_guard<std::mutex> lk(g_ui_mtx);
    return g_menu_open ? 1 : 0;
}

const uint8_t *bayo2_ps5_boot_toast(uint32_t *out_w, uint32_t *out_h, uint64_t *out_version) {
    std::lock_guard<std::mutex> lk(g_toast_mtx);
    if (out_w) *out_w = 0;
    if (out_h) *out_h = 0;
    if (out_version) *out_version = 0;
    if (g_toast_done) {
        return nullptr;
    }
    if (bayo2_ps5_settings_panel_open()) {
        return nullptr;
    }

    uint64_t freq = g_tsc_freq_cached;
    if (freq == 0) {
        freq = sceKernelGetTscFrequency();
        if (freq == 0) freq = 1000000000ULL;
    }
    const uint64_t now = sceKernelReadTsc();
    if (g_toast_start_tsc == 0) {
        g_toast_start_tsc = now;
    }
    const double elapsed = (now >= g_toast_start_tsc)
                               ? (static_cast<double>(now - g_toast_start_tsc) / static_cast<double>(freq))
                               : 0.0;
    if (elapsed >= kBootToastTotalSec) {
        g_toast_done = true;
        std::vector<uint8_t>().swap(g_toast_rgba);
        return nullptr;
    }

    float alpha = 1.0f;
    uint32_t step = 1u;
    if (elapsed > kBootToastHoldSec) {
        const float t = static_cast<float>((elapsed - kBootToastHoldSec) /
                                           (kBootToastTotalSec - kBootToastHoldSec));
        alpha = clamp01(1.0f - t);
        step = static_cast<uint32_t>(std::clamp(t * 30.0f, 1.0f, 30.0f)) + 1u;
    }
    if (g_toast_rgba.empty() || step != g_toast_last_step) {
        g_toast_last_step = step;
        render_boot_toast_locked(alpha);
    }

    if (out_w) *out_w = kBootToastW;
    if (out_h) *out_h = kBootToastH;
    if (out_version) *out_version = g_toast_version;
    return g_toast_rgba.data();
}

}  // extern "C"
