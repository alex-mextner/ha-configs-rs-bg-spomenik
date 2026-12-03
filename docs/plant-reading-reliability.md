# Plant reading reliability

The owner requires an explicit invalid-reading error whenever the displayed
measurement remains numerically unchanged for more than twelve hours. This applies
to 0%, 100%, and intermediate values. A clipped value can reflect a real physical
condition; the error means it no longer provides a trustworthy numerical moisture
estimate, not that a hardware failure has been proved.

The companion persists the last real numeric change independently of physical
sample timestamps. Identical fresh reports, HA restarts, and unavailable/restored
states do not restart the twelve-hour clock. Recorder bootstrap includes the state
at the beginning of its bounded fourteen-day history. Unavailable history fails
closed and retries with bounded backoff; previously persisted change times remain
usable. Independent fresh numeric changes can also establish recovery when
Recorder is unavailable; a repeated initial value never starts a new healthy
twelve-hour grace period.

A fault hides the numeric moisture estimate and disables new watering inference,
forecasts, and current-condition voice reminders. Previously confirmed dry warnings
remain in the record and are explicitly labelled as historical on the card. The
user is told to check the substrate manually. Lower clipping is identified
separately and does not claim the soil is wet or the hardware is broken.

A transient recovery cannot clear the fault. Recovery needs three independent
physical reports spanning ten minutes; frozen-value incidents additionally require
varied values away from the frozen/clipped baseline and varied raw measurements.
If a startup transport error later reveals a frozen-value incident, its identity
is preserved and the recovery requirement becomes stricter.

New watering inference accepts dry baselines at or below the dry calibration.
It rejects a baseline already at or above the wet calibration, which previously
misclassified resistive-probe noise as watering. A cached automatic estimate is
retracted only when retained evidence proves it unsupported or it belongs to the
current invalid interval. Rejected automatic event timestamps remain in a bounded
retention list so rescanning retained samples cannot recreate them after recovery.
Manual watering records are preserved.

## Review resolution

The first independent review identified lower-calibration watering rejection,
source-change state leakage, needless elapsed-age state writes, and a missing
Recorder initial-state bound. These are covered by focused regressions and fixed.
The native role reports also identified recovery without Recorder, matching
replacement-source history, and revoked inference reappearing after recovery.
Focused regressions cover these paths.
Its proposal to exempt a persistent 0% value from error contradicts the owner's
explicit rule above. The implementation keeps the error, identifies lower
clipping accurately, and preserves the earlier confirmed dry warning as context.

The deterministic recovery controller is documented in
[plant-sensor-recovery.md](plant-sensor-recovery.md). It operates on the persisted
incident identity, attempts bounded physical remeasurement and supported recovery
first, and starts one tracked OMP session only when these measures do not resolve
the incident. It never invents calibration points or starts automatic irrigation.
