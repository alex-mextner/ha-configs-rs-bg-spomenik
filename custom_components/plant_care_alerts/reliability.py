"""Persistent evidence of numeric changes, separate from received packet times."""
from __future__ import annotations

import math

KEYS = (
    "reliability_valid", "reliability_reason", "reliability_incident_started_at",
    "reliability_incident_reason", "reliability_incident_value",
    "reliability_incident_raw", "reliability_incident_value_changed_at",
    "last_value_change_at", "last_observed_value", "last_source_change_at",
    "last_source_value", "reliability_last_sample_at", "stagnant_seconds",
    "recovery_started_at", "recovery_sample_at", "recovery_sample_count",
    "recovery_values", "recovery_raw_values", "reliability_recovered_at",
)


def number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def history_clock(points, now, *, maximum=None):
    """Ignore repeated/restored states and outages without inventing a new change."""
    valid = {}
    for point in points:
        try:
            stamp, value = number(point[0]), number(point[1])
        except (TypeError, IndexError):
            continue
        if (stamp is not None and value is not None and stamp <= now
                and (maximum is None or 0 <= value <= maximum)):
            valid.setdefault(stamp, value)
    value = changed = None
    for stamp, current in sorted(valid.items()):
        if current != value:
            value, changed = current, stamp
    return value, changed


def assess(previous, reading, now, settings):
    """Latch a fault until independent healthy samples demonstrate recovery."""
    same_source = ("source_identity" not in previous
                   or previous.get("source_identity") == reading.get("source_identity"))
    state = {key: previous.get(key) if same_source else None for key in KEYS}
    value, stamp = number(reading.get("moisture")), number(reading.get("sample_at"))
    raw = number(reading.get("raw_source_value"))
    stale = settings.get("stale_seconds", 1200)
    frozen = settings.get("unchanged_seconds", 43200)

    history_matches = same_source or (
        previous.get("value_history_source") == reading.get("source_identity")
    )
    if state.get("last_value_change_at") is None and history_matches:
        old_value, changed = history_clock(
            previous.get("value_history", previous.get("samples", [])), now, maximum=100
        )
        if changed is not None:
            state.update(last_observed_value=old_value, last_value_change_at=changed)
    if state.get("last_source_change_at") is None and same_source:
        old_raw, changed = history_clock(previous.get("adc_samples", []), now)
        if changed is not None:
            state.update(last_source_value=old_raw, last_source_change_at=changed)

    reason = None
    if (value is None or not 0 <= value <= 100 or stamp is None
            or stamp > now + 60 or reading.get("source_invalid", False)):
        reason = "invalid_sample"
    elif now - stamp > stale:
        reason = "stale"

    history_missing = reading.get("history_ready") is False and state.get("last_value_change_at") is None
    previous_stamp = number(state.get("reliability_last_sample_at"))
    new_sample = reason is None and (previous_stamp is None or stamp > previous_stamp)
    if reason is None and previous_stamp is not None and stamp < previous_stamp:
        reason = "invalid_sample"
        new_sample = False

    if new_sample:
        if state.get("last_observed_value") != value:
            if state.get("last_observed_value") is not None or not history_missing:
                state["last_value_change_at"] = stamp
            state["last_observed_value"] = value
        if raw is not None and state.get("last_source_value") != raw:
            state.update(last_source_value=raw, last_source_change_at=stamp)
        state["reliability_last_sample_at"] = stamp

    if reason is None and history_missing and state.get("last_value_change_at") is None:
        reason = "history_unavailable"
    changed = number(state.get("last_value_change_at"))
    raw_changed = number(state.get("last_source_change_at"))
    state["stagnant_seconds"] = max(0, now - changed) if changed is not None else None
    if reason is None and changed is not None and now - changed > frozen:
        reason = "saturated" if value == 100 else "lower_saturation" if value == 0 else "unchanged"
    if (reason is None and raw is not None and raw_changed is not None
            and now - raw_changed > frozen):
        reason = "raw_unchanged"

    incident = number(state.get("reliability_incident_started_at"))
    if reason is not None:
        if incident is None:
            state.update(
                reliability_incident_started_at=now,
                reliability_incident_reason=reason,
                reliability_incident_value=value,
                reliability_incident_raw=raw,
                reliability_incident_value_changed_at=changed,
            )
        # A startup transport fault may reveal an older frozen-value fault once
        # history arrives. Preserve the incident ID but strengthen recovery.
        frozen_causes = ("unchanged", "saturated", "lower_saturation", "raw_unchanged")
        if reason in frozen_causes and state.get("reliability_incident_reason") not in frozen_causes:
            state.update(reliability_incident_reason=reason,
                         reliability_incident_value=value, reliability_incident_raw=raw,
                         reliability_incident_value_changed_at=changed)
        state.update(reliability_valid=False, reliability_reason=reason,
                     recovery_started_at=None, recovery_sample_at=None,
                     recovery_sample_count=0, recovery_values=[], recovery_raw_values=[])
        return state

    if incident is not None:
        original = state.get("reliability_incident_reason")
        needs_change = original in ("unchanged", "saturated", "lower_saturation", "raw_unchanged", "history_unavailable")
        index_ok = not needs_change or (
            0 < value < 100 and value != state.get("reliability_incident_value")
        )
        raw_ok = (not needs_change or raw is None
                  or raw != state.get("reliability_incident_raw"))
        if not index_ok or not raw_ok:
            state.update(reliability_valid=False, reliability_reason=original,
                         recovery_started_at=None, recovery_sample_at=None,
                         recovery_sample_count=0, recovery_values=[], recovery_raw_values=[])
            return state

        if new_sample:
            recovery_last = number(state.get("recovery_sample_at"))
            if recovery_last is None or stamp - recovery_last > stale:
                state.update(recovery_started_at=stamp, recovery_sample_count=0,
                             recovery_values=[], recovery_raw_values=[])
            state["recovery_sample_count"] = (state.get("recovery_sample_count") or 0) + 1
            state["recovery_sample_at"] = stamp
            state["recovery_values"] = sorted(set([*(state.get("recovery_values") or []), value]))
            if raw is not None:
                state["recovery_raw_values"] = sorted(set([*(state.get("recovery_raw_values") or []), raw]))
        varied = not needs_change or (
            len(state.get("recovery_values") or []) >= 2
            and (raw is None or len(state.get("recovery_raw_values") or []) >= 2)
        )
        recovered = (
            (state.get("recovery_sample_count") or 0) >= 3
            and stamp - (state.get("recovery_started_at") or stamp) >= 600 and varied
        )
        if not recovered:
            state.update(reliability_valid=False, reliability_reason="recovering")
            return state
        state.update(reliability_incident_started_at=None, reliability_incident_reason=None,
                     reliability_recovered_at=now, recovery_sample_count=0,
                     recovery_values=[], recovery_raw_values=[])

    state.update(reliability_valid=True, reliability_reason=None)
    return state
