# Plant reading reliability

The owner requires an explicit invalid-reading error whenever the displayed
measurement remains numerically unchanged for more than twelve hours. This applies
to 0%, 100%, and intermediate values. A clipped value can reflect a real physical
condition; the error means it no longer provides a trustworthy numerical moisture
estimate, not that a hardware failure has been proved. The twelve-hour threshold
is fixed; configuration cannot shorten or extend it.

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

New watering inference accepts trustworthy dry baselines at or below the dry
calibration. A watering event using invalid evidence, including a long 0% plateau,
is intentionally not inferred; manual or upstream watering reports remain valid.
It rejects a baseline already at or above the wet calibration, which previously
misclassified resistive-probe noise as watering. A cached automatic estimate is
retracted only when retained evidence proves it unsupported or it belongs to the
current invalid interval. Rejected automatic event timestamps remain in a bounded
retention list so rescanning retained samples cannot recreate them after recovery.
Manual watering records are preserved. Persisted invalid intervals also quarantine
all inference evidence from the untrusted plateau start or invalid numeric
measurement through demonstrated recovery, including
recovery samples that could otherwise create a new automatic event after the fault
clears. Intervals are retained for the same fourteen-day inference window.
An absent physical report contains no new numeric evidence to quarantine. A brief
missing poll therefore preserves previously trustworthy trend and wet history
once recovery is confirmed. Real gaps over the freshness limit still break
continuity through the existing sample-gap checks.

Forecasts and prolonged-wet estimates use only the contiguous trustworthy history
after the most recent invalid interval. A post-recovery confirmation flag clears
once the normal sample window is sufficient. Recorder becoming available can
restore a recent stable value through independent samples without requiring it to
change again. Missing startup states are kept untrusted without opening a new
latched incident until HA reaches `CoreState.running` (including its starting
phase); known old plateaus and existing incidents still
fault immediately. Persistent error notices are reason-neutral to avoid stale
explanations or repeated mobile clears; the card and Alice show the current reason.

## Review resolution

The first independent review identified lower-calibration watering rejection,
source-change state leakage, needless elapsed-age state writes, and a missing
Recorder initial-state bound. These are covered by focused regressions and fixed.
The native role reports also identified recovery without Recorder, matching
replacement-source history, and revoked inference reappearing after recovery.
Focused regressions cover these paths.
The second review found legacy short-window samples being mistaken for historic
bootstrap evidence, old source readiness leaking into replacements, inference from
fault-period evidence after recovery, and premature renewed dry warnings during wet
recovery. These paths now have dedicated regressions. The card always requests a
manual substrate check and uses physical sample timestamps only. Recovery away from
a clipped baseline uses a recovery message rather than claiming the old boundary
is still the current value.

Existing mobile clear/re-arm routing is retained by explicit deployment scope; new
error pushes are not introduced. The stricter recovery confirmation is intentional.
`stagnant_seconds` is a snapshot at the last state publication; live consumers use
`last_value_change_at` for the current duration without forcing per-minute writes.

Its proposal to exempt a persistent 0% value from error contradicts the owner's
explicit rule above. The implementation keeps the error, identifies lower
clipping accurately, and preserves the earlier confirmed dry warning as context.

The separately delivered deterministic recovery controller operates on the persisted
incident identity, attempts bounded physical remeasurement and supported recovery
first, and starts one tracked OMP session only when these measures do not resolve
the incident. It never invents calibration points or starts automatic irrigation.

The canonical review of checkpoint c35f8f0 found the distinction between
`CoreState.starting` and fully running, over-quarantining absent physical reports,
and a configurable threshold conflicting with the owner requirement. The follow-up
uses the real running state, preserves trustworthy history across a brief missing
poll while retaining long-gap and frozen-incident checks, and fixes the threshold
at twelve hours. Behavioral regressions cover each case.
