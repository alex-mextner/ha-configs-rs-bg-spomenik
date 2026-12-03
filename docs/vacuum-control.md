# Vacuum controls

The reusable `custom:vacuum-control-card` reads actual robots, room names and current maps from `sensor.vacuum_voice`. The **Уборка** dashboard hosts the same card. It can also be added to any existing Lovelace view:

```yaml
type: custom:vacuum-control-card
entity: sensor.vacuum_voice
title: Уборка
```

Without a configured robot, the card displays a connection action. It does not create placeholder vacuum entities or room IDs.

## Cleaning plan

| Control | Dispatcher mode | Dreame option |
| --- | --- | --- |
| Сухая уборка | `vacuum_only` | `sweeping` |
| Влажная уборка | `vacuum_and_mop` | `sweeping_and_mopping` |

The selected mode applies to newly added steps. A plan may mix dry and wet steps. Room clicks are appended as separate jobs in click order; each drawn rectangle is a separate job. Arrows change the order, and the delete button removes a step. Up to ten steps are accepted.

**Проверить план** validates the entire sequence without starting the robot. **Запустить** submits the same complete sequence to `vacuum_voice.start_queue`, which validates it again before dispatch. The robot's saved room sequence cannot reorder separate jobs.

The map's **Добавить выбор с карты в план** button only adds the selection to the local draft. Its embedded service interface rejects physical HA service calls. The card preserves the map instance, current selection and draft nodes during unrelated HA state updates.

**Отменить оставшиеся шаги** releases the queue and removes pending steps. The current physical cleaning continues. Native vacuum pause/stop controls remain available from the vacuum entity.

The dispatcher advances only after a matching successful cleaning-history record. Returning to the dock, a generic completion event or an old success record is insufficient. Loss of proof, changed map geometry or a conflicting external command halts progression.

## Map and room data

Use a Xiaomi Home cloud account for the Mijia X10+; token-only setup does not provide the map and room metadata required here. Select the actual Xiaomi Home account region. On an Odroid N2 with 4 GB RAM, enable Dreame's **Low resolution** map option.

The integration exposes the current map camera, its `rooms` metadata and calibration points. The dispatcher catalog links these to the real vacuum entity. The card draws only rooms with matching metadata and uses the catalog's map fingerprint as `expected_map_id`. A remap or room merge makes an old draft invalid.

Named zones come from the router configuration and belong to a specific source map. Multiple rectangles in a named zone become separate ordered steps. Aliases, floors and zones are configured in the router; see its service and configuration documentation.

For initial account setup, use the supported Dreame config flow with `configuration_type: mi`. The Xiaomi login step accepts `username`, `password`, `country` and `prefer_cloud`. A CAPTCHA is presented by the integration's `captcha` step; submit its `code` only after the account owner supplies it. Credentials are not part of Lovelace configuration.

## Pinned sources

| Component | Release | Commit | License |
| --- | --- | --- | --- |
| [Tasshack/dreame-vacuum](https://github.com/Tasshack/dreame-vacuum/tree/fec086caf064f2681e8bcc7be20a0d0ef54f444d) | v2.0.3 | `fec086caf064f2681e8bcc7be20a0d0ef54f444d` | MIT |
| [PiotrMachowski/lovelace-xiaomi-vacuum-map-card](https://github.com/PiotrMachowski/lovelace-xiaomi-vacuum-map-card/tree/58242a97918fed2fa0dc47b0ddb692a14e162cbd) | v2.4.1 | `58242a97918fed2fa0dc47b0ddb692a14e162cbd` | MIT |

Both source trees are Git submodules, retaining their upstream license notices. The backend is covered by `integration-sources.json` and the patched HACS Git updater. Updates must reconcile the HACS version and recorded source pin through the normal managed installer.

The free Piotr card is used for map selection. No paid Dreame Vacuum Card license is needed. Its release bundle is audited in `frontend-sources.json`:

- Asset: `xiaomi-vacuum-map-card.js`, 437657 bytes.
- SHA-256: `6eb544c670480607c75d82321bb5d1932c781098c1f34391084ecefcac23d445`.
- Runtime URL: `/local/community/lovelace-xiaomi-vacuum-map-card/xiaomi-vacuum-map-card.js`.
- Source and MIT notice stay at the recorded submodule pin. The installer also places a license notice beside the bundle.

The wrapper hides the pinned v2.4.1 map's icon-only start control and provides a labelled add-to-plan button using the upstream documented `ll-custom` action interface. Check this selector and the action interface when upgrading the map card.

## Deploying a checkout

Commit source pins before running the managed installers. Initialize only the relevant submodules:

```sh
git submodule update --init --checkout --depth 1 -- \
  submodules/dreame-vacuum \
  submodules/lovelace-xiaomi-vacuum-map-card
```

In the HA container, deploy or verify the recorded backend source:

```sh
docker exec homeassistant-homeassistant-1 python3 \
  /config/scripts/ha_setup_integrations.py \
  --target dreame_vacuum --ha-version 2026.9.3
```

Install the audited frontend release asset without building Node dependencies:

```sh
python3 scripts/ha_setup_vacuum_frontend.py
```

The frontend installer verifies the committed source pin, checkout cleanliness, release size and checksum. It refuses to replace an existing unknown artifact. Progress goes to stderr and a private `/tmp/ha-vacuum-frontend-*.log`; stdout is a JSON result.

The Lovelace resource list contains both the upstream map bundle and `/local/vacuum-control/vacuum-control-card.js`. Preserve other resources and dashboards when applying these additions. The card imports `vacuum-control-model.js` from the same directory, so deploy both files together.

Validate the changed YAML and resources before using `scripts/ha_safe_reload.sh`. Use supported HA APIs for configuration entries and Lovelace state; do not edit `.storage`. Keep source pins and the HACS installed version in agreement.

The focused contract check is `node --test tests/vacuum_control_card_test.mjs`. Wider integration and regression checks run through the repository's established CI.

## Upstream contracts

- [Supported devices](https://dv.tasshack.com/guide/more/supported-devices): Mijia X10+ is `dreame.vacuum.p2114a`; `dreame.vacuum.r2228o` is L10s Ultra. Confirm the actual discovered model before configuring device-specific assumptions.
- [Dreame services](https://dv.tasshack.com/guide/services/vacuum-services): mode selection is separate from room/zone service calls.
- [Dreame map entities](https://dv.tasshack.com/guide/entities/map-entities) and [room entities](https://dv.tasshack.com/guide/entities/room-entities).
- [Piotr map-card options and action handling](https://github.com/PiotrMachowski/lovelace-xiaomi-vacuum-map-card/blob/58242a97918fed2fa0dc47b0ddb692a14e162cbd/README.md).
