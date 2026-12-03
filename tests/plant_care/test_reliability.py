"""Bounded regression tests for real timestamps, frozen values and saturation."""
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "_plant_reliability_test"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT / "custom_components/plant_care_alerts")]
sys.modules[PACKAGE] = package


def load(name):
    spec = importlib.util.spec_from_file_location(
        PACKAGE + "." + name, ROOT / "custom_components/plant_care_alerts" / (name + ".py")
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


state_machine = load("state_machine")
analytics = load("analytics")
START = 1794538800.0


def sample(at, value=100, raw=350):
    return dict(source_identity="sensor.soil", moisture=value,
                raw_source_value=raw, sample_at=at, dry_threshold=25,
                has_sensor=True)


def plateau():
    record = {}
    for offset in range(0, 12 * 3600 + 1, 300):
        record = state_machine.evaluate(record, sample(START + offset), START + offset)
    return record


class ReliabilityTests(unittest.TestCase):
    def test_twelve_hours_is_boundary_and_fresh_repeats_do_not_reset(self):
        record = plateau()
        self.assertNotEqual(record["status"], "sensor_error")
        now = START + 12 * 3600 + 1
        record = state_machine.evaluate(record, sample(now), now)
        self.assertEqual(record["status"], "sensor_error")
        self.assertEqual(record["last_value_change_at"], START)
        self.assertEqual(record["reliability_reason"], "saturated")
        self.assertIsNone(record["moisture"])

    def test_constant_midrange_is_not_accepted_as_fresh_healthy(self):
        record = {}
        for offset in range(0, 12 * 3600 + 301, 300):
            now = START + offset
            record = state_machine.evaluate(record, sample(now, 50, 150), now)
        self.assertEqual(record["status"], "sensor_error")
        self.assertEqual(record["reliability_reason"], "unchanged")

    def test_restart_and_unavailable_do_not_reset_numeric_change_clock(self):
        record = plateau()
        record = json.loads(json.dumps(record))
        now = START + 12 * 3600 + 301
        record = state_machine.evaluate(record, sample(now, None, None), now)
        record = state_machine.evaluate(record, sample(now + 300), now + 300)
        self.assertEqual(record["status"], "sensor_error")
        self.assertEqual(record["last_value_change_at"], START)

    def test_one_glitch_does_not_clear_incident(self):
        now = START + 12 * 3600 + 300
        record = state_machine.evaluate(plateau(), sample(now), now)
        incident = record.get("reliability_incident_started_at")
        record = state_machine.evaluate(record, sample(now + 300, 80, 190), now + 300)
        self.assertEqual(record["status"], "sensor_error")
        record = state_machine.evaluate(record, sample(now + 600), now + 600)
        self.assertEqual(record["status"], "sensor_error")
        self.assertEqual(record["reliability_incident_started_at"], incident)

    def test_three_physical_changed_samples_over_ten_minutes_restore(self):
        now = START + 12 * 3600 + 300
        record = state_machine.evaluate(plateau(), sample(now), now)
        for offset, value, raw in [(300, 80, 190), (600, 79, 188)]:
            record = state_machine.evaluate(record, sample(now + offset, value, raw), now + offset)
            self.assertEqual(record["status"], "sensor_error")
        record = state_machine.evaluate(record, sample(now + 900, 78, 187), now + 900)
        self.assertNotEqual(record["status"], "sensor_error")
        self.assertTrue(record["reliability_valid"])

    def test_duplicate_timestamp_cannot_count_as_recovery(self):
        now = START + 12 * 3600 + 300
        record = state_machine.evaluate(plateau(), sample(now), now)
        for offset in [300, 600, 900]:
            record = state_machine.evaluate(record, sample(now + 300, 80, 190), now + offset)
        self.assertEqual(record["status"], "sensor_error")

    def test_future_and_nan_are_errors(self):
        for reading in [sample(START + 600), sample(START, float("nan"))]:
            record = state_machine.evaluate({}, reading, START)
            self.assertEqual(record["status"], "sensor_error")
            self.assertFalse(record.get("reliability_valid", True))

    def test_saturated_raw_noise_does_not_infer_watering(self):
        points = [[START + i * 300, v] for i, v in enumerate([385, 370, 376, 458, 438, 440, 378])]
        result = analytics.analyze({}, points, points[-1][0], calibration=[67, 221])
        self.assertIsNone(result.get("last_watering_at"))

    def test_real_dry_to_wet_rise_can_infer_watering(self):
        points = [[START + i * 300, v] for i, v in enumerate([70, 72, 71, 160, 165, 170])]
        result = analytics.analyze({}, points, points[-1][0], calibration=[67, 221])
        self.assertEqual(result.get("last_watering_at"), points[3][0])

    def test_recorder_bootstrap_ignores_outages_and_restored_equal_values(self):
        now = START + 5 * 86400
        previous = {"value_history": [[START, 100], [START + 86400, None],
                                      [START + 86400 + 300, 100], [now - 300, 100]]}
        result = state_machine.evaluate(previous, sample(now), now)
        self.assertEqual(result["status"], "sensor_error")
        self.assertEqual(result["last_value_change_at"], START)

    def test_stale_history_cannot_create_a_watering_event(self):
        points = [[START + i * 300, v] for i, v in enumerate([70, 72, 71, 160, 165, 170])]
        result = analytics.analyze({}, points, points[-1][0] + 86400, calibration=[67, 221])
        self.assertIsNone(result.get("last_watering_at"))

    def test_previous_auto_estimate_from_saturated_noise_is_retracted(self):
        points = [[START + i * 300, v] for i, v in enumerate([385, 370, 376, 458, 438, 440, 378])]
        previous = {"last_watering_at": points[3][0], "last_watering_source": "auto"}
        result = analytics.analyze(previous, points, points[-1][0], calibration=[67, 221])
        self.assertIsNone(result.get("last_watering_at"))
        self.assertEqual(result.get("untrusted_last_watering_at"), points[3][0])

    def test_manual_watering_record_survives_invalid_source(self):
        points = [[START + i * 300, v] for i, v in enumerate([385, 370, 376, 458, 438, 440, 378])]
        previous = {"last_watering_at": "2026-11-03", "last_watering_source": "user_report"}
        result = analytics.analyze(previous, points, points[-1][0], calibration=[67, 221])
        self.assertEqual(result["last_watering_at"], "2026-11-03")

    def test_failed_history_bootstrap_does_not_grant_twelve_new_hours(self):
        reading = sample(START)
        reading["history_ready"] = False
        result = state_machine.evaluate({}, reading, START)
        self.assertEqual(result["status"], "sensor_error")
        self.assertEqual(result["reliability_reason"], "history_unavailable")
        self.assertIsNone(result.get("last_value_change_at"))

    def test_startup_stale_cause_upgrades_to_frozen_without_new_incident(self):
        now = START + 12 * 3600 + 1800
        record = state_machine.evaluate(plateau(), sample(now - 1800), now)
        incident = record.get("reliability_incident_started_at")
        record = state_machine.evaluate(record, sample(now + 300), now + 300)
        record = state_machine.evaluate(record, sample(now + 600, 99, 210), now + 600)
        for offset in [900, 1200, 1500]:
            record = state_machine.evaluate(record, sample(now + offset), now + offset)
        self.assertEqual(record["status"], "sensor_error")
        self.assertEqual(record["reliability_incident_started_at"], incident)
        self.assertEqual(record["reliability_incident_reason"], "saturated")

    def test_replacement_source_does_not_inherit_old_incident_on_next_read(self):
        now = START + 12 * 3600 + 300
        record = state_machine.evaluate(plateau(), sample(now), now)
        first = dict(sample(now + 300, 60, 170), source_identity="sensor.new")
        record = state_machine.evaluate(record, first, now + 300)
        record = state_machine.evaluate(record, dict(first, sample_at=now + 600), now + 600)
        self.assertTrue(record["reliability_valid"])
        self.assertIsNone(record.get("reliability_incident_started_at"))

    def test_watering_from_below_dry_calibration_is_not_rejected(self):
        points = [[START + i * 300, v] for i, v in enumerate([67, 66, 65, 160, 165, 170])]
        result = analytics.analyze({}, points, points[-1][0], calibration=[67, 221])
        self.assertEqual(result.get("last_watering_at"), points[3][0])

    def test_owner_twelve_hour_rule_also_flags_lower_clipping(self):
        record = {}
        for offset in range(0, 12 * 3600 + 301, 300):
            now = START + offset
            record = state_machine.evaluate(record, sample(now, 0, 60 + (offset % 600) / 100), now)
        self.assertEqual(record["status"], "sensor_error")
        self.assertEqual(record.get("reliability_reason"), "lower_saturation")
        self.assertIsNotNone(record["due_since"])

    def test_live_changes_can_establish_recovery_without_recorder(self):
        record = {}
        for offset, value, raw in [(0, 50, 150), (300, 49, 149), (600, 48, 148), (900, 47, 147)]:
            reading = dict(sample(START + offset, value, raw), history_ready=False)
            record = state_machine.evaluate(record, reading, START + offset)
        self.assertTrue(record["reliability_valid"])
        self.assertNotEqual(record["status"], "sensor_error")

    def test_replacement_bootstraps_its_own_old_constant_history(self):
        now = START + 5 * 86400
        previous = {"source_identity": "sensor.old", "value_history_source": "sensor.new",
                    "value_history": [[START, 100], [now - 300, 100]]}
        reading = dict(sample(now), source_identity="sensor.new")
        record = state_machine.evaluate(previous, reading, now)
        self.assertEqual(record["status"], "sensor_error")
        self.assertEqual(record["last_value_change_at"], START)

    def test_rejected_auto_evidence_does_not_revive_after_recovery(self):
        points = [[START + i * 300, v] for i, v in enumerate([70, 72, 71, 160, 160, 160])]
        previous = analytics.analyze({}, points, points[-1][0], calibration=[67, 221])
        previous = analytics.analyze(previous, points, points[-1][0], calibration=[67, 221],
                                     reliable=False, unreliable_since=points[3][0])
        recovered = analytics.analyze(previous, points, points[-1][0], calibration=[67, 221])
        self.assertIsNone(recovered.get("last_watering_at"))
        self.assertIn(points[3][0], recovered.get("rejected_watering_events", []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
