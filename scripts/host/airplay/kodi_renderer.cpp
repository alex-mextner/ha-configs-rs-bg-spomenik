// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (c) 2026 alex-mextner
// A private, lazy H264-copy/AAC-LC transport. No display/audio sink or log control.
#include "kodi_renderer.h"
#include <algorithm>
#include <atomic>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>
#include <vector>
#include <sys/random.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <gst/gst.h>
#include <gst/app/gstappsrc.h>
#include <gst/app/gstappsink.h>
#include <gst/base/gstaggregator.h>

namespace {
const size_t KODI_MAX_INPUT_BYTES = 2 * 1024 * 1024;
const size_t KODI_MAX_TS_PAYLOAD = 320 * 188;
const size_t KODI_MAX_PARAMETER_SET = 65536;
const unsigned int KODI_MAX_PIPELINE_RECOVERIES = 2;
std::mutex state_lock;
std::mutex transport_lock;
int transport_fd = -1;

struct Output {
    uint64_t session = 0;
    unsigned char audio_ct = 0;
    std::atomic<bool> keyframe {false};
    std::atomic<bool> paused {false};
    std::atomic<bool> failed {false};
    // started and ended are serialized with all socket messages.
    bool started = false;
    bool ended = false;
};

struct Media {
    GstElement *pipeline = nullptr;
    GstElement *video = nullptr;
    GstElement *audio = nullptr;
    GstElement *sink = nullptr;
    GstBus *bus = nullptr;
    std::unique_ptr<Output> output;
    uint64_t origin = 0;
    uint64_t last_video = 0;
    uint64_t last_audio = 0;
    bool first_audio = true;
};

Media media;
bool video_allowed = false;
bool waiting_keyframe = true;
bool paused = false;
unsigned char audio_ct = 0;
unsigned short audio_samples = 0;
unsigned int pipeline_failures = 0;
std::vector<unsigned char> sps, pps;

bool private_socket(const char *path) {
    struct stat info {};
    if (lstat(path, &info) != 0 || !S_ISSOCK(info.st_mode)) return false;
    return info.st_uid == getuid() && (info.st_mode & 0077) == 0;
}

void close_transport() {
    if (transport_fd < 0) return;
    shutdown(transport_fd, SHUT_RDWR);
    close(transport_fd);
    transport_fd = -1;
}

bool transport_available() {
    std::lock_guard<std::mutex> guard(transport_lock);
    return transport_fd >= 0;
}

bool allow_pipeline_recovery() {
    if (++pipeline_failures <= KODI_MAX_PIPELINE_RECOVERIES) return true;
    // This physical sender has exhausted its recovery budget. Closing the
    // private transport lets the supervised receiver restart with backoff.
    std::lock_guard<std::mutex> guard(transport_lock);
    close_transport();
    g_printerr("Kodi media recovery budget exhausted\n");
    return false;
}

bool send_packet(const void *data, size_t length) {
    if (transport_fd < 0) return false;
    if (send(transport_fd, data, length, MSG_NOSIGNAL | MSG_DONTWAIT)
            == static_cast<ssize_t>(length)) return true;
    // Slow or disconnected consumers cannot block callbacks or grow a queue.
    close_transport();
    return false;
}

bool send_event(Output *out, const char *event) {
    char message[256];
    int length;
    if (strcmp(event, "start") == 0) {
        length = snprintf(message, sizeof(message),
            "J{\"event\":\"start\",\"protocol\":1,\"session\":\"%016llx\","
            "\"video_codec\":\"h264\",\"audio_codec\":\"%s\",\"audio_input_ct\":%u}",
            static_cast<unsigned long long>(out->session),
            out->audio_ct ? "aac" : "none", static_cast<unsigned>(out->audio_ct));
    } else {
        length = snprintf(message, sizeof(message),
            "J{\"event\":\"%s\",\"protocol\":1,\"session\":\"%016llx\"}",
            event, static_cast<unsigned long long>(out->session));
    }
    return length > 0 && static_cast<size_t>(length) < sizeof(message)
        && send_packet(message, static_cast<size_t>(length));
}

void end_output(Output *out) {
    if (!out) return;
    std::lock_guard<std::mutex> guard(transport_lock);
    if (out->started && !out->ended) send_event(out, "end");
    out->ended = true;
}

bool valid_ts(const unsigned char *data, size_t size) {
    if (!size || size % 188) return false;
    for (size_t offset = 0; offset < size; offset += 188) {
        if (data[offset] != 0x47 || (data[offset + 1] & 0x80)) return false;
    }
    return true;
}

bool output_ts(Output *out, const unsigned char *data, size_t size) {
    if (!valid_ts(data, size)) return false;
    std::lock_guard<std::mutex> guard(transport_lock);
    if (out->ended || out->failed || out->paused || !out->keyframe) return true;
    if (!out->started) {
        if (!send_event(out, "start")) return false;
        out->started = true;
    }
    std::vector<unsigned char> packet(9 + std::min(size, KODI_MAX_TS_PAYLOAD));
    packet[0] = 'T';
    for (size_t i = 0; i < 8; ++i)
        packet[1 + i] = static_cast<unsigned char>(out->session >> (56 - 8 * i));
    for (size_t offset = 0; offset < size; offset += KODI_MAX_TS_PAYLOAD) {
        const size_t count = std::min(size - offset, KODI_MAX_TS_PAYLOAD);
        memcpy(packet.data() + 9, data + offset, count);
        if (!send_packet(packet.data(), count + 9)) return false;
    }
    return true;
}

GstFlowReturn new_sample(GstAppSink *sink, gpointer opaque) {
    Output *out = static_cast<Output *>(opaque);
    GstSample *sample = gst_app_sink_pull_sample(sink);
    if (!sample) return GST_FLOW_EOS;
    GstBuffer *buffer = gst_sample_get_buffer(sample);
    GstMapInfo map {};
    bool okay = buffer && gst_buffer_map(buffer, &map, GST_MAP_READ);
    if (okay) {
        okay = output_ts(out, map.data, map.size);
        gst_buffer_unmap(buffer, &map);
    }
    gst_sample_unref(sample);
    if (!okay) out->failed = true;
    return okay ? GST_FLOW_OK : GST_FLOW_ERROR;
}

size_t nal_start(const unsigned char *data, size_t size, size_t begin) {
    for (size_t i = begin; i + 3 < size; ++i) {
        if (data[i] || data[i + 1]) continue;
        if (data[i + 2] == 1) return i + 3;
        if (data[i + 2] == 0 && data[i + 3] == 1) return i + 4;
    }
    return size;
}

bool has_idr(const unsigned char *data, size_t size) {
    size_t begin = nal_start(data, size, 0);
    while (begin < size) {
        if ((data[begin] & 0x9f) == 5) return true;
        begin = nal_start(data, size, begin + 1);
    }
    return false;
}

GstPadProbeReturn parsed_video(GstPad *pad, GstPadProbeInfo *info, gpointer opaque) {
    Output *out = static_cast<Output *>(opaque);
    GstBuffer *buffer = GST_PAD_PROBE_INFO_BUFFER(info);
    if (!buffer || GST_BUFFER_FLAG_IS_SET(buffer, GST_BUFFER_FLAG_DELTA_UNIT))
        return GST_PAD_PROBE_OK;
    GstCaps *caps = gst_pad_get_current_caps(pad);
    int width = 0, height = 0;
    if (caps && !gst_caps_is_empty(caps)) {
        const GstStructure *shape = gst_caps_get_structure(caps, 0);
        gst_structure_get_int(shape, "width", &width);
        gst_structure_get_int(shape, "height", &height);
    }
    if (caps) gst_caps_unref(caps);
    GstMapInfo map {};
    bool idr = false;
    if (width > 0 && height > 0 && gst_buffer_map(buffer, &map, GST_MAP_READ)) {
        idr = has_idr(map.data, map.size);
        if (idr) out->keyframe = true;
        gst_buffer_unmap(buffer, &map);
    }
    if (!idr) {
        // h264parse also marks non-IDR I-slices as non-delta. They cannot
        // initialize a fresh decoder, so do not advertise them as TS RAPs.
        buffer = gst_buffer_make_writable(buffer);
        GST_PAD_PROBE_INFO_DATA(info) = buffer;
        if (!buffer) return GST_PAD_PROBE_DROP;
        GST_BUFFER_FLAG_SET(buffer, GST_BUFFER_FLAG_DELTA_UNIT);
    }
    return GST_PAD_PROBE_OK;
}

GstBusSyncReply bus_message(GstBus *, GstMessage *message, gpointer opaque) {
    Output *out = static_cast<Output *>(opaque);
    if (GST_MESSAGE_TYPE(message) == GST_MESSAGE_ERROR) {
        out->failed = true;
        end_output(out);
        g_printerr("Kodi media pipeline rejected received media\n");
    }
    // No bus polling thread, and no accumulating state-change messages.
    if (GST_MESSAGE_TYPE(message) == GST_MESSAGE_EOS) return GST_BUS_PASS;
    gst_message_unref(message);
    return GST_BUS_DROP;
}

void stop_media() {
    if (!media.pipeline) return;
    if (media.video) gst_app_src_end_of_stream(GST_APP_SRC(media.video));
    if (media.audio) gst_app_src_end_of_stream(GST_APP_SRC(media.audio));
    GstMessage *message = gst_bus_timed_pop_filtered(media.bus, 500 * GST_MSECOND,
                                                     GST_MESSAGE_EOS);
    if (message) gst_message_unref(message);
    gst_element_set_state(media.pipeline, GST_STATE_NULL);
    end_output(media.output.get());
    gst_bus_set_sync_handler(media.bus, nullptr, nullptr, nullptr);
    if (media.video) gst_object_unref(media.video);
    if (media.audio) gst_object_unref(media.audio);
    if (media.sink) gst_object_unref(media.sink);
    gst_object_unref(media.bus);
    gst_object_unref(media.pipeline);
    media = Media();
    waiting_keyframe = true;
}

bool recover_failed_pipeline() {
    if (!media.output || !media.output->failed) return true;
    stop_media();
    return allow_pipeline_recovery();
}

void set_caps(GstElement *source, const char *description) {
    GstCaps *caps = gst_caps_from_string(description);
    gst_app_src_set_caps(GST_APP_SRC(source), caps);
    gst_caps_unref(caps);
}

void set_audio_caps(bool adts) {
    if (!media.audio) return;
    if (audio_ct == 8) {
        set_caps(media.audio, "audio/mpeg,mpegversion=(int)4,channels=(int)2,"
            "rate=(int)44100,stream-format=raw,codec_data=(buffer)f8e85000");
    } else if (adts) {
        set_caps(media.audio, "audio/mpeg,mpegversion=(int)4,channels=(int)2,"
            "rate=(int)44100,stream-format=adts");
    } else {
        set_caps(media.audio, "audio/mpeg,mpegversion=(int)4,channels=(int)2,"
            "rate=(int)44100,stream-format=raw,codec_data=(buffer)1210");
    }
}

bool create_pipeline(uint64_t timestamp) {
    GError *error = nullptr;
    if (!gst_init_check(nullptr, nullptr, &error)) {
        if (error) g_error_free(error);
        return false;
    }
    std::unique_ptr<Output> out(new Output());
    if (getrandom(&out->session, sizeof(out->session), 0) != sizeof(out->session))
        return false;
    out->audio_ct = audio_ct;
    std::string launch =
        "appsrc name=video_src format=time is-live=true block=false max-bytes=2097152 "
        "! h264parse name=parser config-interval=-1 "
        "! video/x-h264,stream-format=byte-stream,alignment=au ! mux. ";
    // Prepare the bounded audio branch only after actual video. A late format
    // can then use the same video pipeline instead of losing its only IDR.
    launch +=
        "appsrc name=audio_src format=time is-live=true block=false max-bytes=1048576 "
        "! aacparse ! avdec_aac ! audioconvert ! audioresample "
        "! audio/x-raw,format=F32LE,rate=44100,channels=2,layout=interleaved "
        "! avenc_aac bitrate=128000 ! aacparse "
        "! audio/mpeg,mpegversion=4,stream-format=adts ! mux. ";
    launch += "mpegtsmux name=mux alignment=7 pat-interval=9000 pmt-interval=9000 "
              "! appsink name=output emit-signals=true sync=false max-buffers=8";
    GstElement *pipeline = gst_parse_launch(launch.c_str(), &error);
    if (error || !pipeline) {
        if (error) {
            g_printerr("Kodi mux creation failed: %s\n", error->message);
            g_error_free(error);
        }
        if (pipeline) gst_object_unref(pipeline);
        return false;
    }
    media.pipeline = pipeline;
    media.output = std::move(out);
    media.origin = timestamp;
    media.video = gst_bin_get_by_name(GST_BIN(pipeline), "video_src");
    media.audio = gst_bin_get_by_name(GST_BIN(pipeline), "audio_src");
    media.sink = gst_bin_get_by_name(GST_BIN(pipeline), "output");
    media.bus = gst_element_get_bus(pipeline);
    GstElement *mux = gst_bin_get_by_name(GST_BIN(pipeline), "mux");
    gst_aggregator_set_ignore_inactive_pads(GST_AGGREGATOR(mux), TRUE);
    gst_object_unref(mux);
    set_caps(media.video, "video/x-h264,stream-format=byte-stream,alignment=au");
    set_audio_caps(true);
    GstElement *parser = gst_bin_get_by_name(GST_BIN(pipeline), "parser");
    GstPad *pad = gst_element_get_static_pad(parser, "src");
    gst_pad_add_probe(pad, GST_PAD_PROBE_TYPE_BUFFER, parsed_video,
                     media.output.get(), nullptr);
    gst_object_unref(pad);
    gst_object_unref(parser);
    g_signal_connect(media.sink, "new-sample", G_CALLBACK(new_sample), media.output.get());
    gst_bus_set_sync_handler(media.bus, bus_message, media.output.get(), nullptr);
    if (gst_element_set_state(pipeline, GST_STATE_PLAYING) == GST_STATE_CHANGE_FAILURE) {
        stop_media();
        return false;
    }
    return true;
}

bool push(GstElement *source, const unsigned char *data, size_t length,
          uint64_t timestamp, uint64_t duration) {
    if (!source || timestamp < media.origin || media.output->failed) return false;
    guint64 queued = 0;
    g_object_get(source, "current-level-bytes", &queued, nullptr);
    if (queued + length > KODI_MAX_INPUT_BYTES) {
        media.output->failed = true;
        end_output(media.output.get());
        return false;
    }
    GstBuffer *buffer = gst_buffer_new_allocate(nullptr, length, nullptr);
    if (!buffer) return false;
    gst_buffer_fill(buffer, 0, data, length);
    GST_BUFFER_PTS(buffer) = timestamp - media.origin;
    GST_BUFFER_DTS(buffer) = timestamp - media.origin;
    if (duration) GST_BUFFER_DURATION(buffer) = duration;
    return gst_app_src_push_buffer(GST_APP_SRC(source), buffer) == GST_FLOW_OK;
}

void save_parameter_set(std::vector<unsigned char> &target,
                        const unsigned char *data, size_t length) {
    if (length < 2 || length > KODI_MAX_PARAMETER_SET) return;
    target.assign({0, 0, 0, 1});
    target.insert(target.end(), data, data + length);
}

bool inspect_video(const unsigned char *data, size_t length) {
    bool idr = false;
    size_t begin = nal_start(data, length, 0);
    while (begin < length) {
        size_t next = nal_start(data, length, begin + 1);
        size_t end = next;
        if (next < length) {
            end = next - 3;
            if (end > begin && data[end - 1] == 0) --end;
        }
        const unsigned char type = data[begin] & 0x9f;
        if (type == 7) save_parameter_set(sps, data + begin, end - begin);
        if (type == 8) save_parameter_set(pps, data + begin, end - begin);
        if (type == 5 && end > begin + 1) idr = true;
        begin = next;
    }
    return idr;
}

bool input_valid(const unsigned char *data, int length) {
    return data && length > 0 && static_cast<size_t>(length) <= KODI_MAX_INPUT_BYTES;
}

void change_pause(bool value) {
    paused = value;
    if (!media.output) return;
    media.output->paused = value;
    std::lock_guard<std::mutex> guard(transport_lock);
    if (media.output->started && !media.output->ended)
        send_event(media.output.get(), value ? "pause" : "resume");
}
}

int kodi_renderer_init(const char *socket_path) {
    std::lock_guard<std::mutex> state_guard(state_lock);
    stop_media();
    std::lock_guard<std::mutex> guard(transport_lock);
    close_transport();
    sockaddr_un address {};
    address.sun_family = AF_UNIX;
    if (!socket_path || strlen(socket_path) >= sizeof(address.sun_path)) return -1;
    if (!private_socket(socket_path)) return -1;
    memcpy(address.sun_path, socket_path, strlen(socket_path) + 1);
    const int fd = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd < 0) return -1;
    if (connect(fd, reinterpret_cast<sockaddr *>(&address), sizeof(address)) != 0) {
        close(fd);
        return -1;
    }
    ucred peer {};
    socklen_t peer_size = sizeof(peer);
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &peer_size) != 0
            || peer.uid != getuid()) {
        close(fd);
        return -1;
    }
    transport_fd = fd;
    pipeline_failures = 0;
    const char hello[] = "J{\"event\":\"idle\",\"protocol\":1}";
    return send_packet(hello, sizeof(hello) - 1) ? 0 : -1;
}

void kodi_renderer_audio_format(unsigned char compression, unsigned short samples) {
    std::lock_guard<std::mutex> guard(state_lock);
    const unsigned char supported = compression == 4 || compression == 8 ? compression : 0;
    // Initial audio SETUP may follow video. Only replacing an existing format
    // needs a new decoder/session; unknown -> supported keeps the video GOP.
    if (audio_ct && supported != audio_ct) stop_media();
    audio_ct = supported;
    audio_samples = samples ? samples : (audio_ct == 8 ? 480 : 1024);
}

int kodi_renderer_video_codec(bool h264) {
    std::lock_guard<std::mutex> guard(state_lock);
    if (h264 && video_allowed) return 0;
    stop_media();
    video_allowed = h264;
    waiting_keyframe = true;
    paused = false;
    sps.clear();
    pps.clear();
    return h264 ? 0 : -1;
}

void kodi_renderer_video(const unsigned char *data, int length, uint64_t timestamp) {
    if (!input_valid(data, length)) return;
    std::lock_guard<std::mutex> guard(state_lock);
    if (!video_allowed || paused) return;
    // Teardown belongs on the upstream callback thread, never the streaming
    // bus callback. Retain negotiated parameters and recover at the next IDR.
    if (!recover_failed_pipeline() || !transport_available()) return;
    const bool idr = inspect_video(data, static_cast<size_t>(length));
    if (sps.empty() || pps.empty() || (waiting_keyframe && !idr)) return;
    if (!timestamp) return;
    if (!media.pipeline && !create_pipeline(timestamp)) {
        allow_pipeline_recovery();
        return;
    }
    if (timestamp < media.last_video || media.output->failed) return;
    waiting_keyframe = false;
    media.last_video = timestamp;
    if (idr) {
        std::vector<unsigned char> framed(sps);
        framed.insert(framed.end(), pps.begin(), pps.end());
        framed.insert(framed.end(), data, data + length);
        push(media.video, framed.data(), framed.size(), timestamp, 0);
    } else {
        push(media.video, data, static_cast<size_t>(length), timestamp, 0);
    }
}

void kodi_renderer_audio(const unsigned char *data, int length, uint64_t timestamp,
                         unsigned char compression) {
    if (!input_valid(data, length)) return;
    std::lock_guard<std::mutex> guard(state_lock);
    if (!media.audio || paused || waiting_keyframe || compression != audio_ct) return;
    if (timestamp < media.origin || timestamp < media.last_audio) return;
    if (media.first_audio) {
        set_audio_caps(length > 1 && data[0] == 0xff && (data[1] & 0xf6) == 0xf0);
        media.first_audio = false;
    }
    media.last_audio = timestamp;
    push(media.audio, data, static_cast<size_t>(length), timestamp,
         static_cast<uint64_t>(audio_samples) * GST_SECOND / 44100);
}

void kodi_renderer_pause() {
    std::lock_guard<std::mutex> guard(state_lock);
    change_pause(true);
}

void kodi_renderer_resume() {
    std::lock_guard<std::mutex> guard(state_lock);
    waiting_keyframe = true;
    change_pause(false);
}

void kodi_renderer_flush() {
    std::lock_guard<std::mutex> guard(state_lock);
    // A flush is not an ownership release. Resume only from the next IDR.
    waiting_keyframe = true;
}

void kodi_renderer_end() {
    std::lock_guard<std::mutex> guard(state_lock);
    stop_media();
    video_allowed = false;
    pipeline_failures = 0;
    audio_ct = 0;
    paused = false;
    sps.clear();
    pps.clear();
}

void kodi_renderer_destroy() {
    kodi_renderer_end();
    std::lock_guard<std::mutex> guard(transport_lock);
    close_transport();
}

#ifdef HA_KODI_FIXTURE
// The test target posts a genuine bus error; this entry is absent from UxPlay.
void kodi_renderer_fixture_pipeline_error() {
    std::lock_guard<std::mutex> guard(state_lock);
    if (!media.pipeline) return;
    GError *error = g_error_new_literal(GST_STREAM_ERROR, GST_STREAM_ERROR_FAILED,
                                      "Bounded codec fixture pipeline failure");
    gst_element_post_message(media.pipeline,
        gst_message_new_error(GST_OBJECT(media.pipeline), error, "fixture"));
    g_error_free(error);
}
#endif
