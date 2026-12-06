# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 alex-mextner
"""Bounded upstream parsing and admission cases without network traffic."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_PIN = "df67c212a433cf6dda3676dd40c097900d24e645"
_C_HEADERS = """
#include <stdbool.h>
#include <stdint.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <assert.h>
"""
_AUTH_STUBS = r"""
#define MAX_PW_ATTEMPTS 3
typedef struct {
    const char *method;
    const char *url;
    const char *authorization;
    const char *device;
} http_request_t;
typedef struct {
    int status;
    bool disconnect;
    char challenge[100];
} http_response_t;
typedef struct {
    void *cls;
    const char *(*passwd)(void *, int *);
    void (*display_pin)(void *, const char *);
    void (*report_client_request)(void *, char *, char *, char *, bool *);
    bool (*check_register)(void *, const char *);
    void (*register_client)(void *, const char *, const char *, const char *);
} callbacks_t;
typedef struct {
    callbacks_t callbacks;
    bool use_pin;
} raop_t;
typedef struct {
    raop_t *raop;
    void *session;
    bool pair_verified;
    bool pin_srp_started;
    bool pin_srp_verified;
    bool pin_setup_complete;
    bool pin_key_admitted;
    bool pin_authenticated;
    char pin_challenge[5];
    bool http_authenticated;
    bool http_admitted;
    unsigned char http_auth_failures;
    char http_device_id[18];
    char http_nonce[33];
    char http_password[5];
} raop_conn_t;

static int password_length;
static bool policy_admit = true;
static bool verify_digest;
static int digest_calls;
static int pin_displays;
static char verified_header[1400];
static const char *paired_key_label;
static bool registry_member;
static char *copy_text(const char *value) {
    char *copy = calloc(strlen(value) + 1, 1);
    assert(copy);
    memcpy(copy, value, strlen(value));
    return copy;
}
static void ed25519_pk_to_base64(const unsigned char *key, char **encoded) {
    *encoded = copy_text(key[0] == 1 ? "fixture-key-one" : "fixture-key-two");
}
static void get_pairing_session_client_data(void *session, char **device, char **key) {
    (void) session;
    static char identity[] = "02:00:00:00:00:01";
    *device = identity;
    *key = paired_key_label ? copy_text(paired_key_label) : NULL;
}
static bool registered_key_callback(void *opaque, const char *key) {
    (void) opaque;
    return registry_member && !strcmp(key, "fixture-key-one");
}

static const char *http_request_get_header(http_request_t *request, const char *key) {
    if (!strcmp(key, "Authorization")) return request->authorization;
    if (!strcmp(key, "X-Apple-Device-ID")) return request->device;
    return NULL;
}
static const char *http_request_get_url(http_request_t *request) { return request->url; }
static const char *http_request_get_method(http_request_t *request) { return request->method; }
static void http_response_init(http_response_t *response, const char *protocol,
                               int status, const char *reason) {
    (void) protocol; (void) reason; response->status = status;
}
static void http_response_add_header(http_response_t *response, const char *key,
                                     const char *value) {
    if (!strcmp(key, "WWW-Authenticate")) {
        snprintf(response->challenge, sizeof(response->challenge), "%s", value);
    }
}
static void http_response_set_disconnect(http_response_t *response, int value) {
    response->disconnect = value != 0;
}
static uint64_t raop_ntp_get_local_time(void) { return 1; }
static int pairing_session_make_nonce(void *session, uint64_t *now, const char *url,
                                      unsigned char *nonce, int size) {
    (void) session; (void) now; (void) url;
    memset(nonce, 0x5a, (size_t) size);
    return 0;
}
static char *utils_hex_to_string(unsigned char *data, int size) {
    char *value = calloc(2 * (size_t) size + 1, 1);
    assert(value);
    for (int i = 0; i < size; i++) snprintf(value + 2 * i, 3, "%02x", data[i]);
    return value;
}
static bool pairing_digest_verify(const char *method, const char *header,
                                   const char *password) {
    assert(!strcmp(method, "POST"));
    assert(password && *password);
    digest_calls++;
    snprintf(verified_header, sizeof(verified_header), "%s", header);
    return verify_digest;
}
static int random_pin(void) { return 1234; }
static const char *password_callback(void *opaque, int *length) {
    (void) opaque; *length = password_length;
    return password_length > 0 ? "test-password" : NULL;
}
static void display_pin_callback(void *opaque, const char *pin) {
    (void) opaque; assert(strlen(pin) == 4); pin_displays++;
}
static void admission_callback(void *opaque, char *device, char *model, char *name,
                                bool *admit) {
    (void) opaque; (void) device; (void) model; (void) name; *admit = policy_admit;
}
static raop_t make_receiver(void) {
    raop_t raop = {0};
    raop.callbacks.passwd = password_callback;
    raop.callbacks.display_pin = display_pin_callback;
    raop.callbacks.report_client_request = admission_callback;
    raop.callbacks.check_register = registered_key_callback;
    return raop;
}
"""


def _between(source: str, start: str, end: str) -> str:
    first = source.index(start)
    return source[first : source.index(end, first)]


class TestUpstreamGuards(unittest.TestCase):
    """Exercise applied upstream helpers with ordinary inputs and policy states."""

    @classmethod
    def setUpClass(cls) -> None:
        explicit = os.environ.get("UXPLAY_GUARD_SOURCE")
        output = os.environ.get("UXPLAY_OUTPUT")
        if explicit:
            cls.source = Path(explicit)
        elif output:
            cls.source = Path(output) / "source" / f"UxPlay-{_PIN}"
        else:
            message = "requires the applied pinned upstream source"
            raise unittest.SkipTest(message)
        cls.headers = (cls.source / "lib/http_handlers.h").read_text()
        cls.video = (cls.source / "lib/airplay_video.c").read_text()

    def run_code(self, code: str, *, cxx: bool = False) -> None:
        compiler = shutil.which("c++" if cxx else "cc")
        if not compiler:
            self.skipTest("requires the native CI compiler")
        with tempfile.TemporaryDirectory(prefix="airplay-upstream-unit-") as directory:
            root = Path(directory)
            source = root / ("case.cpp" if cxx else "case.c")
            binary = root / "case"
            source.write_text(code)
            command = [
                compiler,
                "-std=c++11" if cxx else "-std=c99",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-Wno-unused-function",
                str(source),
                "-o",
                str(binary),
            ]
            compiled = subprocess.run(  # noqa: S603
                command, check=False, capture_output=True, text=True, timeout=15
            )
            self.assertEqual(compiled.returncode, 0, compiled.stderr)
            executed = subprocess.run(  # noqa: S603
                [str(binary)], check=False, capture_output=True, text=True, timeout=5
            )
            self.assertEqual(executed.returncode, 0, executed.stderr)

    def auth_code(self, body: str) -> str:
        helpers = _between(
            self.headers,
            "static bool\nhttp_video_reject(",
            "static void\nhttp_video_stop_mirror(",
        )
        return (
            _C_HEADERS
            + _AUTH_STUBS
            + helpers
            + "int main(void) {\n"
            + body
            + "\nreturn 0;\n}\n"
        )

    def test_decimal_controls_and_supported_ranges(self) -> None:
        helper = _between(
            self.headers,
            "static bool\nhttp_video_query_value(",
            "static void\nhttp_video_bad_control(",
        )
        self.run_code(
            _C_HEADERS
            + helper
            + r"""
int main(void) {
    double value = -1.0;
    assert(http_video_query_value("/scrub?position=0", "/scrub?position=", 604800.0, &value));
    assert(value == 0.0);
    assert(http_video_query_value("/scrub?position=12.5", "/scrub?position=", 604800.0, &value));
    assert(value == 12.5);
    assert(http_video_query_value("/scrub?position=604800", "/scrub?position=", 604800.0, &value));
    assert(value == 604800.0);
    assert(!http_video_query_value("/scrub?position=604801", "/scrub?position=", 604800.0, &value));
    assert(value == 604800.0);
    assert(http_video_query_value("/rate?value=0.000000", "/rate?value=", 1.0, &value));
    assert(value == 0.0);
    assert(http_video_query_value("/rate?value=1.000000", "/rate?value=", 1.0, &value));
    assert(value == 1.0);
    assert(!http_video_query_value("/rate?value=2.0", "/rate?value=", 1.0, &value));
    return 0;
}
""",
        )

    def test_ordinary_language_metadata_and_safe_fallback(self) -> None:
        helper = _between(
            self.video,
            "typedef struct language_s",
            "char * select_master_playlist_language(",
        )
        self.run_code(
            _C_HEADERS
            + helper
            + r"""
int main(void) {
    const char *english = "#EXTM3U\n#EXT-X-MEDIA:URI=\"en.m3u8\",DEFAULT=YES,NAME=\"English\",LANGUAGE=\"en\",YT-EXT-AUDIO-CONTENT-ID=\"original\"\n#EXT-X-STREAM-INF:BANDWIDTH=64000\nvideo.m3u8\n";
    const char *regional = "#EXTM3U\n#EXT-X-MEDIA:URI=\"pt.m3u8\",DEFAULT=YES,NAME=\"Portuguese\",LANGUAGE=\"pt-BR\",YT-EXT-AUDIO-CONTENT-ID=\"original\"\n#EXT-X-STREAM-INF:BANDWIDTH=64000\nvideo.m3u8\n";
    const char *extended = "#EXTM3U\n#EXT-X-MEDIA:URI=\"es.m3u8\",DEFAULT=YES,NAME=\"Spanish\",LANGUAGE=\"es-419\",YT-EXT-AUDIO-CONTENT-ID=\"original\"\n#EXT-X-STREAM-INF:BANDWIDTH=64000\nvideo.m3u8\n";
    const char *dual = "#EXTM3U\n#EXT-X-MEDIA:URI=\"en.m3u8\",DEFAULT=YES,NAME=\"English\",LANGUAGE=\"en\",YT-EXT-AUDIO-CONTENT-ID=\"original\"\n#EXT-X-MEDIA:URI=\"sr.m3u8\",DEFAULT=NO,NAME=\"Serbian\",LANGUAGE=\"sr\",YT-EXT-AUDIO-CONTENT-ID=\"dubbed\"\n#EXT-X-STREAM-INF:BANDWIDTH=64000\nvideo.m3u8\n";
    int slices = -1, count = -1;
    language_t *items = master_playlist_process_language(english, &slices, &count);
    assert(items && slices == 3 && count == 1 && !strcmp(items[1].code, "en"));
    master_playlist_free_languages(items, slices - 2);
    items = master_playlist_process_language(regional, &slices, &count);
    assert(items && !strcmp(items[1].code, "pt-BR"));
    master_playlist_free_languages(items, slices - 2);
    items = master_playlist_process_language(extended, &slices, &count);
    assert(!items && slices == 0 && count == 0);
    items = master_playlist_process_language(dual, &slices, &count);
    assert(items && slices == 4 && count == 2 && !strcmp(items[2].code, "sr"));
    master_playlist_free_languages(items, slices - 2);
    return 0;
}
""",
        )

    def test_default_access_and_configured_pin_policy(self) -> None:
        self.run_code(
            self.auth_code(
                r"""
    raop_t raop = make_receiver();
    raop_conn_t open = {.raop = &raop};
    http_request_t request = {.method = "POST", .url = "/play"};
    http_response_t response = {.status = 200};
    assert(http_video_request_admitted(&open, &request, &response));
    assert(open.http_admitted && !open.pair_verified && digest_calls == 0);

    raop.use_pin = true;
    raop_conn_t protected = {.raop = &raop};
    assert(!http_video_request_admitted(&protected, &request, &response));
    assert(response.status == 403 && !protected.http_admitted);
    protected.pair_verified = true;
    assert(!http_video_request_admitted(&protected, &request, &response));
    assert(response.status == 403 && !protected.http_admitted);
    protected.pin_authenticated = true;
    assert(http_video_request_admitted(&protected, &request, &response));

    policy_admit = false;
    raop_conn_t denied = {.raop = &raop, .pair_verified = true, .pin_authenticated = true};
    assert(!http_video_request_admitted(&denied, &request, &response));
    assert(response.status == 403 && !denied.http_admitted);
""",
            ),
        )

    def test_pin_proof_key_binding_and_trusted_reconnect(self) -> None:
        handlers = (self.source / "lib/raop_handlers.h").read_text()
        helpers = _between(
            handlers,
            "static void\nraop_pairing_clear_proof(",
            "static void\nraop_handler_pairpinstart(",
        )
        self.run_code(
            _C_HEADERS
            + _AUTH_STUBS
            + helpers
            + r"""
int main(void) {
    raop_t raop = make_receiver();
    raop.use_pin = true;
    raop_conn_t connection = {.raop = &raop};
    unsigned char key_one[32] = {1};
    unsigned char key_two[32] = {2};
    assert(!raop_pairing_key_admitted(&connection, key_one));
    raop_pairing_verify_complete(&connection);
    assert(connection.pair_verified && !connection.pin_authenticated);

    raop_pairing_clear_proof(&connection);
    paired_key_label = "fixture-key-one";
    connection.pin_setup_complete = true;
    assert(raop_pairing_key_admitted(&connection, key_one));
    assert(!raop_pairing_key_admitted(&connection, key_two));
    connection.pin_key_admitted = raop_pairing_key_admitted(&connection, key_one);
    assert(!connection.pin_authenticated);
    raop_pairing_verify_complete(&connection);
    assert(connection.pin_authenticated);
    raop_pairing_clear_proof(&connection);
    assert(!connection.pin_authenticated && !connection.pair_verified);

    registry_member = true;
    assert(raop_pairing_key_admitted(&connection, key_one));
    assert(!raop_pairing_key_admitted(&connection, key_two));
    connection.pin_key_admitted = raop_pairing_key_admitted(&connection, key_one);
    assert(!connection.pin_authenticated);
    raop_pairing_verify_complete(&connection);
    assert(connection.pin_authenticated);
    return 0;
}
""",
        )

    def test_configured_pin_registry_requires_actual_membership(self) -> None:
        source = (self.source / "uxplay.cpp").read_text()
        callbacks = _between(
            source,
            'extern "C" void register_client(',
            "/* control  callbacks for video player",
        )
        self.run_code(
            r"""
#include <vector>
#include <string>
#include <algorithm>
#include <cstdio>
#include <cstring>
#include <cassert>
#define LOGI(...) ((void) 0)
#define LOGD(...) ((void) 0)
#define LOGE(...) ((void) 0)
static bool registration_list;
static unsigned char pin_pw;
static std::vector<std::string> registered_keys;
static std::string pairing_register;
"""
            + callbacks
            + r"""
int main() {
    const char *known = "fixture-key-one";
    const char *unknown = "fixture-key-two";
    assert(check_register(nullptr, unknown));
    pin_pw = 1;
    assert(!check_register(nullptr, known));
    register_client(nullptr, "02:00:00:00:00:01", known, "AirPlay client");
    assert(check_register(nullptr, known));
    assert(!check_register(nullptr, unknown));
    register_client(nullptr, "02:00:00:00:00:01", known, "AirPlay client");
    assert(registered_keys.size() == 1);
    registration_list = true;
    assert(check_register(nullptr, known));
    assert(!check_register(nullptr, unknown));
    return 0;
}
""",
            cxx=True,
        )

    def test_password_challenge_and_connection_local_verification(self) -> None:
        self.run_code(
            self.auth_code(
                r"""
    raop_t raop = make_receiver();
    password_length = 13;
    raop_conn_t connection = {.raop = &raop};
    http_request_t request = {.method = "POST", .url = "/play"};
    http_response_t response = {.status = 200};
    assert(!http_video_request_admitted(&connection, &request, &response));
    assert(response.status == 401 && strstr(response.challenge, "Digest realm=\"AirPlay\""));
    assert(!connection.http_admitted && digest_calls == 0);
    char authorization[256];
    snprintf(authorization, sizeof(authorization),
             "Digest username=\"AirPlay\", realm=\"AirPlay\", nonce=\"%s\", uri=\"/play\", response=\"00000000000000000000000000000000\"",
             connection.http_nonce);
    request.authorization = authorization;
    assert(!http_video_request_admitted(&connection, &request, &response));
    assert(response.status == 401 && !connection.http_authenticated && digest_calls == 1);
    verify_digest = true;
    assert(http_video_request_admitted(&connection, &request, &response));
    assert(connection.http_authenticated && connection.http_admitted && digest_calls == 2);
    assert(strstr(verified_header, "uri=\"/play\""));
    assert(!connection.http_nonce[0] && !connection.http_password[0]);

    raop_conn_t another = {.raop = &raop};
    assert(!http_video_request_admitted(&another, &request, &response));
    assert(response.status == 401 && !another.http_authenticated && digest_calls == 2);

    password_length = -1;
    request.authorization = NULL;
    raop_conn_t random = {.raop = &raop};
    assert(!http_video_request_admitted(&random, &request, &response));
    assert(response.status == 401 && pin_displays == 1);
    assert(strlen(random.http_password) == 4);
""",
            ),
        )

    def test_internal_playlist_peer_addresses(self) -> None:
        self.run_code(
            self.auth_code(
                r"""
    unsigned char local4[4] = {127, 0, 0, 1};
    unsigned char alias4[4] = {127, 42, 2, 3};
    unsigned char documentation4[4] = {192, 0, 2, 1};
    unsigned char local6[16] = {0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1};
    unsigned char documentation6[16] = {0x20, 0x01, 0x0d, 0xb8, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1};
    unsigned char mapped4[16] = {0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 255, 255, 127, 0, 0, 1};
    assert(http_video_peer_loopback(local4, 4));
    assert(http_video_peer_loopback(alias4, 4));
    assert(http_video_peer_loopback(local6, 16));
    assert(http_video_peer_loopback(mapped4, 16));
    assert(!http_video_peer_loopback(documentation4, 4));
    assert(!http_video_peer_loopback(documentation6, 16));
""",
            ),
        )

    def test_device_identity_and_public_discovery(self) -> None:
        self.run_code(
            self.auth_code(
                r"""
    raop_t raop = make_receiver();
    raop_conn_t connection = {.raop = &raop};
    http_response_t response = {.status = 200};
    http_request_t request = {.method = "GET", .url = "/server-info", .device = "0x020000000001"};
    assert(http_video_capture_device(&connection, &request, &response));
    assert(!strcmp(connection.http_device_id, "02:00:00:00:00:01"));
    request.device = "02:00:00:00:00:01";
    assert(http_video_capture_device(&connection, &request, &response));
    request.device = NULL;
    assert(http_video_capture_device(&connection, &request, &response));
    assert(http_video_request_public("GET", "/server-info"));
    assert(http_video_request_public("POST", "/pair-verify"));
    assert(!http_video_request_public("POST", "/play"));
    assert(!http_video_request_public("POST", "/stop"));
    assert(!http_video_request_public("GET", "/playback-info"));
""",
            ),
        )

    def test_configured_device_lists_require_identity(self) -> None:
        source = (self.source / "uxplay.cpp").read_text()
        callback = _between(
            source,
            'extern "C" void report_client_request(',
            'extern "C" void audio_process',
        )
        self.run_code(
            r"""
#include <vector>
#include <string>
#include <cstring>
#include <cassert>
#define LOGI(...) ((void) 0)
static bool restrict_clients;
static bool use_video;
static std::vector<std::string> blocked_clients;
static bool check_client(char *id) { return !std::strcmp(id, "02:00:00:00:00:01"); }
static bool check_blocked_client(char *id) {
    for (const auto &blocked : blocked_clients) if (blocked == id) return true;
    return false;
}
static void video_renderer_set_device_model(char *model, char *name) {
    (void) model; (void) name;
}
"""
            + callback
            + r"""
int main() {
    bool admitted = false;
    char identity[] = "02:00:00:00:00:01";
    char unknown[] = "";
    char model[] = "test";
    char name[] = "test";
    report_client_request(nullptr, unknown, model, name, &admitted);
    assert(admitted);
    restrict_clients = true;
    report_client_request(nullptr, unknown, model, name, &admitted);
    assert(!admitted);
    report_client_request(nullptr, identity, model, name, &admitted);
    assert(admitted);
    restrict_clients = false;
    blocked_clients.push_back(identity);
    report_client_request(nullptr, unknown, model, name, &admitted);
    assert(!admitted);
    report_client_request(nullptr, identity, model, name, &admitted);
    assert(!admitted);
    return 0;
}
""",
            cxx=True,
        )

    def test_fcup_prefix_and_playlist_rewrite_guards(self) -> None:
        source_guard = _between(
            self.headers,
            "static bool\nhttp_video_fcup_source(",
            "static void\nhttp_video_fcup_clear(",
        )
        helpers = "".join(
            _between(self.video, signature, "\n}\n") + "\n}\n"
            for signature in (
                "int create_media_uri_table(",
                "static bool master_playlist_rewrite_append(",
                "static bool master_playlist_rewrite_pass(",
                "char *adjust_master_playlist (",
            )
        )
        self.run_code(
            _C_HEADERS
            + source_guard
            + helpers
            + r"""
int main(void) {
    char playlist[] = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=64000\nmlhls://fixture/video.m3u8\n";
    char local[] = "http://localhost:7000";
    assert(http_video_fcup_source("mlhls://fixture/master.m3u8"));
    assert(!http_video_fcup_source(NULL));
    assert(!http_video_fcup_source(""));
    assert(!http_video_fcup_source("/master.m3u8"));
    char **table = NULL;
    int count = 0;
    assert(create_media_uri_table("", playlist, (int) strlen(playlist), &table, &count) < 0);
    assert(!table && !count);
    assert(!adjust_master_playlist(playlist, (int) strlen(playlist), "", local));
    assert(!create_media_uri_table("mlhls://fixture", playlist, (int) strlen(playlist), &table, &count));
    assert(count == 1 && !strcmp(table[0], "mlhls://fixture/video.m3u8"));
    free(table[0]);
    free(table);
    char *rewritten = adjust_master_playlist(playlist, (int) strlen(playlist), "mlhls://fixture", local);
    assert(rewritten && strstr(rewritten, "http://localhost:7000/video.m3u8"));
    free(rewritten);
    char multiple[] = "#EXTM3U\nmlhls://fixture/one.m3u8\nmlhls://fixture/two.m3u8\n";
    char *variants[] = {"http://p", "http://localhost:7000"};
    for (int i = 0; i < 2; ++i) {
        char expected[256];
        snprintf(expected, sizeof(expected), "#EXTM3U\n%s/one.m3u8\n%s/two.m3u8\n",
                 variants[i], variants[i]);
        rewritten = adjust_master_playlist(multiple, (int) strlen(multiple),
                                           "mlhls://fixture", variants[i]);
        assert(rewritten && !strcmp(rewritten, expected));
        free(rewritten);
    }
    char no_match[] = "#EXTM3U\n#EXT-X-VERSION:3\n";
    rewritten = adjust_master_playlist(no_match, (int) strlen(no_match), "mlhls://fixture", local);
    assert(rewritten && !strcmp(rewritten, no_match));
    free(rewritten);
    char bounded[4] = {0};
    size_t used = 0;
    assert(master_playlist_rewrite_append(bounded, 3, &used, "abc", 3));
    assert(!master_playlist_rewrite_append(bounded, 3, &used, "d", 1));
    assert(used == 3 && !memcmp(bounded, "abc", 3));
    return 0;
}
""",
        )

    def test_fcup_cache_resolves_real_storage_aliases(self) -> None:
        helper = (
            _between(self.video, "bool airplay_video_cache_complete(", "\n}\n")
            + "\n}\n"
        )
        storage = _between(self.video, "int store_media_playlist(", "\n}\n") + "\n}\n"
        media_types = _between(
            self.video, "typedef enum playlist_type_e", "struct airplay_video_s"
        )
        self.run_code(
            _C_HEADERS
            + media_types
            + r"""
typedef struct media_item_s media_item_t;
typedef struct {
    const char *playback_location;
    const char *uri_prefix;
    const char *master_playlist;
    media_item_t *media_data_store;
    int num_uri;
} airplay_video_t;
static void parse_media_playlist(media_item_t *item) { (void) item; }
static char *copy_playlist(const char *value) {
    size_t length = strlen(value) + 1;
    char *copy = malloc(length);
    assert(copy);
    memcpy(copy, value, length);
    return copy;
}
"""
            + storage
            + helper
            + r"""
int main(void) {
    airplay_video_t video = {.playback_location = "http://media.example/video.mp4"};
    assert(airplay_video_cache_complete(&video));
    video.uri_prefix = "mlhls://fixture";
    assert(!airplay_video_cache_complete(&video));
    char uri[] = "mlhls://fixture/video.m3u8";
    media_item_t media[2] = {{.uri = uri, .num = 0}, {.uri = uri, .num = 1}};
    video.master_playlist = "#EXTM3U\n";
    video.media_data_store = media;
    video.num_uri = 2;
    int count = 1;
    float duration = 1.0f;
    bool endlist = true;
    const char *body = "#EXTM3U\n#EXTINF:1,\nhttp://media.example/segment.ts\n#EXT-X-ENDLIST\n";
    assert(!store_media_playlist(&video, copy_playlist(body), &count, &duration, &endlist, 0));
    assert(!airplay_video_cache_complete(&video));
    assert(store_media_playlist(&video, copy_playlist(body), &count, &duration, &endlist, 1) == 1);
    assert(media[1].num == 0 && !media[1].playlist);
    assert(airplay_video_cache_complete(&video));
    media[1].num = -1;
    assert(!airplay_video_cache_complete(&video));
    media[1].num = video.num_uri;
    assert(!airplay_video_cache_complete(&video));
    media[1].num = 0;
    assert(airplay_video_cache_complete(&video));
    free(media[0].playlist);
    return 0;
}
""",
        )
        play = _between(
            self.headers,
            "static void\nhttp_handler_play(",
            "static void\nhttp_handler_hls(",
        )
        self.assertLess(
            play.index("airplay_video_cache_complete("),
            play.index("http_video_session_set("),
        )
        incomplete = _between(
            play,
            "if (id >= 0 && !airplay_video_cache_complete(",
            "/* check if playlist is already downloaded",
        )
        self.assertIn("raop_destroy_airplay_video(raop, id);", incomplete)
        self.assertIn("id = -1;", incomplete)

    def test_fcup_reverse_channel_follows_the_admitted_sender(self) -> None:
        source = (self.source / "lib/fcup_request.h").read_text()
        helpers = _between(
            source,
            "static bool\nfcup_peer_valid(",
            "int fcup_request(",
        )
        self.run_code(
            _C_HEADERS
            + r"""
#define CONNECTION_TYPE_PTTH 1
typedef struct {
    void *httpd;
    char airplay_control_session[128];
    unsigned char airplay_control_remote[16];
    int airplay_control_remotelen;
    unsigned int airplay_control_zone_id;
} raop_t;
typedef struct {
    raop_t *raop;
    const char *client_session_id;
    unsigned char *remote;
    int remotelen;
    unsigned int zone_id;
    bool http_admitted;
    bool reverse_ready;
    bool removal_scheduled;
} raop_conn_t;
static raop_conn_t *connections[3];
static int connection_count;
static int httpd_count_connection_type(void *httpd, int type) {
    (void) httpd; assert(type == CONNECTION_TYPE_PTTH); return connection_count;
}
static void *httpd_get_connection_by_type(void *httpd, int type, int index) {
    (void) httpd; assert(type == CONNECTION_TYPE_PTTH);
    return index > 0 && index <= connection_count ? connections[index - 1] : NULL;
}
static void httpd_schedule_connection_removal(void *httpd, void *user_data) {
    (void) httpd;
    ((raop_conn_t *) user_data)->removal_scheduled = true;
}
static void select_owner(raop_t *raop, const raop_conn_t *sender) {
    snprintf(raop->airplay_control_session, sizeof(raop->airplay_control_session),
             "%s", sender->client_session_id);
    memcpy(raop->airplay_control_remote, sender->remote, (size_t) sender->remotelen);
    raop->airplay_control_remotelen = sender->remotelen;
    raop->airplay_control_zone_id = sender->zone_id;
}
"""
            + helpers
            + r"""
int main(void) {
    raop_t raop = {0};
    unsigned char peer_a[4] = {192, 0, 2, 1};
    unsigned char peer_b[4] = {192, 0, 2, 2};
    raop_conn_t sender_a = {.raop = &raop, .client_session_id = "sender-A",
                            .remote = peer_a, .remotelen = 4, .http_admitted = true};
    raop_conn_t sender_b = {.raop = &raop, .client_session_id = "sender-B",
                            .remote = peer_b, .remotelen = 4, .http_admitted = true};
    raop_conn_t reverse_a = sender_a, reverse_b = sender_b, replacement = sender_b;
    reverse_a.reverse_ready = true;
    reverse_b.reverse_ready = true;
    connections[0] = &reverse_a;
    connections[1] = &reverse_b;
    connection_count = 2;
    select_owner(&raop, &sender_b);
    assert(fcup_reverse_for_sender(&sender_b) == &reverse_b);
    assert(!fcup_reverse_for_sender(&sender_a));
    reverse_b.http_admitted = false;
    assert(!fcup_reverse_for_sender(&sender_b));
    reverse_b.http_admitted = true;

    connections[2] = &replacement;
    connection_count = 3;
    fcup_retire_sender_channels(&replacement);
    replacement.reverse_ready = true;
    assert(!reverse_b.reverse_ready && reverse_a.reverse_ready);
    assert(reverse_b.removal_scheduled);
    assert(!reverse_a.removal_scheduled && !replacement.removal_scheduled);
    assert(fcup_reverse_for_sender(&sender_b) == &replacement);
    select_owner(&raop, &sender_a);
    assert(fcup_reverse_for_sender(&sender_a) == &reverse_a);

    sender_b.remote = peer_a;
    replacement.remote = peer_a;
    select_owner(&raop, &sender_b);
    assert(fcup_reverse_for_sender(&sender_b) == &replacement);
    assert(!fcup_reverse_for_sender(&sender_a));
    unsigned char mapped[16] = {0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 255, 255, 192, 0, 2, 1};
    assert(fcup_peer_valid(peer_a, 4) && fcup_peer_valid(mapped, 16));
    assert(!fcup_peer_valid(NULL, 4) && !fcup_peer_valid(peer_a, 0));
    assert(fcup_peer_equal(peer_a, 4, 0, mapped, 16, 0));
    unsigned char peer6[16] = {0x20, 1, 0x0d, 0xb8, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1};
    assert(fcup_peer_equal(peer6, 16, 2, peer6, 16, 2));
    assert(!fcup_peer_equal(peer6, 16, 2, peer6, 16, 3));
    return 0;
}
""",
        )
        dispatch = source[source.index("int fcup_request(") :]
        self.assertIn("fcup_reverse_for_sender(conn)", dispatch)
        self.assertNotIn("httpd_get_connection_socket_by_type", dispatch)

    def test_httpd_retirement_defers_only_the_matched_connection(self) -> None:
        source = (self.source / "lib/httpd.c").read_text()
        helper = _between(
            source,
            "void\nhttpd_schedule_connection_removal(",
            "static THREAD_RETVAL\nhttpd_thread(",
        )
        self.run_code(
            _C_HEADERS
            + r"""
typedef struct {
    int connected;
    void *user_data;
    int pending_remove;
} http_connection_t;
typedef struct {
    int max_connections;
    int open_connections;
    http_connection_t *connections;
} httpd_t;
"""
            + helper
            + r"""
int main(void) {
    int predecessor = 1, current = 2, other_sender = 3;
    http_connection_t connections[3] = {
        {.connected = 1, .user_data = &predecessor},
        {.connected = 1, .user_data = &current},
        {.connected = 1, .user_data = &other_sender},
    };
    httpd_t httpd = {.max_connections = 3, .open_connections = 3, .connections = connections};
    httpd_schedule_connection_removal(&httpd, &predecessor);
    assert(connections[0].pending_remove == 1 && connections[0].connected == 1);
    assert(!connections[1].pending_remove && !connections[2].pending_remove);
    assert(httpd.open_connections == 3);
    return 0;
}
""",
        )

    def test_fcup_pending_request_tracks_accepted_play_generation(self) -> None:
        source = (self.source / "lib/raop.c").read_text()
        state = _between(
            source,
            "/* One pending reverse request belongs to one accepted playback generation. */",
            "struct raop_s {",
        )
        helpers = _between(
            self.headers,
            "static void\nhttp_video_fcup_clear(",
            "static bool\nhttp_video_fcup_send(",
        )
        self.run_code(
            _C_HEADERS
            + "#include <limits.h>\n"
            + state
            + helpers
            + r"""
int main(void) {
    const char *master = "https://media.example/master.m3u8";
    const char *media = "https://media.example/video.m3u8";
    airplay_fcup_state_t state = {0};
    http_video_fcup_advance(&state);
    int first = http_video_fcup_expect(&state, 1, master);
    assert(first > 0);
    assert(http_video_fcup_take(&state, 1, (uint64_t) first, master, "mlhls://fixture"));
    assert(!state.pending_url);
    assert(!http_video_fcup_take(&state, 1, (uint64_t) first, master, "mlhls://fixture"));
    int second = http_video_fcup_expect(&state, 1, media);
    assert(second > first);
    assert(http_video_fcup_take(&state, 1, (uint64_t) second, media, "mlhls://fixture"));

    http_video_fcup_advance(&state);
    int cached_play = http_video_fcup_expect(&state, 1, master);
    assert(cached_play > second && state.generation == 2);
    http_video_fcup_advance(&state);
    assert(!state.pending_url && state.generation == 3);
    assert(!http_video_fcup_take(&state, 1, (uint64_t) cached_play, master, NULL));

    http_video_fcup_advance(&state);
    int next_play = http_video_fcup_expect(&state, 3, master);
    assert(next_play > cached_play);
    assert(!http_video_fcup_take(&state, 1, (uint64_t) next_play, master, "mlhls://fixture"));
    assert(http_video_fcup_take(&state, 3, (uint64_t) next_play, master, "mlhls://fixture"));
    http_video_fcup_clear(&state);
    assert(!state.pending_url && !state.pending_request_id);
    state.next_request_id = INT_MAX;
    assert(!http_video_fcup_expect(&state, 3, master));
    assert(!state.pending_url);
    return 0;
}
""",
        )

    def test_fcup_dispatch_consumes_identity_before_playlist_helpers(self) -> None:
        action = _between(
            self.headers,
            "static void\nhttp_handler_action(",
            "static void\nhttp_handler_play(",
        )
        self.assertLess(
            action.index("http_video_fcup_take("),
            action.index("select_master_playlist_language("),
        )
        self.assertIn("fcup_response_url, get_uri_prefix(airplay_video)", action)
        self.assertNotIn("get_next_FCUP_RequestID(", self.headers)
        owner = _between(
            self.headers,
            "http_video_session_set(",
            "static bool\nhttp_video_session_current(",
        )
        self.assertIn("http_video_fcup_advance(&raop->airplay_fcup);", owner)
        source = (self.source / "lib/raop.c").read_text()
        cleanup = _between(
            source,
            "void raop_destroy_airplay_video(",
            "void raop_handle_eos(",
        )
        self.assertIn("http_video_fcup_clear(&raop->airplay_fcup);", cleanup)

    def test_admission_precedes_dispatch_and_pairing_records_success(self) -> None:
        source = (self.source / "lib/raop.c").read_text()
        dispatcher = _between(source, "conn_request(void", "static void\nconn_destroy(")
        self.assertLess(
            dispatcher.index("http_video_request_admitted"),
            dispatcher.index("if (conn->connection_type == CONNECTION_TYPE_UNKNOWN)"),
        )
        self.assertNotIn("raop_rtp_mirror_stop(", dispatcher)
        handlers = (self.source / "lib/raop_handlers.h").read_text()
        verification = _between(
            handlers,
            "raop_handler_pairverify(",
            "static void\nraop_handler_fpsetup(",
        )
        self.assertLess(
            verification.index("pairing_session_finish("),
            verification.index("raop_pairing_verify_complete(conn);"),
        )


if __name__ == "__main__":
    unittest.main()
