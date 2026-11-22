# Bedroom heater

The two UI-editable automations in `automations.yaml` control `switch.grelka`.
They use `sensor.ekf_connect_ir_temperatura` in the living room, as selected by
the owner; this does not measure the bedroom itself.

## Start and stop rules

- At 10:15 in Home Assistant's configured time zone (`Europe/Belgrade`, verified
  through the live configuration API on 2026-11-22), start only
  when the EKF reading is finite and strictly below 20 °C, the relay is off, and
  either `person.ultra` or `person.lena` has been continuously `home` for five
  minutes. The presence check is at 10:15; it does not defer or retry that day's
  start when someone reaches five minutes later. An HA restart within the last
  five minutes before 10:15 also skips that start because the person state's
  continuous-home interval has restarted.
- A confirmed `off` → `on` transition, including a manual activation, records
  its original transition time plus 20 minutes in
  `input_datetime.bedroom_heater_off_deadline`.
- Stop at that deadline, when EKF crosses strictly above 25 °C, or if an active
  cycle has an invalid temperature or a missing, expired or implausible deadline.
  Exactly 25 °C does not trigger the temperature cutoff. Presence never prevents
  shutdown.

## Recovery

The date/time helper is defined in `packages/bedroom_heater.yaml` **without an
`initial` value**, so Home Assistant restores the saved cutoff. Startup,
automation reload, relay availability recovery and a 30-second watchdog recheck
an active cycle. They do not write a new deadline. A missed deadline is handled
when Home Assistant and the relay are reachable again; this is not a hardware
cutoff while Home Assistant is offline. Recovery preserves the remaining time
only while EKF provides a finite reading. If that sensor is still unavailable
when the relay reconnects, the heater is switched off immediately; the morning
start is not retried. A sensor dropout during heating also ends that cycle.

Arming and checking run in one short queued automation. A relay-transition
snapshot is evaluated before queueing; obsolete runs cannot affect a newer
relay cycle. The cutoff is computed from the event time, not the eventual queue
execution time. Invalid or nonfinite readings fail closed. No arbitrary reading
age limit is imposed on a Tuya sensor that can report only on changes.

## Verification

`python3 tests/test_bedroom_heater_automation.py` runs bounded isolated tests
against the real YAML, rendering its Jinja templates and interpreting its
conditions and service sequences. These tests do not contact Home Assistant or
operate a device. They cover temperature and five-minute presence boundaries,
manual cycles, recovery, expired deadlines and stale queued events; they model
the relevant HA behavior rather than running the full HA event loop.

The 2026-11-22 deployment separately validated the two objects with the installed
HA 2026.9.3 schemas, checked the native queue/event-dispatch implementation,
reloaded the input_datetime and automation domains, and read back saved config
and live states. These were deployment checks performed through the HA API and
installed Python modules, not a new deployment command in this repository.
Evidence is recorded in [issue 164](https://github.com/alex-mextner/ha-configs-rs-bg-spomenik/issues/164).

References: [input_datetime restoration](https://www.home-assistant.io/integrations/input_datetime/),
[time triggers](https://www.home-assistant.io/triggers/time/),
[queued automation mode](https://www.home-assistant.io/docs/automation/modes/).
