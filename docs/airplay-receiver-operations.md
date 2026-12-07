# AirPlay receiver into Kodi

The receiver advertises the projector through the pinned UxPlay implementation. Discovery does not call Home Assistant or start Kodi. Actual H.264 screen mirroring creates the native mux pipeline, with received audio converted to AAC-LC while that session is active. An application AirPlay video request creates an encoded H.264/AAC source pipeline instead: HTTP(S) video or HLS is parsed and remuxed to the same local framed FLV stream. This path does not decode or encode video on the Odroid.

The Python service owns one receiver child and accepts its media only over a private Unix sequenced socket. Linux peer credentials must match that exact child PID and service UID. The socket directory is mode 0700 and the socket is mode 0600. Receiver JSON events use protocol 1 and a random 16-hex session identifier. Media packets carry the same identifier and are capped at 60160 bytes per message. Production uses explicitly typed FLV fragments; the relay reconstructs complete header/tag records before publishing them. Explicit legacy TS sessions retain the 188-byte packet contract.

Only complete AVC codec configuration plus a complete actual IDR permits an authenticated start at the matching local host-action adapter. The endpoint returns promptly with accepted or pending; projector readiness and Kodi delivery happen in its normal media-intent worker. Production's admitted media identity is `http://127.0.0.1:8798/airplay/<session>.flv`; an explicitly declared legacy TS session uses `.ts`. The extensions are not aliases. Kodi opens the matching local `.m3u` metadata endpoint, whose single entry sets `isrealtimestream=true` and the exact container MIME. Playback proof, controls and cleanup still require the underlying media identity. Metadata reads cannot acquire ownership or start media.

The framed stream carries each original H.264 access unit with its own decode and presentation time, at one-millisecond wire precision. During source silence, HTTP inserts bounded `onReceiverClock` AMF data tags every 100 ms between complete records. They contain actual receiver timing, create no video/audio samples, are not retained, and stop at source EOF. They keep the stock Kodi demux loop returning while a sender holds one still picture. Actual rendered pixels, original frame hashes and timestamp regressions remain mandatory CI gates; codec metadata alone is insufficient.

## Playback ownership

AirPlay uses its own media owner. A phone session may not inherit a fireplace lease or reopen a file after a later stop, source change or power command.

Pause and resume carry the same session identifier. A new video or seek creates a new identifier and playable URL; old packets and late cancellation replies cannot affect the replacement. Explicit end or error closes the media buffer immediately. Natural source EOF marks the stream as draining: HTTP serves all retained final video and audio before closing, and host ownership observation then retires the completed session. If a start request is already in flight when cancelled, its session is stopped afterwards; the host bridge keeps a cancellation tombstone so a late start cannot recover ownership.

The relay polls ownership every 3 seconds only after an actual start has been dispatched. Revocation closes that stream and signals the native child only while the same session still owns it. A late failed response for an old session cannot kill a newer session sharing the child. Repeated cancellation signals create at most one reaper for a child. The supervisor restarts discovery without replaying any video. Idle discovery has no decode or transcode pipeline and no ownership polling. Unresolved cancellations retain the bounded recheck described below.

A failed stop never revokes or terminates the receiver again. The relay initially sends at most four attempts for that exact session, with 1, 2 and 4 second delays. Other session actions run between cancellation attempts. Only a valid authenticated response for the same session, with a terminal cancellation status, acknowledges revocation. Accepted or pending responses, transport failures and malformed status values remain uncertain. An acknowledgement proves the adapter fenced admission; it does not prove Kodi physically stopped. Exhausted attempts remain explicitly unconfirmed in memory and diagnostics, without a time-based success assumption. Outside shutdown they are rechecked no more often than once a minute per session, with at least five seconds between such rechecks globally and FIFO rotation between uncertain sessions. Only a fresh matching acknowledgement removes an entry. At 128 unresolved cancellations, a new undispatched session is retired before any host start, bounding memory without discarding unknown outcomes; confirmed rechecks free that capacity without a service restart. Shutdown is bounded and logs any remaining uncertainty.

The default media buffer is 8 MiB, with at most two loopback streaming clients and eight HTTP handlers in total. Each request-line or header socket read has an eight-second inactivity timeout before dispatch; this is not a total deadline for a peer that keeps sending bytes. Requests must use the exact loopback Host header. Health diagnostics contain state, buffer size, whether a join point is retained, and cancellation counts; they never publish a session nonce or stream URL. A client that falls behind the retained continuous stream is disconnected. There is no unbounded queue or media file accumulation.

A new HTTP subscription starts at the newest retained actual H.264 IDR, prefixed by its matching FLV header and codec configuration snapshot. Only one bounded configuration snapshot is retained; later codec changes cannot relabel an older GOP. Explicit legacy TS uses its CRC-checked PAT/PMT index. If no decodable point remains, the subscription waits at most four seconds for a new one and otherwise returns unavailable; it never serves a middle-of-GOP tail. Both streaming slots are reserved before this wait. A sender that provides no new IDR after the only retained IDR was evicted cannot be joined by this bounded copy-only path; compatibility with the actual phone requires separate target acceptance.

For application video, the native source holds its validated first media in preroll while the projector and Kodi become ready. Only a real HTTP GET that receives the initial complete decodable media sends the private matching-session subscription receipt. HEAD and health probes have no playback effect. The first subscriber receives the complete retained mux prefix, including audio before the first H.264 keyframe; later reconnects use the regular GOP join. If that prefix was evicted, the first join fails explicitly. The source then continues with clock-paced output, preserving the start of short clips during projector warm-up. This handshake is explicitly requested by the native application-video session; legacy mirroring receives no feedback packets. A failed receipt cancels the owning session with a safe diagnostic instead of leaving the source paused indefinitely. Native readiness has a bounded 150-second deadline covering the host's 120-second activation window and local readiness.

## Installation closure

Install the reviewed and tested native receiver at `/opt/ha-airplay/uxplay` and the standalone Python entrypoint at `/opt/ha-airplay/ha_airplay_receiver.py`. Keep the entire directory owned by root and unwritable by other users. The entrypoint works with `python3 -I -S` and has no Python package dependencies.

The matching host bridge must provide authenticated POST /kodi/airplay with the shared media-intent and power gate. Its top-level JSON responses include boolean ok, a string status and the exact session_id. Active lifecycle statuses are accepted, pending or playing. Cancelled, failed, stopped or superseded are terminal admission states; a successful stop response with one of these statuses acknowledges a durable cancellation fence, while actual playback cleanup may still be asynchronous. Install this adapter before enabling the receiver: the relay distribution does not add that endpoint to an older host bridge.

The packaged paths and dependency closure target Debian 13 / Armbian. They are not a NixOS service module.

Private configuration belongs at `/home/ultra/.config/ha-airplay/config.json`, owned by ultra with mode 0600. It contains:

- `runtime_directory`: `/run/ha-airplay`
- `receiver`: `/opt/ha-airplay/uxplay`
- `receiver_arguments`: the reviewed native options, as a list of strings; include `-m` followed by the stable interface MAC supplied privately on the target
- `host_url`: `http://172.20.0.1:8787/kodi/airplay`
- `token`: the existing private host-action token
- `http_port`: 8798
- `buffer_bytes`: 8388608
- `name`: `Проектор`

The stable MAC belongs only in the private target configuration, not in public examples or receipts. It keeps the native device identity stable and bypasses automatic interface enumeration, which is restricted by the service sandbox. Do not regenerate it on each restart.

Do not put the token in git, command-line arguments or logs. The systemd unit creates its runtime directory and keeps the GStreamer registry there, so discovery does not require writable program or home directories.

Native runtime dependencies are those recorded by the ARM64 build's ELF and GStreamer plugin receipts. The application-video closure includes encoded URI parsing, HTTP source, HLS/MP4/TS demuxers and TLS support, as well as the mirror audio, framed FLV mux and legacy TS mux plugins. The build checks the URI source's parse-streams capability and records actual plugin hashes, linked libraries and installed package versions. Install the missing runtime packages after checking the target package transaction; GIO TLS modules and the CA trust store are explicit dependencies. Building a binary alone does not make this closure complete.

The URI renderer requires GLib's local VFS backend in its service environment.
It rejects alternate VFS backends before source fetch and logs
`reason=uri_policy_unavailable`; this avoids assuming how another backend opens
nested playlist references. Its process-local scheme restrictions preserve
ordinary path reads for TLS trust and GStreamer setup. The ARM64 fixture checks
these boundaries with a generated local file and also checks valid HTTP/HLS
playback through the same renderer.

## LAN discovery on the current Armbian Odroid

This procedure applies to the current Debian 13 / Armbian deployment, whose
connected physical LAN interface is `end0`. It does not apply to the separate
NixOS configuration or a renamed interface. Recheck the interface and discovery
after a reboot, network rename, Avahi restart or Avahi package upgrade. A package
conffile replacement may remove the local setting; retain it or repeat this
procedure in a new idle window. Do not add an unverified interface to the list.

The live host has Docker bridges and a separate `avahi-reflector` container on
its bridge and LAN networks. Its permitted service filters do not exclude plain
hostname records. LAN clients have actually resolved the receiver hostname to a
Docker bridge address. Restricting the host's Avahi to the physical LAN removes
its bridge-side announcements from that path. The container, its filters and
independent mDNS publishers are not changed by this procedure.

`scripts/host/airplay/avahi-end0.conf.patch` adds only
`allow-interfaces=end0` to `[server]` in `/etc/avahi/avahi-daemon.conf`. It preserves
IPv4, IPv6, rate limits, publishing options and the host's disabled reflector.
The restriction affects all clients of that Avahi daemon, excluding Docker
bridge discovery. It changes no interface addresses, routes, NetworkManager,
Docker networking or Tailscale settings. See the installed
`avahi-daemon.conf(5)` manual for interface-selection semantics.

### Prepare and record the baseline

Require an exclusive idle receiver window, unchanged power/source intent, no
native AirPlay connections and health with idle state, zero buffer and zero
pending/unconfirmed stops. Record `MainPID` and
`ExecMainStartTimestampMonotonic` for `ha-airplay.service`,
`ha-host-actions.service`, `kodi.service` and user `ha-youtube-cast.service`, plus
HA power/source revisions, native child parent/start/executable identity,
registry presence and hash (including absence), and idle CPU/memory. Record
known existing Avahi publishers and resolve their exact instances again after
any daemon restart; do not substitute only their process liveness.

Record this receiver's exact AirPlay and RAOP instance names, SRV hostname,
listener port and observed address origins from two other LAN hosts. With the
current arguments the public name is `Проектор@odroidn2`; the RAOP name also has
its private device-ID prefix. Match that complete identity privately, and omit
the device ID from shared logs. Exclude all other LAN advertisers from this
receiver's acceptance check. Record Docker addresses in the original baseline
as the known fault, not as acceptable forward results.

Verify the shipped patch against `artifact-manifest.json`. Save a dated
root-owned backup of the exact config bytes, hash, owner and mode. Prepare a
copy in a root-owned mode-0700 directory. Dry-run with zero fuzz, then actually
apply to that copy; require the sole active-setting difference to be
`[server].allow-interfaces = end0`. Reject existing active allow/deny lists or an
interface mismatch. If the original hash equals `stock_config_sha256` in the
shipped `avahi-config-check.json`, require the prepared hash to equal its
`prepared_config_sha256`. Otherwise record the local-config difference and the
semantic comparison explicitly. Immediately before install, recheck that the
live input still equals the backed-up hash and the root-owned prepared bytes
still equal the reviewed prepared hash. `avahi-daemon --check` tests daemon
presence, not configuration syntax.

### Apply, register and verify

Recheck the idle/intent guards before each effect. A changed guard before the
first write aborts with zero effects. Install the prepared bytes atomically with
the original owner and mode, recording `config_installed_restart_pending`.
If intent changes before Avahi restarts, restore only the original file bytes
when the current file is still our installed hash and the daemon identity is
still unchanged. Do not restart any service in that case. With intervening
bytes or an uncertain daemon identity, leave an explicit pending record and
reconcile it in a new window rather than overwriting another operator.

Restart `avahi-daemon.service` and require active state and its ready D-Bus API
before signalling any child. Failed daemon startup goes to the technical
rollback below. Record `re_registration_pending` until a new native child and
actual registration have been verified. In the same still-idle window, identify
the supervisor's unique current UxPlay child by parent PID, process start time
and executable, and send SIGTERM only to that exact child, preferably through
a PID file descriptor. Never use a process-name-wide kill or signal the Python
supervisor. The existing supervisor reaps and respawns its native child; it and
the runtime directory/registry stay alive. Require the replacement and fresh
listener within 75 seconds, covering the existing supervisor's 60-second maximum
backoff. Do not escalate signals against an uncertain owner. No automatic
restart coupling is installed that could interrupt future AirPlay sessions.

A new human power/source/AirPlay intent after the daemon restart stops further
effects. Keep `re_registration_pending` with the installed config hash, backup
path and old child identity; do not call the change complete. Resume the
child-only registration step in the next explicit idle window without another
Avahi restart. If the supervisor already replaced the child, verify that fresh
child's registration instead of signalling it again. The new listener port may
differ from the original. Preserve newer intent and never restart Avahi merely
to undo healthy configuration.

For the forward change, every resolution of these exact two receiver instances
from both LAN hosts must use an address on `end0` and the current native
listener. Inspect each returned row; local resolution, visible names or helper
exit status cannot hide a wrong answer. Repeat after at least 120 seconds for
old host-address records and require fresh name/port bindings; elapsed time
alone does not expire every service record. Compare the registry hash or
continued absence, idle CPU/memory, recorded publishers, unrelated service
identities and current intent to the baseline. Only this complete proof marks
the change verified. It is discovery evidence, not physical iPhone acceptance.
No HA, bridge, Kodi, power, volume or player action belongs here.

### Technical rollback

Rollback is allowed only for a technical failure while the same owned idle
window holds and the current config still equals our installed hash. Restore
the exact backed-up bytes atomically, restart Avahi, require active/D-Bus-ready
state and perform the guarded child re-registration above. Verify the original
config hash, fresh child/listener and these exact instances from both LAN hosts.
This check restores the recorded baseline: the known original Docker address
origins are tolerated and are recorded as `baseline_restored`, not as a fixed
LAN result. The forward `end0`-only rule does not apply to rollback. Do not repeat
rollback just because the original address fault returns. An intervening config
edit or new intent stops recovery and leaves the remaining step explicitly
pending for a fresh window; never overwrite newer operator changes.

## Automatic diagnostics

The relay initializes logging before reading its configuration. Each invocation
prints its private `/tmp/ha-airplay-<timestamp>-<unique>/run.log` path at startup
and completion, with timestamps, safe lifecycle stages, exit status and elapsed
time. The runtime log rotates at 512 KiB with two backups. It does not record the
private configuration, tokens, stream URLs or packet payloads. Error records
include the exception class and source frames without raw exception text.

The systemd unit uses `PrivateTmp`; while the service is running, its exact log
can be read through `/proc/<MainPID>/root/tmp/...` by the operator. Journald also
receives the same safe progress. Temporary logs are not permanent storage.

Host-action replies log the operation, validated status and success flag, without private tokens or stream identifiers. Terminal host revocation and private IPC closure have separate fixed reason diagnostics, so a host playback timeout can be distinguished from a native peer disconnect. IPC diagnostics include only a fixed reason and numeric errno, never packet contents. Stream diagnostics distinguish a successful join, missing random access, eviction of the last retained keyframe, failed native subscription receipt, and bytes served before disconnect. These stages separate Kodi admission or joining failures from native source/mux errors.

Native transport diagnostics report a temporary wait, recovery or terminal send failure with fixed packet types, numeric errno, byte count and elapsed time. Media diagnostics identify the static video/audio source role, typed GStreamer flow result, queue admission failure and negotiated dimensions. They do not print GStreamer free-form debug strings or remote media URLs. A generic appsrc stream error alone is insufficient to identify the transport or codec cause.

CI source preparation, dependency recording and packaging also create private
per-run logs automatically. The delivery retains the source, runtime-closure and
packaging logs, native test log and relay process test log. No manual shell
redirection is required from the person running these scripts.

## Complete distribution

`artifact-manifest.json` binds immutable contents to the repository commit and
records the verified native-to-HTTP, application-video lifecycle and relay-process boundaries. A verified
build fails packaging if required files are missing. The distribution includes
the receiver, Python relay, systemd unit, this operations guide, native contract,
actual runtime package closure and verification receipts. It also includes the
Avahi LAN patch at its documented relative path and `avahi-config-check.json`;
applying that patch remains a separate guarded configuration operation.

It also retains both pinned upstream source archives with their included
licenses, the receiver patch and renderer, the precise native and AAC-ELD fixture
sources, source-preparation scripts and build workflows. These files accompany
the GPL-linked fixture binaries so the exact build can be reproduced. The
manifest lists the three installation destinations and modes. The authenticated
host bridge remains an explicit external dependency; it must be reviewed and
installed with the matching media-owner adapter before enabling this service.

## Evidence and limits

`test-airplay-relay.yml` runs the actual isolated Python process against private IPC, loopback HTTP and an authenticated host-action test server. It covers zero wake on discovery or metadata alone; first-media start; malformed/stale packets; cancellation during an in-flight start; pause/resume and old-session end; receiver-only cancellation; bounded memory buffers and release on end. Failure controls exercise unavailable host actions, bounded stop retries, uncertain cancellation, stale negative responses, invalid HTTP status lines, malformed JSON outcomes, nonce-free health, header timeouts, bounded handler allocation and loopback Host validation. Application-video regressions additionally cover matching-session readiness, metadata-only HEAD, no feedback to mirroring peers, observable cancellation when the feedback path fails, seek replacement while old cancellation is in flight, and complete final-media drain at natural EOF.

The ARM64 workflow executes the actual C++ callbacks through the isolated Python relay, authenticated private IPC and its real HTTP stream. Independent FFmpeg probing verifies both H.264/AAC-LC and the AAC-ELD input path, decoded video/audio frames and A/V start alignment. Its audio-only case makes no host-action requests. A silent mirror case keeps the native sender open for twelve seconds and requires a real HTTP decoder to produce its first frame before sender EOF, so finite-file probing cannot hide a live startup failure. Application-video fixtures exercise the encoded URI path, delayed HTTP attachment, pause/resume, seek and natural EOF through the real relay. The same artifact job also runs the isolated relay process-boundary suite; both layers must pass before its receipt is marked verified. Real-phone acceptance on the installed target remains a separate requirement.

The same isolated ARM64 job also runs the deployed Kodi 21 package under Xvfb with software rendering and a fresh dedicated profile. A silent fixture sends exactly one colored IDR and keeps its source open for 25 seconds. Within the existing 20-second proof window, the test requires the real matching `Player.GetItem` and `Player.GetProperties` response and independently captured framebuffer pixels containing all four source colors. No second media player, extra source frame or source EOF can satisfy that proof. Its `kodi-render-proof.json` records observed metadata, source liveness and the rendered frame hash; it remains CI evidence, separate from the actual phone/projector check.

This path supports AirPlay screen mirroring with H.264 video and AAC audio, plus compatible application video delivered as HTTP(S) media or HLS with H.264/AAC. It does not implement Apple TV DRM, protected streaming-service playback, HEVC conversion or arbitrary unsupported codecs. Actual application compatibility depends on the sender's AirPlay request and unprotected source media; physical iPhone/projector acceptance is recorded separately from CI. YouTube phone casting uses the separate YouTube Lounge/DIAL integration.

The framed path also requires `mirror-timestamps-proof.json` and `hls-timestamps-proof.json`. They retain the two original mirror pictures separated by 850 ms and a reordered URI source with signed composition offsets, respectively. Actual decoded picture hashes and actual frame PTS are checked; guessed timestamps and advancing metadata clocks cannot satisfy those gates. `framed_transport_verified`, `mirror_source_timestamps_verified` and `hls_source_timestamps_verified` are set only after the corresponding actual tests and the entire native/relay suite pass.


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
