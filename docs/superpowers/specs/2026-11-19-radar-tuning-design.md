# LD2410 radar dashboard and calibration profiles

## Purpose and boundary

Provide an isolated Home Assistant dashboard for the toilet LD2410 radar: occupancy, report health, distances, energies, all nine range gates, history, and intentional configuration changes. The existing ESPHome node supplies these entities. LD2410 has radial distance and energy, not x/y coordinates or proof of crossing a doorway. The view must never invent positions or telemetry. The node is not adopted yet; expected entity names render as unavailable until verified against the device registry.

The frontend runs on Home Assistant 2026.9.3 without installing a backend integration, restarting HA, replacing another dashboard, activating a light, or adding a sensor. Live configuration changes are limited to explicit native radar number, select, switch, and parameter-query actions.

## Components

- A first-party `radar-tuning-card` presents status, scalar measurements, guarded Apollo charts, and calibration drafts.
- Apollo Automation's MIT-licensed distance and gate-energy charts are pinned to release 2.4.2, commit `c5ea185d1473b2127bb3ed20dd71d0799ed8302c`. A git submodule records provenance; the deployed standalone bundle and license are byte-identical copies under `www/radar-tuning/vendor/`. No strategy, setup, auto-calibration, or zone-map card is used.
- Explicit entity bindings cover health, occupancy, moving/still targets, distance/energy sensors, resolution, engineering mode, maximum gates, timeout, all nine threshold pairs, all nine energy pairs, and the existing parameter-query button. No entity-name guessing is used at runtime.
- A reproducible dashboard YAML contains the custom card and native occupancy/health history. A separate inactive profile example documents the calibration schema.

## State and display

The current native HA states are authoritative. Report health must be `on` before distance or energy values are displayed. Numeric `last_updated` is not a heartbeat: unchanged UART reports can be deduplicated by HA. Unknown, missing, or unhealthy telemetry is shown as unavailable, never as zero. Cached calibration settings may remain visible with their availability label but cannot be applied while unhealthy.

All nine gates remain represented. Chart rendering requires all mapped energy/threshold entities and a recognized, explicit distance-resolution value; missing gates or resolution produce an explanation instead of a shortened or incorrectly scaled chart. The view labels gate ranges as radial measurement bins, not room zones. Engineering mode is enabled only by an explicit user action and is described as necessary for per-gate energies.

## Calibration authority and write contract

The card configuration accepts `profile: {name, values}`. `values` is a partial mapping of `timeout`, `max_moving_gate`, `max_still_gate`, `distance_resolution`, `engineering_mode`, `moving_thresholds`, and `still_thresholds`; threshold arrays contain exactly nine numbers. The dashboard has no selected profile initially. A separate illustrative profile changes only the hardware timeout to 5 seconds and makes no claim of physical calibration. The radar's hardware hold is separate from the 60 seconds of continuous healthy absence planned for the toilet light controller in #92. This dashboard does not activate or configure that controller. YAML is a proposal until **Apply YAML profile** is pressed. Loading a page, reconnecting, loading YAML, or restarting does not write to the radar.

Manual controls edit a local draft. **Apply changes** sends only changed values. After an operation finishes, fields already matching their requested HA value leave the draft while all unsent edits remain. A late completion following cancellation is reconciled before the next explicit Apply. Ordinary HA refreshes never clear the active draft or rewrite a focused numeric control. This is displayed agreement, not a hardware acknowledgement. Export/copy produces a narrow, secret-free YAML profile from the native configuration states; it does not rewrite repository files. Export includes only the known calibration values, never arbitrary HA attributes, device addresses, tokens, or credentials.

Before the first write, validate every requested target, the complete coupled settings needed by ESPHome, report health, availability, finite numeric values, min/max/step, and select options. Refuse invalid or incomplete profiles without sending any service. At each step recheck current health and target constraints. An external change to a pending setting or its coupled partner interrupts the batch rather than silently overwriting it.

Card instances in one browser tab share a per-radar lock for explicit native actions. Cancellation or a response timeout stops the remaining batch but retains that lock until the outstanding native call and its minimum settling delay finish. Reports distinguish attempted, accepted, failed, and uncertain commands. Skip unchanged settings. Pause at least 2 seconds after timeout, maximum-gate, or resolution writes because ESPHome restarts/requeries the radar; use at least 500 milliseconds after each threshold or engineering-mode write. Wait for report health to recover before continuing. In a batch that issued a restart-causing write, tolerate an engineering-mode change from on to off during calibration and explicitly restore the requested enabled mode, or the initial enabled mode when unspecified, after all calibration writes even if HA still shows on. Issue the existing **Read Radar Parameters** button at the end, wait its 500 millisecond minimum delay, and observe every 250 milliseconds for a full 2 seconds without returning on an early optimistic match. If only engineering mode drops off in this window after the batch's own restart, restore it at most once more, query again, and repeat the observation. Any repeated disagreement, other state difference, or unavailable report stops the batch. Explicitly requested off is never restored to on. Report a post-query disagreement neutrally without attributing it to another client or a proven hardware rejection. This finite observation does not verify changes arriving after its window. Stop on service error, timeout, stale/missing target, disconnect, or user cancellation; retain a visible partial-progress report. No silent rollback occurs. Other dashboards or clients can still issue native services; they are not globally locked by this frontend.

ESPHome 2026.9.1 publishes number/select/switch controls optimistically before the UART command is acknowledged. A matching HA value, even after the query button, cannot prove a hardware ACK when an unchanged query response is deduplicated. The successful result therefore says **Commands sent; displayed values match**, with this limitation beside it. Service acceptance, displayed state agreement, and hardware confirmation are never conflated.

## Deployment and validation

Add module resources narrowly to the existing `resource_mode: yaml` list and call `lovelace.reload_resources` when live access is available. Create a new storage dashboard through supported Lovelace WebSocket APIs and save this dashboard's config only. Preserve existing resources, dashboards, and unrelated live changes. Do not edit `.storage` directly. The checked-in view is independently reproducible.

Focused Node tests exercise invalid profiles with zero writes, all-nine completeness, health loss, optimistic state, serial order/delays, coupled-setting conflicts, partial failure, cancellation, export whitelisting, and no writes on render. These execute in real CI. Local checks are bounded syntax/source checks. Actual browser QA verifies the new HA view and honest unavailable state; physical sensing/calibration remains pending device adoption.

## Sources

- [Apollo architecture](https://github.com/ApolloAutomation/apollo-mmwave-main/blob/2.4.2/ARCHITECTURE.md)
- [Apollo configuration and card options](https://github.com/ApolloAutomation/apollo-mmwave-main/blob/2.4.2/docs/configuration.md)
- [ESPHome LD2410 source, 2026.9.1](https://github.com/esphome/esphome/tree/2026.9.1/esphome/components/ld2410)
- [HA Lovelace resource reload](https://www.home-assistant.io/actions/lovelace.reload_resources/)
