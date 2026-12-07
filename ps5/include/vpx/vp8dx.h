/*
 * ps5-switch-recomp-template — PS5 libvpx VP9 decoder interface shim header.
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef PORT_PS5_VPX_VP8DX_H
#define PORT_PS5_VPX_VP8DX_H

#include "vpx_decoder.h"

#ifdef __cplusplus
extern "C" {
#endif

enum {
    VP9D_SET_ROW_MT = 16
};

vpx_codec_iface_t *vpx_codec_vp9_dx(void);

#ifdef __cplusplus
}
#endif

#endif /* PORT_PS5_VPX_VP8DX_H */
