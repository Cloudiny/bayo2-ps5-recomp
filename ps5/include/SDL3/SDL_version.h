/*
 * ps5-switch-recomp-template — PS5 SDL3 version shim header.
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef PORT_PS5_SDL_VERSION_H
#define PORT_PS5_SDL_VERSION_H

#ifndef SDLCALL
#define SDLCALL
#endif

#ifdef __cplusplus
extern "C" {
#endif

#define SDL_MAJOR_VERSION 3
#define SDL_MINOR_VERSION 4
#define SDL_MICRO_VERSION 20

#define SDL_VERSIONNUM(major, minor, patch) \
    ((major) * 1000000 + (minor) * 1000 + (patch))

#define SDL_VERSIONNUM_MAJOR(version) ((version) / 1000000)
#define SDL_VERSIONNUM_MINOR(version) (((version) / 1000) % 1000)
#define SDL_VERSIONNUM_MICRO(version) ((version) % 1000)

#define SDL_VERSION \
    SDL_VERSIONNUM(SDL_MAJOR_VERSION, SDL_MINOR_VERSION, SDL_MICRO_VERSION)

#define SDL_VERSION_ATLEAST(X, Y, Z) \
    (SDL_VERSION >= SDL_VERSIONNUM((X), (Y), (Z)))

int SDLCALL SDL_GetVersion(void);

#ifdef __cplusplus
}
#endif

#endif /* PORT_PS5_SDL_VERSION_H */
