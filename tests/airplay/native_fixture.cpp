// SPDX-License-Identifier: GPL-3.0-or-later
// Test-only driver of the actual upstream callbacks, without network clients.
#define main upstream_main
#include "uxplay.cpp"
#undef main
#include <fstream>
#include <vector>

static uint64_t fixture_uint(const unsigned char *bytes, size_t count) {
    uint64_t value = 0;
    for (size_t i = 0; i < count; ++i) value = (value << 8) | bytes[i];
    return value;
}

static void fixture_push(unsigned char kind, uint64_t pts,
                         std::vector<unsigned char> &payload) {
    if (kind == 1) {
        video_decode_struct packet {};
        packet.data = payload.data();
        packet.data_len = static_cast<int>(payload.size());
        packet.nal_count = 1;
        packet.ntp_time_remote = pts;
        packet.ntp_time_local = pts;
        video_process(nullptr, nullptr, &packet);
    } else if (kind == 2) {
        audio_decode_struct packet {};
        packet.data = payload.data();
        packet.data_len = static_cast<int>(payload.size());
        packet.ct = 4;
        packet.ntp_time_remote = pts;
        packet.ntp_time_local = pts;
        audio_process(nullptr, nullptr, &packet);
    } else if (kind == 3) {
        video_pause(nullptr);
    } else if (kind == 4) {
        video_resume(nullptr);
    }
}

int main(int argc, char **argv) {
    if (argc != 4) return 2;
    kodi_socket = argv[1];
    use_audio = false;
    use_video = false;
    if (kodi_renderer_init(argv[1]) != 0) return 3;
    unsigned char compression = 4;
    unsigned short samples_per_frame = 1024;
    bool screen = true, media = false;
    uint64_t format = 0;
    audio_get_format(nullptr, &compression, &samples_per_frame, &screen, &media, &format);
    const bool only_audio = std::string(argv[3]) == "audio";
    if (!only_audio && video_set_codec(nullptr, VIDEO_CODEC_H264) != 0) return 4;
    std::ifstream input(argv[2], std::ios::binary);
    unsigned char header[13];
    while (input.read(reinterpret_cast<char *>(header), sizeof(header))) {
        const size_t length = static_cast<size_t>(fixture_uint(header + 9, 4));
        if (length > 2 * 1024 * 1024) return 5;
        std::vector<unsigned char> payload(length);
        if (!input.read(reinterpret_cast<char *>(payload.data()), length)) return 6;
        if (!(only_audio && header[0] != 2))
            fixture_push(header[0], fixture_uint(header + 1, 8), payload);
        g_usleep(1000);
    }
    g_usleep(500000);
    open_connections = 1;
    conn_destroy(nullptr);
    kodi_renderer_destroy();
    return 0;
}
