"""Atomic exposure preservation and installation-bound alias identities."""

# Existing tests use nonpackage unittest discovery and top-level imports.
# Preserve real unittest assertions without adding another test framework.
# ruff: noqa: PT009, PT027, INP001
import copy
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "custom_components/kodi_media_control/guard.py"
MOVIE = "script.kodi_movie_on_projector"
SERIES = "script.kodi_series_on_projector"


class MediaControlTests(unittest.TestCase):
    """Exercise the real synchronous guard against mutable live entries."""

    def setUp(self) -> None:
        self.assertTrue(SOURCE.is_file(), "Atomic live-entry guard is missing")
        spec = importlib.util.spec_from_file_location(
            "media_control_guard_test", SOURCE
        )
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.smart = SimpleNamespace(
            entry_id="smart",
            domain="yandex_smart_home",
            disabled_by=None,
            data={
                "connection_type": "cloud",
                "cloud_instance": {
                    "id": "instance-local",
                    "token": "CLOUD-SECRET",
                    "password": "PASSWORD",
                },
            },
            options={
                "filter_source": "config_entry",
                "entry_aliases": False,
                "filter": {"include_entities": ["light.owner", "script.owner"]},
                "user_id": "owner-user",
                "future_option": {"keep": [1, 2]},
            },
        )
        self.station = SimpleNamespace(
            entry_id="station",
            domain="yandex_station",
            disabled_by=None,
            data={"cookie": "COOKIE-SECRET"},
            options={"retain": True},
        )
        self.entries = {"smart": self.smart, "station": self.station}
        self.writes = []
        self.states = {}
        self.control = self.module.ExposureControl(
            self.entries.get,
            self.update,
            self.states.get,
            {"domain": "yandex.com", "proxy": "http://proxy.invalid", "ssl": False},
            "smart",
        )
        for row in self.control.binding("smart")["exports"]:
            self.states[row["entity_id"]] = SimpleNamespace(
                attributes={
                    "kodi_media_script": row["script_id"],
                    "kodi_media_installation": row["installation"],
                }
            )

    def update(self, entry, *, options) -> None:
        self.writes.append(copy.deepcopy(options))
        entry.options = copy.deepcopy(options)

    def context(self) -> dict[str, Any]:
        return self.control.context("smart", "station")

    def test_context_omits_credentials_and_preserves_native_transport(self) -> None:
        result = self.context()
        text = repr(result)
        for secret in ("CLOUD-SECRET", "PASSWORD", "COOKIE-SECRET"):
            self.assertNotIn(secret, text)
        self.assertEqual(
            result["native_transport"],
            {
                "domain": "yandex.com",
                "proxy": "http://proxy.invalid",
                "ssl": False,
            },
        )
        self.assertEqual(result["provider"]["instance_id"], "instance-local")
        self.assertEqual(self.writes, [])

    def test_aliases_cannot_cross_two_installations_of_same_shared_skill(self) -> None:
        first = self.control.binding("smart")
        self.smart.data["cloud_instance"]["id"] = "instance-foreign"
        second = self.control.binding("smart")
        self.assertEqual(first["provider"]["skill_id"], second["provider"]["skill_id"])
        first_ids = {row["entity_id"] for row in first["exports"]}
        second_ids = {row["entity_id"] for row in second["exports"]}
        self.assertFalse(first_ids & second_ids)
        self.assertEqual(
            {row["script_id"] for row in first["exports"]}, {MOVIE, SERIES}
        )

    def test_addition_preserves_all_unrelated_live_options_and_order(self) -> None:
        before = copy.deepcopy(self.smart.options)
        result = self.control.expose("smart", "station", self.context()["revision"])
        added = [row["entity_id"] for row in self.control.binding("smart")["exports"]]
        expected = copy.deepcopy(before)
        expected["filter"]["include_entities"] += added
        self.assertEqual(self.smart.options, expected)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(result["status"], "complete")
        again = self.control.expose("smart", "station", self.context()["revision"])
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(len(self.writes), 1)

    def test_owner_options_edit_before_commit_is_never_overwritten(self) -> None:
        planned = self.context()["revision"]
        self.smart.options["user_id"] = "new-owner"
        self.smart.options["filter"]["include_entities"].append("switch.new-owner")
        live = copy.deepcopy(self.smart.options)
        with self.assertRaisesRegex(self.module.ControlError, "revision_conflict"):
            self.control.expose("smart", "station", planned)
        self.assertEqual(self.smart.options, live)
        self.assertEqual(self.writes, [])

    def test_provider_or_station_drift_rejects_the_planned_mutation(self) -> None:
        for entry, data, field in (
            (self.smart, self.smart.data["cloud_instance"], "token"),
            (self.station, self.station.data, "cookie"),
        ):
            with self.subTest(domain=entry.domain):
                planned = self.context()
                previous = copy.deepcopy(entry.data)
                options = copy.deepcopy(self.smart.options)
                data[field] = "changed"
                live_data = copy.deepcopy(entry.data)
                try:
                    current = self.context()
                    self.assertEqual(current["provider"], planned["provider"])
                    self.assertEqual(current["exports"], planned["exports"])
                    self.assertNotEqual(current["revision"], planned["revision"])
                    with self.assertRaisesRegex(
                        self.module.ControlError, "^exposure_revision_conflict$"
                    ):
                        self.control.expose("smart", "station", planned["revision"])
                    self.assertEqual(entry.data, live_data)
                    self.assertEqual(self.smart.options, options)
                    self.assertEqual(self.writes, [])
                finally:
                    entry.data = previous

    def test_unrestricted_yaml_and_complex_filters_are_not_converted(self) -> None:
        for options in (
            {},
            {"filter": {}},
            {"filter": {"include_entities": []}},
            {"filter": {"include_domains": ["script"]}},
            {"filter_source": "yaml", "filter": {"include_entities": ["light.owner"]}},
        ):
            with self.subTest(options=options):
                self.smart.options = copy.deepcopy(options)
                planned = self.context()["revision"]
                with self.assertRaises(self.module.ControlError):
                    self.control.expose("smart", "station", planned)
                self.assertEqual(self.smart.options, options)
        self.assertEqual(self.writes, [])

    def test_missing_or_replaced_alias_rejects_discovery_context(self) -> None:
        alias = next(iter(self.states))
        state = self.states.pop(alias)
        with self.assertRaisesRegex(self.module.ControlError, "alias_not_ready"):
            self.context()
        state.attributes["kodi_media_installation"] = "foreign"
        self.states[alias] = state
        with self.assertRaisesRegex(self.module.ControlError, "alias_not_ready"):
            self.context()

    def test_foreign_entry_and_disabled_entry_are_rejected(self) -> None:
        with self.assertRaises(self.module.ControlError):
            self.control.context("other", "station")
        self.smart.disabled_by = "user"
        with self.assertRaises(self.module.ControlError):
            self.context()


if __name__ == "__main__":
    unittest.main()
