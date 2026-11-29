// SPDX-License-Identifier: GPL-3.0-or-later
// Generate original stereo AAC-ELD test frames; never part of the receiver.
#include <aacenc_lib.h>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <vector>

class Encoder {
    HANDLE_AACENCODER handle = nullptr;
public:
    Encoder() {
        if (aacEncOpen(&handle, 0, 2) != AACENC_OK)
            throw std::runtime_error("Cannot create fixture encoder");
        const struct { AACENC_PARAM name; UINT value; } settings[] = {
            {AACENC_AOT, 39}, {AACENC_SAMPLERATE, 44100},
            {AACENC_CHANNELMODE, MODE_2}, {AACENC_GRANULE_LENGTH, 480},
            {AACENC_BITRATE, 128000}, {AACENC_TRANSMUX, TT_MP4_RAW},
            {AACENC_SBR_MODE, 0}, {AACENC_AFTERBURNER, 1}
        };
        for (const auto &setting : settings) {
            if (aacEncoder_SetParam(handle, setting.name, setting.value) != AACENC_OK)
                throw std::runtime_error("Unsupported fixture encoder configuration");
        }
        if (aacEncEncode(handle, nullptr, nullptr, nullptr, nullptr) != AACENC_OK)
            throw std::runtime_error("Cannot initialize fixture encoder");
        AACENC_InfoStruct info {};
        const unsigned char expected[] = {0xf8, 0xe8, 0x50, 0x00};
        if (aacEncInfo(handle, &info) != AACENC_OK || info.frameLength != 480
                || info.confSize != sizeof(expected)
                || memcmp(info.confBuf, expected, sizeof(expected)))
            throw std::runtime_error("Fixture does not match AirPlay's AAC-ELD config");
    }
    ~Encoder() { if (handle) aacEncClose(&handle); }

    bool frame(int16_t *pcm, int samples) {
        unsigned char bytes[8192];
        void *input = pcm, *output = bytes;
        int input_id = IN_AUDIO_DATA, input_size = samples * sizeof(int16_t), input_unit = 2;
        int output_id = OUT_BITSTREAM_DATA, output_size = sizeof(bytes), output_unit = 1;
        AACENC_BufDesc in {1, &input, &input_id, &input_size, &input_unit};
        AACENC_BufDesc out {1, &output, &output_id, &output_size, &output_unit};
        AACENC_InArgs args {};
        args.numInSamples = samples ? samples : -1;
        AACENC_OutArgs result {};
        const AACENC_ERROR error = aacEncEncode(handle, &in, &out, &args, &result);
        if (error == AACENC_ENCODE_EOF) return false;
        if (error != AACENC_OK || (samples && result.numInSamples != samples))
            throw std::runtime_error("Fixture audio encoding failed");
        if (result.numOutBytes > 0) {
            const uint32_t length = static_cast<uint32_t>(result.numOutBytes);
            const unsigned char header[] = {static_cast<unsigned char>(length >> 24),
                static_cast<unsigned char>(length >> 16), static_cast<unsigned char>(length >> 8),
                static_cast<unsigned char>(length)};
            std::cout.write(reinterpret_cast<const char *>(header), sizeof(header));
            std::cout.write(reinterpret_cast<const char *>(bytes), length);
        }
        return true;
    }
};

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    try {
        Encoder encoder;
        std::ifstream input(argv[1], std::ios::binary);
        if (!input) return 3;
        std::vector<int16_t> pcm(960);
        for (int frame = 0; frame < 1024; ++frame) {
            input.read(reinterpret_cast<char *>(pcm.data()), pcm.size() * sizeof(int16_t));
            const int samples = static_cast<int>(input.gcount() / sizeof(int16_t));
            if (!encoder.frame(pcm.data(), samples)) return 0;
        }
        return 4;
    } catch (const std::exception &error) {
        std::fprintf(stderr, "%s\n", error.what());
        return 5;
    }
}
