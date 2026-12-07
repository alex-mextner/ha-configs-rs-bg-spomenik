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

The production `-kodi` path selects framed FLV output. H.264 access units are
copied in AVC framing and AAC uses its actual codec configuration. Each FLV tag
carries an explicit decode timestamp and signed composition offset; timestamp
precision on this wire is one millisecond. No extra picture or audio sample is
created to release a still frame. The legacy MPEG-TS fixture path remains
available for its existing protocol regressions.

Only an actual H.264 IDR access unit can become a decoder join point. The relay
binds its codec configuration snapshot to that complete keyframe. Non-IDR
I-frames remain media but cannot replace a join point. There is no video decoder,
display sink, ALSA/Pulse output or global volume control in the native pipeline.

Input buffers are limited to two MiB, cached parameter sets to 64 KiB each,
and appsrc queue admission is bounded. Each current mux sample, including all
its datagrams, has one two-second delivery deadline. A temporarily unwritable
private socket is polled in intervals of at most 100 milliseconds without
dropping media or adding another output queue. Disconnects and expired deadlines
close the transport. The owning supervisor then controls receiver restart;
an ordinary session end does not require a restart. Cancelling an output
interrupts its data wait within one poll interval; the final END control
message can separately use its own bounded two-second delivery window.

Repeated H.264 negotiation preserves the live video state. The bounded audio branch is prepared only after accepted video; its FLV mux input is attached only when real encoded AAC and configuration are available. An initial AAC-LC or AAC-ELD format arriving later therefore keeps the same video session and source clock. Replacing an already known audio format may still require a new session. Video-only and audio-only behavior are tested separately.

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
and AAC-LC parsers, and the same framed FLV/private socket output. It preserves
the source PTS/DTS, including reordered B-frames, within the one-millisecond
wire precision. It instantiates no URI media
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

A URI output starts PAUSED. Its bootstrap retains at most two MiB until a
complete codec configuration and actual keyframe are available and the H.264
parser has confirmed dimensions. A file header or audio-first preroll alone
cannot dispatch playback or wait for subscription. The paced mux may briefly
run to complete that bounded prefix before returning to PAUSED. The relay
retains the complete prefix for the first URI subscriber, including audio
preceding the video. Ordinary mirror/reconnect joins use the latest retained
keyframe with its corresponding configuration.

START carries await_subscriber:true only for URI output. The active URI
worker accepts only this bounded, exact, nonce-scoped reverse datagram:

    J{"protocol":1,"event":"subscribed","session":"<16 lowercase hex>"}

The relay sends it after a real GET has received the initial complete media bytes.
HEAD, discovery, pairing and mirror playback send no acknowledgement.
Until that acknowledgement the source clock stays paused, so a short file
cannot finish during projector warmup. The wait expires after 150 seconds, covering the host activation budget
and is immediately cancellable; no URI worker polls while the receiver is
idle. Invalid and stale acknowledgements cannot release a newer session.

Rate zero freezes the pipeline and reported position; rate one resumes only
after subscription. A seek rebuilds the encoded pipeline at the requested
position with a fresh nonce, discarding the old media timeline. Its initial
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
| `J` + JSON start | `event`, `protocol:1`, `session`, `video_codec:"h264"`, `audio_codec:"aac"` or `"none"`, `audio_input_ct:4`, `8` or `0`, `container:"flv"` (absent means legacy MPEG-TS), and `await_subscriber` (true only for URI video). |
| `T` + binary | Eight-byte big-endian session identifier followed by legacy 188-byte MPEG-TS packets. |
| `F` + binary | Eight-byte big-endian session identifier followed by bounded fragments of FLV header/tag records. |
| `J` + JSON control | `event:"pause"`, `"resume"`, `"end"` or URI-only `"eof"`, `protocol:1` and the exact `session`. |

The START audio fields describe the format known when START was sent. A later supported audio negotiation may add AAC to that same session without changing its identifier.

A media payload contains at most 60,160 bytes, for a maximum datagram size of
60,169 bytes. The immutable session format must agree with every packet tag.
For legacy TS, each packet has the sync byte and no transport-error flag. For
FLV, the relay reconstructs and bounds complete header/tag records, checks tag
sizes and PreviousTagSize, and only then publishes them. Codec configuration
alone cannot acquire a host lease: complete AVC configuration plus an actual
complete IDR is required. END is emitted at most once for a started session.

The relay serves one nonce-bound loopback media identity:
`http://127.0.0.1:8798/airplay/<session>.flv` for framed output, or the legacy
`.ts` endpoint for an explicit TS session. An extension alias is rejected on
both GET and HEAD. Host admission, observation and cleanup retain that exact
underlying identity; a `.m3u` playlist cannot itself acquire ownership.

Kodi delivery opens the same nonce's finite `.m3u` endpoint. Its single entry
sets `isrealtimestream=true` and the actual format's MIME (`video/x-flv` or
`video/mp2t`). Metadata GET/HEAD never subscribe, acknowledge readiness or wake
the projector. Retired nonces return 404. Stock Kodi still performs an initial
format/stream probe for FLV, so the actual single-frame render test remains a
required gate rather than relying on the item property alone.

With no new framed media, an active HTTP subscription emits one valid AMF
`onReceiverClock` data tag after a 100 ms empty read. Its values are actual
monotonic receiver elapsed time and the last native tag timestamp. These are
transport metadata, not source video/audio. Each is inserted only between
complete FLV records, is not retained in the media buffer, and ends at source
EOF or cancellation. It lets the stock demuxer return data packets while the
sender's picture remains still, so Kodi can process playback control messages.
The single-AU RGB and original-picture timestamp tests must verify that this
mechanism neither fabricates media nor changes presentation times.

Both formats retain the same two streaming-reader slots. Legacy TS emits only
its standard null packet after a four-second empty read. A successful idle
write preserves a legal request-side TCP half-close; a failed write releases
the closed reader. Neither idle mechanism changes retained source bytes,
source EOF, session ownership or the admission deadline.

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


### Private Kodi inputstream for sparse AirPlay media

Framed sessions select `inputstream.ha-airplay` version `21.3.7.1` through the
session M3U. This separate addon derives from the pinned Debian
`kodi-inputstream-ffmpegdirect` `21.3.7+ds-2` source and compatibility patches.
It accepts only `http://127.0.0.1:8798/airplay/<16-lowercase-hex>.flv` with the
FLV MIME type. Ordinary Kodi playback and the stock FFmpegDirect addon are
unchanged. The private addon has no background service, proxy, catchup mode,
or timeshift/disk buffer.

The consumer disables video frame-rate estimation for this interactive stream.
A still screen may contain only one real picture, so additional video samples
cannot be required during startup. Genuine receiver-clock DATA packets remain
readable and return an empty demux packet before media-position accounting.
They neither become selectable tracks nor alter original audio/video PTS.
This addresses both the initial FLV probe and the synchronous player read loop;
it does not fabricate pictures, audio, source timestamps or source EOF.

The hosted ARM64 workflow builds the addon against the same Kodi 21.2 SDK and
system FFmpeg ABI, publishes complete source/build receipts and loader closure,
and requires the exact compiled library to be absent before Player.Open and
mapped in the dedicated Kodi process during the unchanged one-picture,
20-second RGB proof. `kodi_inputstream_verified` is set only after that actual
proof and the full native/relay gates pass. Failed prototypes remain
non-deployable; phone acceptance is recorded separately.

Activation additionally installs the sealed addon directory under
`/home/ultra/.kodi/addons/inputstream.ha-airplay`. The previous four-file helper
is insufficient for this expanded scope. The reviewed rollout must preserve
all other addons and database/settings files, require a fresh OFF/idle state,
and validate the actual addon discovery/enabling contract without starting
Kodi solely for installation. No addon or service is installed by these docs.

Kodi may show its localized first-discovery prompt for a manually installed addon.
The host and real-Kodi fixture share a bounded handler for that exact private-addon
prompt: verify the dialog, localized heading/question and exact addon name, refresh
power and lease authority, then use Back to close it before the normal enable API.
Unrelated dialogs are left untouched. Enablement still requires verified readback
before the exact session can be opened; this is not a general UI-dismissal routine.
