# AirPlay receiver into Kodi

The receiver advertises the projector through the pinned UxPlay implementation. Discovery does not call Home Assistant or start Kodi. An actual H.264 screen-mirroring session creates the native mux pipeline. Audio is converted to AAC-LC only while that session is active.

The Python service owns one receiver child and accepts its media only over a private Unix sequenced socket. Linux peer credentials must match that exact child PID and service UID. The socket directory is mode 0700 and the socket is mode 0600. Receiver JSON events use protocol 1 and a random 16-hex session identifier. TS packets carry the same identifier, consist of complete 188-byte packets, and are capped at 60160 bytes per message.

Only the first validated TS packet permits an authenticated start at the existing local host-action endpoint. The endpoint must return promptly with accepted or pending; projector readiness and Kodi delivery happen in its normal media-intent worker. The only playable URL is `http://127.0.0.1:8798/airplay/<session>.ts`.

## Playback ownership

AirPlay uses its own media owner. A phone session may not inherit a fireplace lease or reopen a file after a later stop, source change or power command.

Pause and resume carry the same session identifier. End closes the media buffer immediately. If a start request is already in flight, its session is stopped afterwards; the host bridge keeps a cancellation tombstone so a late start cannot recover ownership. A late end for an old session does not stop a newer one.

The relay polls ownership every 3 seconds only after an actual start has been dispatched. Revocation ends that stream and terminates only the receiver child that sent it. The supervisor restarts discovery without replaying any video. Idle operation has no decode or transcode pipeline and no host-action polling.

The default media buffer is 8 MiB, with at most two loopback streaming clients. A client that falls behind the retained continuous stream is disconnected. There is no unbounded queue or media file accumulation.

## Installation closure

Install the reviewed and tested native receiver at `/opt/ha-airplay/uxplay` and the standalone Python entrypoint at `/opt/ha-airplay/ha_airplay_receiver.py`. Keep the entire directory owned by root and unwritable by other users. The entrypoint works with `python3 -I -S` and has no Python package dependencies.

The matching host bridge must provide authenticated `POST /kodi/airplay` with the shared media-intent and power gate. Its top-level JSON responses include `ok`, `status` and `session_id`; successful lifecycle statuses are accepted, pending or playing, and cancelled/failed/stopped terminate a session.

Private configuration belongs at `/home/ultra/.config/ha-airplay/config.json`, owned by ultra with mode 0600. It contains:

- `runtime_directory`: `/run/ha-airplay`
- `receiver`: `/opt/ha-airplay/uxplay`
- `receiver_arguments`: the reviewed native options, as a list of strings
- `host_url`: `http://172.20.0.1:8787/kodi/airplay`
- `token`: the existing private host-action token
- `http_port`: 8798
- `buffer_bytes`: 8388608
- `name`: `Проектор`

Do not put the token in git, command-line arguments or logs. The systemd unit creates its runtime directory and keeps the GStreamer registry there, so discovery does not require writable program or home directories.

Native runtime dependencies are those recorded by the ARM64 build's ELF and GStreamer plugin receipts. Install those runtime packages after checking the target package transaction. Building a binary alone does not make this closure complete.

## Evidence and limits

`test-airplay-relay.yml` runs the actual isolated Python process against private IPC, loopback HTTP and an authenticated host-action test server. It covers zero wake on discovery or metadata alone; first-TS start; malformed/stale packets; cancellation during an in-flight start; pause/resume and old-session end; receiver-only cancellation; bounded memory buffers and release on end.

Native codec callbacks and audio/video timestamps are tested separately in the ARM64 UxPlay workflow. The combined pipeline and real-phone acceptance must also pass before reporting the receiver as installed and working.

This path supports AirPlay screen mirroring with real H.264 video and AAC audio. It does not implement arbitrary application HLS URL playback or Apple TV DRM. YouTube phone casting uses the separate YouTube Lounge/DIAL integration.
