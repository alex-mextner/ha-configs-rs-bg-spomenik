# UxPlay into Kodi: source contract and next implementation

Status: pinned upstream build scaffold only. No listener, service, package or runtime
integration is installed by this change. The current unrelated Kodi playback must
remain untouched. No AirPlay playback or idle-resource claim has been verified.

## Chosen base and target

Use [UxPlay v1.73.7](https://github.com/FDH2/UxPlay/releases/tag/v1.73.7),
commit `df67c212a433cf6dda3676dd40c097900d24e645`. Upstream labels the
current 1.74 branch Experimental. The source archive and inspected-file digests
are pinned in `scripts/ci/uxplay-kodi-source.json`.

The target inventory on 2026-11-15 is Odroid N2, aarch64, Debian 13 / Armbian
trixie, Kodi 21.2. GStreamer, UxPlay, avahi-daemon and libavahi-compat-libdnssd1
are absent. OpenSSL 3.5, libplist 2.6, GLib 2.84 and FFmpeg 7.1 libraries are
present. Ethernet is available; Wi-Fi Direct is not. Kodi owns the projector;
the existing Chromecast is paired with the television.

## Actual upstream callbacks

These are functions in the pinned
[uxplay.cpp](https://github.com/FDH2/UxPlay/blob/df67c212a433cf6dda3676dd40c097900d24e645/uxplay.cpp),
not messages to infer from general stdout.

| Callback | Observed meaning | Integration rule |
|---|---|---|
| `conn_init` / `report_client_request` | Transport connection / admission | Never wake the projector. |
| `audio_get_format` / `audio_process` | Audio negotiation / timestamped audio | Never wake for audio alone. |
| `video_process` | Timestamped received mirror video | Candidate start only after accepted codec configuration and an independently recognized decodable keyframe. |
| `video_pause` / `video_resume` / `video_flush` | Video lifecycle operations | Handle within the current session; a flush alone is not proof of ownership release. |
| `conn_reset` / final `conn_destroy` | Reset / final transport close | Cancel only this AirPlay session and its children. |
| `on_video_play`, rate/scrub/stop and playback-info callbacks | Separate HLS renderer | Keep HLS disabled in the first integration; require separate lifecycle and control proof. |

A small reviewed upstream patch is needed for typed lifecycle events, lazy media
initialization and session identity. Emit through a private Unix socket, with
peer credentials and bounded messages; do not parse logs as control.
Normal AirPlay authentication/pairing remains upstream-owned.

## Media transport contract to prove

The pinned
[video renderer](https://github.com/FDH2/UxPlay/blob/df67c212a433cf6dda3676dd40c097900d24e645/renderers/video_renderer.c)
uses `-vrtp` to bypass video decode and send H264/H265 through the corresponding
RTP payloader. The
[audio renderer](https://github.com/FDH2/UxPlay/blob/df67c212a433cf6dda3676dd40c097900d24e645/renderers/audio_renderer.c)
uses `-artp` to decode audio to S16BE, 44100 Hz, stereo L16 RTP. Audio and video
pipelines have separate base times; two UDP ports alone do not prove synchronization.

The first implementation should advertise only the codec it actually validates,
starting with H264. Use loopback RTP and RTCP with a shared clock mapping and
CNAME, explicit payload types and clock rates, and a single
[`rtpbin`](https://gstreamer.freedesktop.org/documentation/rtpmanager/rtpbin.html)
receiver. Session metadata must carry the exact caps/SDP, ports and session ID.
Prove sender-report timing against actual generated synchronized media before
claiming A/V support. A single on-demand bridge should copy H264, encode the
decoded audio to AAC-LC, and serve one bounded loopback HTTP MPEG-TS stream to
Kodi. [`mpegtsmux`](https://gstreamer.freedesktop.org/documentation/mpegtsmux/mpegtsmux.html)
supports these elementary streams. No video decoder, display sink or ALSA/Pulse
output belongs in the receiver/bridge.

The startup path currently creates GStreamer pipelines. The callback patch must
defer media pipelines until actual media and leave only discovery/control idle.
Share one Avahi provider with Kodi discovery. Measure idle CPU/RSS and open
devices; do not infer negligible cost from headless operation.

## Power and media ownership boundary

The installed `/kodi/fireplace` endpoint is fireplace-specific. It is not a
generic AirPlay lease API and must not receive an AirPlay source or reuse a
fireplace request ID. The controller owner must provide a distinct media-owner
interface or an explicitly separate AirPlay adapter using the existing
`script.source_to_pc` and `power_intent_revision` readiness contract.

Only accepted actual video may request a fresh session. Discovery, pairing,
handshake and audio-only traffic must make zero power or Player.Open calls.
Superseding human media or power intent cancels AirPlay ownership. Stop, timeout
and disconnect may affect only the exact owned media/session; they must not
restore a revoked lease, stop unrelated playback, or change global volume/mute.
The readiness snapshot and paired projector relationship remain authoritative.

## Bounded native build and next proof

The workflow uses a genuine `ubuntu-24.04-arm` runner with a Debian trixie
container, two CPUs, four GiB RAM and a 20-minute job deadline. It verifies the
archive before extracting, compiles with X11 disabled and two jobs, and records
the ELF architecture, dependency versions, source and binary hashes. It does
not launch the receiver. The container tag is deliberately recorded as unpinned;
a later deployable build must bind the resolved image and dependency versions.

This scaffold has no tests that merely mirror source text. Next: implement the
small callback/lazy-init patch and typed session contract, then run real native
fixtures for RTP/RTCP synchronization, keyframe readiness, cancellation,
reconnection and the no-wake cases. HLS remains unimplemented. Only after normal
three-role review, native build/fixture evidence and a valid playback window may
a disabled target artifact be considered for runtime acceptance.
