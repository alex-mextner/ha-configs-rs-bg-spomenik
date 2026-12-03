# Toilet presence and reusable light control

Refs [#92](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/92).

## Equipment and activation

The Seeed Human Static Presence mmWave Sensor for XIAO (SKU101010001, LD2410 protocol) serves a roughly 2 m² toilet. The intended bulb is a future Tuya light. Its actual Home Assistant entity and dimming characteristics still need identification. The example remains disabled, uses an unbound actuator placeholder, and sits outside automatically loaded packages.

Activation requires the correct XIAO USB device, confirmed bulb identity, calibrated seated and empty-room detection, and review of overlapping light automations. Software verification does not establish physical detection or visual fade quality.

## Controller architecture

Each physical light has one command owner. ESPHome owns local outputs such as the corridor LED. The first-party Home Assistant platform owns a remote bulb through a virtual light entity. Existing automations and dashboards for a bound bulb should address that virtual entity.

The reusable ESPHome packages live under `esphome/libs`. The adapters share timing, curve, cancellation semantics, and parity cases. Their brightness floors are independently configurable because the corridor's existing 10% floor would leave a 5% toilet night light unchanged for the entire fade.

The HA implementation has a pure policy model, one serialized and coalescing writer, and a small LightEntity adapter. It has no config flow. Absolute brightness targets avoid accumulating relative-step errors. New intent invalidates queued work with a generation counter; each command is checked again immediately before transport.

## Sensor contract

Expected entity IDs must be verified after pairing:

| Input | Expected entity |
| --- | --- |
| Occupancy | `binary_sensor.toilet_presence_occupancy` |
| Valid radar reports | `binary_sensor.toilet_presence_radar_reports_healthy` |

The sensor invalidates occupancy after five seconds without valid LD2410 reports. The controller accepts presence only when occupancy is `on` or `off` and radar health is `on`. The toilet example sets `vacancy_seconds: 60`: a visit ends only after 60 seconds of continuous healthy absence. Unknown, unavailable, restored states, or missing reports cancel that confirmation; the next valid absence starts a new full interval. Fresh occupied input cancels both absence confirmation and an active vacancy fade, while manual-off suppression keeps priority. The reusable policy's generic default remains 15 seconds for other configurations.

This sensor reports scalar distance and range-gate energy. It does not identify people, measure azimuth or x/y positions, detect a door contact, or reliably distinguish rooms at the same radial distance. The toilet uses this radar alone; no additional sensor or approach input is configured. Its 60-second absence confirmation retains occupancy through brief missed detections. There is no indefinite occupied latch awaiting a door crossing, because scalar LD2410 reports cannot prove that crossing. Sustained missed detection can still be mistaken for vacancy, so seated-stillness calibration remains necessary.

## Profiles and vacancy fade

Defaults are adjustable and use Home Assistant's local time, Europe/Belgrade in this installation.

| Profile | Local time | Brightness | Color temperature |
| --- | --- | --- | --- |
| Day | 06:00–19:59 | 70% | 4000 K |
| Evening | 20:00–22:59 | 20% | 2700 K |
| Night | 23:00–05:59 | 5% | Warmest supported by the bulb |

An automatic entry selects a profile. A profile boundary during an ongoing visit does not itself change the light. Explicit manual brightness and temperature are held until confirmed vacancy.

After confirmed vacancy, brightness declines linearly over 1800 seconds in 10-second steps. The toilet floor defaults to 1/255; the corridor retains its configurable 10% floor. The effective floor is always the smaller of the configured floor and the starting level. A night level of 13/255 therefore declines toward 1/255 before off; a light already at the minimum never brightens. If an on bulb reports no usable brightness, the controller waits without inventing a dimming level, then turns it off after the full vacancy fade duration. Brightness recovered before that deadline starts a fresh full fade from the reported level.

Local monochromatic ESPHome output uses the instantaneous physical level from `current_values.as_brightness`, including an active transition. Remote HA control uses reported brightness and quantized absolute targets. A native transition is requested only when the actuator advertises support: two seconds on entry and one second for final vacancy off. Otherwise the remote bulb receives software steps. Cloud delay, brightness quantization, and device firmware determine visual smoothness.

Reusable approach behavior, unused by the toilet example:

- If the light is off, approach alone leaves it off.
- If on below 10%, raise it to 10%; if brighter, hold its current level.
- Approach cancels vacancy fading. On exit, with vacancy still confirmed, start a new full fade from the then-reported level.
- Confirmed room occupancy takes priority over approach and applies the entry profile.
- Unknown approach pauses automatic shutdown. A manual off or manual setting takes priority.

## Manual off and visit history

A manual off creates a persisted suppression lock before any subsequent automatic command. The lock releases only when both conditions hold:

1. At least 300 seconds have elapsed since the latest manual off.
2. The visit associated with that off has ended through 60 seconds of continuous healthy absence in the toilet configuration.

Repeated off requests count even when the bulb is already off and restart the minimum interval. If the original visit ended and another visit is active when the deadline expires, automatic lighting may resume during that later visit. Restart or loss of reports does not finish an unresolved visit.

Explicit manual on overrides suppression. A restored manual brightness hold prevents automatic profile replacement but does not replay an old on request after startup.

The virtual light is the strongest manual route: its policy changes synchronously before storage or transport awaits. Raw HA `light.turn_on`, `light.turn_off`, and `light.toggle` requests targeting the underlying bulb are also observed, including API calls without a user ID and already-off requests. Explicit calls from other automations or scenes also establish manual intent; automatic writers for the bound bulb must therefore be removed or coordinated through the facade. Raw user calls are checked for permission before the controller acts. Own service calls have separate contexts and cannot create or extend a manual lock.

Manual intent comes from the facade or an observed HA service request. Device reports provide feedback and cannot create a manual override; a contextless brightness update before color temperature must leave the requested temperature pending. Direct Tuya-app or physical-switch changes are not supported as sources of manual intent. Disagreeing device feedback can rearm the current accepted setting while its semantic intent remains active, including after a brief radar outage within the same visit. Reconciliation does not depend on retained service context or expected-report history. While suppression is active, a late cloud on report triggers corrective off without clearing or extending the lock. An already-forwarded cloud action cannot be recalled.

## Feedback, storage, and lifecycle

HA accepting a service call is not sufficient confirmation. The writer retains pending intent until reported on/off, requested brightness, and effective clamped color temperature match. An unconfirmed target is eligible for retry after 30 seconds. Its diagnostic error remains visible until the effective target is confirmed, including after HA accepts a retry. Writes remain serialized and intermediate fade targets are coalesced. Removing or stopping the writer returns a service error to a waiting facade call; caller cancellation remains cancellation.

The bulb's supported temperature range clamps requested values. Night temperature zero means its advertised minimum Kelvin. Brightness-only actuators expose `color_temperature_supported: false`; temperature is omitted from their commands and confirmation checks. On/off-only actuators are rejected for this dimming controller.

Suppression uses HA's supported Store helper. Runtime intervals are monotonic; restoration uses the saved UTC deadline. Only policy changes require storage writes. A clean stop or removal makes a bounded final attempt to save any dirty manual state. Storage failures are visible and block automatic writes while manual off remains usable.

Unknown sensors and unavailable actuators cancel obsolete work and preserve visit history. Unconfirmed entry intent survives a sensor outage. Reconnection does not replay a backlog. Each instance requires a distinct actuator and unique ID, and cannot target another presence-light facade.

## Configuration and private preparation

The HA implementation is in `custom_components/presence_light/`, with behavior and real-HA adapter tests in `tests/presence_light/`. The inactive configuration is `examples/toilet_presence_light.yaml`. It must be explicitly bound and enabled after hardware validation.

The secrets helper defaults to inventory of required key names. Explicit `--prepare` creates a new private 0700 output directory with copied configuration/includes and a minimal 0600 `secrets.yaml`; existing output is never overwritten. Secret values remain on the execution host. The source is `/home/ultra/esphome/secrets.yaml` on the odroid, with a unique `toilet_presence_api_key` for this node. Optional `--harden-source` changes source permissions to 0600 while preserving its contents. Logs contain redacted operational results.

The repository guard rejects secret files, generated firmware/build files, and plaintext sensitive fields in public ESPHome configuration. CI uses fake secrets and ESPHome 2026.9.1, and does not upload firmware artifacts.

## Verification and physical acceptance

Full, adversarial, and integration tests run in actual CI or RunPod. Local development checks are limited to bounded ordinary cases and syntax. Required coverage includes both suppression conditions, a second visit during cooldown, repeated/already-off commands, restart and outage handling, delayed on/off and brightness reports, unavailable bulbs, temperature confirmation, dirty-state shutdown, coalescing, and instance isolation.

Physical acceptance requires observing seated still presence, continuous empty-room clearing, neighboring movement rejection, day/evening/night output, the complete fade, repeated manual off, and manual control during sensor or bulb outages. These checks must use the identified toilet equipment.

## Primary references

- [Seeed sensor hardware and LD2410 protocol](https://wiki.seeedstudio.com/mmwave_for_xiao/)
- [ESPHome LD2410 component](https://esphome.io/components/sensor/ld2410/)
- [ESPHome reusable packages](https://esphome.io/components/packages/)
- [ESPHome light state API](https://api-docs.esphome.io/classesphome_1_1light_1_1_light_state)
- [Home Assistant light entity API](https://developers.home-assistant.io/docs/core/entity/light/)
- [Home Assistant Store implementation, pinned 2026.9.3](https://github.com/home-assistant/core/blob/2026.9.3/homeassistant/helpers/storage.py)
- [Home Assistant Tuya light implementation](https://github.com/home-assistant/core/blob/2026.9.3/homeassistant/components/tuya/light.py)
- [Adaptive Lighting manual-control limitations](https://github.com/basnijholt/adaptive-lighting/blob/main/docs/advanced/manual-control.md)
- [Home Assistant state and context](https://www.home-assistant.io/docs/configuration/state_object/)
- [Home Assistant timer restart behavior](https://www.home-assistant.io/integrations/timer/)
