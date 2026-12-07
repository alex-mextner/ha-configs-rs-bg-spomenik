# UxPlay into Kodi: native callback and delivery contract

The native H.264/AAC transport is implemented. Hosted ARM64 CI exercises the
actual upstream receiver entrypoint and callbacks; no target installation,
projector activation or real-phone acceptance is implied by these fixtures.
The native source is ready to combine with the separately owned HTTP relay and
media-owner adapter. Their combined artifact and review remain deployment gates.

## Source and build

The pinned base is [UxPlay v1.73.7](https://github.com/FDH2/UxPlay/releases/tag/v1.73.7),
commit `df67c212a433cf6dda3676dd40c097900d24e645`. The archive, inspected files,
Debian trixie container digest and CI-only AAC-ELD fixture encoder are pinned in
`scripts/ci/uxplay-kodi-source.json`.

The target is an Odroid N2 running ARM64 Debian 13 / Armbian trixie. The
built artifact includes an actual package and shared-library closure. Check
that closure against the installed target packages and loader before activation;
a successful CI build does not establish target readiness.

The native workflow uses a genuine `ubuntu-24.04-arm` runner, a digest-pinned
Debian container, two CPUs, four GiB memory, two build jobs and a 20-minute job
deadline. It verifies archives before extraction and applies the upstream patch
with `--fuzz=0`. The artifact retains the exact original source archives and
license notices, the applied patch and the original renderer implementation.
The FDK AAC library encodes original test tones in CI only; it is not linked
into the runtime receiver or included in its runtime package closure.

## Callback boundary

The patch calls these functions from the pinned
[uxplay.cpp](https://github.com/FDH2/UxPlay/blob/df67c212a433cf6dda3676dd40c097900d24e645/uxplay.cpp).
It does not interpret ordinary logs as control messages.

| Upstream callback | Native behavior |
|---|---|
| Connection, pairing and audio negotiation | No pipeline, power request or media session. |
| `audio_process` without video | No GStreamer initialization or output session. |
| `video_set_codec` | Accept H.264; reject H.265 in this mode. |
| `video_process` | Require SPS/PPS and IDR, then require parser-confirmed dimensions and a keyframe before emitting media. |
| `video_pause` / `video_resume` | Keep the same session; pause output and resume from a new IDR. |
| `video_flush` | Keep the same ownership; wait for a new IDR. |
| `conn_reset` / final `conn_destroy` | End the current mirror; preserve an active URI handover. |

`-kodi <private-socket>` disables the display/audio renderer paths and cover art,
and enables the private app-video/HLS path. Upstream remains responsible for
AirPlay connection and pairing behavior.
The mode postpones GStreamer initialization until actual accepted video. It has
no periodic playback worker while idle. Idle CPU/RSS on the target has not yet
been measured.

## One clock and one media pipeline

The upstream audio and video callbacks both expose `ntp_time_remote` in
nanoseconds. The renderer uses this shared source timeline directly and
subtracts the first accepted video timestamp. Audio before this origin and
backward timestamps are dropped. It does not create separate RTP clocks.

The on-demand pipeline copies H.264 through
[`h264parse`](https://gstreamer.freedesktop.org/documentation/videoparsersbad/h264parse.html),
decodes supported AAC input with `avdec_aac`, and encodes stereo 44.1 kHz
AAC-LC with `avenc_aac`. Input CT4 supports ADTS or the negotiated raw AAC-LC
configuration; CT8 uses the actual AirPlay AAC-ELD configuration `f8e85000`
and 480-sample frames. The fixture proves this ELD input really decodes before
claiming output AAC-LC support.

[`mpegtsmux`](https://gstreamer.freedesktop.org/documentation/mpegtsmux/mpegtsmux.html)
produces one MPEG-TS timeline. `h264parse config-interval=-1` repeats SPS/PPS at
IDR frames, and PAT/PMT repeat every 9,000 ticks of the muxer's 90 kHz clock.
The output pad marks only actual IDR access units as random-access points;
non-IDR I-frames remain in the stream but cannot replace a decoder join point.
This lets a bounded relay retain or join useful media without needing the
receiver's first packet forever. There is no video decoder, display sink,
ALSA/Pulse output or global volume control in this pipeline.

Mirror output uses the mux's all-available-packets alignment. The final TS
packets of sparse input are delivered without waiting for later media or EOS
to complete a seven-packet UDP group on this private IPC/HTTP path.

Input buffers are limited to two MiB, cached parameter sets to 64 KiB each,
and appsrc queue admission is bounded. Each current TS sample, including all
its datagrams, has one two-second delivery deadline. A temporarily unwritable
private socket is polled in intervals of at most 100 milliseconds without
dropping TS or adding another output queue. Disconnects and expired deadlines
close the transport. The owning supervisor then controls receiver restart;
an ordinary session end does not require a restart. Cancelling an output
interrupts its data wait within one poll interval; the final END control
message can separately use its own bounded two-second delivery window.

Repeated H.264 negotiation preserves the live video state. The bounded audio branch is prepared only after accepted video, with the standard mux clock timeout retained; an initial AAC-LC or AAC-ELD format arriving later therefore keeps the same video session and source clock. Replacing an already known audio format may still require a new session. Video-only and audio-only behavior are tested separately.

A native pipeline ERROR ends its output once. The next upstream video callback tears down the failed pipeline outside the streaming thread, retains negotiated parameter sets and waits for the next real IDR before creating a new session. Recovery permits at most two replacement pipelines per physical connection. A third failure closes the private transport and leaves restart/backoff to the supervisor; no later IDR creates a pipeline on that closed transport. The counter resets only at connection end or a new authenticated transport initialization. Recovery does not pretend that a previously failed output continued uninterrupted. The CI-only failure entry posts an actual GStreamer bus ERROR and is absent from the production receiver target.


## App video and HLS

Kodi mode enables upstream HLS control requests and routes on_video_play,
on_video_scrub, on_video_rate, on_video_stop, playlist removal, and
playback-info directly into the private renderer. Direct HTTP(S) MP4 and HLS
locations work without clientProcName. An HTTP(S) URL ending in
/master.m3u8 remains a normal network source; the special upstream FCUP
playlist proxy is used only for the sender-mediated playlist form.

HTTP playback and control apply the receiver's configured password, PIN and
client-admission rules before fetching video or replacing the media owner.
An unrestricted receiver keeps its existing setup behavior. Password challenges
and successful pairing verification belong to the connection that completed
them; another session identifier or shared source address does not inherit them.
Discovery alone does not stop an existing mirror. Optional playlist-language
metadata and control parameters are bounded and validated before callbacks.

The HTTP handler changes are scoped backports from upstream
[6f925041](https://github.com/FDH2/UxPlay/commit/6f9250414ee33a4e008b6a7638ac448ace0395c9),
[2ece5790](https://github.com/FDH2/UxPlay/commit/2ece5790c0cd834291006f0ceb5b6b0e6a7abbee)
and [f0dd27d1](https://github.com/FDH2/UxPlay/commit/f0dd27d173d0ce662b52bcc9565d2319c30690e8),
adapted to the pinned v1.73.7 API. They retain the binary plist and session-header
protocol, allow an optional process name, handle incomplete cached playlists,
and return an error for missing playlist state instead of asserting.

The lazy URI pipeline uses urisourcebin with parse-streams=true, encoded H.264
and AAC-LC parsers, and the same MPEG-TS/private socket output. It preserves
the source PTS/DTS, including reordered B-frames. It instantiates no URI media
decoder or display/audio sink. Parsed H.265, unsupported audio, audio-only
sources and sources without actual video cannot acquire a media lease.
Network sources must use HTTP or HTTPS; file and other URI schemes do not
reach the media loader. Protected/FairPlay video is outside this path.

Nested HLS fetches use the reviewed adaptive demux2 downloader. Before starting
that path, the child installs a process-local GIO URI policy: local-file spellings,
resource URIs and configured non-HTTP(S) constructors return non-opening files.
The ordinary path API remains available for TLS trust and plugin setup. A default
VFS backend with semantics different from GLib's local VFS fails closed before
source creation. Initialization is idempotent. Legacy adaptive demuxers and
non-HTTP source factories are excluded before activation, including parsebin's
autoplugging. The implementation follows the public
[GIO registration API](https://docs.gtk.org/gio/method.Vfs.register_uri_scheme.html)
and the pinned [adaptive downloader](https://github.com/GStreamer/gstreamer/blob/1.26.2/subprojects/gst-plugins-good/ext/adaptivedemux2/downloadhelper.c).
The isolated guard fixture uses only its own generated file to verify all file
scheme case variants, resource/custom schemes, repeated initialization and
ordinary path reads; it sends no malformed network requests.

The retained startup prefix shares the bounded IPC delivery policy used for
ordinary live mirror output. A briefly descheduled healthy reader can resume
without losing media; a stalled reader cannot hold the sender indefinitely.
Consecutive physical mirror connections receive independent finite
pipeline-recovery budgets.

A URI output starts PAUSED. Its bootstrap retains at most two MiB until PAT,
PMT and an H.264 random-access PES are present and the H.264 parser has
confirmed a real IDR and dimensions. A tables-only or audio-first preroll may
briefly run the paced mux to complete this bounded prefix, then returns to
PAUSED. The relay retains the complete prefix for the first URI subscriber,
including audio preceding the video RAP. Ordinary mirror/reconnect joins
still use a recent decoder entry point.

START carries await_subscriber:true only for URI output. The active URI
worker accepts only this bounded, exact, nonce-scoped reverse datagram:

    J{"protocol":1,"event":"subscribed","session":"<16 lowercase hex>"}

The relay sends it after a real GET has received the initial TS bytes.
HEAD, discovery, pairing and mirror playback send no acknowledgement.
Until that acknowledgement the source clock stays paused, so a short file
cannot finish during projector warmup. The wait expires after 150 seconds, covering the host activation budget
and is immediately cancellable; no URI worker polls while the receiver is
idle. Invalid and stale acknowledgements cannot release a newer session.

Rate zero freezes the pipeline and reported position; rate one resumes only
after subscription. A seek rebuilds the encoded pipeline at the requested
position with a fresh nonce, discarding the old TS timeline. Its initial
zero-position preroll is suppressed. Preroll is sent once even though
appsink returns that buffer again after resuming. Unknown duration is zero,
and not-ready position is -1; only a terminal source reports duration -1
to upstream.

Natural URI EOS emits eof once and retains the relay buffer until its
consumer drains it. Automatic playback-info cleanup does not emit an end that would truncate
the tail. It retains only the terminal nonce so a later explicit stop or new
play can still cancel that draining owner. Explicit stop, receiver shutdown or
a new play emits end even after EOF; duplicate stops remain idempotent. Late mirror
codec negotiation, pause/resume/flush, teardown, audio setup and connection
cleanup cannot cancel an active URI. A genuine new mirror follows explicit
URI stop or terminal URI state.

HTTP video controls belong to the last accepted X-Apple-Session-ID. A new
valid play request replaces that owner; late rate, scrub, stop, playback-info
and playlist-property/action requests from another session return 409 without
calling the renderer. The bounded owner field survives EOF playlist cleanup,
so the current client can still stop a draining output. Explicit stop also
removes pending playlist state before a delayed FCUP reply can restart it.

Native errors report only a controlled stage, GStreamer error domain/code
and factory name. The Kodi callback bypasses upstream's ordinary full-location
log, and stdout is line-buffered so lifecycle timings are visible immediately.

## Private protocol

The receiver connects to a mode-0600 Unix `SOCK_SEQPACKET` socket, checks its
owner and the peer UID, and uses nonblocking sends. The relay also authenticates
the exact child PID. Each new media session uses a `getrandom` 64-bit identifier,
written as 16 lowercase hexadecimal characters in control messages.

| Datagram | Content |
|---|---|
| `J` + JSON | `{"event":"idle","protocol":1}` before any media. |
| `J` + JSON start | `event`, `protocol:1`, `session`, `video_codec:"h264"`, `audio_codec:"aac"` or `"none"`, `audio_input_ct:4`, `8` or `0`, and `await_subscriber` (true only for URI video). |
| `T` + binary | Eight-byte big-endian session identifier followed by 188-byte MPEG-TS packets. |
| `J` + JSON control | `event:"pause"`, `"resume"`, `"end"` or URI-only `"eof"`, `protocol:1` and the exact `session`. |

The START audio fields describe the format known when START was sent. A later supported audio negotiation may add AAC to that same session without changing its identifier.

A `T` payload contains at most 60,160 bytes of media, for a maximum datagram
size of 60,169 bytes. Every transport packet must have the MPEG-TS sync byte and
no transport-error flag. START is emitted immediately before the first validated
TS output, after parser-confirmed video readiness. A header-shaped NAL or audio
packet alone cannot emit START. END is emitted at most once for a started session.

The separately owned relay serves only a nonce-bound loopback URL of the form
`http://127.0.0.1:8798/airplay/<session>.ts`. That URL is an immutable media
identity; it is not a general remote URL admission path.

Kodi delivery opens the same nonce's finite `.m3u` endpoint. Its sole media
entry remains the TS URL above, with Kodi's native `isrealtimestream=true` and
`mimetype=video/mp2t` properties. The host request allowlist and all native-file
ownership checks still accept only that exact TS identity. Playlist GET/HEAD
are bounded metadata reads and do not subscribe, acknowledge readiness, or
wake the projector. Retired nonces return 404 for both endpoints.

The relay retains two streaming-reader slots. After an existing four-second
idle wait, it may write one standard 188-byte null packet (PID 0x1fff) to the
HTTP response. This detects a fully closed reader without treating a legal
request-side TCP half-close as cancellation. Null stuffing is never added to
the retained media buffer and carries no video, audio, PTS, or source EOF.

## Power and ownership

Discovery, pairing, handshake and audio-only traffic make no power or
`Player.Open` requests. An accepted actual video session gets a distinct AirPlay
media lease through the existing power-readiness and human-intent coordinator.
It never reuses a fireplace lease or request ID.

The HTTP adapter persists bounded one-hour session revocations. A delayed START
cannot reacquire a stopped session, including after a process restart. A new
human media or power intent invalidates old activation work. Stop, disconnect
and timeout cleanup must prove the exact URL and lease before touching Kodi;
unrelated playback and global volume/mute remain outside this contract.

## Evidence and artifact completeness

[Native run 46221235192](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/actions/runs/46221235192)
on source `e63c997dd3e70f06f737397ad472b003273c8bc0` passed ten checks:
actual idle receiver, audio-only callbacks, invalid H.264, parameter/delta-only
video, pause/resume/flush, actual H.264 plus AAC-LC, actual H.264 plus AAC-ELD,
and three Debian package-owner parsing regressions. Independent FFmpeg probing
requires decoded video/audio frames, AAC-LC output and initial A/V timestamp
difference below 100 ms. This generated fixture is not a real-phone UI test.

That run exposed incomplete artifact upload from a multiline list of container
paths. The current workflow packages one explicit directory instead and fails
an otherwise successful build if any required native source or proof is absent.
`artifact-manifest.json` records every included file's SHA-256, the exact source
commit, completeness and whether native tests passed. `runtime-closure.json`
records `ldd`, all required GStreamer plugin paths and exact Debian owners and
versions. `native-tests.log` preserves the actual fixture results. The source
archives, receiver, fixture binaries, source manifest, renderer, patch and
receipt are mandatory components of a successful native artifact. The current
distribution also requires `scripts/host/airplay/avahi-end0.conf.patch` and
`avahi-config-check.json`, which binds its compatibility with the Debian conffile.
The actual idle native test requires a graceful zero-status exit after SIGTERM;
forced termination is failure cleanup and cannot satisfy that assertion.

The follow-up controls also cover repeated H.264 negotiation with one IDR, late AAC-LC and AAC-ELD setup, video without audio, and recovery after an actual bus ERROR. Paired immediate and delayed HTTP subscriptions decode the same native mux independently, verifying a recent GOP and aligned audio/video after the late join. Process-boundary controls reject joins after keyframe eviction and invalid program-table CRCs. Further encoded open-GOP controls distinguish non-IDR I-frames from actual join points; five repeated real bus errors verify the finite recovery budget, and the isolated process proves that an exhausted cancellation is rechecked and removed only after a fresh acknowledgement.

Final acceptance requires the combined native-to-relay-to-HTTP fixture, the
media-owner cancellation tests, normal review gates, package closure on the
actual target, and a coordinated real-phone playback window. Protected/DRM video, H.265 and standalone audio playback are outside this
implementation. The URI regression suite uses the actual binary /play endpoint,
H264 B-frames plus AAC, a direct MP4 and HTTP master playlist, longer-than-clip
subscriber delay, complete decoded frame hashes, pause/resume, seek to a fresh
nonce, explicit stop, audio-leading bootstrap, and late mirror teardown. These
new checks are CI gates; the earlier run above is not evidence that they passed.
