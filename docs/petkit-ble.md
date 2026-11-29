# PETKIT fountain over Bluetooth

PETKIT Eversweet Max 2 (`Petkit_CTW3_100`) uses the `petkit_ble` integration for local Bluetooth communication. Home Assistant can connect through a compatible Bluetooth adapter or an ESPHome Bluetooth proxy. No PETKIT cloud relay is needed for normal polling and control.

## Install and add the fountain

The integration source is the pinned `submodules/ha-petkit` Git submodule. `custom_components/petkit_ble` is a relative symlink into that source. Initialize the recorded submodule commit before restarting Home Assistant, and use the normal validated configuration reload procedure.

Open **Settings → Devices & services → Add integration → Petkit BLE**, then choose the discovered fountain.

- For an existing PETKIT app binding, choose **Use the device's existing secret (keeps the PetKit app working)** and supply the fountain's current secret. The setup verifies it without replacing the binding. Obtain the secret through an authenticated account diagnostic; keep it out of Git, chat transcripts and command history.
- A valid, complete identity reply indicating an unbound fountain permits normal initial setup.
- **Re-pair** replaces the existing binding. Use it only after deliberately choosing to replace app access.
- A connection error is not evidence that the fountain is unbound. Improve Bluetooth reception or retry the read.

The app and Home Assistant can retain the same secret, but simultaneous BLE connections depend on the fountain firmware. Close any active app connection when troubleshooting connection failures.

## Behavior and maintenance

The maintained source preserves upstream version 1.11.0 CTW3 fixes and adds existing-secret adoption plus a complete mandatory-state check. A missing or short CTW3 state response makes the poll fail instead of publishing zero values as valid readings.

`integration-sources.json` protects the maintained source branch. Keep the local safeguards when updating from upstream; do not replace this pin with the original upstream release merely because its version looks similar. The configured repository and the parent Git submodule commit identify the deployed source.

Bluetooth diagnostics should keep raw protocol debugging disabled: authentication frames contain the device secret. Read current device state before changing settings, and verify readback afterward. Do not use filter resets, history deletion or pump shutdown as connectivity tests.

## Sources

- [Maintained integration](https://github.com/alex-mextner/ha-petkit)
- [Upstream integration](https://github.com/aavdberg/ha-petkit)
- [Upstream existing-secret adoption change](https://github.com/aavdberg/ha-petkit/pull/159)


## Bedroom controls and notifications

The YAML dashboard `/petkit-fountain/bedroom` uses the observed CTW3 entities.
Its second tab contains every supported settings control, diagnostics, and explicit
confirmation for filter replacement and cleaning. It does not expose initialization
or re-pairing. Apply one setting at a time and wait for the device's reply.

The resource counter at 10% or below produces a yellow maintenance hint only.
Notification incidents use the actual water-shortage, low-battery, filter-warning
and breakdown flags. No volume of water drunk, UV function, or physical cleaning
date is inferred from estimated runtime counters or initialized timestamps.

`packages/petkit_fountain.yaml` updates incidents on state changes. A warning
observed in HA must remain active for 30 seconds; known recovery clears its tagged
HA/mobile notification. The existing BLE integration polls every 60 seconds, so
notification latency also includes that sampling interval. The debounce describes
HA state persistence, not a physical 30-second response guarantee.
Unknown/unavailable data removes stale HA physical claims and relabels the same
mobile tag as an unresolved earlier warning without fresh data. Reconnection
updates that same tag quietly (Android low-importance status channel, iOS passive),
without a new voice alert. Only a known recovery clears the incident latch. The
mobile channel reuses `notify.mobile_app_echowhiskey536` through its own bounded
queue. A missing or failed optional phone service cannot interrupt HA incident
tracking, voice admission or recovery.

Missing telemetry must last 10 minutes. A separate one-shot, event-driven wait
applies the same grace after HA starts; recovery cancels it. Recreating the
connectivity helper starts a fresh grace, with voice allowed only after an observed
connected state. Startup problems can notify silently and never produce a synthetic
water warning. Independent native automations requalify conditions after automation
reload; reloading scripts does not cancel pending warning grace. There is no
periodic poller or repeated voice reminder.

Native Alice speech goes only to the registered bedroom speaker in area `spalnia`.
The shared `remote_announcements.announce_text` service rechecks the incident,
08:00 to 22:00 local window, enable switch and actual speaker area after queueing and
before dispatch. Queued speech carries the original condition's last-changed
identity, so recovery and reactivation cannot revive an older announcement.
The shared controller uses 4/10 while idle and 6/10 during identified media playback.
If Alice is already speaking, the request is skipped. Confirmation requires a new
start/end pair after dispatch. After a lost acknowledgement, the controller keeps
the lock and observes speech until it ends or the original time budget expires.
User volume changes remain authoritative; unconfirmed recovery blocks further
speech until normal reconciliation clears it.
No alternate-room fallback, synthesis provider, or playback stack is introduced.

The voice enable helper has no forced startup value, preserving the owner's choice.
During the authorized first deployment, enable `input_boolean.petkit_fountain_voice`
once through the HA service after validating startup. Do not use a fake device
fault, reset button, or unsolicited spoken test as verification.

Deployment changes the HA Core custom component and requires the ordinary validated
Core restart. `configuration.yaml` must receive only the new dashboard mapping;
its unrelated staged/worktree edits must remain intact. The shared speech files
need exact preimage checks because their production copies may be untracked.
The CI preview uses actual official HA card components with sanitized observed data;
its renderer version and limits are recorded with the artifact. It does not claim
an authenticated production UI session, more-info dialogs or physical audio output.

Keep the maintained `petkit_ble` submodule at its reviewed source pin. Normal HACS
updates must not replace this integration or move the gitlink; upgrades go through
the repository source policy and a separate reviewed change.
