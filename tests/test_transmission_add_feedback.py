# Tests use the existing nonpackage stdlib unittest discovery convention.
# ruff: noqa: INP001, PT009
"""Render the actual manual-add notification and input-clear condition."""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path
from typing import Any

import yaml
from jinja2 import StrictUndefined
from jinja2.nativetypes import NativeEnvironment


def _regex_match(value: str, pattern: str) -> bool:
    """Match the documented HA regex filter semantics in lightweight tests."""
    return re.match(pattern, value) is not None


class TransmissionAddFeedbackTests(unittest.TestCase):
    """Successful torrent creation can still leave source setup pending."""

    def setUp(self) -> None:
        """Read the actual package with secret references treated as plain text."""
        source = Path(
            os.environ.get(
                "TRANSMISSION_PACKAGE",
                str(Path(__file__).resolve().parents[1] / "packages/transmission.yaml"),
            )
        )
        package = source.read_text()
        start = package.index("  transmission_add_from_input:\n")
        end = package.index("\n  transmission_pause_all:", start)
        self.sequence = yaml.safe_load(package[start:end])[
            "transmission_add_from_input"
        ]["sequence"]
        self.environment = NativeEnvironment(undefined=StrictUndefined)
        self.environment.filters["regex_match"] = _regex_match

    def _message(self, response: dict[str, Any]) -> str:
        branch = next(step["choose"][0] for step in self.sequence if "choose" in step)
        action = next(
            step
            for step in branch["sequence"]
            if step.get("action") == "persistent_notification.create"
        )
        return str(
            self.environment.from_string(action["data"]["message"]).render(
                add_response=response
            )
        )

    def _clears(self, current: str, response: dict[str, Any] | None) -> bool:
        step = self.sequence[-1]
        if step.get("action") == "input_text.set_value":
            return True
        condition = step["if"][0]["value_template"]
        context = {
            "states": lambda _entity: current,
            "torrent_value": "submitted-topic",
            "is_rutracker_topic": response is not None,
        }
        if response is not None:
            context["add_response"] = response
        return self.environment.from_string(condition).render(context) is True

    def test_topic_routing_rejects_foreign_embedded_urls(self) -> None:
        """Route only direct origins and exact paths accepted by the backend."""
        cases = (
            ("https://rutracker.org/forum/viewtopic.php?t=123", True),
            ("http://rutracker.org/forum/dl.php?t=123", True),
            ("HTTPS://WWW.RUTRACKER.ORG:443/forum/viewtopic.php?t=123", True),
            ("http://www.rutracker.org:80/forum/dl.php?t=123", True),
            ("https://rutracker.org/forum/viewtopic.php?t=123#post", True),
            (
                "https://dl.example/get?src=https://rutracker.org/forum/viewtopic.php?t=123",
                False,
            ),
            ("https://rutracker.org.invalid/forum/viewtopic.php?t=123", False),
            ("https://other.rutracker.org/forum/viewtopic.php?t=123", False),
            ("https://user@rutracker.org/forum/viewtopic.php?t=123", False),
            ("https://rutracker.org:80/forum/viewtopic.php?t=123", False),
            ("http://rutracker.org:443/forum/viewtopic.php?t=123", False),
            ("ftp://rutracker.org/forum/viewtopic.php?t=123", False),
            ("https://rutracker.org/forum/viewtopic.php/other?t=123", False),
            ("https://rutracker.org/forum/VIEWTOPIC.php?t=123", False),
            ("https://rutracker.org/forum/viewtopic.php", False),
            ("magnet:?xt=urn:btih:123", False),
        )
        template = self.sequence[0]["variables"]["is_rutracker_topic"]
        for value, expected in cases:
            with self.subTest(value=value):
                result = self.environment.from_string(template).render(
                    torrent_value=value,
                    torrent_lower=value.lower(),
                )
                self.assertIs(result, expected)

    def test_partial_success_shows_queue_warning(self) -> None:
        """A created torrent must not hide the producer's pending setup warning."""
        message = self._message(
            {
                "ok": True,
                "title": "Fixture series",
                "warning": "Queue setup pending: source_registration_busy",
            }
        )
        self.assertIn("Added Fixture series", message)
        self.assertIn("source_registration_busy", message)

    def test_plain_success_has_no_missing_warning_error(self) -> None:
        """An ordinary add renders without an optional warning field."""
        self.assertIn(
            "Added Fixture movie", self._message({"ok": True, "title": "Fixture movie"})
        )

    def test_failed_add_shows_error_without_success(self) -> None:
        """The existing failed-result branch stays distinct from partial success."""
        message = self._message({"ok": False, "error": "invalid_topic"})
        self.assertIn("Failed: invalid_topic", message)
        self.assertNotIn("Added", message)

    def test_newer_input_is_not_cleared_after_old_add(self) -> None:
        """A later user edit survives completion of the original request."""
        self.assertFalse(self._clears("newer-topic", {"ok": True}))

    def test_failed_add_retains_original_input(self) -> None:
        """A failed add leaves the original value available for correction."""
        self.assertFalse(self._clears("submitted-topic", {"ok": False}))

    def test_success_clears_only_still_submitted_input(self) -> None:
        """Both tracker and native add paths retain their successful clear action."""
        self.assertTrue(self._clears("submitted-topic", {"ok": True}))
        self.assertTrue(self._clears("submitted-topic", None))


if __name__ == "__main__":
    unittest.main()
