# YouTube phone receiver

Canonical issue: [#70](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/70).
The fireplace release remains independent in [#69](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/69).
Earlier preparation receipts retain the historical UB-209 identifier.

**Isolated source candidate:** receiver, shared media coordinator, authenticated
bridge routes, preparation helper, Kodi namespace and pairing UI are implemented.
No receiver service, menu change or Google-account login is deployed. Managed
Runpod verified 381 host tests and 22 native Home Assistant tests. The latter
snapshot changed only the Home Assistant fixture bootstrap; every host source
remained identical to the passing host run. Exact source manifests and failed
historical receipts are retained in the task evidence. Normal review, native CI
on the final integrated commit and coordinated device acceptance remain required.

The bundle depends on the current main fireplace repair and the merged
`ha_host_http`, `ha_host_media` and `ha_host_audit` modules. Use one accepted bridge
bundle at deployment; do not combine an old production entry with selected new
siblings. The source manifest records these dependency snapshots explicitly.

## Behavior and dependency

The intended receiver, **Домашний проектор**, remains discoverable when Kodi is off.
Only a fresh explicit play command can request normal startup. Discovery,
pairing, reconnect and restored queue state never wake the projector.
Controls apply only to native playback owned by that phone session.

Reuse the pure DIAL/Lounge modules from
https://github.com/giaur500/plugin.video.ytdlpcast,
version 2.7.0, commit d35a41e1f665570a7a8a2638377e391a476bd276 (MIT).
Keep its LICENSE.txt, including TubeCast/Leapcast attribution. The repository
stores integration and hashes, not copied third-party sources. CI fetches exact
dependency bytes into an external directory and includes them in the artifact.

Use the reviewed SmartTube provider for preparation through a separate backend.
The original ytdlpcast Kodi addon is not installed: its service requires Kodi
to be running and adds another Video entry. Its web UI and updater are excluded.

## Integration boundary

`scripts/host/ha_youtube_cast_backend.py` contains the actual asynchronous
`HostBackend` controller and the receiver's authenticated loopback `BridgeBackend`
client. `ha_youtube_cast_bridge.py` supplies the concrete shared `HostBinding` through the
existing listener. Missing private configuration or a missing public fireplace
cancellation seam reports unready; it does not fall back to an unguarded wake.

- ready(): read-only capability/configuration check, no media or power action.
- start(CastRequest): only wake path; validates video/session/request/command
  identity, durably deduplicates intent, prepares in a cancellable process.
- observe(request): pending/playing/paused/stopped/failed/superseded plus native
  source/request/file hash, clock, progression, video/audio codecs, dimensions,
  channels, volume and mute. An open acknowledgement is not playback proof.
- control(request, expected_file_sha256, action, value): re-read source and intent
  immediately before a bounded action. Kodi has no atomic conditional control.
- cancel(request): invalidate and reap that pending preparation without stopping
  unrelated or replacement playback.

Casting must have a separate durable generation and lease. The fireplace
current-request.json cannot be reused for an independent owner. Backend binding
coordinates supersession with fireplace rotation and preserves old active media
until a valid replacement is ready.

A private replay journal consumes ambiguous bootstrap mutation commands without
dispatch and rejects old/duplicate Lounge connection/sequence identities. A
short-lived grant after successful fresh pairing on the same online connection
permits its first explicit play to race with bind completion; pairing alone never
plays. The real-source fixture covers bind, pairing and the first stream response.
State reports may update the phone after reconnect; they do not start the queue.
Malformed replay state fails closed. Native external takeover revokes controls.

## Bridge and adapter binding

These source integrations must be reviewed and tested as one bundle before the
main controller worker performs the coordinated rollout.

| Binding | Required behavior |
| --- | --- |
| `GET /kodi/cast/capabilities` | Existing host-token authentication; report protocol 1 and `ready=true` only when all routes, namespace, provider and intent guards are installed. |
| `POST /kodi/cast` | Existing authentication and bounded JSON; dispatch only `start`, `cancel`, `status`, `control` through `HostBackend.dispatch`. Add `ok=true` only for a successful response. |
| `GET /kodi/cast/manifest` | Authenticate and use `ha_youtube_cast_prepare.read_manifest`; fixed DASH response, no redirect, no cache. Preserve a still-active manifest during a pending replacement. |
| `HostBinding.claim/current/wake/mutate` | Coordinate with fireplace and manual power/media intents. Capture the original native/power baseline without waking, fence older pending opens, use normal startup only for a current explicit play, and immediately recheck ownership before every bounded mutation. |
| `HostBinding.ended` | Return a natural end only from a correlated native event. Missing playback alone must not advance the phone queue. |
| Existing `hayoutube` adapter | Add strict `namespace=cast` handling using only `~/.config/ha-host-actions/youtube-cast`; preserve the fireplace route. Recheck the cast generation immediately before `setResolvedUrl`. |
| Adapter header boundary | Send the host token only in InputStream manifest headers; keep upstream public headers in stream headers. Never place the host token in the MPD or upstream requests. |
| `action=connect` | Invoke `phone_pairing.show_pairing(record)` only on the explicit user action; never show a startup or installation dialog. |

Cast state is separate: `playback.json` holds durable `active`, `pending`, replay
identities and the last outcome; `current-request.json` fences prepared requests.
Per-request files live under `youtube-cast/requests/<UUID>`. Pending intent is
persisted before changing generation. A restart fences incomplete preparation
instead of replaying it. The helper owns and prunes only its marked directories;
malformed state prevents deletion. Cancellation kills and reaps the preparation
process group and never stops an unrelated active item.

The receiver uses only `http://172.20.0.1:8787` and reads the existing private host
token. The adapter uses the fixed authenticated manifest route on
`http://172.20.0.1:8787`. No new control listener is introduced by the backend.
Kodi has no atomic conditional-control primitive: the binding must perform the
fresh identity/intent check immediately before the mutation and must not claim an
atomic compare-and-act operation.

## Visible pairing flow

A clear **Подключить телефон** action must request a real TV code only after the
backend is ready, then show:
**YouTube на телефоне → Настройки → Смотреть на телевизоре → Ввести код ТВ**.
Do not request a code on service startup or demonstrate an unusable pairing.
Do not open a dialog over existing playback during installation.

`phone_pairing.py` invokes only the installed ready-gated pairing helper. It does
not start the service or request playback. The hash-bound
`smarttube-phone-menu.json` recipe adds **Подключить телефон** to the actual pinned
SmartTube home function and retains its browsing/search menu. It also adds
**Аккаунт Google** only when the official YouTube addon is installed. CI must verify
both source and transformed hashes and retain SmartTube's GPL-2.0-only license.

Phone pairing is not Google-account login in Kodi. This is the YouTube app's
DIAL/Lounge route, not Pixel system screen mirroring. SmartTube is intended to be
a Video browsing entry while stock-addon acceptance determines the final frontend.
This candidate moves the internal hayoutube helper to Kodi's documented executable
context and retains its direct resolver URI. It does not claim full invisibility,
hide SmartTube or introduce a third Video addon.

The official YouTube addon, its personal API configuration and Google's own consent
flow remain the account-login path. This package does not mint a Google device code,
reuse browser credentials or represent a Lounge code as Google sign-in. A prepared
Google consent step must come from that actual supported flow.

## Installation after review and native CI

No receiver is installed/enabled by this source checkpoint. The integration must
have a working backend before activation. Verify the accepted artifact receipt,
commit and source digests. Install only owned sources/dependency files and preserve
LICENSE.txt. Guard unexpected paths/symlinks and back up replacements. Keep config
and state private (directories 0700 / files 0600), and reuse normal host authentication.

Example user unit, finalized by the installer:

```ini
[Unit]
Description=YouTube phone receiver for the home projector
After=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/homeassistant/scripts/host
ExecStart=/usr/bin/python3 %h/homeassistant/scripts/host/ha_youtube_cast_service.py --config %h/.config/ha-youtube-cast/config.json
Restart=on-failure
RestartSec=10
TimeoutStopSec=15
UMask=0077
NoNewPrivileges=true
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
MemoryMax=128M
TasksMax=32

[Install]
WantedBy=default.target
```

Populate actual Odroid LAN address/subnet at installation. Bind DIAL to that LAN
and filter SSDP peers accordingly, without firewall changes. Bound HTTP body,
connection timeouts and concurrency. Idle mode uses blocking sockets and one
Lounge long poll, with no Kodi polling when no cast is pending/owned.

Write private, bounded automatic /tmp logs with startup/completion paths.
Never log pairing codes, tokens, signed URLs or raw Lounge traffic. Preserve
unknown files during retention. Do not stop external media during rollback.

## Verification

All automated tests/builds run only in genuine native CI or managed Runpod:

```sh
python3 -m unittest discover -s tests/kodi_fireplace -p 'test_phone_*.py' -v
```

The integrated suite includes the real pinned Lounge receiver, actual SmartTube
menu transformation, authenticated HTTP dispatch, full bridge import, actual
fireplace controller and native Home Assistant WebSocket/entity-service machinery.
The native fixture applies HA's real command schema before handler dispatch.
Source hashes are verified before and after remote execution. Hardware/provider
boundaries remain synthetic in automated tests; they do not prove phone discovery
or room playback. Use the exact result receipt for counts and outcomes.

Native Home Assistant contracts run with Python 3.14 and
`homeassistant==2026.9.3`. The host suite uses Python 3.13.5 and the maintained
`websocket-client==1.8.0` dependency from `requirements/kodi-phone-host.txt`.
The interpreter used by the installed bridge must have that dependency in a
supported user environment before activation. No system-package override or
`--break-system-packages` is part of the installation contract.

The historical tests-first snapshots are preserved. Import-only failures do not
count as behavioral regression evidence. Genuine CI must reach the assertions;
none of these automated tests may run on the household PC or Odroid.

Final acceptance measures idle CPU and RSS and verifies the absence of resolver
or decoder child processes while Kodi is off. Check real LAN discovery from a
separate node, preferably the PC when it is actually on that LAN. This is separate
from using the actual phone: real YouTube pairing, fresh public-video play, exact
native source/clock/picture/HDMI audio evidence, and owned pause/seek/resume/volume/
stop and queue control. Neither CI fixtures nor a phone-protocol emulator prove
these household outcomes. Record digital audio evidence separately from actual
acoustic listening. Restore only task-owned changes, respecting every newer
external media/power intent.

## Power and cancellation protocol

`ha_host_media_intent.py` persists a shared admission record in
`~/.config/ha-host-actions/media-intent.json`. Before each bounded actor call it
checks the current HA power revision and actual Kodi item. There is no atomic
conditional operation in Kodi JSON-RPC; the fresh check does not claim atomicity
against an unrelated simultaneous UI action.

Wake uses `ekf_appliances.wake_if_current(expected_revision)`, with subscription
before dispatch and correlation of the actual service context and revision event
in either arrival order. A newer ON/OFF revision rejects the old request. Missing
startup attributes may be refreshed through normal `update_entity` only during
explicit play, never during idle discovery.

The HA readiness bound is 120 seconds, provider preparation 20 seconds and native
proof 20 seconds. The backend total is 170 seconds. The receiver and the configured
pinned upstream instance share a 180-second pending bound, preserving a valid cold
start past upstream's original 90 seconds. Ready systems return early.

The public fireplace preparation seam synchronizes the pre-Open boundary with
cancellation. It can durably fence only a captured preparation that has not crossed
that boundary. An already opening candidate retains its generation and pending
identity, including when phone preparation fails or the bridge restarts. Cancellation
runs outside the shared coordinator lock and never calls Stop on the old item.
A separate `preparation_cancelled` record prevents pre-Open work from reviving after
restart without turning it into an explicit playback Stop.

Initial playback ownership requires exact source/request/file identity, advancing
time and video plus audio metadata. A later pause retains controls of that proven
item. Phone Open sets repeat off only for the new item; failed preparation leaves
the previous fireplace repeat and delivery intact.

Automatic queue advance requires a correlated native end, exact parent/session,
unchanged power revision and a freshly empty player. A human video between end and
queue admission rejects auto-next. Expected rejection clears the queue and leaves
the listener online. A three-second grace allows native empty before callback;
absence alone never advances. The reverse callback-before-empty order remains a
native acceptance observation: nonempty native state is rejected, with no speculative
retry that could take over a subsequent human item.

The adapter's small readonly service observes verified cast start/end callbacks.
It performs no idle Kodi RPC, resolver, wake or player action. The new authenticated
`POST /kodi/cast/event` route accepts only correlated natural-end evidence.

## Private installation configuration

The bridge phone configuration is an owned mode-0600 regular file at
`~/.config/ha-host-actions/youtube-cast-host.json`:

```json
{"version": 1, "enabled": true}
```

Its explicitly provisioned Home Assistant integration credential is read only from
`~/.config/ha-host-actions/ha-token`; the existing host token remains in `token`.
No runtime search of other accounts or credential stores occurs.

Example receiver configuration at `~/.config/ha-youtube-cast/config.json`:

```json
{
  "receiver_name": "Домашний проектор",
  "lan_address": "192.168.50.10",
  "lan_cidr": "192.168.50.0/24",
  "state_directory": "/home/ultra/.local/state/ha-youtube-cast",
  "upstream_directory": "/home/ultra/.local/share/ha-youtube-cast/upstream"
}
```

The addresses above are examples: installation uses the actually observed LAN
address/subnet. State directories are owned 0700 and configuration/state files
0600. The provided user unit bounds memory to 128 MiB, tasks to 32, restarts to
three per five minutes, and shutdown to 15 seconds. Verify its interpreter and
supported user-service lifetime before enabling it. Do not change the root Kodi
service or enable a listener with an unbound backend.
