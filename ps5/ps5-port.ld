/*
 * ps5-switch-recomp-template — PS5 PIE linker script for PPSA99299.
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

INCLUDE ps5-pie.ld

SECTIONS {
    port_ovr : {
        PROVIDE_HIDDEN(__start_port_ovr = .);
        KEEP(*(port_ovr .port_ovr))
        PROVIDE_HIDDEN(__stop_port_ovr = .);
    } : data

    port_obs : {
        PROVIDE_HIDDEN(__start_port_obs = .);
        KEEP(*(port_obs .port_obs))
        PROVIDE_HIDDEN(__stop_port_obs = .);
    } : data
} INSERT AFTER .data;

PROVIDE(__eh_frame_start = ADDR(.eh_frame));
PROVIDE(__eh_frame_end = ADDR(.eh_frame) + SIZEOF(.eh_frame));
PROVIDE(__eh_frame_hdr_start = ADDR(.eh_frame_hdr));
PROVIDE(__eh_frame_hdr_end = ADDR(.eh_frame_hdr) + SIZEOF(.eh_frame_hdr));
PROVIDE(__port_guest_va_limit = 0x8000000000);
