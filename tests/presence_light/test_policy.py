"""Behavioral acceptance tests for the pure presence-light policy."""

from __future__ import annotations

import importlib
import unittest
from typing import Any


class PolicyTests(unittest.TestCase):
    """Exercise deterministic visit, profile, and suppression behavior."""

    def make(self, **overrides: Any) -> Any:
        module = importlib.import_module("custom_components.presence_light.policy")
        p = module.Policy(module.Config(**overrides))
        p.observe_light(on=False, brightness=0)
        return p

    def occupy(self, p, now=0) -> Any:
        p.observe_presence(occupied=True, now=now)
        return p.tick(now, 1000 + now, 720)

    def vacant(self, p, now) -> Any:
        p.observe_presence(occupied=False, now=now)
        return p.tick(now + p.config.vacancy_seconds, 1000 + now, 720)

    def test_profile_entry(self) -> None:
        command = self.occupy(self.make())
        self.assertTrue(command.on)
        self.assertEqual((command.brightness, command.kelvin), (179, 4000))

    def test_short_absence_preserves_confirmed_entry_profile(self) -> None:
        p = self.make(vacancy_seconds=60)
        p.observe_presence(occupied=True, now=0)
        entry = p.tick(0, 1000, 1198)
        p.observe_light(on=True, brightness=entry.brightness, kelvin=entry.kelvin)
        p.accepted(entry)
        intent = p.intent_revision
        p.observe_presence(occupied=False, now=180)
        self.assertIsNone(p.tick(180, 1180, 1201))
        p.observe_presence(occupied=True, now=185)
        self.assertIsNone(p.tick(185, 1185, 1201))
        self.assertEqual(p.entry_profile, p.config.day)
        self.assertEqual(p.intent_revision, intent)
        self.assertTrue(p.visit_open)

    def test_minimum_and_original_visit_are_independent(self) -> None:
        p = self.make()
        self.occupy(p)
        p.manual_off(0, 1000)
        self.assertFalse(p.tick(600, 1600, 720).on)
        self.vacant(p, 601)
        self.assertFalse(p.suppressed)

    def test_early_exit_does_not_shorten_minimum(self) -> None:
        p = self.make()
        self.occupy(p)
        p.manual_off(0, 1000)
        self.vacant(p, 30)
        p.tick(299, 1299, 720)
        self.assertTrue(p.suppressed)
        p.tick(300, 1300, 720)
        self.assertFalse(p.suppressed)

    def test_second_visit_can_light_at_original_deadline(self) -> None:
        p = self.make()
        self.occupy(p)
        p.manual_off(0, 1000)
        self.vacant(p, 30)
        self.occupy(p, 120)
        self.assertFalse(p.tick(299, 1299, 720).on)
        self.assertTrue(p.tick(300, 1300, 720).on)

    def test_repeated_off_restarts_minimum_even_already_off(self) -> None:
        p = self.make()
        self.occupy(p)
        p.manual_off(0, 1000)
        self.vacant(p, 30)
        p.manual_off(250, 1250)
        p.tick(300, 1300, 720)
        self.assertTrue(p.suppressed)
        p.tick(550, 1550, 720)
        self.assertFalse(p.suppressed)

    def test_unknown_breaks_continuous_absence(self) -> None:
        p = self.make()
        self.occupy(p)
        p.manual_off(0, 1000)
        p.observe_presence(occupied=False, now=301)
        p.observe_presence(occupied=None, now=310)
        p.tick(350, 1350, 720)
        self.assertFalse(p.original_visit_done)
        p.observe_presence(occupied=False, now=351)
        p.tick(365, 1365, 720)
        self.assertTrue(p.suppressed)
        p.tick(366, 1366, 720)
        self.assertFalse(p.suppressed)

    def test_restart_never_invents_exit(self) -> None:
        p = self.make()
        self.occupy(p)
        p.manual_off(0, 1000)
        restored = self.make()
        restored.restore(p.snapshot(5, 1005), 0, 2000)
        restored.tick(600, 2600, 720)
        self.assertTrue(restored.suppressed)
        self.vacant(restored, 601)
        self.assertFalse(restored.suppressed)

    def test_restart_completed_visit_releases_expired_deadline(self) -> None:
        p = self.make()
        self.occupy(p)
        p.manual_off(0, 1000)
        self.vacant(p, 30)
        restored = self.make()
        restored.restore(p.snapshot(50, 1050), 0, 1400)
        self.occupy(restored)
        self.assertFalse(restored.suppressed)

    def test_manual_brightness_is_held_until_vacancy(self) -> None:
        p = self.make()
        self.occupy(p)
        p.observe_light(on=True, brightness=200)
        p.manual_on(5, 90, 2700)
        self.assertEqual(p.tick(6, 1006, 1430).brightness, 90)
        p.observe_light(on=True, brightness=90)
        self.vacant(p, 10)
        self.assertFalse(p.manual_hold)
        self.assertEqual(p.tick(925, 1925, 1430).brightness, 46)

    def test_night_fade_progresses_to_minimum_without_brightening(self) -> None:
        p = self.make()
        p.observe_light(on=True, brightness=13)
        self.vacant(p, 0)
        self.assertEqual(p.tick(915, 1915, 60).brightness, 7)
        self.assertFalse(p.tick(1815, 2815, 60).on)
        p = self.make()
        p.observe_light(on=True, brightness=1)
        self.vacant(p, 0)
        self.assertEqual(p.tick(915, 1915, 60).brightness, 1)

    def test_unknown_and_reentry_invalidate_final_off(self) -> None:
        for presence in (None, True):
            p = self.make()
            p.observe_light(on=True, brightness=100)
            self.vacant(p, 0)
            old = p.tick(1815, 2815, 720)
            p.observe_presence(occupied=presence, now=1815)
            self.assertNotEqual(old.generation, p.generation)
            current = p.tick(1816, 2816, 720)
            self.assertTrue(current is None if presence is None else current.on)

    def test_approach_zero_three_ten_thirtyfive_percent(self) -> None:
        for initial, expected in ((0, None), (8, 26), (26, 26), (89, 89)):
            p = self.make()
            p.observe_light(on=initial > 0, brightness=initial)
            self.vacant(p, 0)
            p.observe_approach(active=True, _now=20)
            command = p.tick(20, 1020, 720)
            self.assertEqual(command.brightness if command else None, expected)

    def test_confirmed_entry_takes_priority_over_approach(self) -> None:
        p = self.make()
        p.observe_light(on=True, brightness=60)
        self.vacant(p, 0)
        p.observe_approach(active=True, _now=20)
        self.assertEqual(p.tick(20, 1020, 720).brightness, 60)
        p.observe_presence(occupied=True, now=21)
        command = p.tick(21, 1021, 720)
        self.assertEqual((command.brightness, command.kelvin), (179, 4000))
        self.assertEqual(command.reason, "entry")
        self.assertEqual(p.mode, "occupied")

    def test_missing_brightness_waits_without_dimming_then_turns_off(self) -> None:
        for brightness in (None, 0):
            with self.subTest(brightness=brightness):
                p = self.make()
                p.observe_light(on=True, brightness=brightness)
                self.assertIsNone(self.vacant(p, 0))
                self.assertEqual(p.mode, "waiting_brightness")
                self.assertIsNone(p.tick(1814, 2814, 720))
                command = p.tick(1815, 2815, 720)
                self.assertFalse(command.on)
                self.assertEqual(command.reason, "vacancy_off")

    def test_recovered_brightness_starts_full_fade_at_observed_level(self) -> None:
        p = self.make()
        p.observe_light(on=True, brightness=None)
        self.vacant(p, 0)
        p.observe_light(on=True, brightness=60)
        command = p.tick(915, 1915, 720)
        self.assertEqual(command.brightness, 60)
        self.assertEqual(p.tick(1815, 2815, 720).brightness, 31)
        self.assertFalse(p.tick(2715, 3715, 720).on)

    def test_approach_exit_restarts_from_observed_level(self) -> None:
        p = self.make()
        p.observe_light(on=True, brightness=80)
        self.vacant(p, 0)
        p.observe_approach(active=True, _now=500)
        p.tick(500, 1500, 720)
        p.observe_light(on=True, brightness=70)
        p.observe_approach(active=False, _now=600)
        self.assertEqual(p.tick(600, 1600, 720).brightness, 70)
        self.assertTrue(p.tick(2399, 3399, 720).on)
        self.assertFalse(p.tick(2400, 3400, 720).on)

    def test_approach_cannot_override_manual_off(self) -> None:
        p = self.make()
        self.occupy(p)
        p.observe_light(on=True, brightness=8)
        p.manual_off(1, 1001)
        p.observe_approach(active=True, _now=2)
        self.assertFalse(p.tick(2, 1002, 720).on)

    def test_unavailable_light_receives_no_command(self) -> None:
        p = self.make()
        self.occupy(p)
        p.observe_light(on=None, brightness=None)
        self.assertIsNone(p.tick(100, 1100, 720))

    def test_profiles_and_validation(self) -> None:
        p = self.make()
        self.assertEqual(p.config.profile(360).brightness, 179)
        self.assertEqual(p.config.profile(1200).brightness, 51)
        self.assertEqual(p.config.profile(1380).brightness, 13)
        self.assertEqual(p.config.profile(10).kelvin, 0)
        with self.assertRaises(ValueError):
            self.make(step_seconds=0)

    def test_restored_manual_hold_does_not_turn_on_without_new_intent(self) -> None:
        p = self.make()
        p.manual_on(0, 50, 2700)
        restored = self.make()
        restored.restore(p.snapshot(0, 1000), 0, 1010)
        self.assertIsNone(restored.tick(1, 1011, 720))
        self.assertTrue(restored.manual_hold)

    def test_bare_manual_on_does_not_invent_full_brightness(self) -> None:
        p = self.make()
        p.manual_on(0, None, None)
        self.assertIsNone(p.tick(0, 1000, 720).brightness)

    def test_pending_entry_survives_sensor_and_actuator_outages(self) -> None:
        p = self.make()
        p.observe_light(on=None, brightness=None)
        p.observe_presence(occupied=True, now=0)
        self.assertIsNone(p.tick(0, 1000, 720))
        p.observe_presence(occupied=None, now=1)
        p.observe_presence(occupied=True, now=2)
        p.observe_light(on=False, brightness=0)
        command = p.tick(3, 1003, 720)
        self.assertTrue(command.on)
        self.assertEqual(command.reason, "entry")
