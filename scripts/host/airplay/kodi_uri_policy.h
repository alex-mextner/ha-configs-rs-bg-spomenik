// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (c) 2026 alex-mextner
#ifndef HA_KODI_URI_POLICY_H
#define HA_KODI_URI_POLICY_H
#include <gst/gst.h>

// Process-local policy for the network-only URI renderer. Filesystem paths used
// by TLS, GStreamer plugins and registry setup remain ordinary local paths.
bool kodi_uri_policy_init();
bool kodi_uri_element_allowed(GstElement *element);
#ifdef HA_KODI_FIXTURE
int kodi_uri_policy_fixture(const char *path);
#endif
#endif
