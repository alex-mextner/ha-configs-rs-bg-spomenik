// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (c) 2026 alex-mextner
#ifndef HA_KODI_RENDERER_H
#define HA_KODI_RENDERER_H
int kodi_renderer_init(const char *socket_path);
void kodi_renderer_destroy();
#endif
