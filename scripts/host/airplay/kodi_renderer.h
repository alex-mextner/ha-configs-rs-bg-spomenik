// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (c) 2026 alex-mextner
#ifndef HA_KODI_RENDERER_H
#define HA_KODI_RENDERER_H
#include <cstdint>
int kodi_renderer_init(const char *socket_path);
void kodi_renderer_destroy();
void kodi_renderer_audio_format(unsigned char compression, unsigned short samples);
int kodi_renderer_video_codec(bool h264);
void kodi_renderer_video(const unsigned char *data, int length, uint64_t remote_ns);
void kodi_renderer_audio(const unsigned char *data, int length, uint64_t remote_ns,
                         unsigned char compression);
void kodi_renderer_pause();
void kodi_renderer_resume();
void kodi_renderer_flush();
void kodi_renderer_end();
#ifdef HA_KODI_FIXTURE
void kodi_renderer_fixture_pipeline_error();
#endif
#endif
