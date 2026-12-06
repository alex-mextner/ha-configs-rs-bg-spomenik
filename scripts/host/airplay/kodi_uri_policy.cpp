// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (c) 2026 alex-mextner
#include "kodi_uri_policy.h"
#include <gio/gio.h>
#include <algorithm>
#include <cstring>
#include <mutex>
#include <string>
#include <vector>

namespace {
const char *BLOCKED_URI = "ha-airplay-blocked:/";
std::once_flag policy_once;
bool policy_ready = false;

struct DeniedScheme {
    std::string scheme;
    GFile *file;
};

GFile *denied_uri(GVfs *, const char *, gpointer opaque) {
    // Return an immutable, already constructed non-opening file. No recursive
    // lookup, registration or I/O occurs while GIO holds its URI-handler lock.
    DeniedScheme *rule = static_cast<DeniedScheme *>(opaque);
    return G_FILE(g_object_ref(rule->file));
}

GFile *denied_parse_name(GVfs *vfs, const char *name, gpointer opaque) {
    DeniedScheme *rule = static_cast<DeniedScheme *>(opaque);
    gchar *scheme = g_uri_parse_scheme(name);
    const bool matches = scheme && g_ascii_strcasecmp(scheme, rule->scheme.c_str()) == 0;
    g_free(scheme);
    return matches ? denied_uri(vfs, name, opaque) : nullptr;
}

void destroy_rule(gpointer opaque) {
    DeniedScheme *rule = static_cast<DeniedScheme *>(opaque);
    g_object_unref(rule->file);
    delete rule;
}

bool deny_scheme(GVfs *vfs, const std::string &scheme, GFile *blocked) {
    // Includes GIO's built-in resource handler and any configured VFS backend.
    // This changes only the receiver child, never the desktop's GVfs policy.
    g_vfs_unregister_uri_scheme(vfs, scheme.c_str());
    DeniedScheme *rule = new DeniedScheme {scheme, G_FILE(g_object_ref(blocked))};
    if (g_vfs_register_uri_scheme(vfs, scheme.c_str(), denied_uri, rule, destroy_rule,
                                 denied_parse_name, rule, nullptr)) return true;
    destroy_rule(rule);
    return false;
}

std::vector<std::string> file_schemes() {
    std::vector<std::string> result {"resource"};
    // GIO 2.80 looks up custom handlers before normalizing the scheme. Cover
    // every spelling of the local VFS's sole built-in file scheme explicitly.
    for (unsigned mask = 0; mask < 16; ++mask) {
        std::string name = "file";
        for (unsigned index = 0; index < name.size(); ++index) {
            if (mask & (1u << index)) name[index] = g_ascii_toupper(name[index]);
        }
        result.push_back(name);
    }
    return result;
}

bool restrict_vfs(GVfs *vfs, GFile *blocked) {
    std::vector<std::string> schemes = file_schemes();
    const gchar * const *supported = g_vfs_get_supported_uri_schemes(vfs);
    for (size_t i = 0; supported && supported[i]; ++i) schemes.emplace_back(supported[i]);
    // Registration invalidates GIO's scheme array, so copy it before mutating.
    std::sort(schemes.begin(), schemes.end());
    schemes.erase(std::unique(schemes.begin(), schemes.end()), schemes.end());
    for (const auto &scheme : schemes) {
        if (g_ascii_strcasecmp(scheme.c_str(), "http") == 0 ||
                g_ascii_strcasecmp(scheme.c_str(), "https") == 0) continue;
        if (!deny_scheme(vfs, scheme, blocked)) return false;
    }
    return true;
}

bool factory_allowed(GstElementFactory *factory) {
    if (!factory) return false;
    const char *name = gst_plugin_feature_get_name(GST_PLUGIN_FEATURE(factory));
    if (gst_element_factory_get_uri_type(factory) == GST_URI_SRC)
        return strcmp(name, "souphttpsrc") == 0;
    const char *klass = gst_element_factory_get_metadata(factory, GST_ELEMENT_METADATA_KLASS);
    // Only adaptive demux2's reviewed HTTP/GIO downloader is supported. Legacy
    // adaptive demuxers use an independent source pipeline outside our bin.
    return !klass || !strstr(klass, "Adaptive") || strcmp(name, "hlsdemux2") == 0;
}

gint select_uri_factory(GstElement *, GstPad *, GstCaps *, GstElementFactory *factory,
                        gpointer) {
    // Public parsebin autoplug-select values: TRY=0, EXPOSE=1, SKIP=2.
    return factory_allowed(factory) ? 0 : 2;
}
}

bool kodi_uri_policy_init() {
    std::call_once(policy_once, [] {
        GVfs *local = g_vfs_get_local();
        GVfs *normal = g_vfs_get_default();
        // A different backend can interpret unknown schemes in its virtual
        // methods. Fail closed instead of assuming its local-VFS semantics.
        if (G_OBJECT_TYPE(normal) != G_OBJECT_TYPE(local)) return;
        GFile *blocked = g_vfs_get_file_for_uri(local, BLOCKED_URI);
        // GLib's local VFS represents unsupported schemes as non-opening files.
        if (!blocked || g_file_is_native(blocked)) {
            if (blocked) g_object_unref(blocked);
            return;
        }
        policy_ready = restrict_vfs(local, blocked) &&
            (normal == local || restrict_vfs(normal, blocked));
        g_object_unref(blocked);
    });
    return policy_ready;
}

bool kodi_uri_element_allowed(GstElement *element) {
    GstElementFactory *factory = gst_element_get_factory(element);
    if (!factory) return true;  // The containing GstPipeline has no factory.
    const char *name = gst_plugin_feature_get_name(GST_PLUGIN_FEATURE(factory));
    if (strcmp(name, "parsebin") == 0 &&
            !g_object_get_data(G_OBJECT(element), "ha-uri-policy")) {
        g_signal_connect(element, "autoplug-select", G_CALLBACK(select_uri_factory), nullptr);
        g_object_set_data(G_OBJECT(element), "ha-uri-policy", GINT_TO_POINTER(1));
    }
    return factory_allowed(factory);
}

#ifdef HA_KODI_FIXTURE
namespace {
bool blocked_lookup(const char *uri) {
    GFile *file = g_file_new_for_uri(uri);
    GError *error = nullptr;
    GFileInputStream *stream = g_file_read(file, nullptr, &error);
    const bool denied = !g_file_is_native(file) && !stream &&
        g_error_matches(error, G_IO_ERROR, G_IO_ERROR_NOT_SUPPORTED);
    if (stream) g_object_unref(stream);
    if (error) g_error_free(error);
    g_object_unref(file);
    return denied;
}

bool fixture_path_readable(GFile *file) {
    gchar *contents = nullptr;
    gsize length = 0;
    const bool read = g_file_load_contents(file, nullptr, &contents, &length, nullptr, nullptr);
    const bool valid = read && length == strlen("uri-policy-fixture\n") &&
        memcmp(contents, "uri-policy-fixture\n", length) == 0;
    g_free(contents);
    return valid;
}

bool fixture_local_forms(const char *uri) {
    if (!uri) return false;
    for (const auto &scheme : file_schemes()) {
        if (scheme == "resource") continue;
        const std::string spelling = scheme + std::string(uri).substr(4);
        if (!blocked_lookup(spelling.c_str())) return false;
    }
    return blocked_lookup("resource:///airplay-fixture") &&
        blocked_lookup("RESOURCE:///airplay-fixture") &&
        blocked_lookup("airplay-fixture:/owned") &&
        blocked_lookup("AirPlay-Fixture:/owned");
}

bool fixture_network_unchanged() {
    const char *uri = "https://example.invalid/fixture";
    GFile *file = g_file_new_for_uri(uri);
    gchar *observed = g_file_get_uri(file);
    const bool same = observed && strcmp(observed, uri) == 0;
    g_free(observed);
    g_object_unref(file);
    return same;
}

bool fixture_factories() {
    GstElementFactory *http = gst_element_factory_find("souphttpsrc");
    GstElementFactory *local = gst_element_factory_find("filesrc");
    GstElementFactory *hls = gst_element_factory_find("hlsdemux2");
    const bool valid = factory_allowed(http) && !factory_allowed(local) && factory_allowed(hls);
    if (http) gst_object_unref(http);
    if (local) gst_object_unref(local);
    if (hls) gst_object_unref(hls);
    return valid;
}
}

int kodi_uri_policy_fixture(const char *path) {
    if (!gst_init_check(nullptr, nullptr, nullptr)) return 20;
    GFile *file = g_file_new_for_path(path);
    // A benign configured custom constructor must be covered along with file
    // and resource. It refers only to this test's freshly generated input.
    const bool custom = deny_scheme(g_vfs_get_default(), "airplay-fixture", file);
    const bool initialized = custom && kodi_uri_policy_init() && kodi_uri_policy_init();
    gchar *uri = g_file_get_uri(file);
    const bool denied = initialized && fixture_local_forms(uri);
    const bool path_readable = fixture_path_readable(file);
    const bool network = fixture_network_unchanged();
    const bool factories = fixture_factories();
    g_printerr("stage=uri_policy_fixture default_vfs=%s local_vfs=%s initialized=%d "
               "denied=%d path_readable=%d network_unchanged=%d factories=%d\n",
               G_OBJECT_TYPE_NAME(g_vfs_get_default()), G_OBJECT_TYPE_NAME(g_vfs_get_local()),
               initialized, denied, path_readable, network, factories);
    const bool valid = denied && path_readable && network && factories;
    g_free(uri);
    g_object_unref(file);
    return valid ? 0 : 21;
}
#endif
