# Toilet presence implementation plan

Refs [#92](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/92).

**Goal:** Prepare an inactive presence-controlled toilet light and reusable ESPHome local fade module.

**Architecture:** ESPHome publishes valid presence and owns local outputs. A first-party HA light platform combines a deterministic policy, one serialized remote writer, supported persistence, and a manual light facade.

**Specification:** [Toilet presence and reusable light control](../specs/2026-11-19-toilet-presence-design.md).

## Constraints

Keep the configuration disabled and unbound until the toilet sensor and bulb are identified and calibrated. Preserve the existing corridor's 1800-second duration, 10-second steps, and 10% floor; use a configurable 1/255 floor for the toilet. The toilet example uses 60 seconds of continuous healthy absence to confirm visit end, using its existing radar alone. Unknown cancels absence confirmation, and fresh presence cancels vacancy fading. Manual off still requires at least 300 seconds and completion of the original visit. Do not add an indefinite latch awaiting door-crossing evidence that this scalar radar cannot provide.

Full, adversarial, and integration tests run only in actual CI or RunPod. Local checks are limited to bounded ordinary cases and syntax. Review and genuine CI results are required before integration. Live deployment, flashing, physical acceptance, and unrelated light enrollment are separate activation work.

## 1. Sensor and reusable local fade

Files: `esphome/toilet-presence.yaml`, `esphome/libs/`, sensor documentation and tests.

- Identify the correct LD2410-compatible hardware and preserve the existing corridor behavior.
- Publish occupancy and radar health with a five-second valid-report timeout.
- Extract the local 1800-second fade, sampled every 10 seconds, from the current physical output. Clamp the floor to the starting level.
- Validate and compile with fake secrets in CI. Cover minimum brightness, interrupted fades, and approach boundaries.

## 2. Policy and serialized writer

Files: `custom_components/presence_light/{__init__,policy,controller}.py`; `tests/presence_light/{test_policy,test_controller}.py`.

- Define regression cases for independent deadline and visit completion, repeated off, restart, manual hold, profiles, fade, and approach.
- Implement a deterministic policy with explicit unknown states, monotonic timing, generation invalidation, and UTC restoration.
- Retain unconfirmed entry intent across outages; reconcile recognized stale reports against the latest accepted target.
- Serialize and coalesce transport writes. Confirm actual feedback, including effective color temperature, and retry unconfirmed commands at a bounded cadence.
- Persist manual changes before later automatic writes and make a bounded final save on shutdown. Keep storage failure visible and automatic actions paused.
- Verify ordering, coalescing, unavailable actuator behavior, storage failure, stale final-off, and instance isolation in CI.

## 3. Home Assistant facade and inactive example

Files: `custom_components/presence_light/{light.py,manifest.json}`; `examples/toilet_presence_light.yaml`; `tests/presence_light/test_ha_adapter.py`.

- Validate explicit actuator/sensor bindings and distinct ownership; reject recursive or on/off-only targets.
- Implement the facade's synchronous manual intent, raw HA service observation, permission checks, context attribution, and specific expected-report matching.
- Clamp bulb capabilities and expose unsupported temperature control. Keep the facade callable for manual off when the actuator is unavailable.
- Use HA Store and lifecycle callbacks; remove callbacks and cancel obsolete writes on shutdown/removal.
- Exercise the actual HA 2026.9.3 entity/service runtime in CI, including already-off, raw toggle, in-flight off, delayed own reports, temperature confirmation, and removal persistence.
- Keep the example disabled, outside loaded packages, with an unbound bulb placeholder and the expected radar entities.

## 4. Private provisioning and CI

Files: `scripts/prepare_esphome_secrets.py`, repository guard, focused tests, workflow, and ignore rules.

- Test key-only inventory, no overwrite, include restrictions, redaction, and permissions before implementing the helper.
- Default to inventory; require explicit preparation of a new private 0700 directory with minimal 0600 secrets and copied configuration.
- Support optional source permission hardening without rewriting values. Keep secrets local and automatic logs redacted.
- Run security, controller, real-HA adapter, C++ fade, and ESPHome 2026.9.1 validation/compile checks in CI using fake credentials.
- Review the complete change and record CI evidence. Activate only after the hardware-dependent acceptance checks in the specification.
