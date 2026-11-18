# Plant sensor recovery

The care integration marks a stagnant or invalid measurement as unreliable. The
host controller responds to that persisted incident, without changing calibration
or making watering decisions.

## Recovery sequence

The Ubuntu user timer checks once a minute. Home Assistant credentials remain on
Odroid; the controller receives only the four relevant entities and bridge health.

1. Request a fresh physical ADC reading and refresh the HA source.
2. After five minutes, repeat the physical reading and check the care state.
3. If both physical requests failed, restart only `ha-soil-moisture.service`
   once, then obtain another sample after five minutes.
4. If the care integration still reports the incident after the verification
   interval, start one saved OMP repair session. A healthy ADC beyond the wet
   calibration point is recorded as saturation and does not cause a service restart.

The integration alone confirms sustained recovery. An unavailable entity, a new
timestamp, a new packet or the existence of an OMP process never means repaired.
The controller requires an available care state and a physical sample at most
20 minutes old before accepting a recovered state.

## Installation

Install the same `scripts/host/ha_plant_sensor_recovery.py` on:

- Odroid: `/home/ultra/homeassistant/scripts/host/ha_plant_sensor_recovery.py`.
- Ubuntu: `/home/ultra/.local/share/ha-plant-sensor-recovery/ha_plant_sensor_recovery.py`.

Install the service and timer in Ubuntu's `~/.config/systemd/user/`, reload the
user manager and enable `ha-plant-sensor-recovery.timer`. Install only after the
care integration exposes the reliability contract below. All operations are quiet.

The existing SSH identity must reach `odroidn2`; a restart is restricted to
`root@odroidn2` and the soil service. The controller cannot reboot the host,
restart Home Assistant or reset shared integrations. The normal launcher,
authentication and approval policy still apply to the OMP session.

Expected SSH/API outages exit with status 75 and remain pending. The service's
`SuccessExitStatus=75` and `RestartPreventExitStatus=75` prevent the separate
generic service-failure repairer from creating an unrelated OMP session. Its next
timer tick retries observation. OMP sessions use transient units, which the
existing generic repairer already excludes.

## Reliability contract

`sensor.strelitsiia_poliv` exposes:

| Attribute | Meaning |
| --- | --- |
| `reliability_valid` | Whether care calculations can trust the measurement. |
| `reliability_reason` | Unchanged, saturated, stale, invalid or recovering. |
| `reliability_incident_started_at` | Persistent UTC epoch identifying the episode. |
| `last_sample_at` | UTC epoch of the physical sample, independently of HA writes. |
| `last_value_change_at` | Last actual numeric change. |
| `stagnant_seconds` | Duration of the unchanged value. |

Missing contract fields defer action. Invalid/future incident timestamps fail
closed. The incident identity uses the entity and persisted start timestamp, not
the current reason; changing reasons cannot create additional sessions.

## Persistence and launch receipts

Private state is under `~/.local/state/ha-plant-sensor-recovery/`. It is atomically
saved and guarded by an exclusive lock. A launch claim is committed before
dispatch. The stable unit name, rig host identity and saved session directory are
reconciled before a retry. A lost reply remains pending; a confirmed absence of
all launch identities retries the same incident with increasing backoff.

The host wrapper runs as a separate `Type=exec` transient service in
`omp.slice`, using the existing OMP memory limits. It stays alive until the rig
hosted session ends, with a 25-minute outer runtime limit and a 20-minute OMP
budget. The periodic monitor can finish without killing the repair session.
A draft report cannot end the service while OMP is still working. After a confirmed
host reboot, an unfinished root conversation can resume once using its exact saved
session file. A completed or stopped turn, a cancellation marker, multiple root
sessions or an uncertain process state prevents automatic resume. The same incident
never creates a replacement conversation after an interruption.

Status distinguishes scheduled/pending launch from observed OMP start. Each
incident keeps sanitized observations, actual remedies, its brief, saved OMP
session and resulting report. The brief forbids recalibrating merely to hide the
fault, physical watering, unrelated device control, sound and outbound messages.

Each run prints its log path and writes a private log under
`/tmp/ha-plant-sensor-recovery/`; only this controller's logs older than two days
are expired.

## Verification

Run the focused stdlib test file:

```sh
python3 tests/plant_recovery/test_recovery.py
```

It covers bounded first aid, healthy saturation, bridge-only restart, durable
deduplication, lost replies, crash-before-launch, deferred retry, state freshness,
recovery cancellation and OMP/report lifetime ordering. Full suites and
adversarial runs use the established CI or RunPod, not production hosts.
